#include <stdint.h>
#include <limits.h>
#include <stdlib.h>
#include <stdio.h>

#define OV_EXCLUDE_STATIC_CALLBACKS
#include <vorbis/vorbisfile.h>
#define DR_MP3_NO_STDIO
#define DR_MP3_IMPLEMENTATION
#include "dr_mp3.h"

#if defined(_WIN32)
#define PUBLIC __declspec(dllexport)
#else
#define PUBLIC __attribute__((visibility("default")))
#endif

typedef size_t (*Read)(void *, void *, size_t);
typedef int (*Seek)(void *, int64_t, int);
typedef int64_t (*Tell)(void *);

typedef struct {
    void *source;
    Read read;
    Seek seek;
    Tell tell;
    union {
        OggVorbis_File vorbis;
        drmp3 mp3;
    } decoder;
    int format;
    int rate;
    int channels;
    int64_t position;
    int64_t frames;
} PCM;

static size_t vorbis_read(void *output, size_t size, size_t count, void *opaque) {
    PCM *pcm = opaque;
    return size ? pcm->read(pcm->source, output, size * count) / size : 0;
}

static int vorbis_seek(void *opaque, ogg_int64_t offset, int origin) {
    PCM *pcm = opaque;
    return pcm->seek(pcm->source, offset, origin);
}

static long vorbis_tell(void *opaque) {
    PCM *pcm = opaque;
    int64_t offset = pcm->tell(pcm->source);
    return offset < 0 || offset > LONG_MAX ? -1 : (long)offset;
}

static size_t mp3_read(void *opaque, void *output, size_t count) {
    PCM *pcm = opaque;
    return pcm->read(pcm->source, output, count);
}

static drmp3_bool32 mp3_seek(void *opaque, int offset, drmp3_seek_origin origin) {
    PCM *pcm = opaque;
    int whence = origin == DRMP3_SEEK_SET ? SEEK_SET
               : origin == DRMP3_SEEK_CUR ? SEEK_CUR : SEEK_END;
    return pcm->seek(pcm->source, offset, whence) == 0;
}

static drmp3_bool32 mp3_tell(void *opaque, drmp3_int64 *offset) {
    PCM *pcm = opaque;
    *offset = pcm->tell(pcm->source);
    return *offset >= 0;
}

PUBLIC void rpkrkr_pcm_close(PCM *pcm) {
    if (pcm->format == 1) {
        ov_clear(&pcm->decoder.vorbis);
    } else {
        drmp3_uninit(&pcm->decoder.mp3);
    }
    free(pcm);
}

PUBLIC PCM *rpkrkr_pcm_open(int format, void *source, Read read, Seek seek, Tell tell) {
    PCM *pcm = calloc(1, sizeof(*pcm));
    if (pcm == NULL) return NULL;
    pcm->source = source;
    pcm->read = read;
    pcm->seek = seek;
    pcm->tell = tell;
    pcm->format = format;
    pcm->frames = -1;

    if (format == 1) {
        ov_callbacks callbacks = {vorbis_read, vorbis_seek, NULL, vorbis_tell};
        OggVorbis_File *decoder = &pcm->decoder.vorbis;
        if (ov_open_callbacks(pcm, decoder, NULL, 0, callbacks) != 0) {
            free(pcm);
            return NULL;
        }
        const vorbis_info *info = ov_info(decoder, 0);
        if (info == NULL) {
            rpkrkr_pcm_close(pcm);
            return NULL;
        }
        pcm->rate = info->rate;
        pcm->channels = info->channels;
        for (int link = 1; link < ov_streams(decoder); ++link) {
            info = ov_info(decoder, link);
            if (info->rate != pcm->rate || info->channels != pcm->channels) {
                rpkrkr_pcm_close(pcm);
                return NULL;
            }
        }
        pcm->frames = ov_pcm_total(decoder, -1);
        if (ov_pcm_tell(decoder) != 0 && ov_pcm_seek(decoder, 0) != 0) {
            rpkrkr_pcm_close(pcm);
            return NULL;
        }
    } else {
        drmp3 *decoder = &pcm->decoder.mp3;
        if (!drmp3_init(decoder, mp3_read, mp3_seek, mp3_tell, NULL, pcm, NULL)) {
            free(pcm);
            return NULL;
        }
        pcm->rate = decoder->sampleRate;
        pcm->channels = decoder->channels;
        if (decoder->totalPCMFrameCount != DRMP3_UINT64_MAX) {
            pcm->frames = (int64_t)drmp3_get_pcm_frame_count(decoder);
        }
    }

    if (pcm->rate <= 0 || pcm->channels <= 0) {
        rpkrkr_pcm_close(pcm);
        return NULL;
    }
    return pcm;
}

PUBLIC int rpkrkr_pcm_rate(const PCM *pcm) { return pcm->rate; }
PUBLIC int rpkrkr_pcm_channels(const PCM *pcm) { return pcm->channels; }
PUBLIC int64_t rpkrkr_pcm_frames(const PCM *pcm) { return pcm->frames; }

PUBLIC int rpkrkr_pcm_read(PCM *pcm, int64_t first, int count, int16_t *output) {
    if (first < 0 || count <= 0 || (pcm->frames >= 0 && first >= pcm->frames)) return 0;
    if (pcm->format == 2) {
        drmp3 *decoder = &pcm->decoder.mp3;
        if (first != pcm->position && !drmp3_seek_to_pcm_frame(decoder, first)) {
            pcm->position = -1;
            if (pcm->frames < 0) {
                pcm->frames = (int64_t)drmp3_get_cursor_in_pcm_frames(decoder);
            }
            return 0;
        }
        int read = (int)drmp3_read_pcm_frames_s16(decoder, count, output);
        pcm->position = first + read;
        if (read < count && pcm->frames < 0) pcm->frames = pcm->position;
        return read;
    }

    OggVorbis_File *decoder = &pcm->decoder.vorbis;
    if (first != pcm->position && ov_pcm_seek(decoder, first) != 0) {
        pcm->position = -1;
        return 0;
    }
    int bytes_per_frame = 2 * pcm->channels;
    int bytes = 0;
    while (bytes < count * bytes_per_frame) {
        int section;
        long read = ov_read(decoder, (char *)output + bytes,
                            count * bytes_per_frame - bytes, 0, 2, 1, &section);
        if (read == OV_HOLE) continue;
        if (read <= 0) break;
        bytes += (int)read;
    }
    pcm->position = ov_pcm_tell(decoder);
    return bytes / bytes_per_frame;
}

#ifdef __wasm__
__attribute__((import_module("pcm_io"), import_name("read")))
extern size_t web_read(void *, void *, size_t);
__attribute__((import_module("pcm_io"), import_name("seek")))
extern int web_seek(void *, int64_t, int);
__attribute__((import_module("pcm_io"), import_name("tell")))
extern int64_t web_tell(void *);

PUBLIC PCM *rpkrkr_pcm_web_open(int format, uintptr_t source) {
    return rpkrkr_pcm_open(format, (void *)source, web_read, web_seek, web_tell);
}

PUBLIC void *rpkrkr_pcm_web_buffer(size_t bytes) { return malloc(bytes); }
PUBLIC void rpkrkr_pcm_web_free(void *buffer) { free(buffer); }
#endif

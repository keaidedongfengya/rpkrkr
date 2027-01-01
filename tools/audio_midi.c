/* Render a timed MIDI event packet using a General MIDI SoundFont. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <vorbis/vorbisfile.h>

/* SF3 stores each sampled instrument as one or more mono Vorbis streams. */
struct midi_sample_stream {
    const unsigned char *next;
    size_t remaining;
};

static size_t midi_sample_read(void *output, size_t size, size_t count, void *source)
{
    struct midi_sample_stream *stream = source;
    if (!size)
        return 0;
    if (count > stream->remaining / size)
        count = stream->remaining / size;
    size_t bytes = size * count;
    memcpy(output, stream->next, bytes);
    stream->next += bytes;
    stream->remaining -= bytes;
    return count;
}

static int midi_decode_vorbis(const unsigned char *first, const unsigned char *last,
        float **pcm, unsigned int *used, unsigned int *capacity, unsigned int initial)
{
    const unsigned int max_samples = 64u * 1024u * 1024u;
    if (*used >= max_samples || !initial || initial > max_samples)
        return 0;
    const ov_callbacks callbacks = {midi_sample_read, NULL, NULL, NULL};
    struct midi_sample_stream source = {first, (size_t)(last - first)};
    OggVorbis_File stream;
    if (ov_open_callbacks(&source, &stream, NULL, 0, callbacks) != 0)
        return 0;

    int success = 0;
    unsigned int start = *used;
    for (;;) {
        int section;
        float **planes;
        long samples = ov_read_float(&stream, &planes, 4096, &section);
        if (samples == 0) {
            success = *used > start;
            break;
        }
        if (samples < 0 || section != 0 || (unsigned long)samples > max_samples - *used)
            break;
        unsigned int needed = *used + (unsigned int)samples;
        if (needed > *capacity) {
            unsigned int next = *capacity ? *capacity : initial;
            while (next < needed) {
                unsigned int step = next < 1048576u ? next : 1048576u;
                next += step < max_samples - next ? step : max_samples - next;
            }
            float *expanded = realloc(*pcm, (size_t)next * sizeof(float));
            if (!expanded)
                break;
            *pcm = expanded;
            *capacity = next;
        }
        memcpy(*pcm + *used, planes[0], (size_t)samples * sizeof(float));
        *used = needed;
    }
    ov_clear(&stream);
    return success;
}

#define TSF_STATIC
#define TSF_NO_STDIO
#define TSF_DECODE_VORBIS midi_decode_vorbis
#define TSF_LAZY_SF3
/* The caller's bank remains alive until tsf_close at the end of this render. */
#define TSF_BORROW_SF2_PCM
#define TSF_IMPLEMENTATION
#include "tsf.h"

#if defined(_WIN32)
#define RPKRKR_EXPORT __declspec(dllexport)
#else
#define RPKRKR_EXPORT __attribute__((visibility("default")))
#endif

#define MIDI_RATE 32000
#define EVENT_BYTES 8
#define MAX_FRAMES (MIDI_RATE * 600)

static uint32_t frame_number(const unsigned char *event)
{
    return (uint32_t)event[0] | ((uint32_t)event[1] << 8) |
           ((uint32_t)event[2] << 16) | ((uint32_t)event[3] << 24);
}

static void midi_reset(tsf *synth)
{
    tsf_reset(synth);
    for (int channel = 0; channel < 16; ++channel)
        tsf_channel_set_presetnumber(synth, channel, 0, channel == 9);
}

static int midi_event(tsf *synth, unsigned char status, int a, int b)
{
    int channel = status & 15;
    if (status == 0xff) {
        midi_reset(synth);
        return 1;
    }
    switch (status & 0xf0) {
    case 0x80: tsf_channel_note_off(synth, channel, a); break;
    case 0x90:
        if (b) return tsf_channel_note_on(synth, channel, a, b / 127.0f);
        else tsf_channel_note_off(synth, channel, a);
        break;
    case 0xb0: tsf_channel_midi_control(synth, channel, a, b); break;
    case 0xc0: tsf_channel_set_presetnumber(synth, channel, a, channel == 9); break;
    case 0xe0: tsf_channel_set_pitchwheel(synth, channel, (b << 7) | a); break;
    }
    return 1;
}

RPKRKR_EXPORT int rpkrkr_pcm_midi_render(const void *bank, int bank_bytes,
        const unsigned char *events, int event_bytes, int frames, short *output)
{
    if (!bank || bank_bytes <= 0 || !events || event_bytes < 0 || event_bytes % EVENT_BYTES ||
        frames <= 0 || frames > MAX_FRAMES || !output)
        return 0;
    uint32_t cursor = 0;
    for (int i = 0; i < event_bytes; i += EVENT_BYTES) {
        uint32_t next = frame_number(events + i);
        if (next < cursor || next > (uint32_t)frames || events[i + 5] > 127 || events[i + 6] > 127)
            return 0;
        cursor = next;
    }
    tsf *synth = tsf_load_memory(bank, bank_bytes);
    if (!synth) return 0;
    if (!tsf_set_max_voices(synth, 96)) {
        tsf_close(synth);
        return 0;
    }
    tsf_set_output(synth, TSF_STEREO_INTERLEAVED, MIDI_RATE, -9.0f);
    midi_reset(synth);
    cursor = 0;
    for (int i = 0; i < event_bytes; i += EVENT_BYTES) {
        uint32_t next = frame_number(events + i);
        if (next != cursor)
            tsf_render_short(synth, output + cursor * 2, (int)(next - cursor), 0);
        if (!midi_event(synth, events[i + 4], events[i + 5], events[i + 6])) {
            tsf_close(synth);
            return 0;
        }
        cursor = next;
    }
    if (cursor < (uint32_t)frames)
        tsf_render_short(synth, output + cursor * 2, frames - (int)cursor, 0);
    tsf_close(synth);
    return frames;
}

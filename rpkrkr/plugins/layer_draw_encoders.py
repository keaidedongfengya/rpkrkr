"""Image encoders for layerExDraw on platforms without GDI+."""

from struct import pack
from io import BytesIO


def _jpg(pixels, stream, options):
    from renpy import display, pygame

    image = display.pgrender.surface((pixels.width, pixels.height), True)
    image.from_data(pixels.data)
    quality = max(-1, min(100, options.get("quality", -1)))
    # Ren'Py's SDL stream adapter treats a file whose .name is a numeric
    # descriptor as a path. A BytesIO works for game files and virtual media.
    with BytesIO() as encoded:
        pygame.image.save(image, encoded, "jpg", compression=quality)
        with encoded.getbuffer() as data:
            stream.write(data)


def _tiff(pixels, stream, options):
    channels = 4 if options.get("depth") == 32 else 3
    width, height = pixels.width, pixels.height
    # A single uncompressed, chunky RGB strip. ExtraSamples=2 is straight alpha.
    tags = [
        (256, 4, 1, width), (257, 4, 1, height), (258, 3, channels, None),
        (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, None),
        (277, 3, 1, channels), (278, 4, 1, height), (279, 4, 1, width * height * channels),
        (284, 3, 1, 1),
    ]
    if channels == 4:
        tags.append((338, 3, 1, 2))
    bits = 8 + 2 + len(tags) * 12 + 4
    offset = bits + channels * 2
    stream.write(b"II*\0" + pack("<IH", 8, len(tags)))
    for tag, kind, count, value in tags:
        stream.write(pack("<HHII", tag, kind, count, value if value is not None else (bits if tag == 258 else offset)))
    stream.write(b"\0" * 4 + pack("<" + "H" * channels, *((8,) * channels)))
    pitch = width * 4
    for y in range(height):
        row = pixels.data[y * pitch:(y + 1) * pitch]
        if channels == 3:
            rgb = bytearray(width * 3)
            for i in range(3):
                rgb[i::3] = row[i::4]
            row = rgb
        stream.write(row)


def _gif(pixels, stream, options):
    width, height = pixels.width, pixels.height
    if width > 65535 or height > 65535:
        raise ValueError("GIF dimensions exceed the format limit")
    data = pixels.data
    palette = {}
    for start in range(0, len(data), 4):
        if data[start + 3] >= 128:
            rgb = bytes(data[start:start + 3])
            palette.setdefault(rgb, len(palette))
            if len(palette) == 256:
                palette = None
                break
    if palette is None:
        colors = bytes(level for r in range(8) for g in range(8) for b in range(4)
                       for level in (r * 255 // 7, g * 255 // 7, b * 255 // 3))
    else:
        colors = b"".join(palette).ljust(256 * 3, b"\0")
    interlaced = options.get("scanmethod") == 7
    legacy = options.get("version") == 9 and not any(a < 128 for a in data[3::4])
    stream.write(b"GIF87a" if legacy else b"GIF89a")
    stream.write(pack("<HHBBB", width, height, 0xf7, 255, 0))
    stream.write(colors)
    if not legacy:
        stream.write(b"\x21\xf9\x04\x01\0\0\xff\0")
    stream.write(b"," + pack("<HHHHBB", 0, 0, width, height, 0x40 if interlaced else 0, 8))
    # Emit bounded runs of literal LZW symbols separated by dictionary clears.
    rows = (y for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)) for y in range(start, height, step)) if interlaced else range(height)
    payload = bytearray()
    bits, packed, since_clear = 0, 0, 0

    def code(symbol):
        nonlocal bits, packed
        packed |= symbol << bits
        bits += 9
        while bits >= 8:
            payload.append(packed & 255)
            packed >>= 8
            bits -= 8
        if len(payload) >= 255:
            stream.write(b"\xff" + payload[:255])
            del payload[:255]

    code(256)
    for y in rows:
        for offset in range(4 * y * width, 4 * (y + 1) * width, 4):
            r, g, b, a = data[offset:offset + 4]
            if a < 128:
                index = 255
            elif palette is None:
                index = min(254, (r >> 5) * 32 + (g >> 5) * 4 + (b >> 6))
            else:
                index = palette[bytes((r, g, b))]
            if since_clear == 250:
                code(256)
                since_clear = 0
            code(index)
            since_clear += 1
    code(257)
    if bits:
        payload.append(packed & 255)
    if payload:
        stream.write(bytes((len(payload),)) + payload)
    stream.write(b"\0;")


def write_image(pixels, stream, mime, options):
    if mime == "image/png":
        stream.write(pixels.png())
    elif mime == "image/bmp":
        depth = options.get("depth", 24)
        stream.write(pixels.bmp(depth if depth in (8, 24, 32) else 24))
    elif mime == "image/jpeg":
        _jpg(pixels, stream, options)
    elif mime == "image/gif":
        _gif(pixels, stream, options)
    elif mime == "image/tiff":
        _tiff(pixels, stream, options)

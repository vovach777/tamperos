"""hximg — PNG without Pillow: read, write, crop, thumbnail, contact sheet (stdlib zlib only).

The harness shows the model a small preview (long side <= 768 px). To look closer, crop the
interesting region of the full-size image into ./preview.png and it is shown at the next step:

    from hximg import *
    im = read_png("shot.png")                      # {"w","h","ch","px": bytearray}
    info("shot.png")                                # size, channels
    crop("shot.png", (x, y, w, h), out="preview.png", scale=2)   # zoom into a region
    thumb("shot.png", 512, out="preview.png")       # small overview
    sheet(["a.png", "b.png", "c.png"], out="preview.png", cell=256)   # several views in one image
    pixel(im, x, y)                                 # (r, g, b[, a])
Supports 8-bit grayscale/RGB/RGBA (+alpha), non-interlaced: what browsers and most tools write.
"""
from __future__ import annotations

import struct
import zlib

__all__ = ["read_png", "write_png", "info", "crop", "thumb", "sheet", "pixel"]

_SIG = b"\x89PNG\r\n\x1a\n"
_CH = {0: 1, 2: 3, 4: 2, 6: 4}


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def read_png(path):
    """Decode an 8-bit non-interlaced PNG into {'w','h','ch','px'} (row-major bytes)."""
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(_SIG):
        raise ValueError(f"{path}: not a PNG")
    pos, idat, w = 8, [], None
    while pos < len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if typ == b"IHDR":
            w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in _CH or inter:
                raise ValueError(f"{path}: only 8-bit non-interlaced gray/RGB/RGBA PNG (got depth={depth} type={ctype} interlace={inter})")
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
    ch = _CH[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride = w * ch
    px = bytearray(h * stride)
    prev = bytearray(stride)
    i = 0
    for y in range(h):
        f = raw[i]; i += 1
        line = bytearray(raw[i:i + stride]); i += stride
        if f == 1:
            for x in range(ch, stride):
                line[x] = (line[x] + line[x - ch]) & 255
        elif f == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif f == 3:
            for x in range(stride):
                left = line[x - ch] if x >= ch else 0
                line[x] = (line[x] + ((left + prev[x]) >> 1)) & 255
        elif f == 4:
            for x in range(stride):
                left = line[x - ch] if x >= ch else 0
                ul = prev[x - ch] if x >= ch else 0
                line[x] = (line[x] + _paeth(left, prev[x], ul)) & 255
        px[y * stride:(y + 1) * stride] = line
        prev = line
    if ch == 2:   # gray+alpha -> RGBA for simplicity
        out = bytearray(w * h * 4)
        for k in range(w * h):
            g, a = px[2 * k], px[2 * k + 1]
            out[4 * k:4 * k + 4] = bytes((g, g, g, a))
        px, ch = out, 4
    if ch == 1:
        out = bytearray(w * h * 3)
        for k in range(w * h):
            out[3 * k:3 * k + 3] = bytes((px[k],) * 3)
        px, ch = out, 3
    return {"w": w, "h": h, "ch": ch, "px": px}


def write_png(im, path):
    """Encode {'w','h','ch','px'} (ch 3 or 4) as PNG."""
    w, h, ch = im["w"], im["h"], im["ch"]
    stride = w * ch
    raw = b"".join(b"\x00" + bytes(im["px"][y * stride:(y + 1) * stride]) for y in range(h))

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)
    hdr = struct.pack(">IIBBBBB", w, h, 8, 6 if ch == 4 else 2, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(_SIG + chunk(b"IHDR", hdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    return path


def _load(src):
    return src if isinstance(src, dict) else read_png(src)


def info(src):
    """Print and return (w, h, channels)."""
    im = _load(src)
    print(f"{src if isinstance(src, str) else 'image'}: {im['w']}x{im['h']}, {im['ch']} channels")
    return im["w"], im["h"], im["ch"]


def pixel(src, x, y):
    """Colour at (x, y)."""
    im = _load(src)
    k = (y * im["w"] + x) * im["ch"]
    return tuple(im["px"][k:k + im["ch"]])


def _resample(im, nw, nh):
    w, h, ch, px = im["w"], im["h"], im["ch"], im["px"]
    out = bytearray(nw * nh * ch)
    for y in range(nh):
        y0, y1 = y * h // nh, max(y * h // nh + 1, (y + 1) * h // nh)
        for x in range(nw):
            x0, x1 = x * w // nw, max(x * w // nw + 1, (x + 1) * w // nw)
            acc = [0] * ch
            n = 0
            for yy in range(y0, y1, max(1, (y1 - y0) // 4)):        # box filter, subsampled for speed
                base = yy * w
                for xx in range(x0, x1, max(1, (x1 - x0) // 4)):
                    k = (base + xx) * ch
                    for c in range(ch):
                        acc[c] += px[k + c]
                    n += 1
            o = (y * nw + x) * ch
            for c in range(ch):
                out[o + c] = acc[c] // n
    return {"w": nw, "h": nh, "ch": ch, "px": out}


def crop(src, box, out="preview.png", scale=1):
    """Cut box=(x, y, w, h) out of the image, optionally enlarge (nearest) by `scale`, save."""
    im = _load(src)
    x, y, bw, bh = box
    x, y = max(0, x), max(0, y)
    bw, bh = min(bw, im["w"] - x), min(bh, im["h"] - y)
    ch = im["ch"]
    px = bytearray()
    for yy in range(y, y + bh):
        k = (yy * im["w"] + x) * ch
        px += im["px"][k:k + bw * ch]
    part = {"w": bw, "h": bh, "ch": ch, "px": px}
    if scale != 1:
        s = int(scale)
        big = bytearray()
        for yy in range(bh):
            row = bytearray()
            for xx in range(bw):
                k = (yy * bw + xx) * ch
                row += bytes(px[k:k + ch]) * s
            big += bytes(row) * s
        part = {"w": bw * s, "h": bh * s, "ch": ch, "px": big}
    write_png(part, out)
    print(f"crop {box} x{scale} -> {out} ({part['w']}x{part['h']})")
    return out


def thumb(src, max_side=512, out="preview.png"):
    """Downscale so the long side is at most max_side; save."""
    im = _load(src)
    k = max(im["w"], im["h"]) / max_side
    if k > 1:
        im = _resample(im, max(1, int(im["w"] / k)), max(1, int(im["h"] / k)))
    write_png(im, out)
    print(f"thumb -> {out} ({im['w']}x{im['h']})")
    return out


def sheet(srcs, out="preview.png", cell=256, cols=None):
    """Tile several images (each fitted into cell x cell) into one contact sheet."""
    ims = [_load(s) for s in srcs]
    cols = cols or min(len(ims), 4)
    rows = (len(ims) + cols - 1) // cols
    W, H = cols * cell, rows * cell
    px = bytearray([255]) * (W * H * 3)
    for i, im in enumerate(ims):
        k = max(im["w"], im["h"]) / cell
        t = _resample(im, max(1, int(im["w"] / k)), max(1, int(im["h"] / k))) if k > 1 else im
        ox, oy = (i % cols) * cell, (i // cols) * cell
        for y in range(t["h"]):
            for x in range(t["w"]):
                s = (y * t["w"] + x) * t["ch"]
                d = ((oy + y) * W + ox + x) * 3
                px[d:d + 3] = t["px"][s:s + 3]
    write_png({"w": W, "h": H, "ch": 3, "px": px}, out)
    print(f"sheet of {len(ims)} -> {out} ({W}x{H})")
    return out

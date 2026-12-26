"""Rebuild LiveDub icons from the vector favicon with Python, CairoSVG and Pillow.

Run python scripts/make_icon.py from any directory. The macOS container uses PNG
representations at each point size and scale, including the Retina variants.
"""
import io
import math
import struct
from pathlib import Path

import cairosvg
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web/theater"
DEPLOY = ROOT / "deploy"
LANCZOS = Image.Resampling.LANCZOS


def squircle(size):
    # |x|^5 + |y|^5 = 1. Sample one quadrant and reflect to avoid gaps at the axes.
    radius = (size - 1) / 2
    arc = []
    for i in range(257):
        t = math.pi * i / 512
        arc.append((radius * math.cos(t)**0.4, radius * math.sin(t)**0.4))
    points = []
    for _ in range(4):
        points.extend((radius + x, radius + y) for x, y in arc)
        arc = [(-y, x) for x, y in arc]
    mask = Image.new("L", (size, size))
    ImageDraw.Draw(mask).polygon(points, fill=255)
    return mask


def mac_icon(master):
    scale = master.width // 1024
    side, inset = 844 * scale, 90 * scale
    mask = squircle(side)
    canvas = Image.new("RGBA", master.size)
    for offset, blur, opacity in [(14, 24, 55), (4, 5, 38)]:
        shadow = Image.new("L", master.size)
        shadow.paste(mask, (inset, inset + offset * scale))
        shadow = shadow.filter(ImageFilter.GaussianBlur(blur * scale))
        layer = Image.new("RGBA", master.size, (5, 12, 48))
        layer.putalpha(shadow.point(lambda x: x * opacity / 255))
        canvas.alpha_composite(layer)
    tile = master.resize(mask.size, LANCZOS)
    tile.putalpha(mask)
    canvas.alpha_composite(tile, (inset, inset))
    return canvas


def chunk(name, data):
    return struct.pack(">4sI", name.encode(), len(data) + 8) + data


def icns(master):
    data = bytearray()
    for size, tags in [(16, ["icp4"]), (32, ["icp5", "ic11"]), (64, ["icp6", "ic12"]),
                       (128, ["ic07"]), (256, ["ic08", "ic13"]), (512, ["ic09", "ic14"]), (1024, ["ic10"])]:
        png = io.BytesIO()
        master.resize((size, size), LANCZOS).save(png, "PNG")
        for tag in tags:
            data.extend(chunk(tag, png.getvalue()))
    return chunk("icns", data)


def main():
    vector = (WEB / "favicon.svg").read_bytes()
    png = cairosvg.svg2png(bytestring=vector, output_width=2048, output_height=2048)
    master = Image.open(io.BytesIO(png)).convert("RGB")
    for size in (32, 64, 180, 192, 512):
        name = "favicon" if size <= 64 else "icon"
        master.resize((size, size), LANCZOS).save(WEB / f"{name}-{size}.png")
    mac = mac_icon(master).resize((1024, 1024), LANCZOS)
    mac.save(DEPLOY / "AppIcon.png")
    (DEPLOY / "AppIcon.icns").write_bytes(icns(mac))


if __name__ == "__main__":
    main()

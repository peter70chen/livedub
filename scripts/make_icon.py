"""Rebuild LiveDub icons from the vector favicon with Python, CairoSVG and Pillow.

Run python scripts/make_icon.py from any directory. The macOS container uses PNG
representations at each point size and scale, including the Retina variants.
"""
import io
import math
import struct
import xml.etree.ElementTree as ET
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


def render_icon():
    """Render the headphones and live wave, including the glow CairoSVG skips."""
    size = 3072
    root = ET.parse(WEB / "favicon.svg").getroot()
    layers = list(root)
    root[:] = [root.find("{*}defs")]
    master = Image.new("RGBA", (size, size))

    def composite(radius=0):
        png = cairosvg.svg2png(bytestring=ET.tostring(root), output_width=size, output_height=size)
        layer = Image.open(io.BytesIO(png)).convert("RGBA")
        if radius:
            # Blur premultiplied channels to keep the edge of the glow bright.
            blur = ImageFilter.GaussianBlur(radius * size / 1024)
            layer = layer.convert("RGBa").filter(blur).convert("RGBA")
        master.alpha_composite(layer)
        del root[1:]  # keep the shared definitions

    for layer in layers[1:]:
        if effect := layer.attrib.pop("filter", None):
            composite()
            name = effect.removeprefix("url(#").removesuffix(")")
            blur = root.find(f".//{{*}}filter[@id='{name}']/{{*}}feGaussianBlur")
            root.append(layer)
            composite(float(blur.attrib["stdDeviation"]))
        else:
            root.append(layer)
    composite()
    return master.convert("RGB")


def main():
    master = render_icon()
    for size in (32, 64, 180, 192, 512):
        name = "favicon" if size <= 64 else "icon"
        master.resize((size, size), LANCZOS).save(WEB / f"{name}-{size}.png")
    mac = mac_icon(master).resize((1024, 1024), LANCZOS)
    mac.save(DEPLOY / "AppIcon.png")
    (DEPLOY / "AppIcon.icns").write_bytes(icns(mac))


if __name__ == "__main__":
    main()

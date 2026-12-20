"""Original static, transparent stickers from the built-in pack."""

from functools import lru_cache
from io import BytesIO
from math import cos, pi, sin

from PIL import Image, ImageDraw


@lru_cache(maxsize=32)
def render(key: str) -> bytes:
    image = Image.new("RGBA", (512, 512))
    d = ImageDraw.Draw(image)
    ink = "#312947"
    white = "#fffaf4"
    color = {
        "sun": "#ffd458",
        "love": "#ffa0aa",
        "cheer": "#a8e8b3",
        "moon": "#b9b1ff",
        "surprise": "#85d5ff",
        "wink": "#ffb56c",
    }[key]
    if key in ("sun", "cheer", "surprise"):
        for i in range(12):
            a = i * pi / 6
            d.line([(256 + r * cos(a), 256 + r * sin(a)) for r in (192, 234)], fill=white, width=38)
            d.line([(256 + r * cos(a), 256 + r * sin(a)) for r in (192, 226)], fill=color, width=19)
    d.ellipse((54, 62, 458, 466), fill=white)
    d.ellipse((68, 76, 444, 452), fill=color, outline=ink, width=11)
    for x in (179, 333):
        d.ellipse((x - 46, 271, x + 32, 300), fill="#fa8484")
        if key == "love":
            for dx in (-20, 20):
                d.ellipse((x + dx - 26, 176, x + dx + 26, 228), fill="#de285b")
            d.polygon([(x - 44, 212), (x + 44, 212), (x, 262)], fill="#de285b")
        elif key in ("moon", "cheer") or key == "wink" and x > 256:
            d.arc(
                (x - 32, 195, x + 32, 250),
                0 if key == "moon" else 180,
                180 if key == "moon" else 360,
                fill=ink,
                width=13,
            )
        else:
            d.ellipse((x - 19, 190, x + 19, 248), fill=ink)
            d.ellipse((x - 9, 197, x + 3, 210), fill=white)
    if key == "surprise":
        d.ellipse((226, 283, 286, 361), fill=ink)
    elif key == "cheer":
        d.chord((181, 212, 331, 364), 0, 180, fill=ink)
        d.arc((211, 312, 301, 360), 180, 360, fill="#ff819a", width=17)
    else:
        d.arc((196, 245, 316, 337), 10, 170, fill=ink, width=13)
    if key == "moon":
        for x, y, r in [(366, 96, 39), (437, 38, 26)]:
            d.line(
                [(x - r, y - r), (x + r, y - r), (x - r, y + r), (x + r, y + r)],
                fill=ink,
                width=13,
                joint="curve",
            )
    output = BytesIO()
    image.resize((256, 256), Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()

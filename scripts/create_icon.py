"""Generate multi-size OmniHub .ico and .png assets using Pillow."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def create_omnihub_icon(size: int = 256) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = int(size * 0.06)
    radius = int(size * 0.22)
    x0, y0, x1, y1 = margin, margin, size - margin, size - margin

    # Base rounded square with subtle vertical gradient simulation
    for y in range(y0, y1):
        t = (y - y0) / max(1, (y1 - y0))
        r = int(15 + t * 14)
        g = int(23 + t * 38)
        b = int(42 + t * 62)
        draw.line([(x0, y), (x1, y)], fill=(r, g, b, 255))

    # Mask rounded corners
    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=255)
    img.putalpha(mask)

    draw = ImageDraw.Draw(img)
    # Subtle cyan border ring
    stroke_w = max(2, int(size * 0.03))
    draw.rounded_rectangle(
        [x0 + stroke_w // 2, y0 + stroke_w // 2, x1 - stroke_w // 2, y1 - stroke_w // 2],
        radius=radius,
        outline=(56, 189, 248, 210),
        width=stroke_w,
    )

    cx, cy = size // 2, size // 2
    orbit_r = int(size * 0.24)
    node_r = max(3, int(size * 0.065))
    center_r = max(5, int(size * 0.115))

    nodes = [
        (cx, cy - orbit_r, (56, 189, 248, 255)),     # Top: Telegram cyan
        (cx + orbit_r, cy, (96, 165, 250, 255)),     # Right: FB blue
        (cx, cy + orbit_r, (240, 138, 108, 255)),    # Bottom: LumiScan coral
        (cx - orbit_r, cy, (52, 211, 153, 255)),     # Left: Extension emerald
    ]

    # Connector lines
    line_w = max(2, int(size * 0.035))
    for nx, ny, _ in nodes:
        draw.line([(cx, cy), (nx, ny)], fill=(148, 163, 184, 180), width=line_w)

    # Outer nodes
    for nx, ny, col in nodes:
        draw.ellipse(
            [nx - node_r, ny - node_r, nx + node_r, ny + node_r],
            fill=col,
            outline=(15, 23, 42, 255),
            width=max(1, int(size * 0.015)),
        )

    # Center hub core
    draw.ellipse(
        [cx - center_r, cy - center_r, cx + center_r, cy + center_r],
        fill=(248, 250, 252, 255),
        outline=(56, 189, 248, 255),
        width=max(2, int(size * 0.025)),
    )
    inner_r = max(2, int(center_r * 0.42))
    draw.ellipse(
        [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
        fill=(14, 165, 233, 255),
    )

    return img


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    base = create_omnihub_icon(256)
    png_path = assets / "omnihub.png"
    ico_path = assets / "omnihub.ico"
    base.save(png_path, format="PNG")
    base.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated {png_path} and {ico_path}")


if __name__ == "__main__":
    main()

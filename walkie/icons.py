"""Generate clean PWA app icons using Pillow."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def _render_icon(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)

    # Outer rounded badge
    pad = int(size * 0.08)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=int(size * 0.22),
        fill=(18, 30, 54, 255),
        outline=(56, 189, 248, 255),
        width=max(2, size // 40),
    )

    cx, cy = size // 2, size // 2

    # Radio waves (right-side arcs)
    for idx, frac in enumerate((0.28, 0.36)):
        r = int(size * frac)
        draw.arc(
            [cx - r, cy - r - int(size * 0.04), cx + r, cy + r - int(size * 0.04)],
            start=-50,
            end=50,
            fill=(56, 189, 248, 255) if idx == 0 else (34, 211, 238, 190),
            width=max(3, size // 28),
        )

    # Antenna
    ant_w = max(3, size // 28)
    ant_x = cx - int(size * 0.11)
    draw.line(
        [(ant_x, int(size * 0.35)), (ant_x, int(size * 0.16))],
        fill=(248, 250, 252, 255),
        width=ant_w,
    )
    tip_r = max(3, size // 26)
    draw.ellipse(
        [
            ant_x - tip_r,
            int(size * 0.16) - tip_r,
            ant_x + tip_r,
            int(size * 0.16) + tip_r,
        ],
        fill=(250, 204, 21, 255),
    )

    # Walkie-talkie body
    bw = int(size * 0.32)
    bh = int(size * 0.44)
    bx0 = cx - int(size * 0.20)
    by0 = cy - int(size * 0.14)
    draw.rounded_rectangle(
        [bx0, by0, bx0 + bw, by0 + bh],
        radius=max(6, size // 18),
        fill=(30, 41, 59, 255),
        outline=(226, 232, 240, 255),
        width=max(2, size // 42),
    )

    # Speaker grille slots
    for row in range(3):
        gy = by0 + int(bh * 0.22) + row * max(4, size // 18)
        draw.line(
            [(bx0 + int(bw * 0.22), gy), (bx0 + int(bw * 0.78), gy)],
            fill=(148, 163, 184, 255),
            width=max(2, size // 45),
        )

    # Green active LED
    led_r = max(3, size // 32)
    lx = bx0 + bw // 2
    ly = by0 + int(bh * 0.75)
    draw.ellipse([lx - led_r, ly - led_r, lx + led_r, ly + led_r], fill=(34, 197, 94, 255))

    return img


def ensure_pwa_icons(icons_dir: Path) -> None:
    """Create icon-192.png, icon-512.png, and apple-touch-icon.png if missing."""
    icons_dir.mkdir(parents=True, exist_ok=True)
    specs = {
        "icon-192.png": 192,
        "icon-512.png": 512,
        "apple-touch-icon.png": 180,
    }
    for filename, dim in specs.items():
        target = icons_dir / filename
        if not target.exists():
            _render_icon(dim).save(target, format="PNG")

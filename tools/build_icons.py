"""Build the existing green waveform brand mark as deterministic app icons.

Run from any directory with the project's Pillow 11.2.1 runtime::

    python tools/build_icons.py

The 32-unit CSS mark sits in a 40-unit transparent canvas so its -5 degree
rotation cannot clip. No font, model, browser, or additional package is needed.
Only SVG/PNG/ICO go into assets/icons. Validation images are image scaling
previews, not verification of real Windows display scaling or shell rendering.
Byte-for-byte reproducibility assumes the same Pillow and zlib versions.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import platform
import struct
import zlib

from PIL import Image, ImageDraw, ImageFont, __version__ as PILLOW_VERSION


ROOT = Path(__file__).resolve().parents[1]
NAME = "speaking-audio-maker"
ICO_SIZES = (16, 20, 24, 32, 48, 64, 128, 256)
SUPERSAMPLE = 8
GREEN = "#22765d"
PREVIEW_NOTICE = "Image scaling preview only; not actual OS display-scaling acceptance."
SVG = '''<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 40 40">
  <title>Speaking Audio Maker</title>
  <desc>Existing green waveform brand mark, rotated -5 degrees with transparent safety margins.</desc>
  <g transform="rotate(-5 20 20)">
    <rect x="4" y="4" width="32" height="32" rx="11" fill="#22765d"/>
    <g fill="#ffffff">
      <rect x="9.5" y="13.5" width="3" height="13" rx="1.5"/>
      <rect x="15.5" y="8" width="3" height="24" rx="1.5"/>
      <rect x="21.5" y="10.5" width="3" height="19" rx="1.5"/>
      <rect x="27.5" y="15" width="3" height="10" rx="1.5"/>
    </g>
  </g>
</svg>
'''


def render_icon(size: int) -> Image.Image:
    """Draw CSS geometry at 8x resolution, rotate, then downsample once."""
    pixels = size * SUPERSAMPLE
    scale = pixels / 40
    canvas = Image.new("RGBA", (pixels, pixels), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    def rounded_rect(x: float, y: float, width: float, height: float, radius: float,
                     fill: str) -> None:
        # Pillow includes the end pixel. Subtracting one high-resolution pixel
        # preserves the width/height and keeps the unrotated mark centered.
        draw.rounded_rectangle(
            (x * scale, y * scale, (x + width) * scale - 1, (y + height) * scale - 1),
            radius=radius * scale,
            fill=fill,
        )

    rounded_rect(4, 4, 32, 32, 11, GREEN)
    for x, height in zip((9.5, 15.5, 21.5, 27.5), (13, 24, 19, 10)):
        rounded_rect(x, 20 - height / 2, 3, height, 1.5, "#ffffff")
    # Pillow positive angles are counterclockwise; CSS/SVG negative angles
    # are counterclockwise in their downward-pointing screen coordinates.
    canvas = canvas.rotate(5, resample=Image.Resampling.BICUBIC, expand=False)
    # Area averaging keeps the 8x subpixel antialiasing without Lanczos ringing
    # leaking tiny nonzero alpha values into the outer transparent safety area.
    return canvas.resize((size, size), Image.Resampling.BOX)


def build_assets() -> dict[str, bytes]:
    png = io.BytesIO()
    render_icon(512).save(png, format="PNG", optimize=False, compress_level=9)
    frames = [render_icon(size) for size in ICO_SIZES]
    ico = io.BytesIO()
    frames[-1].save(
        ico,
        format="ICO",
        sizes=[(size, size) for size in ICO_SIZES],
        append_images=frames[:-1],
    )
    return {
        f"{NAME}.svg": SVG.encode("utf-8"),
        f"{NAME}.png": png.getvalue(),
        f"{NAME}.ico": ico.getvalue(),
    }


def inspect_alpha(icon: Image.Image) -> dict[str, object]:
    if icon.mode != "RGBA":
        raise ValueError(f"Expected RGBA, got {icon.mode}")
    alpha = icon.getchannel("A")
    bbox = alpha.getbbox()
    if bbox is None:
        raise ValueError("Icon is empty")
    width, height = icon.size
    edges = [alpha.crop(box).getextrema()[1] for box in (
        (0, 0, width, 1), (0, height - 1, width, height),
        (0, 0, 1, height), (width - 1, 0, width, height),
    )]
    if any(edges):
        raise ValueError(f"Nontransparent boundary at {icon.size}: {edges}")
    histogram = alpha.histogram()
    if not histogram[0] or not histogram[255] or not sum(histogram[1:255]):
        raise ValueError(f"Missing transparency, solid interior, or antialiasing: {icon.size}")
    return {
        "size": list(icon.size),
        "mode": icon.mode,
        "alpha_bounds": list(bbox),
        "transparent_boundary": True,
        "transparent_pixels": histogram[0],
        "antialiased_pixels": sum(histogram[1:255]),
        "opaque_pixels": histogram[255],
    }


def validate_assets(assets: dict[str, bytes]) -> dict[str, object]:
    with Image.open(io.BytesIO(assets[f"{NAME}.png"])) as png:
        png.load()
        if png.size != (512, 512):
            raise ValueError(f"Wrong PNG size: {png.size}")
        png_report = inspect_alpha(png)
    ico_bytes = assets[f"{NAME}.ico"]
    reserved, kind, count = struct.unpack_from("<HHH", ico_bytes)
    if (reserved, kind, count) != (0, 1, len(ICO_SIZES)):
        raise ValueError("Wrong ICO directory header")
    entries = []
    for index in range(count):
        width, height, _, _, _, bits, length, offset = struct.unpack_from(
            "<BBBBHHII", ico_bytes, 6 + 16 * index
        )
        entries.append((width or 256, height or 256))
        if bits != 32 or offset + length > len(ico_bytes):
            raise ValueError("Invalid ICO frame directory")
    if entries != [(size, size) for size in ICO_SIZES]:
        raise ValueError(f"Wrong ICO sizes: {entries}")
    with Image.open(io.BytesIO(ico_bytes)) as ico:
        frames_report = []
        for size in ICO_SIZES:
            frame = ico.ico.getimage((size, size))
            if frame.tobytes() != render_icon(size).tobytes():
                raise ValueError(f"ICO frame differs from original rendering: {size}")
            frames_report.append(inspect_alpha(frame))
    return {"png": png_report, "ico_frames": frames_report}


def paste_icon(canvas: Image.Image, icon: Image.Image, x: int, y: int) -> None:
    canvas.paste(icon, (x, y), icon)


def save_size_preview(path: Path, dark: bool) -> None:
    background = "#18241f" if dark else "#f7f8f5"
    foreground = "#eef4ef" if dark else "#263d30"
    muted = "#b1c2b6" if dark else "#64756a"
    canvas = Image.new("RGB", (1200, 790), background)
    draw = ImageDraw.Draw(canvas)
    draw.text((28, 24), "Speaking Audio Maker / icon sizes", fill=foreground,
              font=ImageFont.load_default(size=28))
    draw.text((28, 68), PREVIEW_NOTICE, fill=muted,
              font=ImageFont.load_default(size=19))
    for index, size in enumerate(ICO_SIZES):
        column, row = index % 4, index // 4
        center_x, center_y = 150 + column * 300, 250 + row * 330
        paste_icon(canvas, render_icon(size), center_x - size // 2, center_y - size // 2)
        draw.text((center_x, center_y + 140), f"{size} x {size} px", fill=foreground,
                  font=ImageFont.load_default(size=20), anchor="mt")
    canvas.save(path, optimize=False, compress_level=9)


def save_scaling_preview(path: Path, scale_percent: int) -> None:
    canvas = Image.new("RGB", (1200, 590), "#f7f8f5")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 330, 1200, 590), fill="#18241f")
    draw.text((28, 24), f"{scale_percent}% image scaling preview", fill="#263d30",
              font=ImageFont.load_default(size=28))
    draw.text((28, 68), PREVIEW_NOTICE, fill="#64756a",
              font=ImageFont.load_default(size=19))
    source = render_icon(512)
    for row, center_y in enumerate((205, 450)):
        foreground = "#263d30" if row == 0 else "#eef4ef"
        for column, base in enumerate((16, 20, 24, 32, 48, 64)):
            size = round(base * scale_percent / 100)
            icon = source.resize((size, size), Image.Resampling.LANCZOS)
            center_x = 100 + column * 200
            paste_icon(canvas, icon, center_x - size // 2, center_y - size // 2)
            draw.text((center_x, center_y + 65), f"{base} -> {size} px", fill=foreground,
                      font=ImageFont.load_default(size=18), anchor="mt")
    canvas.save(path, optimize=False, compress_level=9)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "assets" / "icons")
    parser.add_argument("--validation-dir", type=Path,
                        default=ROOT / "artifacts" / "icon-validation")
    args = parser.parse_args()
    assets = build_assets()
    validation = validate_assets(assets)
    rebuilt = build_assets()
    if assets != rebuilt:
        raise RuntimeError("Two independent builds produced different icon bytes")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    for name, content in assets.items():
        (args.output_dir / name).write_bytes(content)
    save_size_preview(args.validation_dir / "sizes-light.png", dark=False)
    save_size_preview(args.validation_dir / "sizes-dark.png", dark=True)
    for scale in (125, 150):
        save_scaling_preview(args.validation_dir / f"image-scaling-{scale}-preview.png", scale)
    report = {
        "python_version": platform.python_version(),
        "pillow_version": PILLOW_VERSION,
        "zlib_version": zlib.ZLIB_RUNTIME_VERSION,
        "geometry": {"canvas": 40, "mark": 32, "margin": 4, "corner_radius": 11,
                     "rotation_degrees": -5, "bar_width": 3, "bar_gap": 3,
                     "bar_heights": [13, 24, 19, 10], "green": GREEN,
                     "supersample": SUPERSAMPLE},
        "preview_notice": PREVIEW_NOTICE,
        "reproducibility": "Two independent in-memory builds are byte-identical.",
        "sha256": {name: hashlib.sha256(content).hexdigest()
                   for name, content in assets.items()},
        **validation,
    }
    report_path = args.validation_dir / "validation.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output_dir": str(args.output_dir.resolve()),
                      "validation_report": str(report_path.resolve()), **report}, indent=2))


if __name__ == "__main__":
    main()

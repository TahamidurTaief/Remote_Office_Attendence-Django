"""Generate Google Play Store listing assets in static/store/ using Pillow."""

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = Path(__file__).resolve().parent.parent
STORE_DIR = BASE_DIR / "static" / "store"
ICON_SRC = BASE_DIR / "static" / "icons" / "icon-512.png"
LOGO_SRC = BASE_DIR / "static" / "icons" / "logo-1024.png"

BRAND_DARK = "#0F172A"
BRAND_PRIMARY = "#1877F2"
SURFACE_DARK = "#1E293B"
TEXT_LIGHT = "#F8FAFC"
TEXT_MUTED = "#94A3B8"


def _load_font(size: int) -> ImageFont.ImageFont:
    for font_path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(font_path).exists():
            return ImageFont.truetype(font_path, size=size)
    return ImageFont.load_default()


def _load_logo(max_size: int) -> Image.Image:
    src = LOGO_SRC if LOGO_SRC.exists() else ICON_SRC
    img = Image.open(src).convert("RGBA")
    img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    return img


def make_store_icon() -> Path:
    out = STORE_DIR / "icon-512.png"
    if ICON_SRC.exists():
        img = Image.open(ICON_SRC).convert("RGBA").resize((512, 512), Image.Resampling.LANCZOS)
    else:
        img = Image.new("RGBA", (512, 512), BRAND_DARK)
        logo = _load_logo(384)
        img.paste(logo, ((512 - logo.width) // 2, (512 - logo.height) // 2), logo)
    img.save(out, format="PNG")
    return out


def make_feature_graphic() -> Path:
    out = STORE_DIR / "feature-graphic.png"
    canvas = Image.new("RGBA", (1024, 500), BRAND_DARK)
    draw = ImageDraw.Draw(canvas)

    draw.rectangle([0, 0, 1024, 10], fill=BRAND_PRIMARY)

    logo = _load_logo(220)
    logo_x = 100
    logo_y = (500 - logo.height) // 2
    canvas.paste(logo, (logo_x, logo_y), logo)

    title_font = _load_font(56)
    sub_font = _load_font(28)
    text_x = logo_x + logo.width + 48
    draw.text((text_x, 185), "Signtech Track", fill=TEXT_LIGHT, font=title_font)
    draw.text((text_x, 260), "Smart Field Attendance & Team Sync", fill=TEXT_MUTED, font=sub_font)

    canvas.convert("RGB").save(out, format="PNG")
    return out


def make_phone_screenshots() -> list[Path]:
    specs = [
        ("screenshot-1-home.png", "Staff Home Dashboard", "Live shift status & quick actions"),
        ("screenshot-2-checkin.png", "GPS Attendance Check-In", "Verified location & offline queue"),
        ("screenshot-3-leave.png", "Leave Management", "Apply & track leave balances"),
        ("screenshot-4-attendance.png", "Attendance History", "Monthly logs & overtime summary"),
    ]
    title_font = _load_font(52)
    sub_font = _load_font(30)
    logo = _load_logo(140)
    outputs = []

    for filename, heading, subtitle in specs:
        out = STORE_DIR / filename
        canvas = Image.new("RGBA", (1080, 1920), BRAND_DARK)
        draw = ImageDraw.Draw(canvas)

        draw.rectangle([0, 0, 1080, 18], fill=BRAND_PRIMARY)
        canvas.paste(logo, (80, 120), logo)
        draw.text((250, 155), "Signtech Track", fill=TEXT_LIGHT, font=_load_font(44))

        draw.rounded_rectangle([64, 340, 1016, 1780], radius=36, fill=SURFACE_DARK, outline=BRAND_PRIMARY, width=3)
        draw.text((112, 430), heading, fill=TEXT_LIGHT, font=title_font)
        draw.text((112, 510), subtitle, fill=TEXT_MUTED, font=sub_font)

        canvas.convert("RGB").save(out, format="PNG")
        outputs.append(out)

    return outputs


def main() -> None:
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    generated = [make_store_icon(), make_feature_graphic(), *make_phone_screenshots()]
    for path in generated:
        print(f"Generated: {path.relative_to(BASE_DIR)}")


if __name__ == "__main__":
    main()

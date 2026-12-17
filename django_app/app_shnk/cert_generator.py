"""
Sertifikat generatori: sert2.png shabloniga sertifikat ma'lumotlarini chizadi.

Eski ad.tmsiti.uz serveridagi kodning ko'chirilgani. Natija bir xil chiqishi uchun
LAYOUT, QR_BOX va SCALE o'zgartirilmagan — saytning /certificate/<raqam> sahifasi
QR kodni shablondagi shu koordinatalardan kesib ko'rsatadi.

Django ga bog'liq emas — oddiy python bilan sinab ko'rish mumkin.
"""
from io import BytesIO
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont

APP_DIR = Path(__file__).resolve().parent
ASSETS_DIR = APP_DIR / "static" / "sertifikat"

TEMPLATE_PATH = ASSETS_DIR / "sert2.png"
# Shriftylar: avval repodagi nusxa, keyin Linux dagi Tayms/Liberation (Liberation Serif —
# Times New Roman ga o'lchamdosh erkin shrift).
_FONT_FILES = {
    False: ("times.ttf", "Times_New_Roman.ttf", "LiberationSerif-Regular.ttf"),
    True: ("timesbd.ttf", "Times_New_Roman_Bold.ttf", "LiberationSerif-Bold.ttf"),
}
_FONT_EXTRA_DIRS = (
    Path("/usr/share/fonts/truetype/msttcorefonts"),
    Path("/usr/share/fonts/truetype/liberation"),
)

# Shablonni necha marta kattalashtirib chizamiz (matn tiniq chiqishi uchun).
SCALE = 2
TEXT_COLOR = "#000000"
# Matn qalinligi (kattalashtirilgan rasm pikselida). timesbd.ttf bo'lmasa ham qalin ko'rinadi.
STROKE_REGULAR = 0
STROKE_BOLD = 0          # timesbd.ttf mavjud bo'lsa — shriftning o'zi qalin, qo'shimcha kerak emas
STROKE_FAKE_BOLD = 1     # timesbd.ttf topilmasa — bold o'rniga

# Barcha koordinatalar sert2.png ORIGINAL o'lchamida (1055 x 1491) berilgan.
# (x, y) — x: markaz (anchor="ms") yoki chap chet (anchor="ls"), y: matn tayanch chizig'i.
# max_w — matn sig'adigan maksimal kenglik (oshsa shrift avtomatik kichrayadi).
LAYOUT = {
    "id":          dict(xy=(640, 523),  size=30, bold=True,  anchor="ls", max_w=170),
    "full_name":   dict(xy=(628, 671),  size=36, bold=True,  anchor="ms", max_w=710),
    "start_year":  dict(xy=(351, 755),  size=26, bold=True,  anchor="ms", max_w=40),
    "start_month": dict(xy=(489, 755),  size=26, bold=True,  anchor="ms", max_w=140),
    "end_year":    dict(xy=(683, 755),  size=26, bold=True,  anchor="ms", max_w=40),
    "end_month":   dict(xy=(820, 755),  size=26, bold=True,  anchor="ms", max_w=140),
    "hours":       dict(xy=(622, 995),  size=28, bold=True,  anchor="ms", max_w=580),
    "text1":       dict(xy=(628, 1059), size=30, bold=True,  anchor="ms", max_w=710),
    "text2":       dict(xy=(628, 1123), size=30, bold=True,  anchor="ms", max_w=710),
    "director":    dict(xy=(668, 1283), size=26, bold=True,  anchor="ls", max_w=320),
    "date":        dict(xy=(455, 1341), size=26, bold=True,  anchor="ms", max_w=170),
    "reg_number":  dict(xy=(905, 1341), size=26, bold=True,  anchor="ms", max_w=160),
}
QR_BOX = (835, 462, 150)   # x, y, o'lcham (original shablon pikselida)


def _font_path(bold):
    for name in _FONT_FILES[bool(bold)]:
        path = ASSETS_DIR / name
        if path.exists():
            return path
    for directory in _FONT_EXTRA_DIRS:
        for name in _FONT_FILES[bool(bold)]:
            path = directory / name
            if path.exists():
                return path
    return None


def _font(bold, size):
    path = _font_path(bold)
    if path is None:
        raise RuntimeError(
            "Shrift topilmadi: django_app/app_shnk/static/sertifikat/ ichiga times.ttf (va timesbd.ttf) qo'yilgan bo'lishi kerak"
        )
    return ImageFont.truetype(str(path), size)


def _s(v):
    return int(round(v * SCALE))


def _draw_field(draw, key, value):
    if value is None:
        return
    text = str(value).strip()
    if text in ("", ".", "-", "—"):   # bo'sh joy to'ldiruvchilarni chizmaymiz
        return
    cfg = LAYOUT[key]
    size = _s(cfg["size"])
    max_w = _s(cfg["max_w"])
    font = _font(cfg["bold"], size)
    # Uzun matn chiziqqa sig'masa — shriftni kichraytiramiz
    while draw.textlength(text, font=font) > max_w and size > _s(12):
        size -= 1
        font = _font(cfg["bold"], size)
    if not cfg["bold"]:
        stroke = STROKE_REGULAR
    elif _font_path(True) is not None:
        stroke = STROKE_BOLD
    else:
        stroke = STROKE_FAKE_BOLD
    x, y = cfg["xy"]
    draw.text((_s(x), _s(y)), text, fill=TEXT_COLOR, font=font, anchor=cfg["anchor"],
              stroke_width=stroke, stroke_fill=TEXT_COLOR)


def certificate_image(certificate):
    """Certificate namunasidan (yoki xuddi shu attributli obyekt) sertifikat rasmini yasaydi."""
    template = Image.open(TEMPLATE_PATH).convert("RGB")
    w, h = template.size
    image = template.resize((w * SCALE, h * SCALE), Image.LANCZOS)
    draw = ImageDraw.Draw(image)

    date = certificate.date.strftime("%d.%m.%Y") if certificate.date else ""
    fields = {
        "id":          certificate.number_code,
        "full_name":   certificate.full_name,
        "start_year":  certificate.years,
        "start_month": certificate.start_date,
        "end_year":    certificate.years,
        "end_month":   certificate.end_date,
        "hours":       certificate.hours,
        "text1":       certificate.text1,
        "text2":       certificate.text2,
        "director":    certificate.director,
        "date":        date,
        "reg_number":  certificate.number_code,
    }
    for key, value in fields.items():
        _draw_field(draw, key, value)

    # QR kod
    url = f"https://tmsiti.uz/certificate/{certificate.number_code}"
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=1,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qx, qy, qsize = QR_BOX
    qr_img = qr_img.resize((_s(qsize), _s(qsize)), Image.NEAREST)
    image.paste(qr_img, (_s(qx), _s(qy)))

    return image


def image_to_pdf_bytes(image):
    """Rasmni A4 PDF ga aylantiradi (qo'shimcha kutubxonasiz)."""
    dpi = image.width / 8.27   # A4 kengligi = 8.27 dyuym
    buf = BytesIO()
    image.convert("RGB").save(buf, format="PDF", resolution=dpi)
    return buf.getvalue()

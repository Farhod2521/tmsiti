"""
Metodik qo'llanmalarni zip arxivdan bazaga yuklaydi (saytdagi "Metodik qo'llanmalar" bo'limi).

    python metodik_yuklash.py                     # metodik.zip — shu papkada yoki bir papka yuqorida
    python metodik_yuklash.py /yo'l/metodik.zip
    python metodik_yuklash.py --dry-run           # bazaga yozmasdan, nima qilinishini ko'rsatadi
    python metodik_yuklash.py --replace           # avval yuklanganlarini ham yangilaydi (nom, til, fayl)

Hujjat nomlari metodik_nomlar.json dan olinadi (zip ichidagi fayl nomi -> to'liq nom):
zipdagi fayl nomlarining ko'pi qisqartirilgan ("...определению стоимос.pdf"), to'liq nomlar PDF ning o'zidan olingan.
Ro'yxatda yo'q fayl uchun nom fayl nomidan olinadi va ogohlantirish chiqadi — keyin admin paneldan to'g'rilash mumkin.

Ruscha nomlar asl holicha qoladi (ruschani lotinga o'girib bo'lmaydi), o'zbekcha nomlar lotinga o'giriladi.
Serverdagi fayl nomlari lotincha: media/FILES/Metodik_Qolanma/02-metodicheskie-rekomendatsii-....pdf

Takror ishga tushirish xavfsiz: zipdagi asl fayl nomi (source_name) bo'yicha avval yuklangani o'tkazib yuboriladi.
"""
import argparse
import io
import json
import os
import re
import sys
import unicodedata
import zipfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", f"config.settings.{os.getenv('DJANGO_ENV', 'production')}")

import django  # noqa: E402

django.setup()

from django.core.files.base import ContentFile  # noqa: E402
from django.db import transaction  # noqa: E402

from django_app.app_shnk.models import Metodik_Qolanma  # noqa: E402
from django_app.app_shnk.shnq_docs import to_latin  # noqa: E402

NAMES_FILE = os.path.join(BASE_DIR, "metodik_nomlar.json")
LANGS = {code for code, _ in Metodik_Qolanma.LANG_CHOICES}

# Fayl nomi uchun ruscha -> lotin (faqat ASCII, URL da muammo bo'lmasligi uchun)
RU_ASCII = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya", "ў": "o", "қ": "q", "ғ": "g", "ҳ": "h",
}


def nfc(text):
    return unicodedata.normalize("NFC", text or "").strip()


def slugify_ascii(text, limit=70):
    text = "".join(RU_ASCII.get(ch, ch) for ch in nfc(text).lower())
    # NFKD: "№" -> "No", "ё" kabi belgilardan urg'u olinadi; keyin yana kichik harfga
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return slug[:limit].rstrip("-") or "hujjat"


def open_zip(path):
    """Windows da yaratilgan zip larda kirill nomlar cp866 da yoziladi (UTF-8 belgisisiz)."""
    try:
        return zipfile.ZipFile(path, metadata_encoding="cp866"), True  # Python 3.11+
    except TypeError:
        return zipfile.ZipFile(path), False


def entry_name(info, decoded):
    name = info.filename
    if not decoded and not info.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("cp866")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return nfc(os.path.basename(name.replace("\\", "/")))


def find_zip(arg):
    if arg:
        return arg
    for candidate in (os.path.join(BASE_DIR, "metodik.zip"), os.path.join(os.path.dirname(BASE_DIR), "metodik.zip")):
        if os.path.exists(candidate):
            return candidate
    sys.exit("metodik.zip topilmadi. Yo'lini ko'rsating: python metodik_yuklash.py /yo'l/metodik.zip")


def load_names():
    if not os.path.exists(NAMES_FILE):
        print(f"! {os.path.basename(NAMES_FILE)} topilmadi — nomlar fayl nomlaridan olinadi")
        return {}
    with io.open(NAMES_FILE, encoding="utf-8") as fh:
        items = json.load(fh)
    return {nfc(item["file"]): item for item in items}


def parse_file_name(name):
    """'02. Методические рекомендации ....pdf' -> (2, 'Методические рекомендации ...')"""
    stem = re.sub(r"\.pdf$", "", name, flags=re.I)
    m = re.match(r"\s*(\d+)\s*\.\s*(.+)$", stem)
    number, title = (int(m.group(1)), m.group(2)) if m else (9999, stem)
    title = re.sub(r"\s*;\s*", " – ", title)  # Windows nomlarida ":" o'rniga ";" qo'yilgan
    return number, re.sub(r"\s+", " ", title).strip(" .")


def collect(zip_path, names):
    archive, decoded = open_zip(zip_path)
    entries = []
    for info in archive.infolist():
        name = entry_name(info, decoded)
        if info.is_dir() or not name.lower().endswith(".pdf"):
            continue
        number, file_title = parse_file_name(name)
        meta = names.get(name)
        if meta is None:
            print(f"! Nomlar ro'yxatida yo'q, nom fayl nomidan olindi: {name}")
            meta = {"name_ru": file_title, "lang": "ru"}
        lang = meta.get("lang") or "ru"
        if lang not in LANGS:
            sys.exit(f"Noto'g'ri til '{lang}' ({name}). Mumkin: {', '.join(sorted(LANGS))}")
        entries.append({
            "info": info,
            "source_name": name,
            "number": number,
            # bir raqamli fayllarda (01 va 01 Изм.1) — asosiy hujjat birinchi
            "sort": (number, "изм" in name.lower(), name),
            "name_ru": nfc(meta.get("name_ru")),
            "name_uz": to_latin(nfc(meta.get("name_uz"))),
            "designation": nfc(meta.get("designation")),
            "lang": lang,
        })
    entries.sort(key=lambda e: e["sort"])
    # Tartib raqami: 10, 11, 20, 30 ... — keyin orasiga hujjat qo'shish oson
    previous, sub = None, 0
    for entry in entries:
        sub = sub + 1 if entry["number"] == previous else 0
        previous = entry["number"]
        entry["order"] = entry["number"] * 10 + sub
    return archive, entries


def save(archive, entry, existing):
    obj = existing or Metodik_Qolanma(source_name=entry["source_name"])
    # Nomlar tilma-til yoziladi. obj.name ga yozilmaydi: modeltranslation uni joriy til maydoniga
    # (name_uz) yozib yuboradi va ruscha nom o'zbekcha maydonga tushib qoladi.
    obj.name_ru = entry["name_ru"] or None
    obj.name_uz = entry["name_uz"] or None
    obj.designation = entry["designation"]
    obj.lang = entry["lang"]
    obj.order = entry["order"]

    # Fayl: ruscha hujjat — pdf_ru, o'zbekcha va ikki tilli — pdf_uz
    target, other = ("pdf_ru", "pdf_uz") if entry["lang"] == "ru" else ("pdf_uz", "pdf_ru")
    for field in (target, other):
        old = getattr(obj, field)
        if old:
            old.delete(save=False)
    title_for_slug = entry["name_ru"] or entry["name_uz"]
    file_name = f"{entry['number']:02d}-{slugify_ascii(title_for_slug)}.pdf"
    getattr(obj, target).save(file_name, ContentFile(archive.read(entry["info"])), save=False)
    obj.save()
    return obj


def main():
    parser = argparse.ArgumentParser(description="Metodik qo'llanmalarni zip dan bazaga yuklash")
    parser.add_argument("zip", nargs="?", help="metodik.zip yo'li")
    parser.add_argument("--dry-run", action="store_true", help="Bazaga yozmasdan ko'rsatish")
    parser.add_argument("--replace", action="store_true", help="Avval yuklanganlarini ham yangilash")
    args = parser.parse_args()

    zip_path = find_zip(args.zip)
    archive, entries = collect(zip_path, load_names())
    print(f"{zip_path}: {len(entries)} ta PDF\n")

    created = updated = skipped = 0
    for entry in entries:
        existing = Metodik_Qolanma.objects.filter(source_name=entry["source_name"]).first()
        title = entry["name_uz"] or entry["name_ru"]
        label = f"[{entry['order']:>3}] {entry['lang']:<5} {title[:90]}"
        if existing and not args.replace:
            skipped += 1
            print(f"= {label}  (bor, o'tkazildi)")
            continue
        if args.dry_run:
            print(f"{'~' if existing else '+'} {label}")
            continue
        with transaction.atomic():
            save(archive, entry, existing)
        if existing:
            updated += 1
            print(f"~ {label}")
        else:
            created += 1
            print(f"+ {label}")

    if args.dry_run:
        print("\n--dry-run: bazaga hech narsa yozilmadi.")
    else:
        print(f"\nTayyor: {created} ta qo'shildi, {updated} ta yangilandi, {skipped} ta o'tkazildi.")


if __name__ == "__main__":
    main()

"""
"Konstruktiv va texnik yechimlar katalogi" bo'limiga hujjatlarni bazaga yuklaydi
(saytda: Me'yoriy hujjatlar -> Konstruktiv va texnik yechimlar katalogi, /constructive-catalog).

    python katalog.py              # katalog_fayllar/ dagi PDF larni bazaga yozadi
    python katalog.py --dry-run    # bazaga yozmasdan, nima qilinishini ko'rsatadi
    python katalog.py --replace    # avval yuklanganlarini ham yangilaydi (nom, tartib, fayl)

Oldin model jadvali yaratilgan bo'lishi kerak:
    python manage.py makemigrations app_shnk && python manage.py migrate

Takror ishga tushirish xavfsiz: fayl nomi (source_name) bo'yicha avval yuklangani o'tkazib yuboriladi.
Hujjat nomlari PDF larning o'zidan olingan (Каталог.pdf — muqova, ИК кўчирмаси.pdf — sarlavha).
"""
import argparse
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", f"config.settings.{os.getenv('DJANGO_ENV', 'production')}")

import django  # noqa: E402

django.setup()

from django.core.files.base import ContentFile  # noqa: E402
from django.db import transaction  # noqa: E402

from django_app.app_shnk.models import KonstruktivKatalog  # noqa: E402

FILES_DIR = os.path.join(BASE_DIR, "katalog_fayllar")

# (fayl, saytdagi nomi) — tartib saytdagi tartib bilan bir xil
DOCUMENTS = [
    (
        "katalog.pdf",
        "Каталог по результатам исследований конструктивных и технических решений по ремонту, "
        "реконструкции и укреплению объектов индивидуального жилищного фонда республики",
    ),
    (
        "ilmiy-kengash-kochirmasi.pdf",
        "M.T. O‘rozboyev nomli Mexanika va inshootlar seysmik mustahkamligi instituti Ilmiy kengash "
        "majlisining bayonnomasidan ko‘chirma (2026-yil 5-noyabr, №7)",
    ),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="bazaga yozmasdan ko'rsatish")
    parser.add_argument("--replace", action="store_true", help="avval yuklanganlarini ham yangilash")
    args = parser.parse_args()

    added = updated = skipped = 0
    for order, (file_name, name) in enumerate(DOCUMENTS, start=1):
        path = os.path.join(FILES_DIR, file_name)
        if not os.path.isfile(path):
            print(f"  [XATO] Fayl topilmadi: {path}")
            continue

        obj = KonstruktivKatalog.objects.filter(source_name=file_name).first()
        if obj and not args.replace:
            print(f"  [bor]   {file_name} — avval yuklangan (#{obj.pk}), o'tkazib yuborildi")
            skipped += 1
            continue

        action = "yangilanadi" if obj else "qo'shiladi"
        print(f"  [{'+' if not obj else '~'}]     {file_name} — {action}: {name[:80]}...")
        if args.dry_run:
            continue

        with transaction.atomic():
            obj = obj or KonstruktivKatalog(source_name=file_name)
            obj.name = name
            obj.order = order
            obj.status = True
            if obj.pdf:
                obj.pdf.delete(save=False)  # --replace: eski fayl serverda qolib ketmasin
            with open(path, "rb") as fh:
                obj.pdf.save(file_name, ContentFile(fh.read()), save=False)
            obj.save()
        if action == "qo'shiladi":
            added += 1
        else:
            updated += 1

    prefix = "[dry-run] " if args.dry_run else ""
    print(f"\n{prefix}Qo'shildi: {added}, yangilandi: {updated}, o'tkazib yuborildi: {skipped}")
    print(f"Bazada jami: {KonstruktivKatalog.objects.count()} ta hujjat")


if __name__ == "__main__":
    main()

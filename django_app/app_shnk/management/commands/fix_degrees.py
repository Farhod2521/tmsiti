"""
Bazadagi SHNQ va qonun matnlarida gradus belgisini tuzatadi: "˚S", "°С" (kirill С), "º C", "t<sup>о</sup>С" -> "°C".

Kirillcha tahrirdan lotincha nusxa yaratilganda "°С" dagi kirill С lotincha "S" ga aylanib qolgan edi
(0 ˚S gacha). Yangi yuklanadigan fayllar endi yuklash paytidayoq tuzatiladi (shnq_docs.fix_degrees);
bu buyruq — avval yuklanganlari uchun. Takror ishga tushirish xavfsiz.

    python manage.py fix_degrees --dry-run    # nechta tahrir o'zgarishini ko'rsatadi, hech narsa yozmaydi
    python manage.py fix_degrees              # tuzatadi

Xotira: MySQL da Django natijani bo'laklab o'qiy olmaydi (iterator() ham butun jadvalni yuklaydi),
tahrirlarning JSON maydonlari esa katta. Shuning uchun har bir tahrirning har bir maydoni alohida
so'rov bilan o'qiladi va darhol yoziladi — xotirada bir vaqtda faqat bitta maydon turadi.
"""
import gc

from django.core.management.base import BaseCommand

from django_app.app_shnk.models import LawEdition, ShnkEdition
from django_app.app_shnk.shnq_docs import content_hash, fix_degrees, fix_degrees_deep

JSON_FIELDS = ("raw_blocks", "blocks", "toc")


class Command(BaseCommand):
    help = "SHNQ/qonun matnlarida ˚S, °С kabi gradus belgilarini °C ga almashtiradi"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Hech narsani o'zgartirmasdan ko'rsatish")

    def handle(self, *args, dry_run=False, **options):
        total_changed = 0
        for model in (ShnkEdition, LawEdition):
            ids = list(model.objects.order_by("pk").values_list("pk", flat=True))
            self.stdout.write(f"{model.__name__}: {len(ids)} ta tahrir tekshiriladi...")
            changed = 0
            for n, pk in enumerate(ids, start=1):
                rows = model.objects.filter(pk=pk)
                fixed = []

                for field in JSON_FIELDS:
                    old = rows.values_list(field, flat=True).first()
                    new = fix_degrees_deep(old)
                    if new != old:
                        fixed.append(field)
                        if not dry_run:
                            updates = {field: new}
                            if field == "raw_blocks":
                                updates["content_hash"] = content_hash(new)
                            rows.update(**updates)
                    del old, new

                note = rows.values_list("note", flat=True).first() or ""
                if fix_degrees(note) != note:
                    fixed.append("note")
                    if not dry_run:
                        rows.update(note=fix_degrees(note))

                if fixed:
                    changed += 1
                    self.stdout.write(f"  #{pk}: {', '.join(fixed)}")
                if n % 50 == 0:
                    gc.collect()
                    self.stdout.write(f"  ... {n}/{len(ids)}")

            self.stdout.write(self.style.SUCCESS(
                f"{model.__name__}: {changed} ta tahrir {'tuzatiladi' if dry_run else 'tuzatildi'}"))
            total_changed += changed

        if dry_run:
            self.stdout.write(self.style.WARNING(f"[dry-run] Jami {total_changed} ta tahrir — hech narsa yozilmadi"))
        else:
            self.stdout.write(self.style.SUCCESS(f"Jami {total_changed} ta tahrir tuzatildi"))

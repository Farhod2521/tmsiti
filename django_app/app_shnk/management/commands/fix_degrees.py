"""
Bazadagi SHNQ va qonun matnlarida gradus belgisini tuzatadi: "˚S", "°С" (kirill С), "º C", "t<sup>о</sup>С" -> "°C".

Kirillcha tahrirdan lotincha nusxa yaratilganda "°С" dagi kirill С lotincha "S" ga aylanib qolgan edi
(0 ˚S gacha). Yangi yuklanadigan fayllar endi yuklash paytidayoq tuzatiladi (shnq_docs.fix_degrees);
bu buyruq — avval yuklanganlari uchun. Takror ishga tushirish xavfsiz.

    python manage.py fix_degrees --dry-run    # nechta tahrir o'zgarishini ko'rsatadi, hech narsa yozmaydi
    python manage.py fix_degrees              # tuzatadi
"""
import json

from django.core.management.base import BaseCommand
from django.db import transaction

from django_app.app_shnk.models import LawEdition, ShnkEdition
from django_app.app_shnk.shnq_docs import content_hash, fix_degrees, fix_degrees_deep

JSON_FIELDS = ("raw_blocks", "blocks", "toc")


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Command(BaseCommand):
    help = "SHNQ/qonun matnlarida ˚S, °С kabi gradus belgilarini °C ga almashtiradi"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Hech narsani o'zgartirmasdan ko'rsatish")

    def handle(self, *args, dry_run=False, **options):
        total_changed = 0
        for model, owner in ((ShnkEdition, "shnk"), (LawEdition, "law")):
            changed = 0
            for edition in model.objects.select_related(owner).iterator(chunk_size=50):
                updates = {}
                for field in JSON_FIELDS:
                    old = getattr(edition, field)
                    new = fix_degrees_deep(old)
                    if _dump(new) != _dump(old):
                        updates[field] = new
                new_note = fix_degrees(edition.note or "")
                if new_note != (edition.note or ""):
                    updates["note"] = new_note
                if not updates:
                    continue

                changed += 1
                parent = getattr(edition, owner)
                label = getattr(parent, "designation", None) or getattr(parent, "title", "") or parent.pk
                self.stdout.write(f"  {model.__name__} #{edition.pk} [{edition.lang}] {label}: {', '.join(updates)}")
                if dry_run:
                    continue
                if "raw_blocks" in updates:
                    updates["content_hash"] = content_hash(updates["raw_blocks"])
                with transaction.atomic():
                    model.objects.filter(pk=edition.pk).update(**updates)

            self.stdout.write(self.style.SUCCESS(f"{model.__name__}: {changed} ta tahrir {'tuzatiladi' if dry_run else 'tuzatildi'}"))
            total_changed += changed

        if dry_run:
            self.stdout.write(self.style.WARNING(f"[dry-run] Jami {total_changed} ta tahrir — hech narsa yozilmadi"))
        else:
            self.stdout.write(self.style.SUCCESS(f"Jami {total_changed} ta tahrir tuzatildi"))

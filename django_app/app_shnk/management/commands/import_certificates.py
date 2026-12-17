"""
ad.tmsiti.uz dagi eski sertifikatlarni o'z bazamizga (Certificate) bir martalik ko'chirish.

Ishga tushirish (serverda, bir marta):
    python manage.py import_certificates

Eski serverda ro'yxat API si yo'q — raqamlar ketma-ket tekshiriladi. HTTP 500 =
sertifikat ro'yxatda bor, lekin generatsiya xato beradi — bunday raqamlar oxirida
chiqib turadi, ularni Django admin panelda qo'lda kiritish kerak.
"""
import json
import logging
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from django.core.management.base import BaseCommand

from django_app.app_shnk.models import Certificate

logger = logging.getLogger(__name__)

CERT_API = "https://ad.tmsiti.uz/api/v1/appeal/generate-certificate"
BATCH = 40
GAP_LIMIT = 100      # oxirgi topilgan raqamdan keyin shuncha bo'sh raqam bo'lsa — to'xtaydi
MAX_NUMBER = 20000
WORKERS = 4          # eski server ko'p parallel so'rovni ko'tarmaydi — ko'paytirmang
MAX_ERRORS = 15      # shuncha tarmoq xatosi — eski server o'lgan deb to'xtaydi


class OldServerDown(Exception):
    pass


def _number(n):
    return f"{n:06d}"


def _fetch(n):
    """(raqam, holat, ma'lumot): ok | broken | missing | error."""
    url = f"{CERT_API}/{_number(n)}/?type=json"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return n, "ok", json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return n, "missing", None
        if e.code == 500:  # ro'yxatda bor, lekin generatsiya xato beradi
            return n, "broken", None
        logger.warning("Sertifikat %s: HTTP %s", _number(n), e.code)
        return n, "error", None
    except Exception as e:
        logger.warning("Sertifikat %s: %s", _number(n), e)
        return n, "error", None


def scan_old_server(start=1):
    """Eski serverdagi barcha sertifikatlarni yig'adi: (items, broken_numbers)."""
    items, broken = [], []
    errors = 0
    last_found = 0
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        while start <= MAX_NUMBER and start - last_found <= GAP_LIMIT:
            for n, state, data in pool.map(_fetch, range(start, start + BATCH)):
                if state == "ok":
                    items.append(data)
                    last_found = max(last_found, n)
                elif state == "broken":
                    broken.append(_number(n))
                    last_found = max(last_found, n)
                elif state == "error":
                    errors += 1
                    if errors >= MAX_ERRORS:
                        raise OldServerDown("ad.tmsiti.uz javob bermayapti")
            start += BATCH
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return items, broken


def save_items(items):
    created, updated = 0, 0
    for data in items:
        number = str(data.get("number_code") or "").strip()
        if not number:
            continue
        date = None
        raw_date = (data.get("date") or "").strip()
        if raw_date:
            for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
                try:
                    date = datetime.strptime(raw_date, fmt).date()
                    break
                except ValueError:
                    continue
        fields = dict(
            full_name=(data.get("full_name") or "").strip(),
            years=str(data.get("years") or "").strip(),
            start_date=(data.get("start_date") or "").strip(),
            end_date=(data.get("end_date") or "").strip(),
            hours=(data.get("hours") or "").strip(),
            text1=(data.get("text1") or "").strip(),
            text2=(data.get("text2") or "").strip(),
            director=(data.get("director") or "").strip(),
            date=date,
        )
        obj, was_created = Certificate.objects.update_or_create(number_code=number, defaults=fields)
        if was_created:
            created += 1
        else:
            updated += 1
    return created, updated


class Command(BaseCommand):
    help = "ad.tmsiti.uz dagi sertifikatlarni o'z bazamizga bir martalik ko'chirish"

    def add_arguments(self, parser):
        parser.add_argument(
            "--start", type=int, default=1,
            help="Qaysi raqamdan boshlash (avvalgi skan to'xtab qolsa)",
        )

    def handle(self, *args, **options):
        start = options["start"]
        self.stdout.write("ad.tmsiti.uz dan sertifikatlar yig'ilmoqda (bu bir necha daqiqa olishi mumkin)...")
        try:
            items, broken = scan_old_server(start)
        except OldServerDown:
            self.stderr.write("XATO: ad.tmsiti.uz javob bermayapti. Keyinroq qayta urinib ko'ring "
                              "(--start bilan qayerdan to'xtaganni davom ettirish mumkin).")
            return
        items.sort(key=lambda d: str(d.get("number_code") or ""))
        created, updated = save_items(items)
        self.stdout.write(self.style.SUCCESS(
            f"Tayyor: {created} ta yangi qo'shildi, {updated} ta yangilandi, "
            f"{len(broken)} ta broken (ularni o'zi qo'lda kiritish kerak)."
        ))
        if broken:
            self.stdout.write("Broken raqamlar (eski serverda generatsiya xato beradi): " + ", ".join(broken))

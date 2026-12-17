"""
Admin panel -> Sertifikatlar: malaka oshirish sertifikatlari ro'yxati.

Sertifikatlar alohida serverda (ad.tmsiti.uz) yaratiladi va u yerda ro'yxat API'si yo'q —
faqat raqam bo'yicha bitta sertifikat: .../generate-certificate/<000183>/?type=json|pdf.
Shu sababli ro'yxat raqamlarni ketma-ket tekshirib yig'iladi va keshda saqlanadi.
Qayta yig'ish faqat admin "Ro'yxatni yangilash" tugmasini bosganda (?refresh=1) bo'ladi.

PDF'larni ZIP qilish brauzerda bajariladi (ad.tmsiti.uz CORS ruxsat beradi) — server
yuzlab PDF ni yuklab o'tirmaydi va so'rov vaqt chegarasiga urilmaydi.
"""
import json
import logging
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.utils import timezone
from rest_framework.response import Response

from .shnq_views import AdminAPIView

logger = logging.getLogger(__name__)

CERT_API = "https://ad.tmsiti.uz/api/v1/appeal/generate-certificate"
CACHE_KEY = "admin:certificates:list"
LOCK_KEY = "admin:certificates:scan-lock"
CACHE_TIMEOUT = 30 * 24 * 3600  # o'zi eskirib qolmasin — yangilash faqat tugma bilan

BATCH = 40         # bir martada tekshiriladigan raqamlar
GAP_LIMIT = 100    # oxirgi topilgan raqamdan keyin shuncha raqam bo'sh bo'lsa — to'xtaydi
MAX_NUMBER = 20000  # cheksiz aylanib qolmaslik uchun
WORKERS = 4        # ad.tmsiti.uz ko'p parallel so'rovni ko'tarmaydi (bloklaydi) — ko'paytirmang
MAX_ERRORS = 15    # shuncha tarmoq xatosidan keyin skan to'xtatiladi (server javob bermayapti)


class ScanFailed(Exception):
    pass


def _number(n):
    return f"{n:06d}"


def _fetch(n):
    """(raqam, holat, ma'lumot): holat — ok | broken (sertifikat bor, lekin server xato beradi) | missing | error."""
    url = f"{CERT_API}/{_number(n)}/?type=json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=10) as r:
            return n, "ok", json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return n, "missing", None
        if e.code == 500:  # sertifikat bor, lekin uni yaratishda server xato beradi
            return n, "broken", None
        logger.warning("Sertifikat %s: HTTP %s", _number(n), e.code)  # 429/502/503 — cheklov yoki server band
        return n, "error", None
    except Exception as e:  # tarmoq xatosi, noto'g'ri JSON
        logger.warning("Sertifikat %s: %s", _number(n), e)
        return n, "error", None


def _item(n, data):
    years = str(data.get("years") or "").strip()
    year = f"20{years}" if len(years) == 2 else years
    start, end = (data.get("start_date") or "").strip(), (data.get("end_date") or "").strip()
    course = " ".join(x for x in [(data.get("text1") or "").strip(), (data.get("text2") or "").strip()] if x and x != ".")
    return {
        "number": str(data.get("number_code") or _number(n)),
        "full_name": (data.get("full_name") or "").strip(),
        "course": course,
        "period": f"{start} – {end}, {year}".strip(" –,") if (start or end) else year,
        "hours": (data.get("hours") or "").strip(),
        "date": (data.get("date") or "").strip(),
    }


def scan_certificates():
    items, broken, errors = [], [], []
    last_found = 0
    start = 1
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        while start <= MAX_NUMBER and start - last_found <= GAP_LIMIT:
            for n, state, data in pool.map(_fetch, range(start, start + BATCH)):
                if state == "ok":
                    items.append(_item(n, data))
                elif state == "broken":
                    broken.append(_number(n))
                elif state == "error":
                    errors.append(_number(n))
                    if len(errors) >= MAX_ERRORS:
                        raise ScanFailed("ad.tmsiti.uz javob bermayapti")
                if state in ("ok", "broken"):  # tarmoq xatosi "topildi" hisoblanmaydi — aks holda cheksiz skan
                    last_found = max(last_found, n)
            start += BATCH
    finally:
        # Xato bilan to'xtaganda navbatdagi so'rovlar bekor qilinadi (serverni ortiqcha urmaslik uchun)
        pool.shutdown(wait=False, cancel_futures=True)
    items.sort(key=lambda x: x["number"])
    return {
        "items": items,
        "broken": broken,
        "errors": errors,
        "scanned_at": timezone.now().isoformat(),
        "pdf_base": CERT_API,
    }


class AdminCertificateListAPIView(AdminAPIView):
    """GET — keshdagi ro'yxat (birinchi marta yoki ?refresh=1 da ad.tmsiti.uz dan qayta yig'iladi)."""

    def get(self, request):
        data = cache.get(CACHE_KEY)
        if data is None or request.query_params.get("refresh") == "1":
            # Bir vaqtda ikki admin bosganda server ikki marta skan qilmasin
            if not cache.add(LOCK_KEY, 1, timeout=300):
                if data is not None:
                    return Response(data)
                return Response({"detail": "Ro'yxat hozir yig'ilmoqda, birozdan keyin qayta urinib ko'ring"}, status=409)
            try:
                data = scan_certificates()
                cache.set(CACHE_KEY, data, CACHE_TIMEOUT)
            except ScanFailed:
                # Eski ro'yxat saqlanib qoladi
                return Response(
                    {"detail": "Sertifikatlar serveri (ad.tmsiti.uz) javob bermayapti. Birozdan keyin qayta urinib ko'ring."},
                    status=502,
                )
            finally:
                cache.delete(LOCK_KEY)
        return Response(data)

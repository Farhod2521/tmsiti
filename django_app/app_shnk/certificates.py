"""
Admin panel -> Sertifikatlar: malaka oshirish sertifikatlari ro'yxati va generatsiya.

Sertifikatlar o'z bazamizda (Certificate modeli) turadi — avval ad.tmsiti.uz serverda
edilar, u yopiladi. Endi:
  - GET /api/shnq-admin/certificates/        ro'yxat bazadan (admin token kerak)
  - POST /api/shnq-admin/certificates/import/ — ad.tmsiti.uz dan bir martalik ko'chirish
  - GET /api/certificate/<n>/                bitta sertifikat ma'lumoti (JSON, ommaviy)
  - GET /api/certificate/<n>/png/            sertifikat rasmi (ommaviy)
  - GET /api/certificate/<n>/pdf/            sertifikat PDF (ommaviy)

Rasm/PDF cert_generator.py da chiziladi (sert2.png shabloniga).
Bazani to'ldirish: python manage.py import_certificates (bir marta) yoki Django admin.
"""
import io
import logging

from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.response import Response

from .cert_generator import certificate_image, image_to_pdf_bytes
from .models import Certificate
from .shnq_views import AdminAPIView, PublicAPIView

logger = logging.getLogger(__name__)

# Ro'yxat so'rovlarida har safar bazani urmasin — 2 daqiqa kesh
LIST_CACHE_KEY = "admin:certificates:list-v2"
LIST_CACHE_TIMEOUT = 120


def _item_dict(c):
    return {
        "number": c.number_code,
        "full_name": c.full_name,
        "course": " ".join(x for x in [c.text1.strip(), c.text2.strip()] if x and x != "."),
        "period": f"{c.start_date} – {c.end_date}, {c.years}" if (c.start_date or c.end_date) else c.years,
        "hours": c.hours,
        "date": c.date.strftime("%d.%m.%Y") if c.date else "",
    }


class AdminCertificateListAPIView(AdminAPIView):
    """GET — bazadagi barcha sertifikatlar ro'yxati. ?refresh=1 — keshni yangilash."""

    def get(self, request):
        if request.query_params.get("refresh") == "1":
            cache.delete(LIST_CACHE_KEY)
        data = cache.get(LIST_CACHE_KEY)
        if data is None:
            data = {"items": [_item_dict(c) for c in Certificate.objects.all().order_by("number_code")]}
            cache.set(LIST_CACHE_KEY, data, LIST_CACHE_TIMEOUT)
        return Response(data)


class AdminCertificateImportAPIView(AdminAPIView):
    """POST — ad.tmsiti.uz dan barcha sertifikatlarni bir martalik ko'chirish
    (xuddi shu nomdagi management command mantiqini ishlatadi)."""

    def post(self, request):
        from .management.commands.import_certificates import OldServerDown, save_items, scan_old_server

        try:
            items, broken = scan_old_server()
        except OldServerDown:
            return Response(
                {"detail": "Sertifikatlar serveri (ad.tmsiti.uz) javob bermayapti. Birozdan keyin qayta urinib ko'ring."},
                status=502,
            )
        items.sort(key=lambda d: str(d.get("number_code") or ""))
        created, updated = save_items(items)
        cache.delete(LIST_CACHE_KEY)
        return Response({
            "created": created,
            "updated": updated,
            "broken": broken,
            "detail": f"{created} ta yangi qo'shildi, {updated} ta yangilandi, {len(broken)} ta broken.",
        })


class _CertMixin:
    def _cert(self, number):
        return get_object_or_404(Certificate, number_code=number)

    def _png(self, number):
        image = certificate_image(self._cert(number))
        buf = io.BytesIO()
        image.save(buf, format="PNG", optimize=True)
        resp = HttpResponse(buf.getvalue(), content_type="image/png")
        resp["Content-Disposition"] = f'inline; filename="sertifikat_{number}.png"'
        return resp

    def _pdf(self, number):
        image = certificate_image(self._cert(number))
        resp = HttpResponse(image_to_pdf_bytes(image), content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="sertifikat_{number}.pdf"'
        return resp


class PublicCertificateDetailAPIView(_CertMixin, PublicAPIView):
    """GET — bitta sertifikat ma'lumoti (JSON). Sayt /certificate/<raqam> sahifasi ishlatadi."""

    def get(self, request, number):
        c = self._cert(number)
        return Response({
            "number_code": c.number_code,
            "full_name": c.full_name,
            "years": c.years,
            "start_date": c.start_date,
            "end_date": c.end_date,
            "hours": c.hours,
            "text1": c.text1,
            "text2": c.text2,
            "director": c.director,
            "date": c.date.strftime("%d.%m.%Y") if c.date else None,
        })


class PublicCertificatePngAPIView(_CertMixin, PublicAPIView):
    """Ommaviy rasm — sayt /certificate/<raqam> sahifasi img src sifatida ishlatadi."""

    def get(self, request, number):
        return self._png(number)


class PublicCertificatePdfAPIView(_CertMixin, PublicAPIView):
    def get(self, request, number):
        return self._pdf(number)

# API Lemari Digital untuk aplikasi Flutter, dibuat dengan Django REST Framework
# Disambungkan di lemari/urls.py dengan awalan "api/" -> /lemari/api/...
# Aturan (urutan, filter tab, status dijual/didonasikan, validasi) sama dengan halaman web di views.py
from collections.abc import Mapping
from pathlib import Path

from django.db import transaction
from django.urls import reverse
from rest_framework import serializers, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from lemari.models import WardrobeItem
from lemari.services import (
    BarangTidakDapatDihapusError,
    hapus_barang_lemari,
    sinkronkan_ke_marketplace,
)
from lemari.views import (_status_barang, iklan_aktif, nilai_awal_iklan, simpan_iklan, urutkan_barang,
                          validasi_iklan)
from main.permissions import IsPersonal
from marketplace.forms import MAX_PHOTO_MB, MAX_PHOTOS, PHOTO_TYPES
from sayangin.pilihan import KATEGORI, KONDISI, UKURAN


class CsrfExemptSessionAuthentication(SessionAuthentication):
    """Login Flutter memakai session cookie (pbp_django_auth) tanpa token CSRF HTML."""

    def enforce_csrf(self, request):
        return

# Kunci error dari validasi_iklan (dipakai template web) -> nama field di API
FIELD_IKLAN = {"judul": "title", "kategori": "category", "ukuran": "size", "kondisi": "condition",
               "harga": "price", "berat": "weight"}


def _cek_foto(photo):
    """Pesan error kalau file bukan foto yang boleh diunggah (aturan sama dengan Marketplace)."""
    if Path(photo.name).suffix.lower() not in PHOTO_TYPES or not (photo.content_type or "").startswith("image/"):
        return "Foto harus berupa gambar (JPG, PNG, WEBP, atau GIF)."
    if photo.size > MAX_PHOTO_MB * 1024 * 1024:
        return f"Foto lebih dari {MAX_PHOTO_MB} MB."
    return ""

# Pilihan "terakhir dipakai" yang ada di form web (tambah_barang.html)
TERAKHIR_DIPAKAI = ["Kurang dari 1 bulan", "1–3 bulan lalu", "3–6 bulan lalu", "Lebih dari 6 bulan", "Lupa"]


class WardrobeItemSerializer(serializers.ModelSerializer):
    category_label = serializers.CharField(source="get_category_display", read_only=True)  # mis. "Atasan"
    photo = serializers.FileField(write_only=True, required=False, allow_null=True)
    photo_url = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()

    class Meta:
        model = WardrobeItem
        fields = ["id", "name", "category", "category_label", "size", "last_used", "color", "purchased_at",
                  "notes", "reminder_enabled", "photo", "photo_url", "status", "created_at"]
        read_only_fields = ["reminder_enabled", "created_at"]

    # status dijual/didonasikan dihitung sekali per request, lalu dipakai semua barang
    def _status(self):
        if "status" not in self.context:
            self.context["status"] = _status_barang(self.context["request"].user)
        return self.context["status"]

    def get_status(self, item):
        # {"jenis": "dijual"|"didonasikan", "label": "Dijual"|"Terjual"|...} atau null
        status = self._status().get(item.pk)
        return {"jenis": status["jenis"], "label": status["label"]} if status else None

    # Foto disajikan lewat view lemari:wardrobe_photo (perlu login), jadi Flutter
    # memuatnya dengan Image.network + header cookie dari CookieRequest
    def get_photo_url(self, item):
        if not item.photo:
            return None
        return self.context["request"].build_absolute_uri(reverse("lemari:wardrobe_photo", args=[item.pk]))

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Isi nama barang.")
        return value

    def validate_category(self, value):
        if value not in dict(KATEGORI):
            raise serializers.ValidationError("Pilih kategori.")
        return value

    def validate_last_used(self, value):
        if not value.strip():
            raise serializers.ValidationError("Isi kapan terakhir dipakai.")
        return value.strip()

    # Foto dikirim sebagai multipart (field "photo"); aturannya sama dengan foto Marketplace
    def validate_photo(self, photo):
        if photo is not None and (error := _cek_foto(photo)):
            raise serializers.ValidationError(error)
        return photo


# CRUD barang lemari: /lemari/api/barang/ dan /lemari/api/barang/<id>/
# daftar bisa diurutkan & difilter sama dengan web: ?sort=listed|usage|category&tab=dijual|didonasikan
class WardrobeItemViewSet(viewsets.ModelViewSet):
    serializer_class = WardrobeItemSerializer
    authentication_classes = [CsrfExemptSessionAuthentication]
    permission_classes = [IsPersonal]

    def _get_status(self):
        if not hasattr(self, "_cached_status"):
            self._cached_status = _status_barang(self.request.user)
        return self._cached_status

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if hasattr(self, "_cached_status"):
            context["status"] = self._cached_status
        return context

    def get_queryset(self):
        rows = WardrobeItem.objects.filter(owner=self.request.user)  # milik orang lain tidak ikut -> 404
        if self.action == "list":
            tab = self.request.GET.get("tab", "")
            if tab in ("dijual", "didonasikan"):
                status = self._get_status()
                rows = rows.filter(pk__in=[pk for pk, s in status.items() if s["jenis"] == tab])
            _, rows = urutkan_barang(rows, self.request.GET.get("sort", "listed"))
        return rows

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)  # pemilik diisi otomatis, bukan dari input

    def perform_update(self, serializer):
        new_photo = serializer.validated_data.get("photo")
        with transaction.atomic():
            item = serializer.save()
            sinkronkan_ke_marketplace(item, photo_updated=bool(new_photo))

    def destroy(self, request, *args, **kwargs):
        item = self.get_object()
        try:
            hapus_barang_lemari(item)
        except BarangTidakDapatDihapusError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response(status=204)

    # GET  /lemari/api/barang/<id>/jual/ -> isian awal form jual (sama dengan halaman /lemari/jual/?item=<id>)
    # POST /lemari/api/barang/<id>/jual/ -> tayangkan (atau ubah iklan) barang ini di Marketplace
    # Isian: title, category, size, condition, condition_notes, price, weight, shipped_from;
    # foto opsional "photos" (multipart, maks 4). Tanpa foto, foto barang di lemari yang dipakai.
    @action(detail=True, methods=["get", "post"], url_path="jual")
    def jual(self, request, pk=None):
        item = self.get_object()
        listing = iklan_aktif(request.user, item)
        status = _status_barang(request.user).get(item.pk)
        # Barang yang sudah terjual atau ditawarkan ke lembaga tidak bisa dijual (lagi)
        blocked = ""
        if status and status["jenis"] == "didonasikan":
            blocked = "Barang ini sedang atau sudah didonasikan, jadi tidak bisa dijual."
        elif status and listing is None:
            blocked = "Barang ini sudah terjual."

        if request.method == "GET":
            return Response({
                "values": nilai_awal_iklan(request.user, listing, item),
                "listing_id": listing.pk if listing else None,
                "product_id": listing.product_id if listing else None,
                "blocked": blocked or None,
                "pilihan": {
                    "kategori": [{"value": value, "label": label} for value, label in KATEGORI],
                    "ukuran": UKURAN,
                    "kondisi": [{"value": value, "label": label} for value, label in KONDISI],
                },
            })

        if blocked:
            return Response({"detail": blocked}, status=400)

        if not isinstance(request.data, Mapping):
            return Response({"detail": "Format data tidak valid."}, status=400)

        def text(name):
            val = request.data.get(name)
            return "" if val is None else str(val).strip()

        def integer(name):  # "120.000" atau "120,000" -> 120000 (sama dengan form web)
            value = text(name).replace(".", "").replace(",", "")
            return int(value) if value.isdigit() else None

        values = {
            "title": text("title"),
            "category": text("category"),
            "size": text("size"),
            "condition": text("condition"),
            "condition_notes": text("condition_notes"),
            "price": integer("price"),
            "weight": integer("weight"),
            "shipped_from": text("shipped_from") or "Depok",
        }
        errors = {FIELD_IKLAN.get(key, key): [message] for key, message in validasi_iklan(values).items()}
        photos = request.FILES.getlist("photos")
        if len(photos) > MAX_PHOTOS:
            errors["photos"] = [f"Maksimal {MAX_PHOTOS} foto."]
        elif photo_errors := [error for photo in photos if (error := _cek_foto(photo))]:
            errors["photos"] = photo_errors[:1]
        if errors:
            return Response(errors, status=400)

        is_new = listing is None
        listing = simpan_iklan(request.user, listing, item, values, photos)
        return Response({
            "listing_id": listing.pk,
            "product_id": listing.product_id,
            "item": WardrobeItemSerializer(item, context={"request": request}).data,  # status kini "Dijual"
        }, status=201 if is_new else 200)

    # POST /lemari/api/barang/<id>/toggle-reminder/ (sama dengan tombol pengingat di web)
    @action(detail=True, methods=["post"], url_path="toggle-reminder")
    def toggle_reminder(self, request, pk=None):
        item = self.get_object()
        item.reminder_enabled = not item.reminder_enabled
        item.save(update_fields=["reminder_enabled"])
        return Response(self.get_serializer(item).data)


# Ringkasan bagian atas halaman Lemari: /lemari/api/ringkasan/
@api_view(["GET"])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def ringkasan_api(request):
    status = _status_barang(request.user)
    items = WardrobeItem.objects.filter(owner=request.user)
    # Barang yang sudah dijual/didonasikan tidak perlu diingatkan lagi (sama dengan web)
    reminders = items.filter(reminder_enabled=True).exclude(pk__in=status)
    context = {"request": request, "status": status}
    return Response({
        "total": items.count(),
        "dijual": sum(s["jenis"] == "dijual" for s in status.values()),
        "didonasikan": sum(s["jenis"] == "didonasikan" for s in status.values()),
        "reminders": WardrobeItemSerializer(reminders, many=True, context=context).data,
        "pilihan": {
            "kategori": [{"value": value, "label": label} for value, label in KATEGORI],
            "ukuran": UKURAN,
            "terakhir_dipakai": TERAKHIR_DIPAKAI,
        },
    })

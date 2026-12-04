# API Lemari Digital untuk aplikasi Flutter, dibuat dengan Django REST Framework
# Disambungkan di lemari/urls.py dengan awalan "api/" -> /lemari/api/...
# Aturan (urutan, filter tab, status dijual/didonasikan, validasi) sama dengan halaman web di views.py
from pathlib import Path

from django.urls import reverse
from rest_framework import serializers, viewsets
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from impact.api import CsrfExemptSessionAuthentication, IsPersonal
from lemari.models import WardrobeItem
from lemari.views import _status_barang, urutkan_barang
from marketplace.forms import MAX_PHOTO_MB, PHOTO_TYPES
from sayangin.pilihan import KATEGORI, UKURAN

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
        if photo is None:
            return photo
        if Path(photo.name).suffix.lower() not in PHOTO_TYPES or not (photo.content_type or "").startswith("image/"):
            raise serializers.ValidationError("Foto harus berupa gambar (JPG, PNG, WEBP, atau GIF).")
        if photo.size > MAX_PHOTO_MB * 1024 * 1024:
            raise serializers.ValidationError(f"Foto lebih dari {MAX_PHOTO_MB} MB.")
        return photo


# CRUD barang lemari: /lemari/api/barang/ dan /lemari/api/barang/<id>/
# daftar bisa diurutkan & difilter sama dengan web: ?sort=listed|usage|category&tab=dijual|didonasikan
class WardrobeItemViewSet(viewsets.ModelViewSet):
    serializer_class = WardrobeItemSerializer
    authentication_classes = [CsrfExemptSessionAuthentication]
    permission_classes = [IsPersonal]

    def get_queryset(self):
        rows = WardrobeItem.objects.filter(owner=self.request.user)  # milik orang lain tidak ikut -> 404
        if self.action == "list":
            tab = self.request.GET.get("tab", "")
            if tab in ("dijual", "didonasikan"):
                status = _status_barang(self.request.user)
                rows = rows.filter(pk__in=[pk for pk, s in status.items() if s["jenis"] == tab])
            _, rows = urutkan_barang(rows, self.request.GET.get("sort", "listed"))
        return rows

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)  # pemilik diisi otomatis, bukan dari input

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

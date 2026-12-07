from rest_framework import serializers
from django.utils import timezone
from .models import Kebutuhan, Penawaran


class KebutuhanSerializer(serializers.ModelSerializer):
    nama_lembaga = serializers.ReadOnlyField()
    ukuran_list = serializers.ReadOnlyField()
    sisa = serializers.ReadOnlyField()
    persen = serializers.ReadOnlyField()
    kedaluwarsa = serializers.ReadOnlyField()
    jumlah_tawaran_menunggu = serializers.SerializerMethodField()

    class Meta:
        model = Kebutuhan
        fields = [
            "id",
            "nama_lembaga",
            "nama_barang",
            "kategori",
            "jumlah",
            "terpenuhi",
            "sisa",
            "persen",
            "ukuran",
            "ukuran_list",
            "kondisi_min",
            "tenggat",
            "foto_url",
            "cerita",
            "status",
            "kedaluwarsa",
            "jumlah_tawaran_menunggu",
            "dibuat",
            "diubah",
        ]
        read_only_fields = ["id", "terpenuhi", "dibuat", "diubah"]

    def get_jumlah_tawaran_menunggu(self, obj):
        request = self.context.get("request")
        if not (request and request.user.is_authenticated):
            return 0
        annotated = getattr(obj, "tawaran_menunggu_count", None)
        if annotated is not None:
            return annotated
        return obj.penawaran.filter(status=Penawaran.Status.MENUNGGU).count()

    def validate_tenggat(self, value):
        instance = getattr(self, "instance", None)
        # Jika sedang update data dan tenggat tidak diubah, izinkan nilai lama
        if instance and instance.tenggat == value:
            return value
        if value and value < timezone.localdate():
            raise serializers.ValidationError("Tenggat waktu tidak boleh di masa lalu.")
        return value

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        jumlah = attrs.get("jumlah", instance.jumlah if instance else 1)
        terpenuhi = instance.terpenuhi if instance else 0

        if instance and jumlah < terpenuhi:
            raise serializers.ValidationError({
                "jumlah": f"Jumlah tidak boleh kurang dari barang yang sudah terpenuhi ({terpenuhi})."
            })

        requested_status = attrs.get("status")
        if requested_status == Kebutuhan.Status.SELESAI and terpenuhi < jumlah:
            raise serializers.ValidationError({
                "status": "Status tidak dapat diatur ke 'selesai' sebelum seluruh jumlah terpenuhi."
            })

        if instance is None:
            attrs["status"] = requested_status or Kebutuhan.Status.AKTIF
        else:
            effective_status = requested_status if requested_status is not None else instance.status
            if effective_status != Kebutuhan.Status.DRAFT:
                attrs["status"] = (
                    Kebutuhan.Status.SELESAI if terpenuhi >= jumlah else Kebutuhan.Status.AKTIF
                )
        return attrs


class PenawaranSerializer(serializers.ModelSerializer):
    donatur_username = serializers.ReadOnlyField(source="donatur.username")
    nama_lembaga = serializers.SerializerMethodField()
    kebutuhan_nama = serializers.ReadOnlyField(source="kebutuhan.nama_barang", default="")
    lemari_id = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True, default="")

    class Meta:
        model = Penawaran
        fields = [
            "id",
            "kebutuhan",
            "kebutuhan_nama",
            "lembaga",
            "nama_lembaga",
            "donatur",
            "donatur_username",
            "lemari_id",
            "nama_barang",
            "ukuran",
            "kondisi",
            "jumlah",
            "foto_url",
            "metode",
            "tanggal_rencana",
            "jam",
            "pesan",
            "status",
            "dibuat",
            "diputuskan_pada",
            "diterima_pada",
        ]
        read_only_fields = [
            "id",
            "donatur",
            "lembaga",
            "status",
            "dibuat",
            "diputuskan_pada",
            "diterima_pada",
        ]

    def get_nama_lembaga(self, obj):
        if hasattr(obj.lembaga, "institution_profile") and obj.lembaga.institution_profile.name:
            return obj.lembaga.institution_profile.name
        return obj.lembaga.get_full_name() or obj.lembaga.username

    def validate_lemari_id(self, value):
        return "" if value is None else value.strip()

    def validate_tanggal_rencana(self, value):
        if value and value < timezone.localdate():
            raise serializers.ValidationError("Tanggal rencana donasi tidak boleh di masa lalu.")
        return value

    def validate(self, attrs):
        kebutuhan = attrs.get("kebutuhan")
        tanggal_rencana = attrs.get("tanggal_rencana")

        if kebutuhan and kebutuhan.tenggat and tanggal_rencana:
            if tanggal_rencana > kebutuhan.tenggat:
                tenggat_fmt = kebutuhan.tenggat.strftime("%d %b %Y")
                raise serializers.ValidationError({
                    "tanggal_rencana": f"Tanggal rencana tidak boleh melebihi tenggat lembaga ({tenggat_fmt})."
                })
        return attrs
from pathlib import Path

from django.db import transaction
from django.utils.crypto import get_random_string

from lemari.models import ListingPhoto, SaleListing
from marketplace import views as marketplace_views
from marketplace.forms import PHOTO_TYPES
from marketplace.models import OrderItem, Product
from sayangin.pilihan import KATEGORI, UKURAN

VALID_KATEGORI = dict(KATEGORI)
VALID_UKURAN = set(UKURAN)


class BarangTidakDapatDihapusError(Exception):
    """Dilempar saat barang Lemari tidak boleh dihapus (mis. sedang dalam pesanan aktif)."""


def simpan_foto_marketplace(file):
    """Simpan salinan file foto ke penyimpanan Marketplace dan kembalikan URL-nya."""
    suffix = PHOTO_TYPES.get(Path(file.name).suffix.lower(), ".jpg")
    photos = marketplace_views.PHOTOS
    return photos.url(photos.save(f"{get_random_string(16)}{suffix}", file))


def sinkronkan_ke_marketplace(item, *, photo_updated=False):
    """Sinkronkan perubahan WardrobeItem ke SaleListing dan Product tertaut yang belum terjual.

    Produk yang sudah terjual atau sudah masuk pesanan tidak diubah agar riwayat transaksi
    pembeli tetap akurat.
    """
    with transaction.atomic():
        listings = list(
            SaleListing.objects.select_related("product").filter(
                source_item=item,
                product__isnull=False,
                product__is_sold=False,
            )
        )
        if not listings:
            return []

        product_ids = [listing.product_id for listing in listings]
        locked_products = {
            product.pk: product
            for product in Product.objects.select_for_update().filter(
                pk__in=product_ids,
                is_sold=False,
            )
        }
        ordered_product_ids = set(
            OrderItem.objects.filter(product_id__in=locked_products).values_list(
                "product_id", flat=True
            )
        )
        eligible = [
            (listing, locked_products[listing.product_id])
            for listing in listings
            if listing.product_id in locked_products
            and listing.product_id not in ordered_product_ids
        ]
        if not eligible:
            return []

        new_image_url = None
        if photo_updated and item.photo:
            with item.photo.open("rb") as photo_file:
                new_image_url = simpan_foto_marketplace(photo_file)

        name = (item.name or "").strip()
        category = (item.category or "").strip()
        size = (item.size or "").strip()

        synced_products = []
        for listing, product in eligible:
            listing_fields = []
            product_fields = []

            if name:
                listing.title = name[:160]
                listing_fields.append("title")
                product.name = name[:120]
                product_fields.append("name")

            if category in VALID_KATEGORI:
                listing.category = category
                listing_fields.append("category")
                product.category = category
                product_fields.append("category")

            if size in VALID_UKURAN:
                listing.size = size
                listing_fields.append("size")
                product.size = size[:10]
                product_fields.append("size")

            if new_image_url:
                product.image = new_image_url
                product_fields.append("image")
                first_photo = listing.photos.order_by("pk").first()
                if first_photo:
                    first_photo.image = item.photo.name
                    first_photo.save(update_fields=["image"])
                else:
                    ListingPhoto.objects.create(listing=listing, image=item.photo.name)

            if listing_fields:
                listing_fields.append("updated_at")
                listing.save(update_fields=listing_fields)
            if product_fields:
                product.save(update_fields=product_fields)
                synced_products.append(product)

        return synced_products


def hapus_barang_lemari(item):
    """Hapus WardrobeItem secara atomik dan bersihkan iklan/produk Marketplace yang masih tayang.

    - Jika produk tertaut sedang berada dalam pesanan aktif (belum selesai), penghapusan ditolak.
    - Jika produk tertaut masih tayang / belum terjual (dan belum masuk pesanan), produk beserta
      iklan Lemari ikut dihapus agar tidak meninggalkan iklan yatim di Marketplace.
    - Jika produk tertaut sudah terjual dengan pesanan selesai, produk tetap dipertahankan
      sebagai riwayat penjualan/pesanan dan hanya barang di Lemari yang dihapus.
    """
    with transaction.atomic():
        listings = list(SaleListing.objects.filter(source_item=item))
        product_ids = [listing.product_id for listing in listings if listing.product_id]
        locked_products = {
            product.pk: product
            for product in Product.objects.select_for_update().filter(pk__in=product_ids)
        }

        if locked_products:
            has_active_order = (
                OrderItem.objects.filter(product_id__in=locked_products)
                .exclude(order__status="selesai")
                .exists()
            )
            if has_active_order:
                raise BarangTidakDapatDihapusError(
                    "Barang tidak dapat dihapus karena sedang dalam pesanan aktif di Marketplace."
                )

            ordered_product_ids = set(
                OrderItem.objects.filter(product_id__in=locked_products).values_list(
                    "product_id", flat=True
                )
            )
        else:
            ordered_product_ids = set()

        for listing in listings:
            if listing.product_id is None:
                listing.delete()
                continue
            product = locked_products.get(listing.product_id)
            if product is None:
                listing.delete()
                continue
            if not product.is_sold and product.pk not in ordered_product_ids:
                listing.delete()
                product.delete()

        item.delete()

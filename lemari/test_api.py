import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from donasi.models import Penawaran
from main.models import UserProfile
from marketplace import views as marketplace_views
from marketplace.models import CartItem, Order, OrderItem, Product, ProductPhoto

from .models import SaleListing, WardrobeItem


def make_user(username, role="PERSONAL"):
    user = User.objects.create_user(username=username, password="password123")
    UserProfile.objects.update_or_create(user=user, defaults={"role": role})
    return user


# API Lemari untuk Flutter (lemari/api.py)
class LemariApiTest(APITestCase):
    def setUp(self):
        self.user = make_user("daffa")
        # enforce_csrf_checks: API tetap jalan tanpa token CSRF (seperti dari Flutter)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def make_item(self, owner=None, **kwargs):
        data = {"name": "Kemeja linen", "category": "atasan", "last_used": "3–6 bulan lalu"}
        data.update(kwargs)
        return WardrobeItem.objects.create(owner=owner or self.user, **data)

    def test_tamu_dan_lembaga_ditolak(self):
        guest = APIClient()
        self.assertEqual(guest.get(reverse("lemari:api_barang-list")).status_code, 403)
        self.assertEqual(guest.get(reverse("lemari:api_ringkasan")).status_code, 403)
        guest.force_login(make_user("panti", role="LEMBAGA"))
        self.assertEqual(guest.get(reverse("lemari:api_barang-list")).status_code, 403)

    def test_daftar_hanya_milik_sendiri(self):
        self.make_item(name="A")
        other = self.make_item(owner=make_user("ira"), name="B")
        data = self.client.get(reverse("lemari:api_barang-list")).json()
        self.assertEqual([row["name"] for row in data], ["A"])
        self.assertEqual(data[0]["category_label"], "Atasan")
        self.assertIsNone(data[0]["status"])
        self.assertIsNone(data[0]["photo_url"])
        self.assertEqual(self.client.get(reverse("lemari:api_barang-detail", args=[other.pk])).status_code, 404)

    def test_urutan_terakhir_dipakai(self):
        self.make_item(name="Baru", last_used="Kurang dari 1 bulan")
        self.make_item(name="Lama", last_used="Lebih dari 6 bulan")
        data = self.client.get(reverse("lemari:api_barang-list"), {"sort": "usage"}).json()
        self.assertEqual([row["name"] for row in data], ["Lama", "Baru"])

    def test_tambah_ubah_hapus(self):
        response = self.client.post(reverse("lemari:api_barang-list"),
                                    {"name": "Sweter", "category": "atasan", "last_used": "Lupa"}, format="json")
        self.assertEqual(response.status_code, 201)
        item = WardrobeItem.objects.get(pk=response.json()["id"])
        self.assertEqual(item.owner, self.user)

        url = reverse("lemari:api_barang-detail", args=[item.pk])
        response = self.client.patch(url, {"color": "Krem"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["color"], "Krem")

        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse(WardrobeItem.objects.filter(pk=item.pk).exists())

    def test_validasi(self):
        response = self.client.post(reverse("lemari:api_barang-list"),
                                    {"name": " ", "category": "bukan", "last_used": ""}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()), {"name", "category", "last_used"})

    # foto dikirim multipart dari Flutter, lalu disajikan lewat lemari:wardrobe_photo
    def test_tambah_dan_ganti_foto(self):
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            photo = SimpleUploadedFile("kemeja.jpg", b"fake-image", content_type="image/jpeg")
            response = self.client.post(reverse("lemari:api_barang-list"),
                                        {"name": "Kemeja", "category": "atasan", "last_used": "Lupa", "photo": photo},
                                        format="multipart")
            self.assertEqual(response.status_code, 201)
            item_id = response.json()["id"]
            self.assertEqual(response.json()["photo_url"], f"http://testserver/lemari/foto/{item_id}/")
            served = self.client.get(response.json()["photo_url"])
            self.assertEqual(served.status_code, 200)
            served.close()  # FileResponse menahan file; di Windows harus ditutup sebelum folder dihapus

            new_photo = SimpleUploadedFile("baru.png", b"fake-png", content_type="image/png")
            response = self.client.patch(reverse("lemari:api_barang-detail", args=[item_id]),
                                         {"photo": new_photo}, format="multipart")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(WardrobeItem.objects.get(pk=item_id).photo.name.endswith(".png"))

    def test_foto_bukan_gambar_ditolak(self):
        bad = SimpleUploadedFile("virus.exe", b"MZ", content_type="application/octet-stream")
        response = self.client.post(reverse("lemari:api_barang-list"),
                                    {"name": "Kemeja", "category": "atasan", "last_used": "Lupa", "photo": bad},
                                    format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertIn("photo", response.json())

    def test_toggle_pengingat_dan_ringkasan(self):
        item = self.make_item()
        self.assertEqual(len(self.client.get(reverse("lemari:api_ringkasan")).json()["reminders"]), 1)
        response = self.client.post(reverse("lemari:api_barang-toggle-reminder", args=[item.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["reminder_enabled"])
        data = self.client.get(reverse("lemari:api_ringkasan")).json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["reminders"], [])
        self.assertIn({"value": "atasan", "label": "Atasan"}, data["pilihan"]["kategori"])
        self.assertIn("M", data["pilihan"]["ukuran"])

    def test_tab_dijual_hanya_hitung_status_sekali(self):
        from lemari import api as lemari_api

        item = self.make_item(name="Jaket")
        product = Product.objects.create(seller=self.user, name="Jaket", price=50000, category="atasan",
                                         condition="terawat", city="Depok", image="img/logo.svg")
        SaleListing.objects.create(owner=self.user, source_item=item, product=product, title="Jaket",
                                   category="atasan", size="M", condition="terawat", price=50000, weight=500)
        with patch("lemari.api._status_barang", wraps=lemari_api._status_barang) as spy:
            data = self.client.get(reverse("lemari:api_barang-list"), {"tab": "dijual"}).json()
        self.assertEqual([row["name"] for row in data], ["Jaket"])
        self.assertEqual(data[0]["status"], {"jenis": "dijual", "label": "Dijual"})
        self.assertEqual(spy.call_count, 1)


# Jual barang dari Lemari lewat API (/lemari/api/barang/<id>/jual/), sama dengan halaman /lemari/jual/
class LemariJualApiTest(APITestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = patch.object(marketplace_views, "PHOTOS",
                               FileSystemStorage(location=tmp.name, base_url="/marketplace/foto/"))
        storage.start()
        self.addCleanup(storage.stop)
        media = override_settings(MEDIA_ROOT=tmp.name)
        media.enable()
        self.addCleanup(media.disable)
        self.media_dir = tmp.name
        self.user = make_user("daffa")
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        self.item = WardrobeItem.objects.create(owner=self.user, name="Kemeja linen", category="atasan", size="M",
                                                last_used="Lebih dari 6 bulan", notes="Kancing lengkap")
        self.url = reverse("lemari:api_barang-jual", args=[self.item.pk])

    def data(self, **overrides):
        data = {"title": "Kemeja linen putih", "category": "atasan", "size": "M", "condition": "terawat",
                "condition_notes": "Kondisi baik", "price": "120.000", "weight": "300", "shipped_from": "Depok"}
        data.update(overrides)
        return data

    def test_isian_awal_dari_barang(self):
        data = self.client.get(self.url).json()
        self.assertEqual(data["values"]["title"], "Kemeja linen")
        self.assertEqual(data["values"]["size"], "M")
        self.assertEqual(data["values"]["condition_notes"], "Kancing lengkap")
        self.assertIsNone(data["listing_id"])
        self.assertIsNone(data["blocked"])
        self.assertIn({"value": "terawat", "label": "Bekas, terawat"}, data["pilihan"]["kondisi"])

    def test_jual_tayang_di_marketplace(self):
        response = self.client.post(self.url, self.data(), format="json")
        self.assertEqual(response.status_code, 201)
        product = Product.objects.get(pk=response.json()["product_id"])
        self.assertEqual((product.seller, product.name, product.price), (self.user, "Kemeja linen putih", 120000))
        self.assertFalse(product.is_sold)
        self.assertEqual(response.json()["item"]["status"], {"jenis": "dijual", "label": "Dijual"})

    # menjual lagi barang yang masih tayang = mengubah iklan yang sama, bukan tayang dua kali
    def test_jual_lagi_mengubah_iklan(self):
        first = self.client.post(self.url, self.data(), format="json").json()
        self.assertEqual(self.client.get(self.url).json()["listing_id"], first["listing_id"])
        # kalau produk sempat diubah jadi draf di Marketplace, jual ulang dari Lemari menayangkannya lagi
        Product.objects.filter(pk=first["product_id"]).update(is_draft=True)
        response = self.client.post(self.url, self.data(price="99000"), format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["product_id"], first["product_id"])
        self.assertEqual(SaleListing.objects.filter(source_item=self.item).count(), 1)
        product = Product.objects.get(pk=first["product_id"])
        self.assertEqual((product.price, product.is_draft), (99000, False))

    def test_simpan_iklan_atomic_jika_marketplace_gagal(self):
        with patch("lemari.views._tayangkan_di_marketplace", side_effect=RuntimeError("disk error")):
            with self.assertRaises(RuntimeError):
                self.client.post(self.url, self.data(), format="json")
        self.assertFalse(SaleListing.objects.exists())

    def test_validasi_sama_dengan_web(self):
        response = self.client.post(self.url, self.data(title="", size="XXXL", condition="", price="500", weight="0"),
                                    format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()), {"title", "size", "condition", "price", "weight"})
        self.assertEqual(response.json()["price"], ["Isi harga minimal Rp1.000."])
        self.assertFalse(Product.objects.exists())

    def test_json_null_dan_non_object(self):
        response = self.client.post(self.url, [], format="json")
        self.assertEqual(response.status_code, 400)

        response = self.client.post(self.url, self.data(title=None, condition_notes=None, shipped_from=None),
                                    format="json")
        self.assertEqual(response.status_code, 400)  # title null tidak dianggap "None"
        self.assertIn("title", response.json())
        self.assertFalse(Product.objects.exists())

        response = self.client.post(self.url, self.data(condition_notes=None, shipped_from=None), format="json")
        self.assertEqual(response.status_code, 201)
        product = Product.objects.get(pk=response.json()["product_id"])
        self.assertEqual(product.condition_note, "")
        self.assertEqual(product.city, "Depok")

    def test_foto_iklan(self):
        photos = [SimpleUploadedFile(f"foto{i}.jpg", b"img", content_type="image/jpeg") for i in range(2)]
        response = self.client.post(self.url, {**self.data(), "photos": photos}, format="multipart")
        self.assertEqual(response.status_code, 201)
        product = Product.objects.get(pk=response.json()["product_id"])
        self.assertTrue(product.image.startswith("/marketplace/foto/"))
        self.assertEqual(product.extra_photos.count(), 1)
        listing = SaleListing.objects.get(pk=response.json()["listing_id"])
        self.assertTrue(listing.photos.first().image.path.startswith(self.media_dir))

        bad = SimpleUploadedFile("x.exe", b"MZ", content_type="application/octet-stream")
        response = self.client.post(self.url, {**self.data(), "photos": [bad]}, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertIn("photos", response.json())

    def test_barang_didonasikan_tidak_bisa_dijual(self):
        Penawaran.objects.create(donatur=self.user, lembaga=make_user("panti", role="LEMBAGA"),
                                 lemari_id=str(self.item.pk), nama_barang=self.item.name)
        self.assertIsNotNone(self.client.get(self.url).json()["blocked"])
        response = self.client.post(self.url, self.data(), format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_barang_terjual_tidak_bisa_dijual_lagi(self):
        product_id = self.client.post(self.url, self.data(), format="json").json()["product_id"]
        Product.objects.filter(pk=product_id).update(is_sold=True)
        self.assertEqual(self.client.post(self.url, self.data(), format="json").status_code, 400)
        self.assertEqual(Product.objects.count(), 1)

    def test_barang_orang_lain_dan_tamu(self):
        other = WardrobeItem.objects.create(owner=make_user("ira"), name="Tas", category="tas", last_used="Lupa")
        url = reverse("lemari:api_barang-jual", args=[other.pk])
        self.assertEqual(self.client.post(url, self.data(), format="json").status_code, 404)
        self.assertEqual(APIClient().get(self.url).status_code, 403)


class LemariMarketplaceSyncApiTest(APITestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = patch.object(
            marketplace_views,
            "PHOTOS",
            FileSystemStorage(location=tmp.name, base_url="/marketplace/foto/"),
        )
        storage.start()
        self.addCleanup(storage.stop)
        media = override_settings(MEDIA_ROOT=tmp.name)
        media.enable()
        self.addCleanup(media.disable)

        self.user = make_user("daffa")
        self.buyer = make_user("ira")
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        self.item = WardrobeItem.objects.create(
            owner=self.user,
            name="Kemeja linen",
            category="atasan",
            size="M",
            last_used="3–6 bulan lalu",
            photo=SimpleUploadedFile("awal.jpg", b"initial-image", content_type="image/jpeg"),
        )

    def publish_item(self, **overrides):
        data = {
            "title": "Kemeja linen",
            "category": "atasan",
            "size": "M",
            "condition": "terawat",
            "condition_notes": "Kondisi baik",
            "price": "120000",
            "weight": "300",
            "shipped_from": "Depok",
        }
        data.update(overrides)
        response = self.client.post(
            reverse("lemari:api_barang-jual", args=[self.item.pk]),
            data,
            format="json",
        )
        self.assertIn(response.status_code, (200, 201))
        listing = SaleListing.objects.get(pk=response.json()["listing_id"])
        product = Product.objects.get(pk=response.json()["product_id"])
        return listing, product

    def create_order(self, product, status="dibayar"):
        order = Order.objects.create(
            buyer=self.buyer,
            seller=self.user,
            recipient="Ira",
            phone="08123456789",
            address="Jl. Margonda",
            city="Depok",
            courier="reguler",
            shipping_cost=15000,
            payment_method="transfer",
            status=status,
        )
        order_item = OrderItem.objects.create(
            order=order,
            product=product,
            name=product.name,
            price=product.price,
            image=product.image,
        )
        product.is_sold = True
        product.save(update_fields=["is_sold"])
        return order, order_item

    def test_patch_barang_tayang_sinkron_ke_marketplace(self):
        listing, product = self.publish_item()
        extra = ProductPhoto.objects.create(product=product, image="/marketplace/foto/extra.jpg")
        old_image = product.image

        new_photo = SimpleUploadedFile("baru.png", b"new-png-bytes", content_type="image/png")
        response = self.client.patch(
            reverse("lemari:api_barang-detail", args=[self.item.pk]),
            {
                "name": "Jaket linen oversize",
                "category": "luaran",
                "size": "L",
                "photo": new_photo,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)

        product.refresh_from_db()
        listing.refresh_from_db()
        self.assertEqual(product.name, "Jaket linen oversize")
        self.assertEqual(product.category, "luaran")
        self.assertEqual(product.size, "L")
        self.assertNotEqual(product.image, old_image)
        self.assertTrue(product.image.startswith("/marketplace/foto/"))
        self.assertTrue(product.image.endswith(".png"))
        self.assertTrue(ProductPhoto.objects.filter(pk=extra.pk).exists())
        self.assertEqual(listing.title, "Jaket linen oversize")
        self.assertEqual(listing.category, "luaran")
        self.assertEqual(listing.size, "L")

    def test_patch_tanpa_foto_dan_ukuran_tidak_valid_pertahankan_nilai_marketplace(self):
        listing, product = self.publish_item(size="M")
        old_image = product.image

        response = self.client.patch(
            reverse("lemari:api_barang-detail", args=[self.item.pk]),
            {"name": "Kemeja linen baru", "size": "Custom bebas"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        product.refresh_from_db()
        listing.refresh_from_db()
        self.assertEqual(product.name, "Kemeja linen baru")
        self.assertEqual(product.size, "M")
        self.assertEqual(product.image, old_image)
        self.assertEqual(listing.title, "Kemeja linen baru")
        self.assertEqual(listing.size, "M")

    def test_patch_barang_terjual_tidak_ubah_product_terjual(self):
        listing, product = self.publish_item()
        original_state = (product.name, product.category, product.size, product.image)
        original_listing = (listing.title, listing.category, listing.size)
        product.is_sold = True
        product.save(update_fields=["is_sold"])

        new_photo = SimpleUploadedFile("terjual.png", b"sold-png", content_type="image/png")
        response = self.client.patch(
            reverse("lemari:api_barang-detail", args=[self.item.pk]),
            {
                "name": "Nama diubah setelah terjual",
                "category": "luaran",
                "size": "XL",
                "photo": new_photo,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)

        self.item.refresh_from_db()
        product.refresh_from_db()
        listing.refresh_from_db()
        self.assertEqual(self.item.name, "Nama diubah setelah terjual")
        self.assertEqual((product.name, product.category, product.size, product.image), original_state)
        self.assertEqual((listing.title, listing.category, listing.size), original_listing)

    def test_patch_atomic_jika_sinkronisasi_gagal(self):
        self.publish_item()
        with patch("lemari.api.sinkronkan_ke_marketplace", side_effect=RuntimeError("sync error")):
            with self.assertRaises(RuntimeError):
                self.client.patch(
                    reverse("lemari:api_barang-detail", args=[self.item.pk]),
                    {"name": "Harus rollback"},
                    format="json",
                )
        self.item.refresh_from_db()
        self.assertEqual(self.item.name, "Kemeja linen")

    def test_delete_barang_tayang_hapus_product_dan_listing_di_marketplace(self):
        listing, product = self.publish_item()
        CartItem.objects.create(user=self.buyer, product=product)

        response = self.client.delete(reverse("lemari:api_barang-detail", args=[self.item.pk]))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(WardrobeItem.objects.filter(pk=self.item.pk).exists())
        self.assertFalse(SaleListing.objects.filter(pk=listing.pk).exists())
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())
        self.assertFalse(CartItem.objects.filter(product_id=product.pk).exists())

    def test_delete_barang_dalam_pesanan_aktif_ditolak(self):
        listing, product = self.publish_item()
        self.create_order(product, status="dikemas")

        response = self.client.delete(reverse("lemari:api_barang-detail", args=[self.item.pk]))
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.json())
        self.assertTrue(WardrobeItem.objects.filter(pk=self.item.pk).exists())
        self.assertTrue(SaleListing.objects.filter(pk=listing.pk).exists())
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())

    def test_delete_barang_pesanan_selesai_pertahankan_product_terjual(self):
        _, product = self.publish_item()
        _, order_item = self.create_order(product, status="selesai")

        response = self.client.delete(reverse("lemari:api_barang-detail", args=[self.item.pk]))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(WardrobeItem.objects.filter(pk=self.item.pk).exists())
        self.assertTrue(Product.objects.filter(pk=product.pk, is_sold=True).exists())
        order_item.refresh_from_db()
        self.assertEqual(order_item.product_id, product.pk)

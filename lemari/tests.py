import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.test.client import BOUNDARY, encode_multipart
from django.urls import reverse

from donasi.models import Kebutuhan, Penawaran
from marketplace import views as marketplace_views
from marketplace.models import Order, OrderItem, Product

from .models import SaleListing, WardrobeItem


class LemariFlowTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = patch.object(marketplace_views, "PHOTOS", FileSystemStorage(location=tmp.name, base_url="/marketplace/foto/"))
        storage.start()
        self.addCleanup(storage.stop)
        media = override_settings(MEDIA_ROOT=tmp.name)
        media.enable()
        self.addCleanup(media.disable)
        self.user = User.objects.create_user(username="alice", password="password123")
        self.other_user = User.objects.create_user(username="bob", password="password123")
        self.photo = SimpleUploadedFile("shirt.jpg", b"fake-image-content", content_type="image/jpeg")

    def login(self):
        self.client.force_login(self.user)

    def valid_item_data(self, **overrides):
        data = {"nama": "Kemeja linen", "kategori": "atasan", "ukuran": "M", "terakhir_dipakai": "3–6 bulan lalu", "warna": "Putih", "kapan_dibeli": "2025-08", "catatan": "Kancing masih lengkap", "action": "save"}
        data.update(overrides)
        return data

    def valid_listing_data(self, **overrides):
        data = {"judul": "Kemeja linen untuk dijual", "kategori": "atasan", "ukuran": "M", "kondisi": "terawat", "catatan": "Kondisi baik", "harga": "120000", "berat": "800", "dikirim_dari": "Depok"}
        data.update(overrides)
        return data

    def post_multipart(self, url, data):
        return self.client.post(url, encode_multipart(BOUNDARY, data), content_type=f"multipart/form-data; boundary={BOUNDARY}")

    def test_index_only_shows_items_owned_by_logged_in_user(self):
        own_item = WardrobeItem.objects.create(owner=self.user, name="Punya Alice", category="atasan", last_used="3–6 bulan lalu")
        WardrobeItem.objects.create(owner=self.other_user, name="Punya Bob", category="atasan", last_used="3–6 bulan lalu")
        self.login()
        response = self.client.get(reverse("lemari:index"))
        self.assertContains(response, own_item.name)
        self.assertNotContains(response, "Punya Bob")

    def test_empty_wardrobe_uses_empty_page(self):
        self.login()
        response = self.client.get(reverse("lemari:index"))
        self.assertTemplateUsed(response, "lemari/kosong.html")
        self.assertContains(response, "Tambah barang pertama")

    def test_add_item_assigns_current_user(self):
        self.login()
        data = self.valid_item_data()
        data["foto"] = self.photo
        response = self.post_multipart(reverse("lemari:tambah_barang"), data)
        self.assertRedirects(response, reverse("lemari:index"))
        item = WardrobeItem.objects.get(name="Kemeja linen")
        self.assertEqual(item.owner, self.user)
        self.assertEqual(item.size, "M")
        self.assertEqual(item.purchased_at, "2025-08")

    def test_save_and_add_again_stays_on_add_page(self):
        self.login()
        data = self.valid_item_data(action="save_add")
        data["foto"] = self.photo
        response = self.post_multipart(reverse("lemari:tambah_barang"), data)
        self.assertRedirects(response, reverse("lemari:tambah_barang"))
        self.assertEqual(WardrobeItem.objects.filter(owner=self.user).count(), 1)

    def test_user_cannot_open_another_users_detail(self):
        item = WardrobeItem.objects.create(owner=self.other_user, name="Rahasia Bob", category="Aksesori", last_used="Lupa")
        self.login()
        response = self.client.get(reverse("lemari:detail_barang", args=[item.pk]))
        self.assertEqual(response.status_code, 404)

    def test_reminder_toggle_can_turn_off_and_on(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Barang pengingat", category="atasan", last_used="Lebih dari 6 bulan")
        self.login()
        self.client.post(reverse("lemari:toggle_reminder", args=[item.pk]))
        item.refresh_from_db()
        self.assertFalse(item.reminder_enabled)
        self.client.post(reverse("lemari:toggle_reminder", args=[item.pk]))
        item.refresh_from_db()
        self.assertTrue(item.reminder_enabled)

    def test_sell_page_prefills_source_wardrobe_item(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Jaket hijau", category="atasan", last_used="3–6 bulan lalu")
        self.login()
        response = self.client.get(reverse("lemari:jual") + f"?item={item.pk}")
        self.assertContains(response, "Jaket hijau")
        self.assertContains(response, f'name="source_item" value="{item.pk}"')

    def test_jual_dari_lemari_tayang_di_marketplace_dan_jualanku(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Jaket hijau", category="atasan", last_used="3–6 bulan lalu")
        self.login()
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item.pk), judul="Jaket hijau", harga="150000"))
        product = Product.objects.get(name="Jaket hijau")
        self.assertEqual(product.seller, self.user)
        self.assertEqual(product.price, 150000)
        self.assertEqual(product.category, "atasan")
        self.assertContains(self.client.get(reverse("marketplace:my_products")), "Jaket hijau")
        self.assertContains(self.client.get(reverse("marketplace:catalog")), "Jaket hijau")

    def test_jual_barang_yang_sama_mengubah_iklan_bukan_tayang_dua_kali(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Jaket hijau", category="atasan", last_used="3–6 bulan lalu")
        self.login()
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item.pk), harga="150000"))
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item.pk), harga="99000"))
        self.assertEqual(Product.objects.filter(seller=self.user).count(), 1)
        self.assertEqual(Product.objects.get(seller=self.user).price, 99000)

    def test_tab_dijual_dan_status_barang(self):
        dijual = WardrobeItem.objects.create(owner=self.user, name="Barang dijual", category="atasan", last_used="Lupa")
        WardrobeItem.objects.create(owner=self.user, name="Barang biasa", category="atasan", last_used="Lupa")
        self.login()
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(dijual.pk)))
        response = self.client.get(reverse("lemari:index") + "?tab=dijual")
        self.assertContains(response, "Barang dijual")
        self.assertNotContains(response, "Barang biasa")
        self.assertContains(self.client.get(reverse("lemari:detail_barang", args=[dijual.pk])), "Lihat di Marketplace")

    def test_donasi_selesai_barang_tetap_di_lemari_dengan_status_didonasikan(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Buku cerita", category="Buku", last_used="Lupa")
        kebutuhan = Kebutuhan.objects.create(lembaga=self.other_user, nama_barang="Buku anak", jumlah=5, status="aktif", kategori="buku")
        tawaran = Penawaran.objects.create(donatur=self.user, lembaga=self.other_user, kebutuhan=kebutuhan, nama_barang=item.name, lemari_id=str(item.pk))
        self.login()
        self.assertContains(self.client.get(reverse("lemari:index") + "?tab=didonasikan"), "Menunggu keputusan")
        tawaran.terima()
        tawaran.selesaikan()
        self.assertTrue(WardrobeItem.objects.filter(pk=item.pk).exists())
        response = self.client.get(reverse("lemari:index") + "?tab=didonasikan")
        self.assertContains(response, "Buku cerita")
        self.assertContains(response, "Didonasikan")

    def test_form_barang_punya_ukuran_anak_seperti_kebutuhan_lembaga(self):
        self.login()
        self.assertContains(self.client.get(reverse("lemari:tambah_barang")), ">10 th</option>")

    def test_publishing_listing_keeps_source_item_and_owner(self):
        item = WardrobeItem.objects.create(owner=self.user, name="Jaket hijau", category="atasan", last_used="3–6 bulan lalu")
        self.login()
        response = self.client.post(reverse("lemari:jual") + f"?item={item.pk}", self.valid_listing_data(source_item=str(item.pk)))
        listing = SaleListing.objects.get(title="Kemeja linen untuk dijual")
        self.assertEqual(listing.owner, self.user)
        self.assertEqual(listing.source_item, item)
        self.assertRedirects(response, reverse("lemari:jual_sukses", args=[listing.pk]))

    def test_edit_web_barang_tayang_sinkron_ke_marketplace(self):
        item = WardrobeItem.objects.create(
            owner=self.user,
            name="Jaket hijau",
            category="atasan",
            size="M",
            last_used="3–6 bulan lalu",
            photo=self.photo,
        )
        self.login()
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item.pk), judul="Jaket hijau"))
        listing = SaleListing.objects.get(source_item=item)
        product = listing.product
        old_image = product.image

        edit_data = self.valid_item_data(
            edit_item=str(item.pk),
            nama="Jaket hijau revisi",
            kategori="luaran",
            ukuran="L",
            foto=SimpleUploadedFile("baru.png", b"new-photo", content_type="image/png"),
        )
        response = self.post_multipart(reverse("lemari:tambah_barang"), edit_data)
        self.assertRedirects(response, reverse("lemari:detail_barang", args=[item.pk]))

        product.refresh_from_db()
        listing.refresh_from_db()
        self.assertEqual(product.name, "Jaket hijau revisi")
        self.assertEqual(product.category, "luaran")
        self.assertEqual(product.size, "L")
        self.assertNotEqual(product.image, old_image)
        self.assertTrue(product.image.endswith(".png"))
        self.assertEqual(listing.title, "Jaket hijau revisi")
        self.assertEqual(listing.category, "luaran")
        self.assertEqual(listing.size, "L")

    def test_edit_web_barang_terjual_tidak_ubah_product_terjual(self):
        item = WardrobeItem.objects.create(
            owner=self.user,
            name="Jaket hijau",
            category="atasan",
            size="M",
            last_used="3–6 bulan lalu",
        )
        self.login()
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item.pk), judul="Jaket hijau"))
        product = SaleListing.objects.get(source_item=item).product
        original_state = (product.name, product.category, product.size, product.image)
        product.is_sold = True
        product.save(update_fields=["is_sold"])

        edit_data = self.valid_item_data(
            edit_item=str(item.pk),
            nama="Jaket diubah setelah laku",
            kategori="luaran",
            ukuran="XL",
            foto=SimpleUploadedFile("baru.png", b"new-photo", content_type="image/png"),
        )
        response = self.post_multipart(reverse("lemari:tambah_barang"), edit_data)
        self.assertRedirects(response, reverse("lemari:detail_barang", args=[item.pk]))

        product.refresh_from_db()
        self.assertEqual((product.name, product.category, product.size, product.image), original_state)

    def test_hapus_web_barang_tayang_bersihkan_marketplace_dan_lindungi_pesanan_aktif(self):
        self.login()

        item_tayang = WardrobeItem.objects.create(owner=self.user, name="Kemeja tayang", category="atasan", size="M", last_used="Lupa")
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item_tayang.pk), judul="Kemeja tayang"))
        listing_tayang = SaleListing.objects.get(source_item=item_tayang)
        product_tayang = listing_tayang.product

        response = self.client.post(reverse("lemari:hapus_item", args=[item_tayang.pk]))
        self.assertRedirects(response, reverse("lemari:index"))
        self.assertFalse(WardrobeItem.objects.filter(pk=item_tayang.pk).exists())
        self.assertFalse(SaleListing.objects.filter(pk=listing_tayang.pk).exists())
        self.assertFalse(Product.objects.filter(pk=product_tayang.pk).exists())

        item_dipesan = WardrobeItem.objects.create(owner=self.user, name="Kemeja dipesan", category="atasan", size="M", last_used="Lupa")
        self.client.post(reverse("lemari:jual"), self.valid_listing_data(source_item=str(item_dipesan.pk), judul="Kemeja dipesan"))
        product_dipesan = SaleListing.objects.get(source_item=item_dipesan).product
        order = Order.objects.create(
            buyer=self.other_user,
            seller=self.user,
            recipient="Bob",
            phone="08123456789",
            address="Jl. Margonda",
            city="Depok",
            courier="reguler",
            shipping_cost=15000,
            payment_method="transfer",
            status="dibayar",
        )
        OrderItem.objects.create(
            order=order,
            product=product_dipesan,
            name=product_dipesan.name,
            price=product_dipesan.price,
            image=product_dipesan.image,
        )
        product_dipesan.is_sold = True
        product_dipesan.save(update_fields=["is_sold"])

        response = self.client.post(reverse("lemari:hapus_item", args=[item_dipesan.pk]), follow=True)
        self.assertRedirects(response, reverse("lemari:detail_barang", args=[item_dipesan.pk]))
        self.assertContains(response, "pesanan aktif")
        self.assertTrue(WardrobeItem.objects.filter(pk=item_dipesan.pk).exists())
        self.assertTrue(Product.objects.filter(pk=product_dipesan.pk).exists())

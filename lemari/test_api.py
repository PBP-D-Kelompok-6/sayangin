import tempfile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from main.models import UserProfile

from .models import WardrobeItem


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

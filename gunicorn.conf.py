# Pengaturan gunicorn untuk deployment di PWS.
# Gunicorn membaca file ini otomatis dari folder tempat ia dijalankan (./gunicorn.conf.py),
# jadi tidak perlu mengubah perintah start di PWS.

# Upload foto besar (mis. foto langsung dari HP di Lemari/Marketplace) bisa butuh lebih dari
# 30 detik, batas bawaan gunicorn. Worker yang masih menerima upload saat itu dibunuh gunicorn
# (log PWS: "handle_abort ... SystemExit: 1" saat membaca body request) dan pengguna melihat
# "Internal Server Error". Beri waktu lebih lama untuk upload.
timeout = 120

# Dengan worker "sync", satu upload yang lambat membuat worker itu tidak bisa melayani request lain
# selama upload berlangsung. Worker berbasis thread tetap bisa melayani pengguna lain.
worker_class = "gthread"
threads = 4

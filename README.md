# Distributed Network Monitoring — Tema 13

Aplikasi master–worker untuk memantau konektivitas alamat IPv4 secara terdistribusi. **Wi-Fi/hotspot adalah cara koneksi yang disarankan**: hubungkan master dan semua worker ke jaringan yang sama. Master memilih satu subnet Wi-Fi (mengutamakan interface dengan default route), menemukan worker lewat UDP broadcast dengan fallback TCP sweep, lalu otomatis menjadikan IP setiap worker yang ditemukan sebagai target monitoring.

## Fitur utama

- Discovery worker otomatis memakai UDP `9999`, dengan fallback pemindaian TCP `9998`.
- Target monitoring dibuat otomatis dari semua worker yang ditemukan.
- Worker menjalankan ping ICMP secara paralel menggunakan `ProcessPoolExecutor`.
- Tiga mode eksekusi: sequential, local parallel, dan distributed.
- Pembagian tugas statis dan load balancing dinamis.
- Simulasi fault tolerance dengan retry otomatis ke master lokal.
- Pengukuran waktu, throughput, speedup, efficiency, recovery time, serta CPU/RAM proses dan child process melalui `psutil`.
- Hasil pengujian disimpan otomatis ke direktori `hasil/`.

## Struktur proyek

```text
.
├── master.py            # Menemukan semua worker, menjalankan suite pengujian, menyimpan hasil
├── worker.py            # Menjawab discovery dan mengeksekusi tugas ping dari master
├── process_metrics.py   # Sampling CPU/RAM proses beserta child process
├── requirements.txt     # Dependensi Python (psutil)
├── hasil/               # Catatan hasil pengujian (hasil_monitoring.txt, 1_..., 2_..., dst.)
└── README.md
```

## Prasyarat

- Python 3.8 atau lebih baru pada master dan semua worker.
- `psutil` pada semua node (lihat `requirements.txt`).
- Perintah `ping` yang tersedia di PATH. Di Linux biasanya berasal dari paket `iputils`; di Windows sudah tersedia.
- Master dan worker berada pada subnet yang sama, dan komunikasi antarperangkat tidak diblokir client/AP isolation.
- Port worker terbuka: TCP `9998` untuk info/tugas dan UDP `9999` untuk discovery.

## Menjalankan

### 1. Pasang dependensi

Jalankan di direktori proyek pada setiap node. Virtual environment menghindari pemasangan paket ke Python sistem:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Di Windows, aktifkan venv dengan `.venv\Scripts\activate`. Di Termux, jalankan `pkg install python` terlebih dahulu jika Python belum tersedia, lalu aktifkan kembali `.venv` setiap membuka sesi terminal baru.

### 2. Jalankan worker

Di setiap perangkat worker:

```sh
python worker.py
```

Worker menampilkan hostname, jumlah core, port TCP/UDP, dan penanda protokol `tema13-network-monitor-worker-v1`. Master hanya mendaftarkan worker yang menjawab protokol tersebut, jadi pastikan semua node memakai versi `worker.py` terbaru.

### 3. Jalankan master

Di perangkat master:

```sh
python master.py
```

Master akan:

1. Mencari worker pada subnet Wi-Fi/hotspot aktif.
2. Memasukkan semua worker jaringan yang ditemukan dan master lokal sebagai node pemroses.
3. Meminta jumlah probe per IP dan timeout sekali saja.
4. Menjalankan suite pengujian lengkap dan menyimpan hasilnya. Jika discovery gagal, program meminta IP worker untuk ditambahkan; IP hanya diterima jika merespons protokol worker Tema 13 yang valid.

### 4. Pilihan mode

| Perintah | Keterangan |
| --- | --- |
| `python master.py` | Menjalankan seluruh suite pengujian satu kali. |
| `python master.py --10` | Menjalankan suite yang sama sebanyak 10 kali dengan konfigurasi yang sama, lalu menampilkan rata-rata tiap skenario. |
| `python master.py --evaluasi` | Memilih satu skenario pengujian secara terpisah. |

Suite lengkap pada mode normal berisi:

1. Sequential baseline.
2. Local parallel pada master.
3. Distributed dengan pembagian statis.
4. Perbandingan load balancing statis vs dinamis.
5. Fault tolerance dan retry lokal.
6. Scalability dengan 1, 2, 4, 6, dan 9 worker jaringan jika jumlah worker tersedia. Semua worker yang terdeteksi tetap digunakan pada pengujian lain dan konfigurasi scalability yang dapat dijalankan.

Mode `--evaluasi` menyediakan menu:

1. Pemantauan jaringan (semua worker).
2. Sequential baseline.
3. Local parallel.
4. Distributed dengan jumlah node yang dipilih.
5. Perbandingan load balancing statis vs dinamis.
6. Fault tolerance.
7. Scalability.

Pada scalability, master lokal ikut sebagai node pemroses. Skenario yang jumlah worker jaringannya tidak tersedia akan dilewati. Untuk menjalankan seluruh variasi dibutuhkan 1 master dan 9 worker jaringan.

Pada akhir `--10`, program menghitung rata-rata per skenario dari pengulangan yang berhasil, mencakup waktu, throughput, speedup, efficiency, RTT, packet loss, CPU/RAM, dan recovery time jika metrik tersebut tersedia. Rata-rata juga ditulis pada file hasil yang sama.

## Cara kerja program

1. **Worker menunggu master.** `worker.py` membuka TCP `9998` untuk permintaan info dan task, serta UDP `9999` untuk menjawab discovery. Worker menampilkan notifikasi saat menerima discovery master dan setelah setiap task/batch selesai.
2. **Master memilih jaringan Wi-Fi.** Master memilih satu subnet Wi-Fi yang terdeteksi, mengirim UDP broadcast, lalu memakai TCP sweep pada subnet yang sama sebagai fallback. Hanya host yang menjawab protokol worker Tema 13 yang didaftarkan.
3. **Target dibuat otomatis.** Semua IP worker yang ditemukan menjadi target monitoring. Pilihan node pemroses terpisah dari target: operator dapat memilih node yang menjalankan komputasi, tetapi semua IP worker yang ditemukan tetap dipantau.
4. **Setiap target diprobe.** Worker menjalankan ping ICMP sebanyak jumlah probe yang dipilih (1–20). Hasil per IP memuat status UP/DOWN, RTT, dan packet loss. RTT dibaca dari keluaran `ping`; nilai `time<1ms` dicatat sebagai estimasi setengah batas tersebut.
5. **Task diproses dan hasil digabung.** Master membagi daftar target ke node pemroses. Tiap node menjalankan target secara multiprocessing, kemudian mengirim hasil kembali melalui TCP. Untuk perbandingan load balancing, probe dipecah menjadi beberapa task independen per IP agar antrean lebih besar daripada jumlah node; mode dinamis memberi batch berikutnya ke node yang lebih dulu selesai.
6. **Metrik dan hasil disimpan.** Program mengukur waktu, throughput, speedup/efficiency jika ada baseline, recovery time, serta sampel CPU/RAM proses dan child process menggunakan `psutil`. Master menulis konfigurasi, hasil per target, metrik, dan analisis ke `hasil/hasil_monitoring.txt`.

## Format hasil

- Setiap run membuat file baru. Jika `hasil_monitoring.txt` sudah ada, master memakai awalan nomor: `1_hasil_monitoring.txt`, `2_hasil_monitoring.txt`, dan seterusnya.
- File berisi konfigurasi run (probe, timeout, target, worker ditemukan, node terpilih), hasil per skenario, metrik per node, serta analisis otomatis.
- Setiap baris hasil memuat IP, status, RTT rata-rata/min/max, packet loss, dan jumlah paket diterima/terkirim.
- Baris `[pemulihan]` mencatat waktu retry lokal saat fault tolerance diuji.
- Direktori `hasil/` pada repo ini sudah berisi contoh catatan pengujian sebelumnya; file baru akan ditambahkan dengan nomor berikutnya.

## Membuka port firewall pada worker

Jalankan perintah pada komputer **worker**. TCP `9998` dipakai master untuk meminta info dan mengirim tugas; UDP `9999` dipakai untuk discovery. Perintah firewall biasanya perlu dijalankan dengan hak administrator/root.

### Linux (UFW, misalnya Ubuntu/Debian)

```sh
sudo apt update
sudo apt install ufw
sudo ufw allow 9998/tcp
sudo ufw allow 9999/udp
sudo ufw status
```

Untuk distro berbasis Fedora/RHEL, gunakan `firewalld` pada bagian berikutnya, atau pasang UFW jika repositori distro menyediakan paketnya.

### Arch Linux (UFW)

```sh
sudo pacman -S ufw
sudo systemctl enable --now ufw.service
sudo ufw allow 9998/tcp
sudo ufw allow 9999/udp
sudo ufw status verbose
```

Jika UFW baru saja diaktifkan, pastikan rule dibuat sesuai jaringan yang dipercaya dan jangan mengaktifkan pengelola firewall lain bersamaan tanpa memahami konflik aturannya. Rujukan: [ArchWiki UFW](https://wiki.archlinux.org/title/Uncomplicated_Firewall).

### Linux (firewalld, misalnya Fedora/RHEL)

```sh
sudo firewall-cmd --permanent --add-port=9998/tcp
sudo firewall-cmd --permanent --add-port=9999/udp
sudo firewall-cmd --reload
sudo firewall-cmd --list-ports
```

### Termux (Android)

Termux tidak menyediakan perintah firewall yang setara dengan UFW; Android umumnya tidak mengizinkan aplikasi biasa mengubah aturan firewall. Tidak ada command `ufw` yang perlu dijalankan. Jika Android menjadi hotspot, jalankan worker di Android dan hubungkan perangkat lain sebagai klien Wi-Fi ke hotspot tersebut. Pastikan hotspot/router tidak mengaktifkan client/AP isolation. Root diperlukan untuk mengubah aturan firewall tingkat sistem secara manual.

Periksa alamat interface dan rute di Termux:

```sh
ip -4 addr
ip route
```

Lakukan hal yang sama di master, lalu pastikan kedua perangkat berada pada subnet yang sama.

### Windows (PowerShell sebagai Administrator)

```powershell
New-NetFirewallRule -DisplayName "Tema13 Worker TCP 9998" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9998 -Profile Private,Domain
New-NetFirewallRule -DisplayName "Tema13 Worker UDP 9999" -Direction Inbound -Action Allow -Protocol UDP -LocalPort 9999 -Profile Private,Domain
Get-NetFirewallRule -DisplayName "Tema13 Worker *"
```

Gunakan profil `Private` untuk jaringan lab/rumah yang dipercaya. Jika jaringan berprofil Public, ubah `-Profile Private,Domain` menjadi `-Profile Any` hanya bila memang diperlukan dan diizinkan kebijakan jaringan. Master tidak perlu membuka port inbound untuk komunikasi task karena master membuat koneksi keluar ke worker.

## Troubleshooting

### Worker tidak ditemukan otomatis

1. Pastikan semua node berada di Wi-Fi/hotspot yang sama dan client/AP isolation nonaktif.
2. Pastikan `worker.py` versi terbaru berjalan. Banner worker harus menampilkan `Protokol discovery: tema13-network-monitor-worker-v1`.
3. Hentikan worker lama dengan `Ctrl+C`, lalu jalankan ulang.
4. Periksa konektivitas TCP dari master (ganti IP dengan alamat worker):

   ```sh
   nc -vz 192.168.43.1 9998
   ```

   Jika `nc` belum terpasang di Arch, jalankan `sudo pacman -S openbsd-netcat`.
5. Jika TCP berhasil tetapi discovery otomatis tetap gagal, ketik `add <IP-worker>` pada prompt node master.

### Worker Termux tidak terdeteksi

Salin `worker.py` terbaru ke perangkat Android, jalankan ulang, lalu pastikan alamat IPv4 Android yang dipakai pada `add <IP>` sesuai keluaran `ip -4 addr` di Termux. `192.168.43.1` hanyalah contoh.

### Semua target DOWN

Ping ICMP dapat diblokir firewall atau kebijakan jaringan. Pastikan target merespons ping dari worker, dan jangan menyimpulkan perangkat mati hanya dari status DOWN bila ICMP memang diblokir.

### Hanya pengujian sequential/local yang tersedia

Mode `--evaluasi` tetap dapat menjalankan sequential dan local parallel tanpa worker jaringan. Fault tolerance dan scalability memerlukan setidaknya satu worker jaringan terpilih; skenario lain akan dilewati bila jumlah worker tidak mencukupi.

## Interpretasi dan batasan

- `UP` berarti satu atau lebih probe ICMP menerima balasan; `DOWN` berarti semua probe gagal/timeout. Ping yang diblokir firewall juga dapat tampak `DOWN`.
- Discovery hanya memindai satu subnet Wi-Fi/hotspot agar tidak membuang waktu pada interface lain. TCP sweep dibatasi 4096 alamat di sekitar IP master.
- Setiap worker memakai `ProcessPoolExecutor` untuk memproses target secara paralel. Static membagi daftar target merata; dynamic memberikan batch berikutnya ke node yang lebih dulu selesai.
- Jika worker gagal pada simulasi fault tolerance, task-nya dimasukkan kembali dengan retry pada master lokal dan waktu pemulihannya dicatat.
- Pengukuran utilization disampling selama task dan dinormalisasi terhadap total core/RAM perangkat. `psutil` diperlukan pada semua node agar metrik ini tersedia.
- Hasil benchmark dapat bervariasi antar-run karena kondisi jaringan, beban perangkat, dan latensi Wi-Fi. Dokumentasikan topologi, konfigurasi node/jaringan, hasil percobaan terkontrol, dan analisis tiap metrik dalam laporan.

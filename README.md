# OKX Spot Altcoin Bot — LIVE (1H)

Bot trading **spot** otomatis untuk OKX. Fokusnya **altcoin**: beli saat momentum di candle 1H, dan berusaha jual di dekat puncak. Setiap sinyal dikonfirmasi dengan **USDT.D** dan **BTC.D**.

> ⚠️ **Paket ini hanya mode LIVE = UANG ASLI.** Tidak ada mode paper atau demo. Setiap BUY/SELL adalah order sungguhan di akun OKX Anda. Trading crypto berisiko tinggi, dan tidak ada strategi yang menjamin profit. Pakai hanya dana yang siap hilang.

---

## 1. Instalasi

Butuh **Python 3.11 atau lebih baru** (centang *Add Python to PATH* saat instalasi).

Ekstrak zip, buka terminal di folder hasil ekstrak, lalu jalankan:

```powershell
pip install -r requirements.txt
```

## 2. API key OKX → file `.env`

1. Login ke OKX (akun **live**, bukan Demo Trading), lalu buka **Profile → API → Create API key**.
2. Pilih permission **Read + Trade** saja. **JANGAN centang Withdraw.**
3. Isi **IP whitelist** dengan IP publik PC/VPS yang menjalankan bot. Key dengan izin trade tanpa IP akan kedaluwarsa setelah 14 hari tidak dipakai.
4. Buka file **`.env`** dengan Notepad, lalu isi:

```
OKX_API_KEY=xxxxxxxx
OKX_API_SECRET=xxxxxxxx
OKX_API_PASSPHRASE=xxxxxxxx

TELEGRAM_BOT_TOKEN=        (opsional)
TELEGRAM_CHAT_ID=          (opsional)
```

- Isi setelah tanda `=` tanpa spasi dan tanpa tanda kutip.
- Telegram bersifat **opsional**. Jika token dan chat id diisi, notifikasi BUY / TP1 / SELL otomatis terkirim. Jika dikosongkan, bot tetap jalan normal tanpa notifikasi.
  - Token didapat dari **@BotFather**. Chat id didapat dari **@userinfobot** (untuk grup, id-nya diawali `-100`).
  - Kirim pesan apa saja ke bot Telegram Anda sekali, supaya bot boleh mengirim pesan ke Anda.
- **File `.env` berisi rahasia.** Jangan dikirim, di-upload, atau di-screenshot.

## 3. Atur `config.yaml`

Yang paling penting:

| Setting | Default | Arti |
|---|---|---|
| `capital.max_usdt` | `250` | Modal yang boleh dipakai bot. USDT lain di akun tidak disentuh. `0` = pakai semua saldo USDT bebas |
| `okx.hostname` | `www.okx.com` | Akun dari app.okx.com (US/AU) → `us.okx.com`; my.okx.com (EU) → `eea.okx.com` |
| `execution.order_type` | `market` | `market` langsung terisi; `limit` dipasang 0.15% di bawah harga sinyal dan batal otomatis setelah 20 menit |
| `risk.*` | lihat bagian 8 | Risiko per trade, jumlah posisi maksimum, stop loss, dll. |

Saldo USDT harus berada di **Trading account** OKX, bukan di Funding account.

## 4. WAJIB: cek akun sebelum menjalankan bot

```powershell
python main.py check
```

Perintah ini **hanya membaca** (tidak ada order). Yang dicek: API key, jam PC, izin key (Withdraw harus tidak aktif), IP whitelist, mode akun, pinjaman otomatis, saldo, fee akun, dan koin yang bisa ditradingkan. Perbaiki semua **FAIL** sebelum lanjut.

Setelah itu, uji order sungguhan sekali:

```powershell
python main.py check --roundtrip
```

Uji ini membeli ~10 USDT DOGE lalu langsung menjualnya, kemudian memasang limit order jauh di bawah harga dan membatalkannya. Kode yang dipakai sama persis dengan kode bot. Anda harus mengetik `TEST` untuk konfirmasi, dan biayanya hanya fee ~0.02 USDT.

## 5. Menjalankan bot 24/7

Klik dua kali **`start_bot.bat`**.

| Kapan | Apa yang dilakukan bot |
|---|---|
| Setiap candle 1H tutup (+20 detik) | Ambil USDT.D/BTC.D → scan ~30 altcoin → **BUY otomatis** jika ada sinyal → kelola exit sinyal puncak |
| Setiap 60 detik | Cek stop loss / TP1 / trailing → **SELL otomatis** · cek limit order · proses tombol dashboard |
| Setiap 15 menit (jika ada posisi) | Tabel posisi di terminal: PnL USDT dan %, R, berapa rugi jika kena SL |
| Terus-menerus | Dashboard di **http://127.0.0.1:8787** |

Agar bot benar-benar jalan 24/7:
- `start_bot.bat` otomatis **restart** jika bot berhenti.
- Supaya bot ikut jalan saat Windows login, jalankan sekali: `powershell -ExecutionPolicy Bypass -File install_autostart.ps1`. Untuk menghapusnya, tambahkan `-Remove`.
- Matikan sleep: *Settings → System → Power → Sleep: Never*.
- Paling ideal: pakai **VPS** yang menyala 24 jam (IP-nya juga stabil untuk whitelist).

### Bot Futures di VPS Linux (systemd), otomatis penuh

Cukup jalankan sekali dari folder bot di VPS. Sebelumnya, hentikan dulu bot yang sedang jalan manual, karena lock hanya mengizinkan satu instance:

```bash
pkill -f "main.py futures-run"; sleep 5
bash deploy/install_systemd.sh
```

Hasilnya:
- Bot jalan otomatis saat VPS boot.
- Bot restart sendiri 30 detik setelah crash atau dimatikan OOM.
- Bot tidak ikut mati saat SSH/Termius putus.
- `SIGTERM` (stop/restart) ditunggu sampai titik aman, jadi tidak pernah berhenti di tengah order.
- Telegram mengirim pesan saat bot berhenti atau mati tidak normal.
- Watchdog (`deploy/watchdog.py`) jalan tiap 2 menit dan memberi alert jika:
  - loop macet lebih dari 5 menit,
  - tidak ada analisa 1H lebih dari 75 menit,
  - OKX tidak terjangkau lebih dari 10 menit, atau
  - error terus berulang.

  Watchdog hanya membaca, tidak pernah membuat order.
- Menjalankan `main.py futures-run` kedua kali akan ditolak. Ini mencegah dua bot mengelola posisi yang sama.

| Perintah | Fungsi |
|---|---|
| `sudo systemctl status okx-futures` | status |
| `journalctl -u okx-futures -f` | log live (Ctrl+C keluar, bot tetap jalan) |
| `git pull && sudo systemctl restart okx-futures` | update kode |
| `sudo systemctl stop okx-futures` | hentikan (SL/TP tetap aktif di server OKX) |

### Bot Futures: exit E2 dan slot "hari sepi"

- **Exit E2** (`futures.risk`):
  - `tp1_fraction: 0.3`: hanya 30% posisi ditutup di TP1.
  - `sl_protect_to_r: 0.15`: SL dinaikkan ke +0.15R begitu candle 1H tutup di +0.6R.
- **Slot hari sepi** (`futures.drought`, kode di `bot/futures_drought.py`):
  - Kalau sampai 14:00 WIB belum ada posisi yang dibuka hari itu, bot boleh membuka 1 trade "hampir lolos" berukuran 0.5x.
  - "Hampir lolos" artinya sinyal dari aturan yang sama dengan satu syarat dilonggarkan: RSI(2) 15/85, regime dominance 0, atau tanpa EMA200.
  - Syarat searah BTC 1H+4H **tidak pernah** dilonggarkan, karena trade melawan arah BTC rugi di riset.
  - Slot ini terpisah dari 2 slot normal, jadi maksimal ada 2 posisi normal ditambah 1 posisi hari sepi.
  - Di Telegram, trade ini diberi label `SLOT HARI SEPI`. Di riwayat trade, trigger-nya diawali `near:`.
  - **Mematikan:** set `futures.drought.enabled: false` lalu `sudo systemctl restart okx-futures`. Posisi hari sepi yang masih terbuka tetap dikelola sampai selesai.
- **Hasil riset** pada snapshot data 2026, termasuk fee dan slippage:

  | Data uji Agustus–Desember | Sebelum | E2 + slot hari sepi |
  |---|---|---|
  | Hari yang ada trade | 72% | 89% |
  | Winrate | 54% | 60% |
  | PnL | +56 USDT | +80 USDT |
  | PF | 1.24 | 1.29 |

  Di data pemilihan (Januari–Agustus), PnL naik dari +109 ke +178 USDT dan drawdown turun dari -31% ke -19%.

Posisi tersimpan di `data/state_live.db`. Jika bot restart, posisi lama dilanjutkan, dan saldo dicocokkan dengan akun OKX. Jika koin sudah Anda jual manual di OKX, posisi itu otomatis dihapus dari catatan bot.

### Internet putus

Bot mengulang request otomatis. Terminal hanya menampilkan `✖ Koneksi ke OKX terputus`, lalu `✔ pulih setelah X dtk`.
- Analisa jam yang gagal diulang otomatis.
- Data candle yang belum lengkap tidak dipakai.
- Setelah tersambung, semua posisi langsung dicek ulang.
- Jika harga sudah melewati SL selama offline, posisi dijual di harga saat itu, dengan catatan "lewat SL".

## 6. Dashboard (http://127.0.0.1:8787)

- **Bagian atas:** equity, PnL posisi terbuka, PnL hari ini dan total, win rate, cash, kurva equity, regime dominance.
- **Kartu per posisi:**
  - PnL besar (USDT, %, R).
  - Bar harga SL → entry → harga sekarang → TP1.
  - Berapa rugi jika kena SL dan untung di TP1.
- **Tombol Close:** menjual posisi di harga market (order sungguhan).
- **Riwayat trade** dan hasil scan terakhir.
- **Pause entry:** tidak ada pembelian baru, tapi posisi yang sudah ada tetap dikelola sampai exit.
- **Scan sekarang:** menjalankan analisa saat itu juga.

Untuk membuka dashboard dari HP di WiFi yang sama, set `dashboard.host: 0.0.0.0` **dan** isi `dashboard.password`.

## 7. Perintah lain

| Perintah | Fungsi |
|---|---|
| `python main.py check [--roundtrip]` | Cek kesiapan akun OKX |
| `python main.py status` | Posisi terbuka dan riwayat trade di terminal |
| `python main.py dashboard` | Dashboard saja, tanpa trading |
| `python main.py scan` | Analisa sekali di terminal, tanpa order |
| `python main.py backtest --days 240` | Uji strategi di data historis, tanpa order |

**Menghentikan bot:** tutup jendela `start_bot.bat`. Posisi tetap ada di akun OKX dan **tidak lagi dijaga stop loss** sampai bot dijalankan lagi. Jika ingin berhenti total, klik **Pause entry**, tunggu semua posisi selesai (atau klik Close), baru tutup bot.

---

## 8. Cara kerja strategi

### Filter dominance (USDT.D & BTC.D)

Data diambil per jam dari TradingView. Tren masing-masing ditentukan dari EMA12 vs EMA48.

| | BTC.D turun | BTC.D flat | BTC.D naik |
|---|---|---|---|
| **USDT.D turun** | ALTSEASON **+3** | RISK_ON **+2** | BTC_LED **+1** |
| **USDT.D flat** | ALT_ROTATE **+1** | NEUTRAL **0** | BTC_DOMINANT **−1** |
| **USDT.D naik** | RISK_OFF **−2** | RISK_OFF **−2** | ALT_BLEED **−4 (blok entry)** |

Jika USDT.D naik tajam (> 0.6% dalam 3 jam), entry juga diblok. Tanpa data dominance, bot tidak membuka posisi baru.

### Syarat entry BUY (dicek setiap candle 1H tutup)

- Regime dominance ≥ +1.
- Ada trigger momentum: MACD histogram cross ke atas 0, atau breakout high 20 bar. Trigger harus didukung volume > 1.2x rata-rata.
- Searah tren: close > EMA50, EMA20 > EMA50, dan tren 4H naik.
- Belum overextended: RSI < 72 dan jarak dari EMA20 < 2.2 ATR.
- BTC tidak sedang crash.
- Skor sinyal ≥ minimum. Jika kandidat lebih banyak dari slot, yang dipilih skor tertinggi.

Bot hanya membeli **altcoin crypto**:
- Saham tokenized (XNVDA, XQQQ, dst.), emas tokenized, stablecoin, dan BTC selalu diblokir.
- Pemblokiran berlaku di universe, saat scan, dan sekali lagi tepat sebelum order dikirim.

### Exit

- **Stop loss awal:** entry − 2 ATR (maksimal 8%).
- **TP1 di 1.5R:** jual 50%, lalu stop pindah ke impas.
- **Trailing stop:** highest close − 3 ATR. Jika muncul sinyal puncak, trailing dirapatkan ke 1.2 ATR.
- **Skor puncak ≥ 4:** jual semua. Skor ini dihitung dari:
  - RSI turun dari > 75
  - bearish divergence
  - rejection di upper Bollinger Band
  - volume climax
  - MACD melemah
  - sinyal dominance
- **Time stop:** keluar setelah 72 jam tanpa progres.

### Manajemen risiko (modal 250 USDT)

- Risiko per trade **1%** (2.5 USDT) jika kena SL.
- Nilai posisi maksimal **20%** (50 USDT) per koin, dan maksimal **4 posisi** terbuka.
- Batas rugi harian **4%**: jika tercapai, tidak ada entry baru hari itu.
- Cooldown 6 jam sebelum masuk lagi ke koin yang sama.
- Sizing memakai maksimal 94% cash, karena OKX mengunci ~5% tambahan saat market buy.

---

## 9. Hasil backtest dan ekspektasi yang realistis

Backtest ±8 bulan pada 30 altcoin top-volume, dengan fee 0.1% dan slippage 0.05% per sisi:

| | Dominance ON | Dominance OFF | BTC buy & hold |
|---|---|---|---|
| Return | **+19.9%** | −10.5% | −15.2% |
| Profit factor | 1.20 | 0.94 | – |
| Max drawdown | −12.3% | −26.6% | – |
| Win rate | 36.6% | 35.8% | – |

Cara membaca angka ini:
- **Win rate ~37% itu normal.** Profit datang dari sedikit trade yang naik jauh, jadi bersiaplah menghadapi **5–8 kali rugi beruntun**.
- **Edge-nya tipis.** Perbedaan fee, slippage, atau sumber data bisa menghapusnya. Strategi yang sama yang diuji di data candle perpetual (harga hampir identik, volume berbeda) hasilnya negatif.
- **Ada survivorship bias.** Backtest memakai daftar koin top-volume *hari ini*, sehingga hasil live hampir pasti lebih buruk dari backtest.

## 10. Keterbatasan penting

- **Stop loss TIDAK dipasang sebagai order di OKX.** SL, TP, dan trailing dijalankan oleh bot ini, yang mengecek harga setiap 60 detik lalu mengirim market sell. Akibatnya:
  - Jika PC mati, tidur, atau internet putus, posisi **tidak terlindungi** sampai bot jalan lagi.
  - Saat harga gap turun tajam, harga jual bisa lebih buruk dari harga stop.
- **Feed TradingView tidak resmi.** Jika gagal, bot memakai cache lalu snapshot CoinGecko. Jika data dominance tidak ada sama sekali, bot tidak membuka posisi baru.
- **Fee di config** (taker 0.10%, maker 0.08%) adalah tier dasar OKX. `python main.py check` menampilkan fee akun Anda yang sebenarnya.

## 11. Detail eksekusi (diverifikasi terhadap dokumentasi OKX API v5)

- **Endpoint order:** `POST /api/v5/trade/order` dengan `tdMode=cash` (spot, tanpa pinjaman).
  - Market buy memakai `tgtCcy=quote_ccy`, sehingga `sz` = jumlah USDT.
  - Sell dan limit memakai `sz` = jumlah koin.
- **`clOrdId` unik per order.** Jika respons hilang setelah order terkirim, bot mencari order itu lagi lewat `clOrdId`. Tidak ada order ganda, dan tidak ada koin yang terbeli tanpa tercatat.
- **Hasil eksekusi** dibaca dari `accFillSz`, `avgPx`, `fee`, `feeCcy` (fee negatif = biaya). Hasilnya tetap benar walau OKX mengecilkan order.
- **Saldo** dibaca dari `availBal`.
- **Jam** disinkronkan otomatis dengan server OKX.
- **Order di bawah minimum** OKX ditolak sebelum dikirim.

## 12. Struktur

```
main.py                CLI (run / check / status / dashboard / scan / backtest)
start_bot.bat          launcher 24/7 dengan auto-restart
install_autostart.ps1  jalan otomatis saat login Windows
config.yaml            semua parameter
.env                   API key OKX + Telegram (RAHASIA)
bot/live.py            loop bot
bot/exchange.py        data pasar OKX + eksekusi order live
bot/strategy.py        skor entry & skor puncak
bot/risk.py            sizing, SL, TP, trailing, time stop
bot/dominance.py       regime pasar dari USDT.D / BTC.D (tvfeed.py = client TradingView)
bot/check.py           pemeriksaan akun OKX
bot/dashboard.py       dashboard web (+ dashboard.html)
bot/backtest.py        backtest
bot/state.py           SQLite (posisi, trade, equity)
data/  logs/           dibuat otomatis saat bot jalan
```

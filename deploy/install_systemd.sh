#!/usr/bin/env bash
# Pasang bot Futures sebagai service systemd di VPS Linux (Ubuntu):
#   - otomatis jalan saat VPS boot, otomatis restart 30 dtk setelah crash / dimatikan OOM
#   - tidak mati saat SSH/Termius putus
#   - alert Telegram saat bot mati + watchdog tiap 2 menit (loop macet / analisa berhenti / OKX down)
#
# Jalankan dari folder bot:   bash deploy/install_systemd.sh
# Setelah itu JANGAN jalankan bot manual lagi (python main.py futures-run) -> akan ditolak oleh lock.
set -euo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(id -un)"
PY="$BOT_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
echo "Folder bot : $BOT_DIR"
echo "User       : $USER_NAME"
echo "Python     : $PY"
"$PY" -c "import ccxt, pandas, yaml, dotenv" || { echo "Library belum lengkap: $PY -m pip install -r requirements.txt"; exit 1; }
if pgrep -f "main.py futures-run" >/dev/null && ! systemctl is-active --quiet okx-futures 2>/dev/null; then
  echo "Bot Futures masih jalan manual (PID: $(pgrep -f 'main.py futures-run' | xargs))."
  echo "Hentikan dulu:  pkill -f 'main.py futures-run'   (SL/TP tetap aktif di server OKX), lalu jalankan skrip ini lagi."
  exit 1
fi

sudo tee /etc/systemd/system/okx-futures.service >/dev/null <<EOF
[Unit]
Description=OKX Futures bot (LIVE)
Wants=network-online.target time-sync.target
After=network-online.target time-sync.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$BOT_DIR
Environment=PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
ExecStart=$PY main.py futures-run --yes
ExecStopPost=$PY $BOT_DIR/deploy/watchdog.py --exit
Restart=always
RestartSec=30
# 75 = bot lain sudah memegang lock -> jangan restart terus-menerus
RestartPreventExitStatus=75
# Bot menangani SIGTERM: berhenti di titik aman (tidak di tengah order). Analisa bisa ~1-2 menit.
TimeoutStopSec=180
StandardInput=null

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/okx-futures-watchdog.service >/dev/null <<EOF
[Unit]
Description=OKX Futures bot watchdog (read-only)

[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$BOT_DIR
ExecStart=$PY $BOT_DIR/deploy/watchdog.py
EOF

sudo tee /etc/systemd/system/okx-futures-watchdog.timer >/dev/null <<EOF
[Unit]
Description=Cek bot OKX Futures tiap 2 menit

[Timer]
OnBootSec=5min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now okx-futures.service okx-futures-watchdog.timer
sleep 3
systemctl --no-pager --lines=5 status okx-futures.service || true
echo
echo "Selesai. Perintah berguna:"
echo "  sudo systemctl status okx-futures        # status"
echo "  journalctl -u okx-futures -f              # log live (Ctrl+C untuk keluar, bot tetap jalan)"
echo "  tail -f $BOT_DIR/logs/futures-run.log     # log detail bot"
echo "  sudo systemctl restart okx-futures        # restart (mis. setelah git pull)"
echo "  sudo systemctl stop okx-futures           # hentikan (SL/TP tetap aktif di server OKX)"

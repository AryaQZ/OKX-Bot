@echo off
REM ==================================================================
REM  Menjalankan bot FUTURES LIVE (LONG & SHORT, ISOLATED 2x) 24/7
REM  Terpisah dari bot Spot (DB: state_futures.db, Dashboard: :8788).
REM  WAJIB jalankan "python main.py futures-check" dulu sebelum memakai ini.
REM  Tutup jendela ini (atau Ctrl+C lalu Y) untuk menghentikan bot.
REM ==================================================================
title OKX Altcoin Bot - FUTURES LIVE (Long/Short)
cd /d "%~dp0"

:loop
echo [%date% %time%] Futures Bot start...
python main.py futures-run --yes
echo [%date% %time%] Futures Bot berhenti (kode %errorlevel%). Restart dalam 20 detik... tekan Ctrl+C untuk batal.
timeout /t 20 >nul
goto loop

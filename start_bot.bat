@echo off
REM ==================================================================
REM  Menjalankan bot LIVE (UANG ASLI) 24/7 dengan auto-restart jika proses berhenti.
REM  Jalankan "python main.py check" dulu sebelum pertama kali memakai file ini.
REM  Dashboard: http://127.0.0.1:8787
REM  Tutup jendela ini (atau Ctrl+C lalu Y) untuk menghentikan bot.
REM ==================================================================
title OKX Altcoin Bot - LIVE
cd /d "%~dp0"

:loop
echo [%date% %time%] Bot start...
python main.py run --yes
echo [%date% %time%] Bot berhenti (kode %errorlevel%). Restart dalam 20 detik... tekan Ctrl+C untuk batal.
timeout /t 20 >nul
goto loop

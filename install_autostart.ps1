# ==================================================================
#  Daftarkan bot agar otomatis jalan setiap kali Anda login ke Windows.
#  Jalankan sekali:   powershell -ExecutionPolicy Bypass -File install_autostart.ps1
#  Hapus lagi:        powershell -ExecutionPolicy Bypass -File install_autostart.ps1 -Remove
# ==================================================================
param([switch]$Remove)

$TaskName = "OKX Altcoin Bot"
$Bat = Join-Path $PSScriptRoot "start_bot.bat"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Autostart '$TaskName' dihapus."
    return
}

$action   = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Bat`"" -WorkingDirectory $PSScriptRoot
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -StartWhenAvailable
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Autostart terdaftar: bot akan berjalan otomatis setiap login Windows."
Write-Host "Cek di Task Scheduler > '$TaskName'. Dashboard: http://127.0.0.1:8787"

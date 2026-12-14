# Сборка автономного ContextSearch.exe (Windows).
# Запуск: powershell -ExecutionPolicy Bypass -File build_exe.ps1

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

Write-Host "Проверка PyInstaller..."
python -m PyInstaller --version | Out-Null

Write-Host "Сборка ContextSearch.exe..."
python -m PyInstaller --noconfirm --clean --onefile --windowed --name ContextSearch context_search_gui.py

$exe = Join-Path $PSScriptRoot "dist\ContextSearch.exe"
if (-not (Test-Path -LiteralPath $exe)) {
    throw "Сборка не удалась: $exe не найден."
}

Write-Host ""
Write-Host "Готово: $exe"

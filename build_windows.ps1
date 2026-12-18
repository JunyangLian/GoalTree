# Build the portable PauperAgent Windows package (PyInstaller onedir).
# Usage: powershell -ExecutionPolicy Bypass -File build_windows.ps1 [-Install]
param(
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PYTHONUTF8 = '1'

if ($Install) {
    python -m pip install --upgrade pyinstaller pywebview
}
python -m PyInstaller --version | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'PyInstaller is missing. Re-run with -Install or install it with: python -m pip install pyinstaller'
}
python -c "import webview" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw 'pywebview is missing. Re-run with -Install or install it with: python -m pip install pywebview'
}

if (Test-Path 'build\PauperAgent') { Remove-Item 'build\PauperAgent' -Recurse -Force }
if (Test-Path 'dist\PauperAgent') { Remove-Item 'dist\PauperAgent' -Recurse -Force }

python -m PyInstaller --clean --noconfirm PauperAgent.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed' }

$exe = Join-Path $PSScriptRoot 'dist\PauperAgent\PauperAgent.exe'
if (-not (Test-Path $exe)) { throw "Missing built executable: $exe" }

$zip = Join-Path $PSScriptRoot 'dist\PauperAgent-windows-x64.zip'
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path (Join-Path $PSScriptRoot 'dist\PauperAgent\*') -DestinationPath $zip -CompressionLevel Optimal
if (-not (Test-Path $zip)) { throw 'ZIP creation failed' }

Write-Output ("EXE: " + $exe)
Write-Output ("ZIP: " + $zip)

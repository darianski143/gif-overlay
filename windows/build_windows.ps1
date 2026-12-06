# Construiește dist\GifOverlay.exe: un singur fișier care merge pe orice Windows 10/11,
# fără Python sau alte dependențe instalate.
# Cerințe pentru build: Python 3.10+ în PATH.
# Folosire (din PowerShell, în folderul windows):  .\build_windows.ps1

# Erorile se verifică prin $LASTEXITCODE: în Windows PowerShell 5.1, „Stop” ar opri scriptul
# și la mesajele normale pe care pip/PyInstaller le scriu pe stderr.
Set-Location $PSScriptRoot

if (-not (Test-Path .venv)) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Nu pot crea mediul Python (.venv). E instalat Python 3.10+?" }
}
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
& $py -m pip install --disable-pip-version-check -q -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install a eșuat" }

# iconița aplicației
@'
from PIL import Image, ImageDraw
img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((16, 16, 240, 240), radius=56, fill="#2563EB")
d.polygon([(96, 72), (96, 184), (192, 128)], fill="white")
img.save("icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
'@ | & $py -
if ($LASTEXITCODE -ne 0) { throw "Nu pot crea iconița" }

& $py -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name GifOverlay --icon "$PSScriptRoot\icon.ico" `
    --hidden-import pystray._win32 gif_overlay.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller a eșuat" }

Get-Item dist\GifOverlay.exe | Select-Object Name, @{n = "MB"; e = { [math]::Round($_.Length / 1MB, 1) } }

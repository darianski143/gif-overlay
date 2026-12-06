# GIF Overlay

Pune GIF-uri și APNG-uri animate direct pe desktop, deasupra tuturor ferestrelor, cu fundal
transparent. Pentru **Windows** și **macOS** (Intel și Apple Silicon).

- Transparență reală, inclusiv margini semi-transparente și umbre.
- Fiecare animație rulează la ritmul din fișierul ei (10, 24, 30, 60, 100 fps, cadre cu durate diferite).
- Animații mari la rezoluție completă: cadrele sunt ținute comprimate în memorie și decomprimate
  în paralel. Un APNG de 750×999 cu 1360 de cadre la 60 fps folosește ~700 MB în loc de ~4 GB.
- Mai multe GIF-uri deodată, fiecare cu mărime, opacitate, oglindire și poziție proprii.
- Totul se controlează din iconița din tray (Windows) sau din bara de meniu (macOS).
- Mod click-through: GIF-urile rămân vizibile, dar click-urile trec prin ele.
- Pornire automată odată cu sistemul și setări păstrate între porniri.

## Descărcare

Din [Releases](../../releases):

| Sistem | Fișier | Cerințe |
|---|---|---|
| Windows 10/11 | `GifOverlay.exe` | nimic; dublu-click |
| macOS 11+ (Intel și Apple Silicon) | `GIF-Overlay-macOS.zip` | nimic; vezi „Prima deschidere pe macOS” |

Pe Windows, la prima pornire SmartScreen poate spune „Windows a protejat PC-ul”
(exe-ul nu e semnat digital): **Mai multe informații → Rulează oricum**.

### Prima deschidere pe macOS

Aplicația nu e semnată de Apple, așa că macOS o blochează o singură dată:

1. Dezarhivează și trage **GIF Overlay.app** în **Aplicații**, apoi deschide-o (va fi blocată).
2. **Setări sistem → Confidențialitate și securitate**, jos la „GIF Overlay”: **Deschide oricum**.

Sau din Terminal: `xattr -dr com.apple.quarantine "/Applications/GIF Overlay.app"`

## Folosire

| Acțiune | Windows | macOS |
|---|---|---|
| Meniul aplicației | click dreapta pe iconița din tray | click pe iconița din bara de meniu |
| Arată / ascunde toate | click stânga pe iconiță | din meniu |
| Mută un GIF | trage-l cu mouse-ul | trage-l cu mouse-ul |
| Meniul unui GIF | click dreapta pe el | click dreapta sau ⌃-click pe el |
| Mărime | `+` / `-` sau săgeți sus/jos | `+` / `-` sau săgeți sus/jos |
| Oglindire | `H` / `V` | `H` / `V` |
| Click-through (din orice aplicație) | `Ctrl+Shift+G` | `⌃⇧G` |

Din meniu, fiecare GIF deschis are un submeniu: vizibil, adu în centrul ecranului, mărime,
opacitate, oglindire, blocare poziție, schimbă fișierul, închide.

Setările: `~/.gif_overlay_config.json`. Jurnal de erori: `%LOCALAPPDATA%\DesktopGifOverlay\gif_overlay.log`
(Windows) sau `~/Library/Logs/GifOverlay.log` (macOS).

## Rulare din cod

```bash
# Windows (Python 3.10+)
pip install -r windows/requirements.txt
python windows/gif_overlay.py

# macOS (Python 3.10+)
pip install pillow pyobjc-core pyobjc-framework-Cocoa pyobjc-framework-Quartz
python3 macos/gif_overlay_mac.py
```

## Construirea aplicațiilor

**Windows** → `windows/dist/GifOverlay.exe` (un singur fișier):

```powershell
cd windows
.\build_windows.ps1
```

**macOS** → `macos/dist/GIF Overlay.app` universal și `macos/GIF-Overlay-macOS.zip`.
Trebuie rulat pe un Mac, cu Python universal2 de pe [python.org](https://www.python.org/downloads/macos/)
și Xcode Command Line Tools:

```bash
cd macos
./build_mac.sh
```

Pillow nu are pachete universal2, așa că scriptul combină binarele variantelor arm64 și x86_64
(`fuse_pillow.py`) și verifică la final că toate binarele din aplicație sunt universale.

## Cum funcționează

- **Decodare:** Pillow citește cadrele (GIF/APNG) pe un fir separat, iar redimensionarea și
  oglindirea rulează în paralel pe mai multe nuclee. Interfața nu se blochează niciodată.
- **Afișare pe Windows:** fereastră stratificată actualizată cu `UpdateLayeredWindow`
  (BGRA premultiplicat, ~2 ms pe cadru).
- **Afișare pe macOS:** fereastră Cocoa transparentă; fiecare cadru e un `CGImage` pus în
  layer-ul Core Animation al ferestrei.
- **Ritm:** fiecare cadru are durata din fișier. Întârzierile mici se recuperează fără a sări
  cadre; cadre se sar doar dacă sistemul e supraîncărcat, ca viteza să rămână corectă.

## Licență

[MIT](LICENSE)

#!/bin/zsh
# Construiește "GIF Overlay.app" universal (Intel + Apple Silicon) și arhiva GIF-Overlay-macOS.zip.
#
# Cerințe pentru build (doar pe Mac-ul pe care construiești):
#   - Python de la python.org (installerul „universal2”), implicit 3.14;
#     alt Python:  PYTHON=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 ./build_mac.sh
#   - Xcode Command Line Tools (xcode-select --install)
#   - Rosetta nu e necesară pentru build, doar pentru a testa varianta Intel pe un Mac ARM.
# Folosire (din folderul macos):  ./build_mac.sh
set -e
cd "$(dirname "$0")"
PYTHON=${PYTHON:-/Library/Frameworks/Python.framework/Versions/3.14/bin/python3}

ARCHS=$(lipo -archs "$(readlink -f "$PYTHON")" 2>/dev/null || true)
if [[ "$ARCHS" != *x86_64* || "$ARCHS" != *arm64* ]]; then
  echo "Am nevoie de un Python universal2 (x86_64 + arm64); $PYTHON are: ${ARCHS:-necunoscut}."
  echo "Instalează-l de pe python.org (macOS 64-bit universal2 installer)."
  exit 1
fi

[ -d venv ] || "$PYTHON" -m venv venv
PY=./venv/bin/python
$PY -m pip install -q --disable-pip-version-check --upgrade pip
$PY -m pip install -q --disable-pip-version-check pyinstaller pyobjc-core pyobjc-framework-Cocoa pyobjc-framework-Quartz

# Pillow nu publică pachete universal2: instalăm varianta arm64 și îi combinăm
# binarele cu cele din varianta x86_64 (lipo), ca să meargă pe ambele procesoare.
PYVER=$($PY -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
rm -rf wheels && mkdir -p wheels
$PY -m pip download -q --disable-pip-version-check --only-binary=:all: --no-deps -d wheels \
    --platform macosx_11_0_arm64 --python-version "$PYVER" --implementation cp pillow
PILVER=$(ls wheels/pillow-*arm64.whl | sed -E 's/.*pillow-([^-]+)-.*/\1/')
$PY -m pip download -q --disable-pip-version-check --only-binary=:all: --no-deps -d wheels \
    --platform macosx_10_15_x86_64 --platform macosx_11_0_x86_64 --platform macosx_13_0_x86_64 \
    --platform macosx_14_0_x86_64 --python-version "$PYVER" --implementation cp "pillow==$PILVER"
$PY -m pip install -q --disable-pip-version-check --force-reinstall --no-deps wheels/pillow-*arm64.whl
$PY fuse_pillow.py wheels/pillow-*x86_64.whl

# iconița aplicației (.icns)
$PY - <<'EOF'
from PIL import Image, ImageDraw
img = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((100, 100, 924, 924), radius=200, fill="#2563EB")
d.polygon([(400, 300), (400, 724), (760, 512)], fill="white")
img.save("icon.icns")
EOF

rm -rf build dist
$PY -m PyInstaller --noconfirm --clean GifOverlay.spec

APP="dist/GIF Overlay.app"
# semnătură ad-hoc a întregului pachet (obligatorie pe Apple Silicon; nu e semnare Apple)
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP" && echo "semnătură ad-hoc: OK"

echo "--- arhitecturi: $(lipo -archs "$APP/Contents/MacOS/GifOverlay")"
NOT_FAT=$(find "$APP" -type f \( -name "*.so" -o -name "*.dylib" -o -perm -111 \) -exec sh -c 'a=$(lipo -archs "$1" 2>/dev/null) || exit 0; case "$a" in *x86_64*arm64*|*arm64*x86_64*) ;; *) echo "$a  $1";; esac' _ {} \;)
if [ -n "$NOT_FAT" ]; then echo "binare care NU sunt universale:"; echo "$NOT_FAT"; exit 1; fi
echo "toate binarele sunt universale (x86_64 + arm64)"

# arhiva de distribuit: aplicația + instrucțiunile pentru prima deschidere
rm -rf package && mkdir -p "package/GIF Overlay"
ditto "$APP" "package/GIF Overlay/GIF Overlay.app"
cp "Citeste-ma.txt" "package/GIF Overlay/"
rm -f GIF-Overlay-macOS.zip
ditto -c -k --keepParent "package/GIF Overlay" GIF-Overlay-macOS.zip
ls -lh GIF-Overlay-macOS.zip

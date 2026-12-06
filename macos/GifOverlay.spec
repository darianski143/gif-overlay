# PyInstaller: GIF Overlay.app universal (Intel + Apple Silicon)
a = Analysis(
    ["gif_overlay_mac.py"],
    excludes=["tkinter", "_tkinter", "pystray"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="GifOverlay",
    console=False,
    target_arch="universal2",
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="GifOverlay", upx=False)
app = BUNDLE(
    coll,
    name="GIF Overlay.app",
    icon="icon.icns",
    bundle_identifier="local.gifoverlay",
    info_plist={
        "CFBundleName": "GIF Overlay",
        "CFBundleDisplayName": "GIF Overlay",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSUIElement": True,                 # doar în bara de meniu, fără iconiță în Dock
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "11.0",
    },
)

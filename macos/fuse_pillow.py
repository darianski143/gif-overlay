"""Face Pillow (instalat din wheel-ul arm64) universal2: combină fiecare binar Mach-O
cu perechea lui din wheel-ul x86_64, cu lipo."""
import os, subprocess, sys, zipfile, tempfile, sysconfig
x86_whl = sys.argv[1]
site = sysconfig.get_paths()["purelib"]
tmp = tempfile.mkdtemp()
zipfile.ZipFile(x86_whl).extractall(tmp)
merged = missing = 0
for root, _, files in os.walk(tmp):
    for f in files:
        src = os.path.join(root, f)
        if not (f.endswith(".so") or f.endswith(".dylib")):
            continue
        rel = os.path.relpath(src, tmp)
        dst = os.path.join(site, rel)
        if not os.path.exists(dst):
            print("lipsește în arm64:", rel); missing += 1; continue
        archs = subprocess.run(["lipo", "-archs", dst], capture_output=True, text=True).stdout.split()
        if "x86_64" in archs:
            continue
        subprocess.run(["lipo", "-create", dst, src, "-output", dst + ".fat"], check=True)
        os.replace(dst + ".fat", dst)
        merged += 1
print(f"combinate: {merged}, lipsă: {missing}")

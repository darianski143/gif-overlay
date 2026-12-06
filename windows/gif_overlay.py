import os
import sys
import json
import time
import zlib
import queue
import ctypes
import ctypes.wintypes
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import winreg
import tkinter as tk
from tkinter import filedialog
from PIL import Image, ImageSequence, ImageDraw, ImageOps
import pystray

APP_NAME = "DesktopGifOverlay"
CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".gif_overlay_config.json")

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
VK_G = 0x47
WM_HOTKEY = 0x0312
HOTKEY_ID = 1

# Animațiile mici stau în RAM ca imagini gata de afișat (cel mai rapid).
# Peste limita asta (cadre RGBA decomprimate) trec în „mod streaming”: cadrele sunt ținute
# comprimate, la rezoluție completă, și decomprimate în paralel chiar înainte de afișare.
NORMAL_MODE_LIMIT = 150 * 1024 * 1024
PREFETCH = 12            # câte cadre pregătește din timp în mod streaming
MAX_LAG = 0.1            # secunde de întârziere recuperată fără a sări cadre
RESCALE_DELAY_MS = 150   # așteptare după +/- înainte de redimensionare
SAVE_DELAY_MS = 500      # așteptare înainte de scrierea configului

# Prelucrarea cadrelor rulează în paralel pe mai multe nuclee; Pillow și zlib
# eliberează GIL-ul în timpul acestor operații. Redarea are pool separat, ca o
# încărcare lungă să nu sacadeze animațiile care rulează deja.
POOL = ThreadPoolExecutor(max_workers=max(2, min(8, os.cpu_count() or 2)))
PLAY_POOL = ThreadPoolExecutor(max_workers=4)


# ---------------------------------------------------------------------------
# Desenare directă prin Windows (UpdateLayeredWindow).
# Tk are nevoie de ~20 ms ca să afișeze un cadru mare; așa durează ~2 ms,
# iar transparența parțială (margini fine, umbre) se vede corect.
# Biblioteci proprii (WinDLL), ca tipurile setate aici să nu le afecteze pe ale pystray.
# ---------------------------------------------------------------------------
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
wt = ctypes.wintypes


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


_user32.GetDC.restype = wt.HDC
_user32.GetDC.argtypes = [wt.HWND]
_user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_user32.GetParent.restype = wt.HWND
_user32.GetParent.argtypes = [wt.HWND]
_user32.GetWindowLongW.restype = wt.LONG
_user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
_user32.SetWindowLongW.restype = wt.LONG
_user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
_user32.UpdateLayeredWindow.restype = wt.BOOL
_user32.UpdateLayeredWindow.argtypes = [
    wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
    ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD]
_gdi32.CreateCompatibleDC.restype = wt.HDC
_gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
_gdi32.CreateDIBSection.restype = wt.HBITMAP
_gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT,
                                    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
_gdi32.SelectObject.restype = wt.HGDIOBJ
_gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
_gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
_gdi32.DeleteDC.argtypes = [wt.HDC]

AC_SRC_OVER = 0
AC_SRC_ALPHA = 1
ULW_ALPHA = 2


class LayeredSurface:
    """Pune imagini BGRA premultiplicate direct într-o fereastră Windows stratificată."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.screen_dc = _user32.GetDC(None)
        self.mem_dc = _gdi32.CreateCompatibleDC(self.screen_dc)
        self.bitmap = None
        self.old_bitmap = None
        self.bits = None
        self.size = None
        self.warned = False

    def _ensure(self, size):
        if size == self.size:
            return
        # înălțime negativă = rânduri de sus în jos, ca în Pillow
        bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), size[0], -size[1], 1, 32,
                               0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        bmp = _gdi32.CreateDIBSection(self.mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not bmp:
            raise OSError(f"CreateDIBSection a eșuat ({ctypes.get_last_error()})")
        old = _gdi32.SelectObject(self.mem_dc, bmp)
        if self.bitmap:
            _gdi32.DeleteObject(self.bitmap)
        else:
            self.old_bitmap = old
        self.bitmap, self.bits, self.size = bmp, bits, size

    def draw(self, data, size, alpha):
        self._ensure(size)
        ctypes.memmove(self.bits, data, len(data))
        self.update(alpha)

    def update(self, alpha):
        if not self.size:
            return
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(alpha * 255))), AC_SRC_ALPHA)
        size = wt.SIZE(*self.size)
        src = wt.POINT(0, 0)
        ok = _user32.UpdateLayeredWindow(self.hwnd, self.screen_dc, None, ctypes.byref(size),
                                         self.mem_dc, ctypes.byref(src), 0, ctypes.byref(blend),
                                         ULW_ALPHA)
        if not ok and not self.warned:
            self.warned = True
            print(f"UpdateLayeredWindow a eșuat ({ctypes.get_last_error()})", file=sys.stderr)

    def close(self):
        if self.old_bitmap:
            _gdi32.SelectObject(self.mem_dc, self.old_bitmap)
        if self.bitmap:
            _gdi32.DeleteObject(self.bitmap)
        _gdi32.DeleteDC(self.mem_dc)
        _user32.ReleaseDC(None, self.screen_dc)
        self.bitmap = self.size = None


# ---------------------------------------------------------------------------
# Pregătirea cadrelor. Toate cadrele de afișat sunt octeți BGRA premultiplicați
# (formatul cerut de UpdateLayeredWindow), opțional comprimați cu zlib.
# ---------------------------------------------------------------------------
def display_size(base_size, scale):
    return (max(20, int(base_size[0] * scale)), max(20, int(base_size[1] * scale)))


def resize_img(img, size):
    if size == img.size:
        return img
    if size[0] < img.width:
        # micșorare: BILINEAR + reducing_gap arată aproape ca LANCZOS, dar e ~2x mai rapid
        return img.resize(size, Image.Resampling.BILINEAR, reducing_gap=2.0)
    return img.resize(size, Image.Resampling.BICUBIC)


def flip_img(img, flip_h, flip_v):
    if flip_h:
        img = ImageOps.mirror(img)
    if flip_v:
        img = ImageOps.flip(img)
    return img


def to_bgra(img, size, flip_h=False, flip_v=False):
    """Imagine RGBA/RGBa -> octeți BGRA premultiplicați la mărimea dată."""
    return flip_img(resize_img(img, size), flip_h, flip_v).tobytes("raw", "BGRa")


def from_bgra(data, size):
    return Image.frombytes("RGBa", size, data, "raw", "BGRa")


def unpack_frame(data, size, flip):
    """Mod streaming, pe PLAY_POOL: decomprimă un cadru și aplică oglindirea."""
    raw = zlib.decompress(data)
    if flip[0] or flip[1]:
        raw = flip_img(from_bgra(raw, size), *flip).tobytes("raw", "BGRa")
    return raw


def frame_duration(frame):
    """Durata cadrului în ms, exact cum e scrisă în fișier, deci fiecare animație își păstrează
    propriul ritm (inclusiv cadre cu durate diferite). Doar cadrele fără durată (0 sau lipsă)
    primesc 100 ms, la fel ca în browsere."""
    try:
        d = float(frame.info.get("duration") or 0)
    except (TypeError, ValueError):
        d = 0.0
    return d if d > 0 else 100.0


def decode_frames(path, scale, flip_h, flip_v, is_current):
    """Rulează pe un fir separat. Întoarce un dict cu sursele, cadrele de afișat, duratele,
    mărimea reală și modul (streaming sau nu), ori None dacă a fost anulat."""
    with Image.open(path) as img:
        w, h = img.size
        n = getattr(img, "n_frames", 1)
        streaming = n * w * h * 4 > NORMAL_MODE_LIMIT
        size = display_size((w, h), scale)

        def process(f):
            if streaming:
                # sursa e la rezoluție completă; la 100% servește direct și pentru afișare
                src = zlib.compress(f.tobytes("raw", "BGRa"), 1)
                disp = None if size == (w, h) else zlib.compress(to_bgra(f, size), 1)
                return src, disp
            return f, to_bgra(f, size, flip_h, flip_v)

        sources, displays, durations = [], [], []
        pending = deque()   # cadre trimise la prelucrat în paralel, în ordine

        def collect():
            src, disp = pending.popleft().result()
            sources.append(src)
            displays.append(disp)

        for frame in ImageSequence.Iterator(img):
            if not is_current():
                return None
            # decodarea e secvențială (cadrele depind unul de altul), restul e în paralel
            pending.append(POOL.submit(process, frame.convert("RGBA")))
            # durata în ms (APNG o dă cu zecimale, de ex. 16.67 la 60 fps)
            durations.append(frame_duration(frame))
            while len(pending) > 32:   # nu ține prea multe cadre necomprimate în așteptare
                collect()
        while pending:
            collect()

    if streaming:
        frameset = {"frames": sources if size == (w, h) else displays,
                    "size": size, "flip": (flip_h, flip_v)}
    else:
        frameset = {"frames": displays, "size": size, "flip": (False, False)}
    return {"sources": sources, "frameset": frameset, "durations": durations,
            "base_size": (w, h), "streaming": streaming}


def render_frames(sources, base_size, scale, flip_h, flip_v, streaming, is_current):
    """Rulează pe un fir separat. Refă cadrele de afișat din surse, sau None dacă a fost anulat."""
    size = display_size(base_size, scale)
    if streaming:
        # oglindirea se aplică la redare; la 100% sursele se afișează direct
        if size == base_size:
            return {"frames": sources, "size": size, "flip": (flip_h, flip_v)}

        def one(src):
            if not is_current():
                return None
            return zlib.compress(to_bgra(from_bgra(zlib.decompress(src), base_size), size), 1)
    else:
        def one(src):
            if not is_current():
                return None
            return to_bgra(src, size, flip_h, flip_v)

    out = list(POOL.map(one, sources))
    if not is_current() or any(f is None for f in out):
        return None
    return {"frames": out, "size": size,
            "flip": (flip_h, flip_v) if streaming else (False, False)}


class GifWidget:
    def __init__(self, manager, path, x=100, y=100, scale=1.0, alpha=1.0, locked=False,
                 flip_h=False, flip_v=False, hidden=False):
        self.manager = manager
        self.path = path
        self.scale = scale
        self.alpha = alpha
        self.locked = locked
        self.flip_h = flip_h
        self.flip_v = flip_v

        self.win = tk.Toplevel(manager.root)
        self.win.overrideredirect(True)
        self.win.wm_attributes("-topmost", True)

        self.win.config(bg="black", cursor="arrow")
        self.win.geometry(f"1x1+{x}+{y}")
        self.win.update_idletasks()
        # Fereastra devine „stratificată”: conținutul ei vine doar din LayeredSurface.
        # Până la primul cadru e invizibilă.
        self.hwnd = _user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
        style = _user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
        _user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
        self.surface = LayeredSurface(self.hwnd)
        self.win_size = None    # mărimea ferestrei, potrivită după cadre

        self.sources = []       # cadrele originale RGBA (comprimate în mod streaming)
        self.base_size = None   # mărimea reală a animației
        self.streaming = False
        self.frames = []        # cadre BGRA gata de afișat (comprimate în mod streaming)
        self.frame_size = None  # mărimea cadrelor din self.frames
        self.play_flip = (False, False)   # oglindire aplicată la redare (doar în mod streaming)
        self.prefetch = {}      # mod streaming: index cadru -> decomprimare în curs
        self.durations = []
        self.current_frame = 0
        self.next_due = 0.0     # când trebuie afișat următorul cadru (time.perf_counter)
        self.anim_job = None
        self.rescale_job = None
        self.job_id = 0         # crește la fiecare încărcare/redimensionare; joburile vechi se anulează
        self.closed = False
        self.loading = False    # încărcarea unui fișier e în curs
        self.hidden = False     # ascuns din tray/meniu: fereastra e retrasă, animația oprită
        self.offset_x = 0
        self.offset_y = 0

        self.win.bind("<Button-1>", self.start_move)
        self.win.bind("<B1-Motion>", self.do_move)
        self.win.bind("<ButtonRelease-1>", lambda e: self.manager.save_state())
        self.win.bind("<Button-3>", self.show_menu)

        # Taste rapide (+ / - / săgeți)
        self.win.bind("<plus>", lambda e: self.change_scale(0.1))
        self.win.bind("<equal>", lambda e: self.change_scale(0.1))
        self.win.bind("<KP_Add>", lambda e: self.change_scale(0.1))
        self.win.bind("<minus>", lambda e: self.change_scale(-0.1))
        self.win.bind("<KP_Subtract>", lambda e: self.change_scale(-0.1))
        self.win.bind("<Up>", lambda e: self.change_scale(0.1))
        self.win.bind("<Down>", lambda e: self.change_scale(-0.1))
        self.win.bind("<h>", lambda e: self.set_flip(h=not self.flip_h))
        self.win.bind("<H>", lambda e: self.set_flip(h=not self.flip_h))
        self.win.bind("<v>", lambda e: self.set_flip(v=not self.flip_v))
        self.win.bind("<V>", lambda e: self.set_flip(v=not self.flip_v))

        # Variabilele meniului. Meniul în sine se construiește abia la primul click dreapta:
        # emoji-urile din etichete îl fac pe Tk să scaneze toate fonturile (~2s o singură dată),
        # iar asta nu trebuie să întârzie pornirea.
        self.flip_h_var = tk.BooleanVar(value=self.flip_h)
        self.flip_v_var = tk.BooleanVar(value=self.flip_v)
        self.lock_var = tk.BooleanVar(value=self.locked)
        self.startup_var = tk.BooleanVar(value=False)
        self.menu = None

        self.load_gif(self.path)
        self.win.update_idletasks()
        self.apply_click_through(self.manager.click_through)
        if hidden:
            self.set_hidden(True, save=False)

    def _build_menu(self):
        self.menu = tk.Menu(self.win, tearoff=0)
        self.menu.add_command(label="➕ Mărește (+)", command=lambda: self.change_scale(0.15))
        self.menu.add_command(label="➖ Micșorează (-)", command=lambda: self.change_scale(-0.15))
        self.menu.add_command(label="📐 Mărime originală (100%)", command=lambda: self.set_scale(1.0))
        self.menu.add_separator()

        self.menu.add_checkbutton(
            label="↔️ Oglindire orizontală (H)",
            variable=self.flip_h_var,
            command=lambda: self.set_flip(h=self.flip_h_var.get())
        )
        self.menu.add_checkbutton(
            label="↕️ Oglindire verticală (V)",
            variable=self.flip_v_var,
            command=lambda: self.set_flip(v=self.flip_v_var.get())
        )
        self.menu.add_separator()

        self.menu.add_checkbutton(
            label="🔒 Blochează poziția",
            variable=self.lock_var,
            command=lambda: self.set_locked(self.lock_var.get())
        )
        self.menu.add_command(label="🙈 Ascunde (îl readuci din tray)",
                              command=lambda: self.set_hidden(True))
        self.menu.add_command(
            label="👻 Activează Click-Through (Ctrl+Shift+G)",
            command=lambda: self.manager.set_click_through(True)
        )
        self.menu.add_separator()
        self.menu.add_command(label="🖼️ Adaugă încă un GIF...", command=self.manager.add_gif_dialog)
        self.menu.add_command(label="🔄 Schimbă acest GIF...", command=self.change_gif)

        # Submeniu Opacitate
        self.alpha_menu = tk.Menu(self.menu, tearoff=0)
        for pct in [100, 85, 70, 50, 30]:
            self.alpha_menu.add_command(
                label=f"{pct}%",
                command=lambda p=pct: self.set_alpha(p / 100.0)
            )
        self.menu.add_cascade(label="💧 Opacitate", menu=self.alpha_menu)

        self.menu.add_separator()
        self.menu.add_checkbutton(
            label="🚀 Pornește odată cu Windows",
            variable=self.startup_var,
            command=lambda: self.manager.set_startup(self.startup_var.get())
        )
        self.menu.add_separator()
        self.menu.add_command(label="❌ Închide acest GIF", command=self.close)
        self.menu.add_command(label="🛑 Închide aplicația", command=self.manager.quit_all)


    def display_name(self):
        name = os.path.basename(self.path)
        return name if len(name) <= 40 else name[:37] + "..."

    def set_locked(self, locked):
        self.locked = locked
        self.lock_var.set(locked)
        self.manager.save_state()

    def set_hidden(self, hidden, save=True):
        if hidden == self.hidden or self.closed:
            return
        self.hidden = hidden
        if hidden:
            if self.anim_job:
                self.win.after_cancel(self.anim_job)
                self.anim_job = None
            self.win.withdraw()
        else:
            self.win.deiconify()
            self.win.wm_attributes("-topmost", True)
            self.apply_click_through(self.manager.click_through)
            self.next_due = time.perf_counter()
            if self.frames and not self.anim_job:
                self.animate()
        if save:
            self.manager.save_state()

    def center_on_screen(self):
        """Aduce GIF-ul în mijlocul ecranului principal (util dacă a rămas pe alt monitor)."""
        self.set_hidden(False)
        w, h = self.win_size or (200, 200)
        x = max(0, (self.win.winfo_screenwidth() - w) // 2)
        y = max(0, (self.win.winfo_screenheight() - h) // 2)
        self.win.geometry(f"+{x}+{y}")
        self.manager.save_state()

    def apply_click_through(self, enabled):
        style = _user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE) | WS_EX_LAYERED
        if enabled:
            style |= WS_EX_TRANSPARENT
        else:
            style &= ~WS_EX_TRANSPARENT
        _user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, style)

    def _new_job(self):
        """Pornește un job nou și întoarce funcția care spune dacă mai e cel curent."""
        self.job_id += 1
        my_id = self.job_id
        return lambda: not self.closed and self.job_id == my_id

    def load_gif(self, path):
        """Decodează și pregătește cadrele în fundal; animația curentă continuă între timp."""
        is_current = self._new_job()
        self.loading = True
        scale, flip_h, flip_v = self.scale, self.flip_h, self.flip_v

        def work():
            try:
                res = decode_frames(path, scale, flip_h, flip_v, is_current)
                if res is None:
                    return
            except Exception as e:
                if is_current():
                    self.manager.call_in_ui(lambda: self._load_failed(path, e))
                return

            def apply():
                if not is_current():
                    return
                self.loading = False
                self.path = path
                self.sources = res["sources"]
                self.base_size = res["base_size"]
                self.streaming = res["streaming"]
                self.durations = res["durations"]
                self._swap_frames(res["frameset"], restart=True)
                if (self.scale, self.flip_h, self.flip_v) != (scale, flip_h, flip_v):
                    self.render_scaled_frames()   # s-a schimbat ceva cât se încărca
                self.manager.save_state()

            self.manager.call_in_ui(apply)

        threading.Thread(target=work, daemon=True).start()

    def _load_failed(self, path, error):
        self.loading = False
        print(f"Nu pot încărca {path}: {error}", file=sys.stderr)
        if not self.frames and not self.closed:
            self.close()   # n-avea nimic afișat înainte

    def render_scaled_frames(self):
        """Refă cadrele (mărime/oglindire) în fundal, pornind de la sursele deja decodate."""
        # în timpul încărcării nu anulăm jobul; la final se reface oricum dacă s-a schimbat ceva
        if not self.sources or self.loading:
            return
        is_current = self._new_job()
        args = (self.sources, self.base_size, self.scale, self.flip_h, self.flip_v, self.streaming)

        def work():
            frames = render_frames(*args, is_current)
            if frames is not None:
                self.manager.call_in_ui(
                    lambda: is_current() and self._swap_frames(frames, restart=False))

        threading.Thread(target=work, daemon=True).start()

    def _swap_frames(self, frameset, restart):
        for fut in self.prefetch.values():
            fut.cancel()
        self.prefetch = {}
        self.frames = frameset["frames"]
        self.frame_size = frameset["size"]
        self.play_flip = frameset["flip"]
        if restart or self.current_frame >= len(self.frames):
            self.current_frame = 0
        if self.anim_job:
            self.win.after_cancel(self.anim_job)
        self.next_due = time.perf_counter()
        self.animate()

    def schedule_rescale(self):
        """La apăsări rapide de +/- redimensionează o singură dată, după ce te oprești."""
        if self.rescale_job:
            self.win.after_cancel(self.rescale_job)
        self.rescale_job = self.win.after(RESCALE_DELAY_MS, self._do_rescale)

    def _do_rescale(self):
        self.rescale_job = None
        self.render_scaled_frames()

    def _streamed_frame(self, i):
        """Mod streaming: cadrul i dacă e deja decomprimat, altfel None. Pornește din timp
        decomprimarea următoarelor PREFETCH cadre."""
        n = len(self.frames)
        window = {(i + k) % n for k in range(min(PREFETCH, n))}
        for j in list(self.prefetch):
            if j not in window:            # cadre sărite: renunțăm la ele
                self.prefetch.pop(j).cancel()
        for j in sorted(window, key=lambda j: (j - i) % n):
            if j not in self.prefetch:
                self.prefetch[j] = PLAY_POOL.submit(
                    unpack_frame, self.frames[j], self.frame_size, self.play_flip)
        fut = self.prefetch[i]
        if not fut.done():
            return None
        del self.prefetch[i]
        return fut.result()

    def animate(self):
        self.anim_job = None
        if not self.frames or self.closed or self.hidden:
            return
        n = len(self.frames)
        now = time.perf_counter()
        if now - self.next_due > 0.25:
            self.next_due = now            # a rămas mult în urmă (ex. PC ocupat): o ia de aici
        # O întârziere mică (timer, alte ferestre) se recuperează afișând cadrele imediat,
        # fără să sară vreunul. Doar dacă rămâne în urmă cu peste MAX_LAG (PC supraîncărcat)
        # sare cadrele expirate, ca viteza animației să rămână cea din fișier.
        while n > 1 and now - (self.next_due + self.durations[self.current_frame] / 1000) > MAX_LAG:
            self.next_due += self.durations[self.current_frame] / 1000
            self.current_frame = (self.current_frame + 1) % n
        i = self.current_frame

        if self.streaming:
            data = self._streamed_frame(i)
            if data is None:               # încă se decomprimă: mai încearcă imediat
                self.anim_job = self.win.after(2, self.animate)
                return
        else:
            data = self.frames[i]
        if self.win_size != self.frame_size:
            # Tk trebuie să știe mărimea reală, ca click-urile să ajungă la fereastră
            self.win_size = self.frame_size
            self.win.geometry(f"{self.frame_size[0]}x{self.frame_size[1]}")
        self.surface.draw(data, self.frame_size, self.alpha)

        if n == 1:
            return      # imagine statică: odată afișată, nu mai e nimic de redesenat
        self.next_due += self.durations[i] / 1000
        self.current_frame = (i + 1) % n
        delay = max(1, int((self.next_due - time.perf_counter()) * 1000))
        self.anim_job = self.win.after(delay, self.animate)

    def start_move(self, event):
        self.win.focus_force()
        if self.locked:
            return
        self.offset_x = event.x
        self.offset_y = event.y

    def do_move(self, event):
        if self.locked:
            return
        x = self.win.winfo_x() + event.x - self.offset_x
        y = self.win.winfo_y() + event.y - self.offset_y
        self.win.geometry(f"+{x}+{y}")

    def change_scale(self, delta):
        self.set_scale(self.scale + delta)

    def set_scale(self, new_scale):
        self.scale = round(max(0.15, min(3.0, new_scale)), 2)
        self.schedule_rescale()
        self.manager.save_state()

    def set_flip(self, h=None, v=None):
        if h is not None:
            self.flip_h = h
        if v is not None:
            self.flip_v = v
        self.flip_h_var.set(self.flip_h)
        self.flip_v_var.set(self.flip_v)
        self.schedule_rescale()
        self.manager.save_state()

    def set_alpha(self, alpha):
        self.alpha = round(alpha, 2)
        self.surface.update(self.alpha)
        self.manager.save_state()

    def change_gif(self):
        file_path = filedialog.askopenfilename(
            title="Alege un alt fișier GIF",
            filetypes=[("Animații (GIF, APNG)", "*.gif *.apng"), ("Fișiere GIF", "*.gif"), ("Fișiere APNG", "*.apng")]
        )
        if file_path:
            self.load_gif(file_path)

    def show_menu(self, event):
        self.win.focus_force()
        if self.menu is None:
            self._build_menu()
        self.lock_var.set(self.locked)
        self.startup_var.set(self.manager.startup_enabled)
        self.menu.post(event.x_root, event.y_root)

    def get_state(self):
        return {
            "path": self.path,
            "x": self.win.winfo_x(),
            "y": self.win.winfo_y(),
            "scale": self.scale,
            "alpha": self.alpha,
            "locked": self.locked,
            "flip_h": self.flip_h,
            "flip_v": self.flip_v,
            "hidden": self.hidden
        }

    def close(self):
        self.closed = True   # oprește joburile din fundal ale acestui widget
        for fut in self.prefetch.values():
            fut.cancel()
        for job in (self.anim_job, self.rescale_job):
            if job:
                self.win.after_cancel(job)
        self.surface.close()
        self.win.destroy()
        self.manager.remove_widget(self)


class GifOverlayManager:
    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.widgets = []
        self.click_through = False
        self.tray_icon = None
        self.startup_enabled = self.is_startup_enabled()
        self.save_job = None
        self.alive = True
        # Firele din fundal (încărcare, tray, hotkey) nu ating Tk direct:
        # pun funcții în coada asta, iar firul Tk le rulează.
        self.ui_queue = queue.Queue()
        self._poll_ui_queue()

        self.load_state()
        if not self.widgets:
            self.root.after(100, self.add_gif_dialog)

        threading.Thread(target=self.listen_global_hotkey, daemon=True).start()
        threading.Thread(target=self.setup_tray_icon, daemon=True).start()

    def call_in_ui(self, func):
        """Sigur de apelat din orice fir."""
        self.ui_queue.put(func)

    def _poll_ui_queue(self):
        if not self.alive:
            return
        while True:
            try:
                func = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                func()
            except Exception as e:
                print(f"Eroare: {e}", file=sys.stderr)
            if not self.alive:
                return
        self.root.after(30, self._poll_ui_queue)

    def set_click_through(self, enabled):
        self.click_through = enabled
        for w in self.widgets:
            w.apply_click_through(enabled)
        self.save_state()

    def toggle_click_through(self):
        self.set_click_through(not self.click_through)

    def listen_global_hotkey(self):
        user32 = ctypes.windll.user32
        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT, VK_G):
            return
        msg = ctypes.wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.call_in_ui(self.toggle_click_through)
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def create_tray_image(self):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill="#2563EB")
        draw.polygon([(24, 18), (24, 46), (48, 32)], fill="white")
        return img

    def refresh_tray(self):
        """Reconstruiește meniul din tray (bife, lista de GIF-uri)."""
        if self.tray_icon:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def _ui(self, func):
        """Acțiunile din tray rulează pe firul tray-ului; le trimitem firului Tk."""
        return lambda icon, item: self.call_in_ui(func)

    def _widget_tray_items(self, w):
        M, I, ui = pystray.Menu, pystray.MenuItem, self._ui

        def pct_items(values, current, setter):
            return [I(f"{p}%", ui(lambda p=p: setter(p / 100)),
                      checked=lambda item, p=p: abs(current() - p / 100) < 0.001, radio=True)
                    for p in values]

        return [
            I("Vizibil", ui(lambda: w.set_hidden(not w.hidden)), checked=lambda item: not w.hidden),
            I("Adu în centrul ecranului", ui(w.center_on_screen)),
            M.SEPARATOR,
            I("Mărime", M(*pct_items((25, 50, 75, 100, 150, 200, 300),
                                     lambda: w.scale, w.set_scale))),
            I("Mărește (+)", ui(lambda: w.change_scale(0.15))),
            I("Micșorează (-)", ui(lambda: w.change_scale(-0.15))),
            I("Opacitate", M(*pct_items((100, 85, 70, 50, 30), lambda: w.alpha, w.set_alpha))),
            I("Oglindire orizontală", ui(lambda: w.set_flip(h=not w.flip_h)),
              checked=lambda item: w.flip_h),
            I("Oglindire verticală", ui(lambda: w.set_flip(v=not w.flip_v)),
              checked=lambda item: w.flip_v),
            I("Blochează poziția", ui(lambda: w.set_locked(not w.locked)),
              checked=lambda item: w.locked),
            M.SEPARATOR,
            I("Schimbă fișierul...", ui(w.change_gif)),
            I("Închide acest GIF", ui(w.close)),
        ]

    def _tray_items(self):
        """Apelată de pystray la fiecare refresh_tray(): meniul reflectă starea curentă."""
        M, I, ui = pystray.Menu, pystray.MenuItem, self._ui
        widgets = list(self.widgets)
        items = []
        for w in widgets:
            label = w.display_name() + ("  (ascuns)" if w.hidden else "")
            items.append(I(label, M(*self._widget_tray_items(w))))
        if not widgets:
            items.append(I("Niciun GIF deschis", None, enabled=False))
        items += [
            M.SEPARATOR,
            I("Adaugă GIF...", ui(self.add_gif_dialog)),
            # elementul implicit: rulează la click stânga pe iconiță
            I("Arată / ascunde toate", ui(self.toggle_all_hidden), default=True,
              enabled=lambda item: bool(self.widgets)),
            I("Mod Click-Through (Ctrl+Shift+G)", ui(self.toggle_click_through),
              checked=lambda item: self.click_through),
            I("Pornește odată cu Windows", ui(lambda: self.set_startup(not self.startup_enabled)),
              checked=lambda item: self.startup_enabled),
            M.SEPARATOR,
            I("Închide aplicația", ui(self.quit_all)),
        ]
        return items

    def toggle_all_hidden(self):
        # dacă măcar unul e vizibil, le ascunde pe toate; altfel le arată pe toate
        hide = any(not w.hidden for w in self.widgets)
        for w in self.widgets:
            w.set_hidden(hide, save=False)
        self.save_state()

    def setup_tray_icon(self):
        self.tray_icon = pystray.Icon(APP_NAME, self.create_tray_image(), "GIF Overlay",
                                      pystray.Menu(self._tray_items))
        self.tray_icon.run()

    def add_gif_dialog(self):
        file_paths = filedialog.askopenfilenames(
            title="Alege unul sau mai multe fișiere GIF",
            filetypes=[("Animații (GIF, APNG)", "*.gif *.apng"), ("Fișiere GIF", "*.gif"), ("Fișiere APNG", "*.apng")]
        )
        for i, path in enumerate(file_paths):
            offset = i * 40
            self.create_widget(path, x=150 + offset, y=150 + offset)

    def create_widget(self, path, x=150, y=150, scale=1.0, alpha=1.0, locked=False,
                      flip_h=False, flip_v=False, hidden=False):
        if os.path.exists(path):
            widget = GifWidget(self, path, x=x, y=y, scale=scale, alpha=alpha, locked=locked,
                               flip_h=flip_h, flip_v=flip_v, hidden=hidden)
            self.widgets.append(widget)
            self.save_state()

    def remove_widget(self, widget):
        # aplicația rămâne în tray chiar dacă nu mai e niciun GIF deschis
        if widget in self.widgets:
            self.widgets.remove(widget)
            self.save_state()

    def save_state(self):
        """Programează o salvare; mai multe cereri apropiate devin o singură scriere.
        Orice schimbare de stare trece pe aici, deci tot de aici se actualizează și tray-ul."""
        if not self.alive:
            return
        self.refresh_tray()
        if self.save_job:
            self.root.after_cancel(self.save_job)
        self.save_job = self.root.after(SAVE_DELAY_MS, self.save_now)

    def save_now(self):
        if self.save_job:
            self.root.after_cancel(self.save_job)
        self.save_job = None
        data = {
            "click_through": self.click_through,
            "widgets": [w.get_state() for w in self.widgets]
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass

    def load_state(self):
        if not os.path.exists(CONFIG_FILE):
            return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                items = data
            else:
                self.click_through = data.get("click_through", False)
                items = data.get("widgets", [])
            for item in items:
                self.create_widget(
                    path=item["path"],
                    x=item.get("x", 150),
                    y=item.get("y", 150),
                    scale=item.get("scale", 1.0),
                    alpha=item.get("alpha", 1.0),
                    locked=item.get("locked", False),
                    flip_h=item.get("flip_h", False),
                    flip_v=item.get("flip_v", False),
                    hidden=item.get("hidden", False)
                )
        except (OSError, json.JSONDecodeError, KeyError):
            pass

    def get_startup_command(self):
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        pythonw = sys.executable.replace("python.exe", "pythonw.exe")
        script = os.path.abspath(__file__)
        return f'"{pythonw}" "{script}"'

    def is_startup_enabled(self):
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ
            )
            winreg.QueryValueEx(key, APP_NAME)
            winreg.CloseKey(key)
            return True
        except FileNotFoundError:
            return False

    def set_startup(self, enable):
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE
        )
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, self.get_startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass
        winreg.CloseKey(key)
        self.startup_enabled = enable
        self.refresh_tray()

    def quit_all(self):
        if not self.alive:
            return
        self.save_now()
        self.alive = False
        for w in self.widgets:
            w.closed = True   # oprește încărcările din fundal
        if self.tray_icon:
            self.tray_icon.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def setup_logging():
    """Ca .exe fără consolă, sys.stdout/sys.stderr sunt None și orice print ar da eroare.
    Mesajele și erorile neprevăzute ajung într-un fișier jurnal."""
    if sys.stderr is not None and sys.stdout is not None:
        return
    log_dir = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_NAME)
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "gif_overlay.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > 1024 * 1024:
            os.replace(log_path, log_path + ".old")   # jurnalul nu crește la nesfârșit
        log = open(log_path, "a", encoding="utf-8", buffering=1)
        log.write(f"\n=== pornire {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
    except OSError:
        log = open(os.devnull, "w")
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log


def already_running():
    """Un singur exemplar: dacă aplicația rulează deja, al doilea se oprește."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wt.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    # păstrăm handle-ul cât trăiește procesul (Windows îl eliberează la ieșire)
    global _instance_mutex
    _instance_mutex = kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}_single_instance")
    return ctypes.get_last_error() == 183   # ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    setup_logging()
    if already_running():
        ctypes.windll.user32.MessageBoxW(
            None, "GIF Overlay rulează deja.\n\nCaută iconița albastră din tray "
                  "(lângă ceas, eventual sub săgeata ^).", "GIF Overlay", 0x40)
        sys.exit(0)
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass
    app = GifOverlayManager()
    app.run()
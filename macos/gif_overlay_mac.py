"""GIF Overlay pentru macOS (Intel și Apple Silicon).

Aceeași aplicație ca gif_overlay.py (Windows), dar construită direct pe Cocoa:
- fiecare GIF/APNG e o fereastră transparentă, fără margini, deasupra celorlalte;
- cadrele sunt pregătite în fundal (BGRA premultiplicat, ca pe Windows) și afișate
  ca CGImage prin Core Animation, deci merge fluid și la 60 fps la rezoluție completă;
- iconița din bara de meniu (sus, dreapta) are tot meniul de control;
- ⌃⇧G (Control+Shift+G) comută modul click-through din orice aplicație.
"""
import os
import sys
import json
import time
import zlib
import fcntl
import ctypes
import plistlib
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageSequence, ImageDraw, ImageOps

import objc
import Quartz
from Foundation import NSObject, NSData, NSMakeRect, NSRunLoop, NSRunLoopCommonModes, NSTimer
from AppKit import (
    NSAlert, NSApplication, NSApplicationActivationPolicyAccessory, NSBackingStoreBuffered,
    NSColor, NSControlStateValueOff, NSControlStateValueOn, NSEvent, NSEventModifierFlagControl,
    NSFloatingWindowLevel, NSImage, NSMenu, NSMenuItem, NSModalResponseOK, NSOpenPanel, NSScreen,
    NSStatusBar, NSVariableStatusItemLength, NSView, NSWindow,
    NSWindowCollectionBehaviorCanJoinAllSpaces, NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorIgnoresCycle, NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
)
from PyObjCTools import AppHelper

APP_NAME = "GifOverlay"
CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".gif_overlay_config.json")
SUPPORT_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", APP_NAME)
LOG_FILE = os.path.join(os.path.expanduser("~"), "Library", "Logs", "GifOverlay.log")
LAUNCH_AGENT = os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", "local.gifoverlay.plist")
FILE_TYPES = ["gif", "apng", "png"]

# Animațiile mici stau în memorie ca imagini gata de afișat. Peste limita asta (cadre RGBA
# decomprimate) trec în „mod streaming”: cadrele sunt ținute comprimate, la rezoluție
# completă, și decomprimate în paralel chiar înainte de afișare.
NORMAL_MODE_LIMIT = 150 * 1024 * 1024
PREFETCH = 12            # câte cadre pregătește din timp în mod streaming
MAX_LAG = 0.1            # secunde de întârziere recuperată fără a sări cadre
RESCALE_DELAY = 0.15     # secunde de așteptare după +/- înainte de redimensionare
SAVE_DELAY = 0.5         # secunde de așteptare înainte de scrierea configului

POOL = ThreadPoolExecutor(max_workers=max(2, min(8, os.cpu_count() or 2)))
PLAY_POOL = ThreadPoolExecutor(max_workers=4)

_SRGB = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
# octeții sunt B, G, R, A în memorie, cu alfa premultiplicat
_BITMAP_INFO = Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little


# ---------------------------------------------------------------------------
# Utilitare Cocoa
# ---------------------------------------------------------------------------
class _Callback(NSObject):
    """Ține o funcție Python ca țintă pentru NSTimer / NSMenuItem."""

    def initWithFunc_(self, func):
        self = objc.super(_Callback, self).init()
        if self is not None:
            self.func = func
        return self

    def fire_(self, sender):
        try:
            self.func()
        except Exception:
            log_exception()


def call_later(seconds, func):
    """Ca after() din Tk. Rulează și cât timp e deschis un meniu (NSRunLoopCommonModes)."""
    cb = _Callback.alloc().initWithFunc_(func)
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
        max(0.0, seconds), cb, "fire:", None, False)
    NSRunLoop.mainRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
    return timer


def call_in_ui(func):
    """Sigur de apelat din orice fir: funcția rulează pe firul principal."""
    AppHelper.callAfter(func)


def log_exception():
    import traceback
    traceback.print_exc()


def primary_height():
    return NSScreen.screens()[0].frame().size.height


# ---------------------------------------------------------------------------
# Pregătirea cadrelor (aceeași logică ca pe Windows)
# ---------------------------------------------------------------------------
def display_size(base_size, scale):
    return (max(20, int(base_size[0] * scale)), max(20, int(base_size[1] * scale)))


def resize_img(img, size):
    if size == img.size:
        return img
    if size[0] < img.width:
        return img.resize(size, Image.Resampling.BILINEAR, reducing_gap=2.0)
    return img.resize(size, Image.Resampling.BICUBIC)


def flip_img(img, flip_h, flip_v):
    if flip_h:
        img = ImageOps.mirror(img)
    if flip_v:
        img = ImageOps.flip(img)
    return img


def to_bgra(img, size, flip_h=False, flip_v=False):
    return flip_img(resize_img(img, size), flip_h, flip_v).tobytes("raw", "BGRa")


def from_bgra(data, size):
    return Image.frombytes("RGBa", size, data, "raw", "BGRa")


def make_cgimage(data, size):
    """Octeți BGRA premultiplicați -> CGImage (se poate face pe orice fir)."""
    w, h = size
    provider = Quartz.CGDataProviderCreateWithCFData(NSData.dataWithBytes_length_(data, len(data)))
    return Quartz.CGImageCreate(w, h, 8, 32, w * 4, _SRGB, _BITMAP_INFO, provider, None, False,
                                Quartz.kCGRenderingIntentDefault)


def unpack_frame(data, size, flip):
    """Mod streaming, pe PLAY_POOL: decomprimă un cadru, aplică oglindirea, face CGImage."""
    raw = zlib.decompress(data)
    if flip[0] or flip[1]:
        raw = flip_img(from_bgra(raw, size), *flip).tobytes("raw", "BGRa")
    return make_cgimage(raw, size)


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
    with Image.open(path) as img:
        w, h = img.size
        n = getattr(img, "n_frames", 1)
        streaming = n * w * h * 4 > NORMAL_MODE_LIMIT
        size = display_size((w, h), scale)

        def process(f):
            if streaming:
                src = zlib.compress(f.tobytes("raw", "BGRa"), 1)
                disp = None if size == (w, h) else zlib.compress(to_bgra(f, size), 1)
                return src, disp
            return f, make_cgimage(to_bgra(f, size, flip_h, flip_v), size)

        sources, displays, durations = [], [], []
        pending = deque()

        def collect():
            src, disp = pending.popleft().result()
            sources.append(src)
            displays.append(disp)

        for frame in ImageSequence.Iterator(img):
            if not is_current():
                return None
            pending.append(POOL.submit(process, frame.convert("RGBA")))
            durations.append(frame_duration(frame))
            while len(pending) > 32:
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
    size = display_size(base_size, scale)
    if streaming:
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
            return make_cgimage(to_bgra(src, size, flip_h, flip_v), size)

    out = list(POOL.map(one, sources))
    if not is_current() or any(f is None for f in out):
        return None
    return {"frames": out, "size": size,
            "flip": (flip_h, flip_v) if streaming else (False, False)}


# ---------------------------------------------------------------------------
# Fereastra unui GIF
# ---------------------------------------------------------------------------
class OverlayWindow(NSWindow):
    def canBecomeKeyWindow(self):
        return True      # altfel o fereastră fără margini nu primește taste

    def canBecomeMainWindow(self):
        return False


class OverlayView(NSView):
    """Primește mouse-ul și tastele; conținutul e în layer (CGImage)."""

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True      # se poate trage din primul click, fără să activezi întâi aplicația

    def mouseDown_(self, event):
        if event.modifierFlags() & NSEventModifierFlagControl:   # ⌃-click = click dreapta
            self.widget.show_context_menu(event, self)
            return
        self.widget.start_move()

    def mouseDragged_(self, event):
        self.widget.do_move()

    def mouseUp_(self, event):
        self.widget.manager.save_state()

    def rightMouseDown_(self, event):
        self.widget.show_context_menu(event, self)

    def keyDown_(self, event):
        w = self.widget
        chars = event.charactersIgnoringModifiers() or ""
        code = event.keyCode()
        if chars in ("+", "=") or code == 126:        # 126 = săgeată sus
            w.change_scale(0.1)
        elif chars == "-" or code == 125:             # 125 = săgeată jos
            w.change_scale(-0.1)
        elif chars.lower() == "h":
            w.set_flip(h=not w.flip_h)
        elif chars.lower() == "v":
            w.set_flip(v=not w.flip_v)
        else:
            objc.super(OverlayView, self).keyDown_(event)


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
        self.hidden = False

        self.sources = []
        self.base_size = None
        self.streaming = False
        self.frames = []
        self.frame_size = None
        self.play_flip = (False, False)
        self.prefetch = {}
        self.durations = []
        self.current_frame = 0
        self.next_due = 0.0
        self.anim_timer = None
        self.rescale_timer = None
        self.job_id = 0
        self.closed = False
        self.loading = False
        self.drag_offset = None
        self.shown_once = False
        self.top_left = (x, y)      # poziția cerută, până la primul cadru (știm mărimea abia atunci)

        rect = NSMakeRect(0, 0, 1, 1)
        self.win = OverlayWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)
        self.win.setOpaque_(False)
        self.win.setBackgroundColor_(NSColor.clearColor())
        self.win.setHasShadow_(False)
        self.win.setLevel_(NSFloatingWindowLevel)
        self.win.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary |
            NSWindowCollectionBehaviorIgnoresCycle | NSWindowCollectionBehaviorFullScreenAuxiliary)
        self.win.setReleasedWhenClosed_(False)
        self.win.setAlphaValue_(alpha)
        self.view = OverlayView.alloc().initWithFrame_(rect)
        self.view.widget = self
        self.view.setWantsLayer_(True)
        layer = self.view.layer()
        layer.setContentsGravity_(Quartz.kCAGravityResize)
        layer.setActions_({"contents": None, "bounds": None, "position": None})  # fără animații implicite
        self.win.setContentView_(self.view)
        self.win.makeFirstResponder_(self.view)
        self.apply_click_through(manager.click_through)

        self.load_gif(path)
        if hidden:
            self.set_hidden(True, save=False)

    # ----- poziție (coordonate stânga-sus, ca pe Windows; Cocoa are originea jos-stânga) -----
    def get_top_left(self):
        if not self.shown_once:
            return self.top_left
        f = self.win.frame()
        return (int(f.origin.x), int(primary_height() - f.origin.y - f.size.height))

    def set_frame(self, top_left, size):
        x, y = top_left
        w, h = size
        self.win.setFrame_display_(NSMakeRect(x, primary_height() - y - h, w, h), False)

    # ----- încărcare și pregătire -----
    def _new_job(self):
        self.job_id += 1
        my_id = self.job_id
        return lambda: not self.closed and self.job_id == my_id

    def load_gif(self, path):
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
                    call_in_ui(lambda: self._load_failed(path, e))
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
                    self.render_scaled_frames()
                self.manager.save_state()

            call_in_ui(apply)

        threading.Thread(target=work, daemon=True).start()

    def _load_failed(self, path, error):
        self.loading = False
        print(f"Nu pot încărca {path}: {error}", file=sys.stderr)
        if not self.frames and not self.closed:
            self.close()

    def render_scaled_frames(self):
        if not self.sources or self.loading:
            return
        is_current = self._new_job()
        args = (self.sources, self.base_size, self.scale, self.flip_h, self.flip_v, self.streaming)

        def work():
            frames = render_frames(*args, is_current)
            if frames is not None:
                call_in_ui(lambda: is_current() and self._swap_frames(frames, restart=False))

        threading.Thread(target=work, daemon=True).start()

    def _swap_frames(self, frameset, restart):
        for fut in self.prefetch.values():
            fut.cancel()
        self.prefetch = {}
        self.frames = frameset["frames"]
        self.play_flip = frameset["flip"]
        new_size = frameset["size"]
        if new_size != self.frame_size:
            top_left = self.get_top_left()
            self.frame_size = new_size
            self.set_frame(top_left, new_size)       # colțul stânga-sus rămâne pe loc
        if restart or self.current_frame >= len(self.frames):
            self.current_frame = 0
        self._cancel_anim()
        self.next_due = time.perf_counter()
        self.animate()

    def schedule_rescale(self):
        if self.rescale_timer:
            self.rescale_timer.invalidate()
        self.rescale_timer = call_later(RESCALE_DELAY, self._do_rescale)

    def _do_rescale(self):
        self.rescale_timer = None
        self.render_scaled_frames()

    # ----- redare -----
    def _cancel_anim(self):
        if self.anim_timer:
            self.anim_timer.invalidate()
            self.anim_timer = None

    def _streamed_frame(self, i):
        n = len(self.frames)
        window = {(i + k) % n for k in range(min(PREFETCH, n))}
        for j in list(self.prefetch):
            if j not in window:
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
        self.anim_timer = None
        if not self.frames or self.closed or self.hidden:
            return
        n = len(self.frames)
        now = time.perf_counter()
        if now - self.next_due > 0.25:
            self.next_due = now
        # O întârziere mică (timer, alte ferestre) se recuperează afișând cadrele imediat,
        # fără să sară vreunul. Doar dacă rămâne în urmă cu peste MAX_LAG (PC supraîncărcat)
        # sare cadrele expirate, ca viteza animației să rămână cea din fișier.
        while n > 1 and now - (self.next_due + self.durations[self.current_frame] / 1000) > MAX_LAG:
            self.next_due += self.durations[self.current_frame] / 1000
            self.current_frame = (self.current_frame + 1) % n
        i = self.current_frame

        if self.streaming:
            image = self._streamed_frame(i)
            if image is None:
                self.anim_timer = call_later(0.002, self.animate)
                return
        else:
            image = self.frames[i]
        self.view.layer().setContents_(image)
        if not self.shown_once:
            self.shown_once = True
            self.win.orderFrontRegardless()

        if n == 1:
            return      # imagine statică: odată afișată, nu mai e nimic de redesenat
        self.next_due += self.durations[i] / 1000
        self.current_frame = (i + 1) % n
        self.anim_timer = call_later(max(0.001, self.next_due - time.perf_counter()), self.animate)

    # ----- interacțiune -----
    def start_move(self):
        if self.locked:
            self.drag_offset = None
            return
        mouse = NSEvent.mouseLocation()
        origin = self.win.frame().origin
        self.drag_offset = (mouse.x - origin.x, mouse.y - origin.y)

    def do_move(self):
        if self.locked or self.drag_offset is None:
            return
        mouse = NSEvent.mouseLocation()
        self.win.setFrameOrigin_((mouse.x - self.drag_offset[0], mouse.y - self.drag_offset[1]))

    def show_context_menu(self, event, view):
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        self.manager.fill_widget_menu(menu, self, context=True)
        NSMenu.popUpContextMenu_withEvent_forView_(menu, event, view)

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
        self.schedule_rescale()
        self.manager.save_state()

    def set_alpha(self, alpha):
        self.alpha = round(alpha, 2)
        self.win.setAlphaValue_(self.alpha)
        self.manager.save_state()

    def set_locked(self, locked):
        self.locked = locked
        self.manager.save_state()

    def apply_click_through(self, enabled):
        self.win.setIgnoresMouseEvents_(bool(enabled))

    def set_hidden(self, hidden, save=True):
        if hidden == self.hidden or self.closed:
            return
        self.hidden = hidden
        if hidden:
            self._cancel_anim()
            self.win.orderOut_(None)
        else:
            if self.shown_once:
                self.win.orderFrontRegardless()
            self.next_due = time.perf_counter()
            if self.frames and not self.anim_timer:
                self.animate()
        if save:
            self.manager.save_state()

    def center_on_screen(self):
        self.set_hidden(False)
        screen = NSScreen.mainScreen().visibleFrame()
        w, h = self.frame_size or (200, 200)
        self.win.setFrameOrigin_((screen.origin.x + (screen.size.width - w) / 2,
                                  screen.origin.y + (screen.size.height - h) / 2))
        self.manager.save_state()

    def change_gif(self):
        paths = self.manager.choose_files(multiple=False)
        if paths:
            self.load_gif(paths[0])

    def display_name(self):
        name = os.path.basename(self.path)
        return name if len(name) <= 40 else name[:37] + "..."

    def get_state(self):
        x, y = self.get_top_left()
        return {"path": self.path, "x": x, "y": y, "scale": self.scale, "alpha": self.alpha,
                "locked": self.locked, "flip_h": self.flip_h, "flip_v": self.flip_v,
                "hidden": self.hidden}

    def close(self):
        if self.closed:
            return
        self.closed = True
        for fut in self.prefetch.values():
            fut.cancel()
        self._cancel_anim()
        if self.rescale_timer:
            self.rescale_timer.invalidate()
        self.win.orderOut_(None)
        self.win.close()
        self.manager.remove_widget(self)


# ---------------------------------------------------------------------------
# Scurtătură globală ⌃⇧G prin Carbon (nu cere permisiuni de Accesibilitate)
# ---------------------------------------------------------------------------
class GlobalHotkey:
    kVK_ANSI_G = 5
    shiftKey, controlKey = 0x0200, 0x1000

    def __init__(self, callback):
        self.callback = callback
        self.ok = False
        try:
            carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")

            class EventTypeSpec(ctypes.Structure):
                _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]

            class EventHotKeyID(ctypes.Structure):
                _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]

            handler_t = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
            carbon.InstallEventHandler.argtypes = [ctypes.c_void_p, handler_t, ctypes.c_uint32,
                                                   ctypes.POINTER(EventTypeSpec), ctypes.c_void_p,
                                                   ctypes.c_void_p]
            carbon.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, EventHotKeyID,
                                                   ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]

            def on_hotkey(next_handler, event, user_data):
                call_in_ui(self.callback)
                return 0

            self._handler = handler_t(on_hotkey)          # trebuie ținut în viață
            target = carbon.GetApplicationEventTarget()
            spec = EventTypeSpec(int.from_bytes(b"keyb", "big"), 5)   # kEventHotKeyPressed
            self._ref = ctypes.c_void_p()
            st1 = carbon.InstallEventHandler(target, self._handler, 1, ctypes.byref(spec), None, None)
            st2 = carbon.RegisterEventHotKey(self.kVK_ANSI_G, self.controlKey | self.shiftKey,
                                             EventHotKeyID(int.from_bytes(b"GIFO", "big"), 1),
                                             target, 0, ctypes.byref(self._ref))
            self.ok = st1 == 0 and st2 == 0
            if not self.ok:
                print(f"Scurtătura ⌃⇧G nu a putut fi înregistrată ({st1}, {st2})", file=sys.stderr)
        except Exception:
            log_exception()


# ---------------------------------------------------------------------------
# Aplicația: iconița din bara de meniu, configurare, pornire la login
# ---------------------------------------------------------------------------
class _MenuDelegate(NSObject):
    def menuNeedsUpdate_(self, menu):
        try:
            self.manager.fill_status_menu(menu)
        except Exception:
            log_exception()


class GifOverlayManager:
    def __init__(self):
        self.widgets = []
        self.click_through = False
        self.save_timer = None
        self.alive = True
        self._actions = []       # țintele elementelor de meniu (NSMenuItem le ține doar slab)

    def start(self):
        self.status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.status_item.button().setImage_(self.make_status_image())
        self.status_item.button().setToolTip_("GIF Overlay")
        self.status_menu = NSMenu.alloc().init()
        self.status_menu.setAutoenablesItems_(False)
        self.menu_delegate = _MenuDelegate.alloc().init()
        self.menu_delegate.manager = self
        self.status_menu.setDelegate_(self.menu_delegate)     # meniul se reface la fiecare deschidere
        self.status_item.setMenu_(self.status_menu)

        self.hotkey = GlobalHotkey(self.toggle_click_through)
        self.load_state()
        if not self.widgets:
            call_later(0.3, self.add_gif_dialog)

    def make_status_image(self):
        # imagine „template”: macOS o colorează singur pentru tema deschisă/întunecată
        img = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((3, 3, 33, 33), radius=8, outline=(0, 0, 0, 255), width=3)
        d.polygon([(13, 10), (13, 26), (26, 18)], fill=(0, 0, 0, 255))
        import io
        buf = io.BytesIO()
        img.save(buf, "PNG")
        ns = NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue())))
        ns.setSize_((18, 18))
        ns.setTemplate_(True)
        return ns

    # ----- construirea meniurilor -----
    def _add(self, menu, title, func=None, checked=None, enabled=True, submenu=None, key=""):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, "fire:" if func else None, key)
        if func:
            target = _Callback.alloc().initWithFunc_(func)
            self._actions.append(target)
            item.setTarget_(target)
        if checked is not None:
            item.setState_(NSControlStateValueOn if checked else NSControlStateValueOff)
        item.setEnabled_(enabled)
        if submenu is not None:
            item.setSubmenu_(submenu)
        menu.addItem_(item)
        return item

    def _submenu(self):
        m = NSMenu.alloc().init()
        m.setAutoenablesItems_(False)
        return m

    def fill_widget_menu(self, menu, w, context=False):
        add = lambda *a, **k: self._add(menu, *a, **k)
        if not context:
            add("Vizibil", lambda: w.set_hidden(not w.hidden), checked=not w.hidden)
        add("Adu în centrul ecranului", w.center_on_screen)
        menu.addItem_(NSMenuItem.separatorItem())
        sizes = self._submenu()
        for p in (25, 50, 75, 100, 150, 200, 300):
            self._add(sizes, f"{p}%", lambda p=p: w.set_scale(p / 100), checked=abs(w.scale - p / 100) < 0.001)
        add("Mărime", submenu=sizes)
        add("Mărește (+)", lambda: w.change_scale(0.15))
        add("Micșorează (-)", lambda: w.change_scale(-0.15))
        opac = self._submenu()
        for p in (100, 85, 70, 50, 30):
            self._add(opac, f"{p}%", lambda p=p: w.set_alpha(p / 100), checked=abs(w.alpha - p / 100) < 0.001)
        add("Opacitate", submenu=opac)
        add("Oglindire orizontală (H)", lambda: w.set_flip(h=not w.flip_h), checked=w.flip_h)
        add("Oglindire verticală (V)", lambda: w.set_flip(v=not w.flip_v), checked=w.flip_v)
        add("Blochează poziția", lambda: w.set_locked(not w.locked), checked=w.locked)
        menu.addItem_(NSMenuItem.separatorItem())
        if context:
            add("Ascunde (îl readuci din bara de meniu)", lambda: w.set_hidden(True))
            add("Activează click-through (⌃⇧G)", lambda: self.set_click_through(True))
            add("Adaugă încă un GIF...", self.add_gif_dialog)
        add("Schimbă fișierul...", w.change_gif)
        add("Închide acest GIF", w.close)
        if context:
            menu.addItem_(NSMenuItem.separatorItem())
            add("Închide aplicația", self.quit_all)

    def fill_status_menu(self, menu):
        menu.removeAllItems()
        self._actions = []
        for w in list(self.widgets):
            sub = self._submenu()
            self.fill_widget_menu(sub, w)
            self._add(menu, w.display_name() + ("  (ascuns)" if w.hidden else ""), submenu=sub)
        if not self.widgets:
            self._add(menu, "Niciun GIF deschis", enabled=False)
        menu.addItem_(NSMenuItem.separatorItem())
        self._add(menu, "Adaugă GIF...", self.add_gif_dialog)
        self._add(menu, "Arată / ascunde toate", self.toggle_all_hidden, enabled=bool(self.widgets))
        self._add(menu, "Mod click-through (⌃⇧G)", self.toggle_click_through, checked=self.click_through)
        self._add(menu, "Pornește la login", lambda: self.set_startup(not self.is_startup_enabled()),
                  checked=self.is_startup_enabled())
        menu.addItem_(NSMenuItem.separatorItem())
        self._add(menu, "Închide aplicația", self.quit_all, key="q")

    # ----- acțiuni -----
    def choose_files(self, multiple=True):
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        panel = NSOpenPanel.openPanel()
        panel.setTitle_("Alege unul sau mai multe fișiere GIF / APNG")
        panel.setAllowsMultipleSelection_(multiple)
        panel.setCanChooseDirectories_(False)
        panel.setAllowedFileTypes_(FILE_TYPES)
        if panel.runModal() != NSModalResponseOK:
            return []
        return [str(u.path()) for u in panel.URLs()]

    def add_gif_dialog(self):
        for i, path in enumerate(self.choose_files()):
            self.create_widget(path, x=150 + i * 40, y=150 + i * 40)

    def set_click_through(self, enabled):
        self.click_through = enabled
        for w in self.widgets:
            w.apply_click_through(enabled)
        self.save_state()

    def toggle_click_through(self):
        self.set_click_through(not self.click_through)

    def toggle_all_hidden(self):
        hide = any(not w.hidden for w in self.widgets)
        for w in self.widgets:
            w.set_hidden(hide, save=False)
        self.save_state()

    def create_widget(self, path, x=150, y=150, scale=1.0, alpha=1.0, locked=False,
                      flip_h=False, flip_v=False, hidden=False):
        if os.path.exists(path):
            self.widgets.append(GifWidget(self, path, x=x, y=y, scale=scale, alpha=alpha,
                                          locked=locked, flip_h=flip_h, flip_v=flip_v, hidden=hidden))
            self.save_state()

    def remove_widget(self, widget):
        if widget in self.widgets:
            self.widgets.remove(widget)
            self.save_state()

    # ----- configurare -----
    def save_state(self):
        if not self.alive:
            return
        if self.save_timer:
            self.save_timer.invalidate()
        self.save_timer = call_later(SAVE_DELAY, self.save_now)

    def save_now(self):
        if self.save_timer:
            self.save_timer.invalidate()
        self.save_timer = None
        data = {"click_through": self.click_through, "widgets": [w.get_state() for w in self.widgets]}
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
            items = data if isinstance(data, list) else data.get("widgets", [])
            if isinstance(data, dict):
                self.click_through = data.get("click_through", False)
            for item in items:
                self.create_widget(path=item["path"], x=item.get("x", 150), y=item.get("y", 150),
                                   scale=item.get("scale", 1.0), alpha=item.get("alpha", 1.0),
                                   locked=item.get("locked", False), flip_h=item.get("flip_h", False),
                                   flip_v=item.get("flip_v", False), hidden=item.get("hidden", False))
        except (OSError, ValueError, KeyError):
            log_exception()

    # ----- pornire la login (LaunchAgent) -----
    def startup_program(self):
        if getattr(sys, "frozen", False):
            # .../GifOverlay.app/Contents/MacOS/GifOverlay -> .../GifOverlay.app
            app = os.path.abspath(os.path.join(os.path.dirname(sys.executable), "..", ".."))
            return ["/usr/bin/open", "-a", app]
        return [sys.executable, os.path.abspath(__file__)]

    def is_startup_enabled(self):
        return os.path.exists(LAUNCH_AGENT)

    def set_startup(self, enable):
        if enable:
            os.makedirs(os.path.dirname(LAUNCH_AGENT), exist_ok=True)
            with open(LAUNCH_AGENT, "wb") as f:
                plistlib.dump({"Label": "local.gifoverlay", "ProgramArguments": self.startup_program(),
                               "RunAtLoad": True}, f)
        elif os.path.exists(LAUNCH_AGENT):
            os.remove(LAUNCH_AGENT)

    def quit_all(self):
        if not self.alive:
            return
        self.save_now()
        self.alive = False
        for w in self.widgets:
            w.closed = True
        NSApplication.sharedApplication().terminate_(None)


class AppDelegate(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        try:
            self.manager.start()
        except Exception:
            log_exception()

    def applicationShouldTerminate_(self, app):
        if self.manager.alive:
            self.manager.save_now()
        return 1   # NSTerminateNow


def setup_logging():
    """Ca aplicație .app nu există terminal: mesajele și erorile merg în ~/Library/Logs."""
    if not getattr(sys, "frozen", False):
        return
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        log = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        log.write(f"\n=== pornire {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
        sys.stdout = sys.stderr = log
    except OSError:
        pass


_instance_lock = None


def already_running():
    """Un singur exemplar, printr-un fișier blocat cât timp rulează aplicația."""
    global _instance_lock
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    _instance_lock = open(os.path.join(SUPPORT_DIR, "instance.lock"), "w")
    try:
        fcntl.flock(_instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


def main():
    setup_logging()
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)   # fără iconiță în Dock
    if already_running():
        app.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_("GIF Overlay rulează deja")
        alert.setInformativeText_("Caută iconița din bara de meniu, sus în dreapta ecranului.")
        alert.runModal()
        return
    delegate = AppDelegate.alloc().init()
    delegate.manager = GifOverlayManager()
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()

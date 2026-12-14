"""Game Clipper - record or clip just the game window (no overlays)."""
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
ICON_PATH = APP_DIR / "shadow_icon.ico"
OLD_CONFIG = Path.home() / "Videos" / "Game Clipper App" / "config.json"
LIB = APP_DIR / "lib"
if not (LIB / "customtkinter").exists() and (APP_DIR / "lib.zip").exists():
    import zipfile
    zipfile.ZipFile(APP_DIR / "lib.zip").extractall(LIB)
sys.path.insert(0, str(LIB))
sys.path.insert(0, str(APP_DIR))

DEFAULTS = {
    "clip_seconds": 30,
    "fps": 60,
    "quality": 20,
    "save_folder": str(Path.home() / "Videos" / "Game Clipper"),
    "audio": {"game": {"on": True, "vol": 100},
              "pc": {"on": False, "vol": 100, "device": "", "device_name": ""},
              "mic": {"on": False, "vol": 100, "device": "", "device_name": "",
                      "ptt": False, "ptt_keys": []},
              "apps": {}},
    "capture_mode": "window",
    "show_cursor": False,
    "instant_replay": False,
    "hotkey_record": "alt+f9",
    "hotkey_clip": "alt+f10",
    "audio_offset_ms": 0,
    "last_source": "",
    "pipeline_hint": 0,
    "ffmpeg_path": "",
}

CLIP_LENGTHS = [10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 420, 600, 900, 1200]


def fmt_len(sec):
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m" if not s else f"{m}m {s}s"


# colours
BG, CARD, CARD2, BORDER = "#0e1014", "#171a21", "#1f232c", "#2a2f3a"
FG, DIM, FAINT = "#eceef3", "#9aa1ae", "#5d6472"
ACCENT, ACCENT_H = "#7c5cff", "#6a49f0"
RED, RED_H, RED_DARK = "#ef4444", "#dc2626", "#7f1d1d"
GREEN = "#22c55e"


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        src = CONFIG_PATH if CONFIG_PATH.exists() else OLD_CONFIG     # carry over old settings
        saved = json.loads(src.read_text(encoding="utf-8"))
        if "audio" in saved and "system" in saved["audio"] and "pc" not in saved["audio"]:
            saved["audio"]["pc"] = saved["audio"].pop("system")
        for k, v in saved.items():
            if k == "audio" and isinstance(v, dict):
                for ak, av in v.items():
                    if isinstance(av, dict) and isinstance(cfg["audio"].get(ak), dict):
                        cfg["audio"][ak].update(av)
            else:
                cfg[k] = v
    except Exception:
        pass
    m = cfg["audio"]["mic"]
    if not m.get("ptt_keys") and int(m.get("ptt_vk") or 0) > 0:
        m["ptt_keys"] = [{"vk": int(m["ptt_vk"]), "name": m.get("ptt_name") or "Key"}]
    m.pop("ptt_vk", None)
    m.pop("ptt_name", None)
    return cfg


def save_cfg(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


# ------------------------------------------------------------ hotkeys
MOD_NAMES = [(0x2, "ctrl"), (0x4, "shift"), (0x1, "alt"), (0x8, "win")]


def parse_hotkey(spec):
    mods, vk = 0, None
    for part in (spec or "").lower().replace(" ", "").split("+"):
        if part == "alt":
            mods |= 0x1
        elif part in ("ctrl", "control"):
            mods |= 0x2
        elif part == "shift":
            mods |= 0x4
        elif part == "win":
            mods |= 0x8
        elif part.startswith("vk") and part[2:].isdigit():
            vk = int(part[2:])
        elif part.startswith("f") and part[1:].isdigit():
            vk = 0x6F + int(part[1:])
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
    return mods, vk


def make_hotkey(mods, vk):
    parts = [n for bit, n in MOD_NAMES if mods & bit]
    if 0x70 <= vk <= 0x87:
        key = f"f{vk - 0x6F}"
    elif 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        key = chr(vk).lower()
    else:
        key = f"vk{vk}"
    return "+".join(parts + [key])


def hotkey_label(spec):
    import engine
    mods, vk = parse_hotkey(spec)
    if vk is None:
        return "Not set"
    parts = [n.capitalize() for bit, n in MOD_NAMES if mods & bit]
    return " + ".join(parts + [engine.key_name(vk)])


class Hotkeys:
    """Global hotkeys (work while you're in game). Can be changed while running."""
    WM_RELOAD, WM_PAUSE = 0x8001, 0x8002

    def __init__(self, get_bindings, q):
        self.get_bindings, self.q = get_bindings, q
        self.tid = None
        self.ready = threading.Event()
        if os.name == "nt":
            threading.Thread(target=self._run, daemon=True).start()
            self.ready.wait(2)

    def _register(self, report=True):
        import ctypes
        u = ctypes.windll.user32
        for i in range(1, 10):
            u.UnregisterHotKey(None, i)
        self.actions = {}
        for i, (spec, action) in enumerate(self.get_bindings(), 1):
            mods, vk = parse_hotkey(spec)
            if vk is None:
                continue
            if u.RegisterHotKey(None, i, mods | 0x4000, vk):
                self.actions[i] = action
            elif report:
                self.q.put(("log", f"Hotkey {hotkey_label(spec)} is already used by another app - "
                                   "pick a different one."))

    def _run(self):
        import ctypes
        import ctypes.wintypes as wt
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        msg = wt.MSG()
        u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)        # create the message queue
        self.tid = k.GetCurrentThreadId()
        self._register()
        self.ready.set()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312 and msg.wParam in self.actions:
                self.q.put(("hotkey", self.actions[msg.wParam]))
            elif msg.message == self.WM_RELOAD:
                self._register()
            elif msg.message == self.WM_PAUSE:
                for i in range(1, 10):
                    u.UnregisterHotKey(None, i)
                self.actions = {}

    def _post(self, m):
        if self.tid:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self.tid, m, 0, 0)

    def reload(self):
        self._post(self.WM_RELOAD)

    def pause(self):
        self._post(self.WM_PAUSE)


def beep(kind="ok"):
    if os.name == "nt":
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_OK if kind == "ok" else winsound.MB_ICONHAND)
        except Exception:
            pass


# ---------------------------------------------------------------- app
class App:
    def __init__(self):
        import customtkinter as ctk
        import engine
        self.ctk, self.engine_mod = ctk, engine
        ctk.set_appearance_mode("dark")
        self.cfg = load_cfg()
        self.q = queue.Queue()
        self.eng = engine.CaptureEngine(self.cfg, lambda k, d: self.q.put((k, d)))
        self.sources, self.windows, self.monitors = [], [], []
        self.pending_record = False
        self.rec_t0 = None
        self.wanted_exe = None
        self._audio_job = None
        self._restart_after_rec = False
        self.speakers, self.mics = [], []

        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Shadow.GameClipper")
            except Exception:
                pass
        r = self.root = ctk.CTk(fg_color=BG)
        r.title("Game Clipper")
        self.set_icon()
        r.after(300, self.set_icon)          # CustomTkinter swaps in its own icon after ~200 ms
        r.geometry("1120x720")
        r.minsize(1000, 660)
        self.F = lambda size=13, w="normal": ctk.CTkFont(family="Segoe UI", size=size, weight=w)

        # ---- header
        head = ctk.CTkFrame(r, fg_color="transparent")
        head.pack(fill="x", padx=24, pady=(18, 8))
        ctk.CTkLabel(head, text="◉", text_color=ACCENT, font=self.F(26, "bold")).pack(side="left")
        ctk.CTkLabel(head, text="  Game Clipper", text_color=FG, font=self.F(22, "bold")).pack(side="left")
        self.status = ctk.CTkLabel(head, text="  Idle  ", fg_color=CARD2, corner_radius=12,
                                   text_color=DIM, font=self.F(12, "bold"), height=28)
        self.status.pack(side="right")
        ctk.CTkButton(head, text="Open clips folder", width=140, height=30, corner_radius=10,
                      fg_color=CARD2, hover_color=BORDER, font=self.F(12, "bold"),
                      command=self.open_folder).pack(side="right", padx=(0, 10))
        self.talk_dot = ctk.CTkLabel(head, text="", text_color=GREEN, font=self.F(12, "bold"))
        self.talk_dot.pack(side="right", padx=12)

        body = ctk.CTkFrame(r, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=24, pady=(0, 18))
        body.grid_columnconfigure(0, weight=5, uniform="c")
        body.grid_columnconfigure(1, weight=6, uniform="c")
        body.grid_rowconfigure(0, weight=1)
        left = ctk.CTkFrame(body, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        right = ctk.CTkFrame(body, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=(10, 0))

        self.build_capture_card(left)
        self.build_buttons(left)
        self.build_settings_card(left)
        self.build_log(right)
        self.sound_card = self.card(right, fill="both", expand=True)
        self.build_sound_card()

        r.protocol("WM_DELETE_WINDOW", self.on_close)
        r.report_callback_exception = self.on_callback_error

        prob = self.eng.problem()
        if prob:
            self.write_log(prob)
            self.set_status("Setup needed", RED)
            if os.name == "nt":
                r.after(500, self.offer_ffmpeg_install, prob)
        else:
            hw = self.eng.caps.get("hw_encoder") or "CPU (no GPU encoder found)"
            self.write_log(f"Ready. Video encoder: {hw}.")
        self.hotkeys = Hotkeys(lambda: [(self.cfg["hotkey_record"], "record"),
                                        (self.cfg["hotkey_clip"], "clip")], self.q)
        self.refresh_sources()
        if self.cfg["instant_replay"] and self.current_source():
            self.start_capture()
        r.after(100, self.poll)
        r.after(3000, self.watch)

    def change_hotkey(self, key):
        if getattr(self, "_hk_waiting", None):
            return
        self._hk_waiting = key
        self.hk_btns[key].configure(text="Press keys...", fg_color=ACCENT)
        self.write_log("Press the new hotkey, e.g. Alt+F9 or Ctrl+Shift+R (Esc = cancel).")
        self.hotkeys.pause()                      # so the old hotkey doesn't fire while choosing
        threading.Thread(target=lambda: self.q.put(
            ("hotkey_set", (key, self.engine_mod.wait_for_combo(10.0)))), daemon=True).start()

    def finish_hotkey(self, key, combo):
        self._hk_waiting = None
        other = "hotkey_clip" if key == "hotkey_record" else "hotkey_record"
        if combo:
            spec = make_hotkey(*combo)
            if spec == self.cfg[other]:
                self.write_log(f"{hotkey_label(spec)} is already the other hotkey - pick another.")
            else:
                self.cfg[key] = spec
                save_cfg(self.cfg)
                self.write_log(f"Hotkey set: {hotkey_label(spec)}")
        else:
            self.write_log("Hotkey not changed.")
        self.hk_btns[key].configure(text=hotkey_label(self.cfg[key]), fg_color="#2c2550")
        self.hotkeys.reload()

    def on_callback_error(self, exc, val, tb):
        err = "".join(traceback.format_exception(exc, val, tb))
        try:
            (APP_DIR / "clipper_error.txt").write_text(err, encoding="utf-8")
        except Exception:
            pass
        self.write_log(f"Something went wrong: {val}")

    def set_icon(self):
        if os.name == "nt" and ICON_PATH.exists():
            try:
                self.root.iconbitmap(str(ICON_PATH))
            except Exception:
                pass

    FFMPEG_URL = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                  "ffmpeg-master-latest-win64-gpl.zip")

    def offer_ffmpeg_install(self, prob):
        from tkinter import messagebox
        if messagebox.askyesno("Game Clipper", prob + "\n\nDownload FFmpeg now? It's free, about "
                               "200 MB, and only needed once. Game Clipper will be ready when "
                               "it finishes."):
            self.set_status("Downloading FFmpeg...", ACCENT)
            self.write_log("Downloading FFmpeg (about 200 MB)...")
            threading.Thread(target=self.download_ffmpeg, daemon=True).start()

    def download_ffmpeg(self):
        import shutil
        import urllib.request
        import zipfile
        dest = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GameClipper" / "ffmpeg"
        dest.mkdir(parents=True, exist_ok=True)
        tmp = dest / "ffmpeg_download.zip"
        try:
            req = urllib.request.Request(self.FFMPEG_URL, headers={"User-Agent": "GameClipper"})
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                got, last = 0, 0.0
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if time.time() - last > 0.4:
                        last = time.time()
                        self.q.put(("dl", (got, total)))
            self.q.put(("dl", (-1, 0)))
            with zipfile.ZipFile(tmp) as z:
                name = next(n for n in z.namelist() if n.lower().endswith("/bin/ffmpeg.exe"))
                part = dest / "ffmpeg.exe.part"
                with z.open(name) as src, open(part, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
            os.replace(part, dest / "ffmpeg.exe")
            self.q.put(("dl_done", str(dest / "ffmpeg.exe")))
        except Exception as ex:
            self.q.put(("dl_fail", str(ex)))
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def ffmpeg_ready(self, path):
        e = self.engine_mod
        self.eng.ff = e.find_ffmpeg(self.cfg.get("ffmpeg_path", ""))
        self.eng.caps = e.ffmpeg_capabilities(self.eng.ff) if self.eng.ff else {}
        prob = self.eng.problem()
        if prob:
            self.write_log("FFmpeg downloaded, but: " + prob)
            self.set_status("Setup needed", RED)
            return
        hw = self.eng.caps.get("hw_encoder") or "CPU (no GPU encoder found)"
        self.write_log(f"FFmpeg is ready. Video encoder: {hw}.")
        self.set_status("Idle", DIM)
        beep()
        if self.cfg["instant_replay"] and self.current_source():
            self.start_capture()

    # ================================================================ layout
    def card(self, parent, title=None, sub=None, **pack):
        ctk = self.ctk
        c = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16, border_width=1, border_color=BORDER)
        pack.setdefault("fill", "x")
        c.pack(pady=(0, 14), **pack)
        if title:
            ctk.CTkLabel(c, text=title, text_color=FG, font=self.F(15, "bold")).pack(
                anchor="w", padx=18, pady=(14, 0))
        if sub:
            ctk.CTkLabel(c, text=sub, text_color=DIM, font=self.F(12), justify="left").pack(
                anchor="w", padx=18, pady=(0, 6))
        return c

    def build_capture_card(self, parent):
        ctk = self.ctk
        c = self.card(parent, "What to capture")
        self.mode_seg = ctk.CTkSegmentedButton(
            c, values=["Game window", "Whole screen"], command=self.on_mode, height=34,
            font=self.F(13, "bold"), selected_color=ACCENT, selected_hover_color=ACCENT_H,
            unselected_color=CARD2, unselected_hover_color=BORDER, fg_color=CARD2, corner_radius=10)
        self.mode_seg.pack(fill="x", padx=18, pady=(10, 10))
        self.mode_seg.set("Whole screen" if self.cfg["capture_mode"] == "monitor" else "Game window")

        self.mode_area = ctk.CTkFrame(c, fg_color="transparent")
        self.mode_area.pack(fill="x", padx=18)
        # window picker
        self.win_frame = ctk.CTkFrame(self.mode_area, fg_color="transparent")
        row = ctk.CTkFrame(self.win_frame, fg_color="transparent")
        row.pack(fill="x")
        self.win_menu = ctk.CTkOptionMenu(row, values=["Loading..."], command=self.on_window_pick,
                                          height=36, corner_radius=10, fg_color=CARD2,
                                          button_color=CARD2, button_hover_color=BORDER,
                                          dropdown_fg_color=CARD2, dropdown_hover_color=BORDER,
                                          font=self.F(13), dropdown_font=self.F(12),
                                          dynamic_resizing=False, anchor="w")
        self.win_menu.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(row, text="↻", width=36, height=36, corner_radius=10, fg_color=CARD2,
                      hover_color=BORDER, font=self.F(16, "bold"),
                      command=self.refresh_all).pack(side="left", padx=(8, 0))
        ctk.CTkLabel(self.win_frame, text="Only the game is recorded - Crosshair X, Discord and "
                                          "stat overlays stay out.", text_color=DIM,
                     font=self.F(12), wraplength=420, justify="left").pack(anchor="w", pady=(8, 0))
        # screen picker
        self.mon_frame = ctk.CTkFrame(self.mode_area, fg_color="transparent")
        self.mon_tiles = ctk.CTkFrame(self.mon_frame, fg_color="transparent")
        self.mon_tiles.pack(fill="x")
        ctk.CTkLabel(self.mon_frame, text="Records everything on that screen, overlays included.",
                     text_color=DIM, font=self.F(12)).pack(anchor="w", pady=(8, 0))
        self.sel_monitor = None
        ctk.CTkFrame(c, fg_color="transparent", height=14).pack()

    def build_buttons(self, parent):
        ctk = self.ctk
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=(0, 14))
        row.grid_columnconfigure((0, 1), weight=1, uniform="b")
        self.rec_btn = ctk.CTkButton(row, text="●   Start Recording", height=58, corner_radius=14,
                                     fg_color=RED, hover_color=RED_H, font=self.F(16, "bold"),
                                     command=self.toggle_record)
        self.rec_btn.grid(row=0, column=0, sticky="ew", padx=(0, 7))
        self.clip_btn = ctk.CTkButton(row, text="", height=58, corner_radius=14, fg_color=ACCENT,
                                      hover_color=ACCENT_H, font=self.F(16, "bold"),
                                      command=self.save_clip)
        self.clip_btn.grid(row=0, column=1, sticky="ew", padx=(7, 0))
        self.update_clip_label()

    def build_settings_card(self, parent):
        ctk = self.ctk
        c = self.card(parent, "Settings")
        inner = ctk.CTkFrame(c, fg_color="transparent")
        inner.pack(fill="x", padx=18, pady=(8, 14))
        inner.grid_columnconfigure(1, weight=1)
        self.replay_sw = self.switch(inner, "Instant replay  (always keep a clip ready)",
                                     self.cfg["instant_replay"], self.on_replay_toggle)
        self.replay_sw.grid(row=0, column=0, columnspan=3, sticky="w", pady=4)
        self.cursor_sw = self.switch(inner, "Show mouse cursor", self.cfg["show_cursor"],
                                     self.on_option)
        self.cursor_sw.grid(row=1, column=0, columnspan=3, sticky="w", pady=4)

        ctk.CTkLabel(inner, text="Clip length", text_color=FG, font=self.F(13)).grid(
            row=2, column=0, sticky="w", pady=(10, 4))
        self.len_lbl = ctk.CTkLabel(inner, text="", text_color=DIM, font=self.F(13, "bold"), width=64)
        self.len_lbl.grid(row=2, column=2, sticky="e", pady=(10, 4))
        cur = min(range(len(CLIP_LENGTHS)), key=lambda i: abs(CLIP_LENGTHS[i] - self.cfg["clip_seconds"]))
        self.cfg["clip_seconds"] = CLIP_LENGTHS[cur]
        self.len_slider = ctk.CTkSlider(inner, from_=0, to=len(CLIP_LENGTHS) - 1,
                                        number_of_steps=len(CLIP_LENGTHS) - 1,
                                        button_color=ACCENT, button_hover_color=ACCENT_H,
                                        progress_color=ACCENT, fg_color=CARD2,
                                        command=self.on_len)
        self.len_slider.set(cur)
        self.len_slider.grid(row=2, column=1, sticky="ew", padx=12, pady=(10, 4))
        self.len_lbl.configure(text=fmt_len(self.cfg["clip_seconds"]))

        ctk.CTkLabel(inner, text="Frame rate", text_color=FG, font=self.F(13)).grid(
            row=3, column=0, sticky="w", pady=(8, 4))
        self.fps_seg = ctk.CTkSegmentedButton(
            inner, values=["30", "60", "120"], command=lambda v: self.on_option(), height=30,
            selected_color=ACCENT, selected_hover_color=ACCENT_H, unselected_color=CARD2,
            unselected_hover_color=BORDER, fg_color=CARD2, font=self.F(12, "bold"), corner_radius=8)
        self.fps_seg.set(str(self.cfg["fps"]))
        self.fps_seg.grid(row=3, column=1, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        foot = ctk.CTkFrame(c, fg_color=CARD2, corner_radius=12)
        foot.pack(fill="x", padx=18, pady=(0, 16))
        foot.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(foot, text="Hotkeys  (click to change)", text_color=DIM,
                     font=self.F(12, "bold")).grid(row=0, column=0, columnspan=2, sticky="w",
                                                   padx=12, pady=(8, 2))
        self.hk_btns = {}
        for row, (key, what) in enumerate([("hotkey_record", "Start / stop recording"),
                                           ("hotkey_clip", "Save clip")], 1):
            ctk.CTkLabel(foot, text=what, text_color=FG, font=self.F(12)).grid(
                row=row, column=0, sticky="w", padx=12, pady=3)
            b = ctk.CTkButton(foot, text=hotkey_label(self.cfg[key]), width=190, height=28,
                              corner_radius=14, fg_color="#2c2550", hover_color=ACCENT,
                              border_width=1, border_color=ACCENT, font=self.F(12, "bold"),
                              command=lambda k=key: self.change_hotkey(k))
            b.grid(row=row, column=1, sticky="e", padx=10, pady=(3, 10 if row == 2 else 3))
            self.hk_btns[key] = b


    def build_log(self, parent):
        self.log = self.ctk.CTkTextbox(parent, height=110, fg_color=CARD, border_color=BORDER,
                                       border_width=1, corner_radius=12, text_color=DIM,
                                       font=self.ctk.CTkFont(family="Consolas", size=11),
                                       wrap="word", state="disabled")
        self.log.pack(side="bottom", fill="x")

    def switch(self, parent, text, value, cmd):
        sw = self.ctk.CTkSwitch(parent, text=text, command=cmd, progress_color=ACCENT,
                                button_color=FG, button_hover_color="#ffffff", fg_color=BORDER,
                                text_color=FG, font=self.F(13))
        if value:
            sw.select()
        return sw

    # ---------------------------------------------------------------- sound card
    def build_sound_card(self):
        ctk = self.ctk
        c = self.sound_card
        for w in c.winfo_children():
            w.destroy()
        a = self.cfg["audio"]
        try:
            self.speakers, self.mics = self.engine_mod.list_audio_devices()
        except Exception:
            self.speakers, self.mics = [], []
        try:
            apps = self.engine_mod.list_audio_apps()
        except Exception:
            apps = []
        top = ctk.CTkFrame(c, fg_color="transparent")
        top.pack(fill="x", padx=18, pady=(14, 4))
        ctk.CTkLabel(top, text="Sounds in your clips", text_color=FG,
                     font=self.F(15, "bold")).pack(side="left")
        ctk.CTkLabel(top, text="switch on what you want  •  sliders set volume",
                     text_color=DIM, font=self.F(12)).pack(side="right")

        pc_on = a["pc"].get("on")
        self.sound_row(c, "Game sound", "Only the game you picked", a["game"],
                       disabled=pc_on)

        # microphone
        m = a["mic"]
        mic_box = self.sound_row(c, "Microphone", None, m)
        self.device_menu(mic_box, m, self.mics, "Default mic").pack(fill="x", padx=14, pady=(0, 6))
        ptt = ctk.CTkFrame(mic_box, fg_color="transparent")
        ptt.pack(fill="x", padx=14, pady=(0, 10))
        self.ptt_sw = self.switch(ptt, "Push to talk", m.get("ptt"), self.on_ptt_toggle)
        self.ptt_sw.pack(side="left", anchor="n", pady=3)
        self.ptt_keys_frame = ctk.CTkFrame(ptt, fg_color="transparent")
        self.ptt_keys_frame.pack(side="right", anchor="e")
        self.build_ptt_chips()

        # pc sound
        p = a["pc"]
        pc_box = self.sound_row(c, "PC sound", "Everything playing on this output",
                                p, toggle_cb=lambda: self.root.after(10, self.build_sound_card))
        self.device_menu(pc_box, p, self.speakers, "Default output").pack(
            fill="x", padx=14, pady=(0, 10))

        lbl = "Other apps  (only that app's sound)"
        if pc_on:
            lbl = "Other apps  (off - PC sound already includes everything)"
        ctk.CTkLabel(c, text=lbl, text_color=DIM, font=self.F(12, "bold")).pack(
            anchor="w", padx=20, pady=(6, 2))
        sc = ctk.CTkScrollableFrame(c, fg_color="transparent", height=120,
                                    scrollbar_button_color=BORDER)
        sc.pack(fill="both", expand=True, padx=10, pady=(0, 12))
        apps_cfg = a.setdefault("apps", {})
        known = {x["exe"].lower() for x in apps}
        for exe in list(apps_cfg):
            if exe.lower() not in known:
                apps.append({"exe": exe, "name": Path(exe).stem + "  (not running)"})
        if not apps:
            ctk.CTkLabel(sc, text="No apps found - open Discord etc. and press ↻",
                         text_color=FAINT, font=self.F(12)).pack(pady=10)
        for app in apps:
            node = apps_cfg.get(app["exe"]) or {"on": False, "vol": 100}
            apps_cfg[app["exe"]] = node
            self.sound_row(sc, app["name"], app["exe"], node, disabled=pc_on, compact=True)

    def sound_row(self, parent, title, sub, node, disabled=False, compact=False, toggle_cb=None):
        ctk = self.ctk
        box = ctk.CTkFrame(parent, fg_color=CARD2, corner_radius=12)
        box.pack(fill="x", padx=14 if not compact else 4, pady=(6 if not compact else 3))
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=8 if not compact else 5)
        sw = ctk.CTkSwitch(row, text="", width=46, progress_color=ACCENT, button_color=FG,
                           fg_color=BORDER)
        if node.get("on"):
            sw.select()

        def toggled():
            node["on"] = bool(sw.get())
            self.schedule_audio_restart()
            if toggle_cb:
                toggle_cb()
        sw.configure(command=toggled)
        sw.pack(side="left")
        txt = ctk.CTkFrame(row, fg_color="transparent")
        txt.pack(side="left", padx=(2, 8))
        ctk.CTkLabel(txt, text=title, text_color=FAINT if disabled else FG,
                     font=self.F(13, "bold"), anchor="w").pack(anchor="w")
        if sub:
            ctk.CTkLabel(txt, text=sub, text_color=FAINT, font=self.F(11), anchor="w").pack(anchor="w")
        pct = ctk.CTkLabel(row, text=f"{int(node.get('vol', 100))}%", width=44, text_color=DIM,
                           font=self.F(12, "bold"))
        pct.pack(side="right")

        def moved(v):
            node["vol"] = int(v)
            pct.configure(text=f"{int(v)}%")
        sl = ctk.CTkSlider(row, from_=0, to=200, number_of_steps=40, width=150,
                           button_color=ACCENT, button_hover_color=ACCENT_H, progress_color=ACCENT,
                           fg_color=BORDER, command=moved)
        sl.set(node.get("vol", 100))
        sl.bind("<ButtonRelease-1>", lambda e: save_cfg(self.cfg))
        sl.pack(side="right", padx=6)
        if disabled:
            sw.configure(state="disabled")
        return box

    def device_menu(self, parent, node, devices, default_label):
        names = [default_label] + [d["name"] + ("  (default)" if d.get("default") else "")
                                   for d in devices]
        ids = [""] + [d["id"] for d in devices]
        cur = default_label
        if node.get("device") in ids:
            cur = names[ids.index(node["device"])]

        def chosen(v):
            i = names.index(v)
            node["device"] = ids[i]
            node["device_name"] = "" if i == 0 else devices[i - 1]["name"]
            self.schedule_audio_restart()
        m = self.ctk.CTkOptionMenu(parent, values=names, command=chosen, height=30,
                                   corner_radius=8, fg_color=BORDER, button_color=BORDER,
                                   button_hover_color=FAINT, dropdown_fg_color=CARD2,
                                   dropdown_hover_color=BORDER, font=self.F(12),
                                   dropdown_font=self.F(12), dynamic_resizing=False, anchor="w")
        m.set(cur)
        return m

    def build_ptt_chips(self):
        ctk = self.ctk
        f = self.ptt_keys_frame
        for w in f.winfo_children():
            w.destroy()
        keys = self.cfg["audio"]["mic"].setdefault("ptt_keys", [])
        for i, k in enumerate(keys):
            ctk.CTkButton(f, text=f"{k['name']}   \u00d7", width=10, height=28, corner_radius=14,
                          fg_color="#2c2550", hover_color=RED_DARK, border_width=1,
                          border_color=ACCENT, font=self.F(12, "bold"),
                          command=lambda i=i: self.root.after(1, self.remove_ptt_key, i)).grid(
                row=i // 3, column=i % 3, padx=3, pady=2, sticky="e")
        self.ptt_add_btn = ctk.CTkButton(f, text="+ Add key", width=90, height=28, corner_radius=14,
                                         fg_color=BORDER, hover_color=FAINT, font=self.F(12, "bold"),
                                         command=self.add_ptt_key)
        n = len(keys)
        self.ptt_add_btn.grid(row=n // 3, column=n % 3, padx=3, pady=2, sticky="e")

    def keys_text(self):
        keys = self.cfg["audio"]["mic"].get("ptt_keys") or []
        return " or ".join(k["name"] for k in keys) or "your key"

    def on_ptt_toggle(self):
        m = self.cfg["audio"]["mic"]
        m["ptt"] = bool(self.ptt_sw.get())
        save_cfg(self.cfg)
        if m["ptt"] and not m.get("ptt_keys"):
            self.add_ptt_key()
        self.write_log("Push to talk " + (f"on - mic only records while you hold {self.keys_text()}."
                                          if m["ptt"] else "off."))

    def add_ptt_key(self):
        if getattr(self, "_waiting_key", False):
            return
        self._waiting_key = True
        self.ptt_add_btn.configure(text="Press a key...", fg_color=ACCENT)
        self.write_log("Press the key or mouse button to add for push to talk (8 seconds).")
        threading.Thread(target=lambda: self.q.put(
            ("ptt_key", self.engine_mod.wait_for_key(8.0))), daemon=True).start()

    def remove_ptt_key(self, i):
        keys = self.cfg["audio"]["mic"].get("ptt_keys") or []
        if 0 <= i < len(keys):
            k = keys.pop(i)
            self.write_log(f"Removed push-to-talk key {k['name']}.")
            save_cfg(self.cfg)
        self.build_ptt_chips()

    # ================================================================ helpers
    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S   ") + text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_status(self, text, color=DIM):
        self.status.configure(text=f"  {text}  ", text_color=color)

    def update_clip_label(self):
        self.clip_btn.configure(text=f"✂   Save Clip  ({fmt_len(self.cfg['clip_seconds'])})")

    # ================================================================ sources
    def refresh_sources(self):
        try:
            self.sources = self.engine_mod.list_sources()
        except Exception as e:
            self.write_log(f"Could not list windows: {e}")
            self.sources = []
        self.windows = [s for s in self.sources if s["kind"] == "window"]
        self.monitors = [s for s in self.sources if s["kind"] == "monitor"]
        labels = [s["label"] for s in self.windows] or ["No windows found - open your game, press ↻"]
        self.win_menu.configure(values=labels)
        cur = self.win_menu.get()
        if cur not in labels:
            key = self.cfg.get("last_source", "")
            pick = next((s["label"] for s in self.windows if self.source_key(s) == key), labels[0])
            self.win_menu.set(pick)
        self.build_monitor_tiles()
        self.show_mode()

    def build_monitor_tiles(self):
        ctk = self.ctk
        for w in self.mon_tiles.winfo_children():
            w.destroy()
        key = self.cfg.get("last_source", "")
        if self.sel_monitor is None or self.sel_monitor not in [m["name"] for m in self.monitors]:
            self.sel_monitor = next((m["name"] for m in self.monitors if self.source_key(m) == key),
                                    self.monitors[0]["name"] if self.monitors else None)
        if not self.monitors:
            ctk.CTkLabel(self.mon_tiles, text="No screens found.", text_color=DIM).pack()
        for i, m in enumerate(self.monitors):
            sel = m["name"] == self.sel_monitor
            main = "  \u2022  main" if m["primary"] else ""
            t = ctk.CTkButton(
                self.mon_tiles, height=76, corner_radius=12, border_width=2,
                border_color=ACCENT if sel else BORDER, fg_color="#241d4a" if sel else CARD2,
                hover_color=BORDER, font=self.F(13, "bold"), text_color=FG,
                text=f"{m['name']}\n{m['w']}x{m['h']}{main}",
                command=lambda n=m["name"]: self.root.after(1, self.on_monitor_pick, n))
            t.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 6, 0))
            self.mon_tiles.grid_columnconfigure(i, weight=1, uniform="m")

    def show_mode(self):
        if self.cfg["capture_mode"] == "monitor":
            self.win_frame.pack_forget()
            self.mon_frame.pack(fill="x")
        else:
            self.mon_frame.pack_forget()
            self.win_frame.pack(fill="x")

    def source_key(self, s):
        if s["kind"] == "window":
            return "exe:" + s["exe"].lower()
        return "monitor:" + s["name"]

    def current_source(self):
        if self.cfg["capture_mode"] == "monitor":
            return next((m for m in self.monitors if m["name"] == self.sel_monitor), None)
        return next((s for s in self.windows if s["label"] == self.win_menu.get()), None)

    def on_mode(self, value):
        self.cfg["capture_mode"] = "monitor" if value == "Whole screen" else "window"
        self.show_mode()
        self.source_changed()

    def on_window_pick(self, _):
        self.source_changed()

    def on_monitor_pick(self, name):
        self.sel_monitor = name
        self.build_monitor_tiles()
        self.source_changed()

    def source_changed(self):
        s = self.current_source()
        if not s:
            save_cfg(self.cfg)
            return
        self.cfg["last_source"] = self.source_key(s)
        self.cfg["pipeline_hint"] = 0
        save_cfg(self.cfg)
        self.write_log(f"Capture source: {s['label']}")
        if self.eng.running:
            was_rec = self.eng.recording

            def work():
                self.eng.stop()
                self.eng.start(s)
            threading.Thread(target=work, daemon=True).start()
            if was_rec:
                self.pending_record = True

    def refresh_all(self):
        self.refresh_sources()
        self.build_sound_card()
        self.write_log("Refreshed windows, screens and sound devices.")

    # ================================================================ capture control
    def start_capture(self):
        s = self.current_source()
        if not s:
            self.write_log("Pick a game window or a screen first.")
            return False
        if self.eng.problem():
            self.write_log(self.eng.problem())
            return False
        if not self.engine_mod.source_alive(s):
            self.refresh_sources()
            self.write_log("That window is gone - pick it again.")
            return False
        self.wanted_exe = s.get("exe")
        self.eng.start(s)
        return True

    def toggle_record(self):
        if self.eng.recording or self.pending_record:
            self.pending_record = False
            self.eng.stop_recording()
            if not self.replay_sw.get():
                threading.Thread(target=self.eng.stop, daemon=True).start()
            return
        if self.eng.running and self.eng.status == "running":
            self.eng.start_recording()
        else:
            if not self.eng.running and not self.start_capture():
                beep("err")
                return
            self.pending_record = True
            self.set_status("Starting...", ACCENT)

    def save_clip(self):
        if not self.eng.running and not self.eng.last_session_dir:
            self.write_log("Nothing to clip yet - turn on Instant replay (or start recording) first.")
            beep("err")
            return
        msg = self.eng.save_clip(self.cfg["clip_seconds"])
        if msg:
            self.write_log(msg)
            beep("err")
        else:
            self.write_log("Saving clip...")
            beep()

    def on_replay_toggle(self):
        self.cfg["instant_replay"] = bool(self.replay_sw.get())
        save_cfg(self.cfg)
        if self.cfg["instant_replay"]:
            if not self.eng.running:
                self.start_capture()
        elif not self.eng.recording and not self.pending_record and self.eng.running:
            threading.Thread(target=self.eng.stop, daemon=True).start()

    def on_option(self):
        fps = int(self.fps_seg.get() or 60)
        changed = self.cfg["show_cursor"] != bool(self.cursor_sw.get()) or self.cfg["fps"] != fps
        self.cfg["show_cursor"] = bool(self.cursor_sw.get())
        self.cfg["fps"] = fps
        save_cfg(self.cfg)
        if changed:
            self.restart_capture("Settings changed")

    def on_len(self, v):
        sec = CLIP_LENGTHS[int(round(v))]
        self.cfg["clip_seconds"] = sec
        self.len_lbl.configure(text=fmt_len(sec))
        self.update_clip_label()
        save_cfg(self.cfg)

    def schedule_audio_restart(self):
        save_cfg(self.cfg)
        if self._audio_job:
            self.root.after_cancel(self._audio_job)
        self._audio_job = self.root.after(900, lambda: self.restart_capture("Sound choices changed"))

    def restart_capture(self, why):
        self._audio_job = None
        if not self.eng.running:
            return
        if self.eng.recording:
            self.write_log(f"{why} - will apply after this recording.")
            self._restart_after_rec = True
            return
        self.write_log(f"{why} - restarting capture.")
        s = self.current_source()

        def work():
            self.eng.stop()
            if s:
                self.eng.start(s)
        threading.Thread(target=work, daemon=True).start()

    def open_folder(self):
        try:
            p = Path(os.path.expandvars(os.path.expanduser(self.cfg["save_folder"])))
            p.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.write_log(f"Could not open the clips folder: {e}")
            return
        self.write_log(f"Opening {p}")
        if os.name != "nt":
            return
        try:
            import ctypes
            import subprocess
            ctypes.windll.user32.AllowSetForegroundWindow(-1)   # let Explorer come to the front
            subprocess.Popen(["explorer.exe", str(p)], close_fds=True)
        except Exception:
            try:
                os.startfile(str(p))
            except Exception as e:
                self.write_log(f"Could not open the clips folder: {e}")

    # ================================================================ loop
    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                self.handle(kind, data)
        except queue.Empty:
            pass
        if self.eng.recording and self.rec_t0:
            s = int(time.time() - self.rec_t0)
            self.set_status(f"● REC  {s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}", RED)
        m = self.cfg["audio"]["mic"]
        talking = (m.get("on") and m.get("ptt")
                   and any(self.engine_mod.key_down(int(k["vk"])) for k in m.get("ptt_keys") or []))
        self.talk_dot.configure(text="\u25CF talking" if talking else "")
        self.root.after(150, self.poll)

    def handle(self, kind, data):
        if kind == "log":
            self.write_log(data)
        elif kind == "error":
            self.write_log("Problem: " + data)
            beep("err")
        elif kind == "hotkey":
            (self.toggle_record if data == "record" else self.save_clip)()
        elif kind == "hotkey_set":
            self.finish_hotkey(*data)
        elif kind == "dl":
            got, total = data
            if got < 0:
                self.set_status("Unpacking FFmpeg...", ACCENT)
            elif total:
                self.set_status(f"Downloading FFmpeg  {got * 100 // total}%", ACCENT)
            else:
                self.set_status(f"Downloading FFmpeg  {got >> 20} MB", ACCENT)
        elif kind == "dl_done":
            self.ffmpeg_ready(data)
        elif kind == "dl_fail":
            self.write_log(f"FFmpeg download failed: {data}. Check your internet and reopen "
                           "Game Clipper to try again.")
            self.set_status("Setup needed", RED)
            beep("err")
        elif kind == "ptt_key":
            self._waiting_key = False
            keys = self.cfg["audio"]["mic"].setdefault("ptt_keys", [])
            if data:
                vk = int(data)
                if any(int(k["vk"]) == vk for k in keys):
                    self.write_log(f"{self.engine_mod.key_name(vk)} is already a push-to-talk key.")
                else:
                    keys.append({"vk": vk, "name": self.engine_mod.key_name(vk)})
                    self.write_log(f"Push to talk now works with {self.keys_text()}.")
            else:
                self.write_log("No key pressed - nothing added.")
            save_cfg(self.cfg)
            self.build_ptt_chips()
        elif kind == "saved":
            what, path = data
            self.write_log(f"{what} saved: {Path(path).name}")
            beep()
        elif kind == "state":
            state, name = data
            if state == "starting":
                self.set_status("Starting...", ACCENT)
            elif state == "running":
                if self.pending_record:
                    self.pending_record = False
                    self.eng.start_recording()
                else:
                    self.set_status(f"● Replay ready  •  {name}", GREEN)
            elif state == "recording":
                self.rec_t0 = time.time()
                self.rec_btn.configure(text="■   Stop Recording", fg_color=RED_DARK,
                                       hover_color="#991b1b")
                self.write_log(f"Recording {name}...")
                beep()
            elif state == "rec_stopped":
                if self._restart_after_rec:
                    self._restart_after_rec = False
                    self.root.after(4000, lambda: self.restart_capture("Applying changes"))
                self.rec_t0 = None
                self.rec_btn.configure(text="●   Start Recording", fg_color=RED, hover_color=RED_H)
                self.write_log("Recording stopped - saving...")
                if self.eng.running:
                    self.set_status(f"● Replay ready  •  {name}", GREEN)
            elif state == "idle":
                self.pending_record = False
                self.rec_t0 = None
                self.rec_btn.configure(text="●   Start Recording", fg_color=RED, hover_color=RED_H)
                self.set_status("Idle", DIM)

    def watch(self):
        """Re-attach instant replay when the game is reopened."""
        try:
            if (self.cfg["instant_replay"] and not self.eng.running and self.wanted_exe
                    and self.cfg["capture_mode"] == "window"):
                for s in self.engine_mod.list_sources():
                    if s["kind"] == "window" and s["exe"].lower() == self.wanted_exe.lower():
                        self.refresh_sources()
                        self.win_menu.set(s["label"])
                        self.write_log(f"{s['exe']} is open again - capturing.")
                        self.start_capture()
                        break
        except Exception:
            pass
        self.root.after(3000, self.watch)

    def on_close(self):
        self.set_status("Closing...", DIM)
        self.root.update()
        try:
            self.eng.stop()
            self.eng.wait_saves()
        except Exception:
            pass
        save_cfg(self.cfg)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def already_running():
    """Only one Game Clipper at a time - bring the open one to the front instead."""
    if os.name != "nt":
        return False
    import ctypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    main._mutex = k32.CreateMutexW(None, False, "Local\\ShadowGameClipper")
    if k32.GetLastError() == 183:            # ERROR_ALREADY_EXISTS
        hwnd = u32.FindWindowW(None, "Game Clipper")
        if hwnd:
            u32.ShowWindow(hwnd, 9)
            u32.SetForegroundWindow(hwnd)
        return True
    return False


def main():
    if already_running():
        return
    try:
        App().run()
    except Exception:
        err = traceback.format_exc()
        (APP_DIR / "clipper_error.txt").write_text(err, encoding="utf-8")
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, "Game Clipper crashed:\n\n" + err[-1500:],
                                             "Game Clipper", 0x10)
        raise


if __name__ == "__main__":
    main()

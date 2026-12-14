"""Game Clipper capture engine.

Captures ONE window (game only - overlays such as Crosshair X, Discord or
stat overlays are separate windows and are left out) or a whole monitor,
using Windows Graphics Capture through FFmpeg's gfxcapture source.

Video is encoded continuously into short segments. From those segments we can
  * save the last N seconds (instant replay / clip), and
  * build a full recording between Start and Stop.
"""
import array
import glob
import math
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

IS_WIN = os.name == "nt"
TEST_MODE = os.environ.get("CLIPPER_TEST") == "1"   # used for testing off Windows
SEG = 2                                             # segment length in seconds

if IS_WIN:
    import ctypes
    import ctypes.wintypes as wt
    user32 = ctypes.windll.user32
    CREATE_NO_WINDOW = 0x08000000
    BELOW_NORMAL = 0x00004000
else:
    CREATE_NO_WINDOW = BELOW_NORMAL = 0


# --------------------------------------------------------------- helpers
def find_ffmpeg(cfg_path=""):
    cands = []
    if cfg_path:
        cands.append(cfg_path)
    home = os.environ.get("GAMECLIPPER_HOME", "")
    if home:                                   # ffmpeg bundled in the Game Clipper folder
        cands += [os.path.join(home, "ffmpeg", "ffmpeg.exe"), os.path.join(home, "ffmpeg.exe")]
    la = os.environ.get("LOCALAPPDATA", "")
    if la:                                     # ffmpeg the app downloaded itself
        cands.append(os.path.join(la, "GameClipper", "ffmpeg", "ffmpeg.exe"))
    here = Path(__file__).resolve().parent
    cands.append(str(here / "ffmpeg" / "bin" / ("ffmpeg.exe" if IS_WIN else "ffmpeg")))
    w = shutil.which("ffmpeg")
    if w:
        cands.append(w)
    la = os.environ.get("LOCALAPPDATA", "")
    if la:
        cands.append(os.path.join(la, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
        cands += sorted(glob.glob(os.path.join(
            la, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "bin", "ffmpeg.exe"),
            recursive=True), reverse=True)
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _run_text(args):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=20,
                           creationflags=CREATE_NO_WINDOW)
        return (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa
        return str(e)


def ffmpeg_capabilities(ff):
    filters = _run_text([ff, "-hide_banner", "-filters"])
    encoders = _run_text([ff, "-hide_banner", "-encoders"])
    hw = None
    for enc in ("h264_nvenc", "h264_amf", "h264_qsv"):
        if f" {enc} " in encoders:
            hw = enc
            break
    return {"gfxcapture": " gfxcapture " in filters, "hw_encoder": hw}


def safe_name(s, limit=40):
    out = "".join(ch if (ch.isalnum() or ch in " ._-") else " " for ch in s)
    out = " ".join(out.split())[:limit].strip(" .")
    return out or "Capture"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ------------------------------------------------------- windows helpers
if IS_WIN:
    kernel32 = ctypes.windll.kernel32

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                    ("szExeFile", wt.WCHAR * 260)]

    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    user32.GetAsyncKeyState.restype = ctypes.c_short


def processes():
    """[(pid, parent_pid, exe_name)] without any extra packages."""
    if not IS_WIN:
        return []
    out = []
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        return out
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((e.th32ProcessID, e.th32ParentProcessID, e.szExeFile))
            ok = kernel32.Process32NextW(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    return out


def key_down(vk):
    return IS_WIN and vk > 0 and bool(user32.GetAsyncKeyState(vk) & 0x8000)


KEY_NAMES = {0x01: "Mouse 1", 0x02: "Mouse 2", 0x04: "Mouse 3", 0x05: "Mouse 4", 0x06: "Mouse 5",
             0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x10: "Shift", 0x11: "Ctrl", 0x12: "Alt",
             0x14: "Caps Lock", 0x1B: "Esc", 0x20: "Space", 0xA0: "Left Shift", 0xA1: "Right Shift",
             0xA2: "Left Ctrl", 0xA3: "Right Ctrl", 0xA4: "Left Alt", 0xA5: "Right Alt",
             0xC0: "`", 0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
             0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}


def key_name(vk):
    if vk in KEY_NAMES:
        return KEY_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x60 <= vk <= 0x69:
        return f"Num {vk - 0x60}"
    return f"Key {vk}"


def wait_for_key(timeout=8.0, stop=None):
    """Return the first key / mouse button pressed anywhere (not left/right click)."""
    if not IS_WIN:
        return None
    skip = {0x01, 0x02, 0x10, 0x11, 0x12}       # generic shift/ctrl/alt -> use left/right ones
    held = {vk for vk in range(1, 255) if key_down(vk)}
    end = time.time() + timeout
    while time.time() < end and not (stop and stop.is_set()):
        for vk in range(1, 255):
            if vk in skip:
                continue
            down = key_down(vk)
            if down and vk not in held:
                return vk
            if not down:
                held.discard(vk)
        time.sleep(0.01)
    return None


def wait_for_combo(timeout=10.0):
    """Wait for a keyboard shortcut. Returns (modifiers, vk) or None (Esc / timeout)."""
    if not IS_WIN:
        return None
    modkeys = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C}
    held = {vk for vk in range(8, 255) if key_down(vk)}
    end = time.time() + timeout
    while time.time() < end:
        for vk in range(8, 255):
            if vk in modkeys:
                continue
            down = key_down(vk)
            if down and vk not in held:
                if vk == 0x1B:
                    return None
                mods = ((0x1 if key_down(0x12) else 0) | (0x2 if key_down(0x11) else 0) |
                        (0x4 if key_down(0x10) else 0) |
                        (0x8 if key_down(0x5B) or key_down(0x5C) else 0))
                return (mods, vk)
            if not down:
                held.discard(vk)
        time.sleep(0.01)
    return None


# ------------------------------------------------------- source listing
def list_sources():
    """Return capture sources: game/app windows first, then screens."""
    if not IS_WIN:
        return [{"kind": "window", "hwnd": 1, "pid": 1, "exe": "test.exe", "title": "Test game",
                 "name": "Test game", "label": "Test game  -  test.exe"},
                {"kind": "monitor", "hmonitor": 1, "name": "Screen 1", "w": 1920, "h": 1080,
                 "primary": True, "label": "Screen 1  (main)  1920x1080"},
                {"kind": "monitor", "hmonitor": 2, "name": "Screen 2", "w": 1920, "h": 1080,
                 "primary": False, "label": "Screen 2  1920x1080"}]
    my_pid = os.getpid()
    names = {pid: exe for pid, _, exe in processes()}
    wins, mons = [], []
    try:
        dwmapi = ctypes.windll.dwmapi
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def cb(hwnd, _):
            try:
                if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):
                    return True
                if user32.GetWindowLongW(hwnd, -20) & 0x80:      # tool window
                    return True
                cloaked = ctypes.c_int(0)
                dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
                if cloaked.value:
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n == 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                r = wt.RECT()
                user32.GetClientRect(hwnd, ctypes.byref(r))
                if r.right < 200 or r.bottom < 150:
                    return True
                pid = wt.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == my_pid:
                    return True
                exe = names.get(pid.value, "?")
                if exe.lower() in ("textinputhost.exe", "applicationframehost.exe",
                                   "shellexperiencehost.exe", "searchhost.exe"):
                    return True
                wins.append({"kind": "window", "hwnd": int(hwnd), "pid": pid.value,
                             "title": buf.value, "exe": exe, "name": safe_name(buf.value),
                             "label": f"{buf.value[:60]}  -  {exe}"})
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        pass

    try:
        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT),
                        ("dwFlags", wt.DWORD), ("szDevice", wt.WCHAR * 32)]

        MONENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC,
                                         ctypes.POINTER(wt.RECT), wt.LPARAM)
        found = []

        def mcb(hmon, hdc, rect, _):
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
            rc = mi.rcMonitor
            found.append((rc.left, rc.top, int(hmon), rc.right - rc.left, rc.bottom - rc.top,
                          bool(mi.dwFlags & 1)))
            return True

        user32.EnumDisplayMonitors(None, None, MONENUMPROC(mcb), 0)
        for i, (x, y, hm, w, h, prim) in enumerate(sorted(found), 1):   # left to right
            mons.append({"kind": "monitor", "hmonitor": hm, "name": f"Screen {i}", "w": w, "h": h,
                         "primary": prim,
                         "label": f"Screen {i}{'  (main)' if prim else ''}  {w}x{h}"})
    except Exception:
        pass
    wins.sort(key=lambda s: s["title"].lower())
    return wins + mons


def source_alive(src):
    if src["kind"] == "window" and IS_WIN:
        return bool(user32.IsWindow(src["hwnd"]))
    return True


# ------------------------------------------------------------- audio
HELPER = Path(__file__).resolve().parent / "proc_audio.exe"
KNOWN_AUDIO_APPS = {"discord.exe": "Discord", "spotify.exe": "Spotify", "chrome.exe": "Chrome",
                    "msedge.exe": "Edge", "firefox.exe": "Firefox", "opera.exe": "Opera",
                    "opera_gx.exe": "Opera GX", "brave.exe": "Brave", "teamspeak.exe": "TeamSpeak",
                    "ts3client_win64.exe": "TeamSpeak 3", "steam.exe": "Steam", "vlc.exe": "VLC"}
SKIP_APPS = {"explorer.exe", "python.exe", "pythonw.exe", "pyw.exe", "py.exe", "claude.exe",
             "systemsettings.exe", "taskmgr.exe", "crosshairx.exe", "cmd.exe",
             "windowsterminal.exe", "conhost.exe", "?"}


def root_pid_for_exe(exe):
    """Top process of an app (e.g. the main Discord.exe), so its whole tree is captured."""
    exe_l = exe.lower()
    procs = [(pid, ppid) for pid, ppid, name in processes() if name.lower() == exe_l]
    if not procs:
        return None
    pids = {p for p, _ in procs}
    roots = [p for p, pp in procs if pp not in pids]
    return (roots or [procs[0][0]])[0]


def list_audio_apps():
    """Apps whose sound can be picked: windowed apps + known voice/music apps."""
    if not IS_WIN:
        return [{"exe": "discord.exe", "name": "Discord"}, {"exe": "spotify.exe", "name": "Spotify"}]
    seen = {}
    for s in list_sources():
        if s["kind"] == "window":
            e = s["exe"].lower()
            if e not in SKIP_APPS and e not in seen:
                seen[e] = {"exe": s["exe"], "name": KNOWN_AUDIO_APPS.get(e, Path(s["exe"]).stem)}
    for _, _, name in processes():
        e = name.lower()
        if e in KNOWN_AUDIO_APPS and e not in seen:
            seen[e] = {"exe": name, "name": KNOWN_AUDIO_APPS[e]}
    return sorted(seen.values(), key=lambda a: a["name"].lower())


def list_audio_devices():
    """Returns (speakers, mics): lists of {"id", "name", "default"}."""
    if not IS_WIN:
        return ([{"id": "spk1", "name": "Speakers (Realtek Audio)", "default": True},
                 {"id": "spk2", "name": "Headset Earphone (HyperX)", "default": False}],
                [{"id": "mic1", "name": "Microphone (HyperX QuadCast)", "default": True},
                 {"id": "mic2", "name": "Headset Microphone (HyperX)", "default": False}])
    spk, mic = [], []
    if not HELPER.exists():
        return spk, mic
    try:
        r = subprocess.run([str(HELPER), "list"], capture_output=True, timeout=10,
                           creationflags=CREATE_NO_WINDOW)
        for line in r.stdout.decode("utf-8", "ignore").splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                d = {"id": parts[2], "name": parts[3], "default": parts[1] == "1"}
                (spk if parts[0] == "spk" else mic).append(d)
    except Exception:
        pass
    return spk, mic


class BufferedAudio:
    """Base: something fills self.buf with s16le PCM; read() hands it out in real time."""
    label = "audio"

    def __init__(self, rate=48000, ch=2, volume_getter=None, gate=None):
        self.rate, self.ch, self.fb = rate, ch, ch * 2
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.volume = volume_getter or (lambda: 1.0)
        self.gate = gate

    def push(self, data):
        with self.lock:
            self.buf += data
            cap = self.rate * self.fb
            if len(self.buf) > cap:
                del self.buf[:len(self.buf) - cap]

    PRIME = 0.06          # seconds of audio kept as a cushion against late packets
    FADE = 0.006          # seconds - short fades so starts/stops never click

    def read(self, nbytes, max_backlog_bytes):
        """Hand out exactly nbytes. Never splices silence into the middle of sound:
        if data runs short we fade out, wait for a cushion to refill, then fade back in."""
        fb = self.fb
        prime = int(self.rate * self.PRIME) * fb
        fade_out = fade_in = False
        with self.lock:
            if not getattr(self, "_playing", False):
                if len(self.buf) >= prime + nbytes:
                    self._playing = True
                    fade_in = True
            if getattr(self, "_playing", False):
                limit = max(max_backlog_bytes, prime * 3)
                if len(self.buf) > limit + nbytes:           # too far behind -> catch up
                    drop = len(self.buf) - prime - nbytes
                    drop -= drop % fb
                    del self.buf[:drop]
                    fade_in = True
                reserve = int(self.rate * self.FADE) * fb      # always keep enough to fade out
                if len(self.buf) >= nbytes + reserve:
                    out = bytes(self.buf[:nbytes])
                    del self.buf[:nbytes]
                else:                                         # running dry: fade out smoothly
                    have = min(len(self.buf), nbytes)
                    have -= have % fb
                    out = bytes(self.buf[:have]) + b"\x00" * (nbytes - have)
                    del self.buf[:have]
                    self._playing = False
                    fade_out = have
            else:
                out = None
        if out is None:
            self._was_open = False
            return b"\x00" * nbytes
        # push-to-talk gate with fades
        open_now = self.gate() if self.gate is not None else True
        was_open = getattr(self, "_was_open", False)
        self._was_open = open_now
        if not open_now and not was_open:
            return b"\x00" * nbytes
        if open_now and not was_open:
            fade_in = True
        gate_close = (not open_now) and was_open
        v = self.volume()
        if v <= 0.001:
            return b"\x00" * nbytes
        if not (fade_in or fade_out or gate_close) and abs(v - 1.0) <= 0.01:
            return out
        a = array.array("h")
        a.frombytes(out)
        frames = len(a) // self.ch
        nf = max(1, int(self.rate * self.FADE))
        end = frames if not fade_out else fade_out // fb
        gains = [v] * frames
        if fade_in:
            for i in range(min(nf, frames)):
                gains[i] *= i / nf
        if gate_close:                                    # fade to silence over this chunk
            for i in range(frames):
                gains[i] *= max(0.0, 1 - i / nf)
        if fade_out:
            span = min(nf, end)
            for i in range(end - span, end):
                gains[i] *= max(0.0, (end - i) / span)
            for i in range(end, frames):
                gains[i] = 0.0
        ch = self.ch
        for i in range(frames):
            g = gains[i]
            if g != 1.0:
                for c in range(ch):
                    x = int(a[i * ch + c] * g)
                    a[i * ch + c] = 32767 if x > 32767 else (-32768 if x < -32768 else x)
        return a.tobytes()

    def flush(self):
        with self.lock:
            self.buf.clear()

    def close(self):
        pass


class HelperAudio(BufferedAudio):
    """Audio from proc_audio.exe: one app, a mic, or a speaker (loopback)."""

    def __init__(self, args, label, volume_getter=None, emit=None, gate=None):
        super().__init__(48000, 2, volume_getter, gate)
        self.label = label
        if not HELPER.exists():
            raise RuntimeError("proc_audio.exe is missing")
        self.proc = subprocess.Popen([str(HELPER)] + [str(a) for a in args],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=CREATE_NO_WINDOW)
        self.emit = emit
        self.closed = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        out = self.proc.stdout
        while True:
            data = out.read1(8192) if hasattr(out, "read1") else out.read(8192)
            if not data:
                break
            self.push(data)
        err = (self.proc.stderr.read() or b"").decode(errors="ignore").strip()
        if not self.closed and self.emit:
            self.emit("log", f"{self.label}: sound stopped ({err[-160:] or 'helper exited'})")

    def close(self):
        self.closed = True
        try:
            self.proc.kill()
        except Exception:
            pass


class FakeAudio(BufferedAudio):
    """Sine tone, only used for testing off Windows."""

    def __init__(self, freq=440, label="test tone", volume_getter=None, gate=None):
        super().__init__(48000, 2, volume_getter, gate)
        self.label, self.freq, self.n = label, freq, 0
        threading.Thread(target=self._gen, daemon=True).start()

    def _gen(self):
        while True:
            a = array.array("h")
            for i in range(4800):
                v = int(8000 * math.sin(2 * math.pi * self.freq * (self.n + i) / 48000))
                a.append(v)
                a.append(v)
            self.push(a.tobytes())
            self.n += 4800
            time.sleep(0.1)


def ptt_keys(mic_cfg):
    """List of {"vk", "name"} push-to-talk keys (handles the old single-key setting)."""
    keys = [k for k in (mic_cfg.get("ptt_keys") or []) if int(k.get("vk", 0)) > 0]
    if not keys and int(mic_cfg.get("ptt_vk") or 0) > 0:
        keys = [{"vk": int(mic_cfg["ptt_vk"]), "name": mic_cfg.get("ptt_name") or key_name(int(mic_cfg["ptt_vk"]))}]
    return keys


def make_ptt_gate(cfg, hold=0.3):
    """Mic passes only while the push-to-talk key is held (+ a short tail)."""
    state = {"last": 0.0}

    def gate():
        m = cfg.get("audio", {}).get("mic", {})
        if not m.get("ptt"):
            return True
        keys = ptt_keys(m)
        if not keys:
            return True
        now = time.time()
        if any(key_down(k["vk"]) for k in keys) or (TEST_MODE and m.get("_test_down")):
            state["last"] = now
            return True
        return now - state["last"] < hold
    return gate


def build_audio(cfg, src, emit):
    """Create the audio sources picked in the app. Returns a list of BufferedAudio."""
    a = cfg.get("audio") or {}

    def vol(*path):
        def g():
            node = cfg.get("audio", {})
            for k in path:
                node = node.get(k, {})
            return max(0.0, float(node.get("vol", 100))) / 100.0
        return g

    mic = a.get("mic", {})
    if TEST_MODE:
        out = [FakeAudio(440, "game (test)", vol("game"))]
        if mic.get("on"):
            out.append(FakeAudio(660, "mic (test)", vol("mic"), make_ptt_gate(cfg)))
        return out
    out = []

    def add(factory, label):
        try:
            out.append(factory())
        except Exception as e:
            emit("log", f"{label}: could not open ({e})")

    pc = a.get("pc", {})
    g = a.get("game", {})
    if pc.get("on"):
        dev = pc.get("device") or "default"
        add(lambda: HelperAudio(["loopback", dev], f"PC sound ({pc.get('device_name') or 'default'})",
                                vol("pc"), emit), "PC sound")
    else:
        if g.get("on", True):
            if src.get("kind") == "window" and src.get("pid"):
                add(lambda: HelperAudio(["pid", src["pid"]], f"Game sound ({src['exe']})",
                                        vol("game"), emit), "Game sound")
            elif src.get("kind") == "monitor":
                emit("log", "Game sound needs a game window - recording all PC sound for this screen.")
                add(lambda: HelperAudio(["loopback", "default"], "PC sound", vol("game"), emit),
                    "PC sound")
        for exe, conf in (a.get("apps") or {}).items():
            if not conf.get("on"):
                continue
            if (src.get("kind") == "window" and src.get("exe", "").lower() == exe.lower()
                    and g.get("on", True)):
                continue                                   # already captured as game sound
            pid = root_pid_for_exe(exe)
            if not pid:
                emit("log", f"{exe} isn't running - skipping its sound.")
                continue
            add(lambda pid=pid, exe=exe: HelperAudio(["pid", pid], exe, vol("apps", exe), emit), exe)
    if mic.get("on"):
        dev = mic.get("device") or "default"
        add(lambda: HelperAudio(["mic", dev], f"Mic ({mic.get('device_name') or 'default'})",
                                vol("mic"), emit, make_ptt_gate(cfg)), "Mic")
    return out


def audio_pump(sock, audio, stop_evt):
    """Feed audio to ffmpeg at exactly real-time speed (pads silence)."""
    start = time.perf_counter()
    sent = 0
    backlog = int(audio.rate * 0.15) * audio.fb
    while not stop_evt.is_set():
        due = int((time.perf_counter() - start) * audio.rate)
        n = due - sent
        if n > 0:
            try:
                sock.sendall(audio.read(n * audio.fb, backlog))
            except OSError:
                break
            sent += n
        time.sleep(0.01)
    try:
        sock.close()
    except OSError:
        pass


# ------------------------------------------------------------ engine
class CaptureEngine:
    def __init__(self, cfg, emit):
        """emit(kind, data): kind in log, state, saved, error"""
        self.cfg = cfg
        self.emit = emit
        self.ff = find_ffmpeg(cfg.get("ffmpeg_path", ""))
        self.caps = ffmpeg_capabilities(self.ff) if self.ff else {}
        self.source = None
        self.thread = None
        self.stop_evt = threading.Event()
        self.lock = threading.RLock()
        self.proc = None
        self.session_dir = None
        self.last_session_dir = None
        self.pinned = set()
        self.rec = None              # {"dir", "start", "name", "t0"}
        self.save_lock = threading.Lock()
        self.buffer_root = Path(tempfile.gettempdir()) / "GameClipper"
        shutil.rmtree(self.buffer_root, ignore_errors=True)
        self.buffer_root.mkdir(parents=True, exist_ok=True)
        self.status = "idle"

    # ---------------- checks
    def problem(self):
        if not self.ff:
            return "Game Clipper needs FFmpeg (free) to record, and it isn't installed."
        if not TEST_MODE and not self.caps.get("gfxcapture"):
            return "Your FFmpeg is too old - game-only capture needs FFmpeg 8 or newer."
        return None

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    @property
    def recording(self):
        return self.rec is not None

    # ---------------- pipelines
    def _pipelines(self):
        fps = int(self.cfg.get("fps", 60))
        if TEST_MODE:
            return [("Test (x264)", f"testsrc2=size=1280x720:rate={fps},format=yuv420p", "x264")]
        s = self.source
        cur = 1 if self.cfg.get("show_cursor") else 0
        if s["kind"] == "window":
            base = f"gfxcapture=hwnd={s['hwnd']}"
        else:
            base = f"gfxcapture=hmonitor={s['hmonitor']}"
        base += f":capture_cursor={cur}:max_framerate={fps}"
        even = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        hw = self.caps.get("hw_encoder")
        pl = []
        if hw:
            pl += [("GPU zero-copy (nv12)", f"{base},fps={fps},scale_d3d11=format=nv12", hw),
                   ("GPU zero-copy", f"{base},fps={fps}", hw),
                   ("GPU encode", f"{base},hwdownload,format=bgra,fps={fps},{even},format=nv12", hw)]
        pl.append(("CPU x264", f"{base},hwdownload,format=bgra,fps={fps},{even},format=yuv420p", "x264"))
        return pl

    def _encoder_args(self, enc):
        fps = int(self.cfg.get("fps", 60))
        q = int(self.cfg.get("quality", 20))
        gop = ["-g", str(fps * SEG), "-force_key_frames", f"expr:gte(t,n_forced*{SEG})"]
        if enc == "h264_nvenc":
            return ["-c:v", enc, "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", str(q),
                    "-b:v", "0", "-maxrate", "60M", "-bufsize", "120M", "-forced-idr", "1"] + gop
        if enc == "h264_amf":
            return ["-c:v", enc, "-quality", "balanced", "-rc", "cqp", "-qp_i", str(q),
                    "-qp_p", str(q + 2)] + gop
        if enc == "h264_qsv":
            return ["-c:v", enc, "-global_quality", str(q), "-look_ahead", "0"] + gop
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(q + 1)] + gop

    # ---------------- control
    def start(self, source):
        with self.lock:
            if self.running:
                self.stop()
            self.source = source
            self.stop_evt = threading.Event()
            self.thread = threading.Thread(target=self._supervise, args=(source, self.stop_evt),
                                           daemon=True)
            self.thread.start()

    def stop(self):
        with self.lock:
            if self.rec:
                self.stop_recording()
            self.stop_evt.set()
            self._quit_proc()
            t = self.thread
        if t:
            t.join(timeout=8)
        self.thread = None
        self._state("idle")

    def _state(self, s, detail=""):
        self.status = s
        self.emit("state", (s, detail))

    def _quit_proc(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.stdin.write(b"q")
                p.stdin.flush()
            except Exception:
                pass
            try:
                p.wait(timeout=4)
            except Exception:
                p.kill()

    def _launch(self, chain, enc, session, audios):
        cmd = [self.ff, "-hide_banner", "-loglevel", "warning", "-nostats", "-y"]
        ports = []
        off = float(self.cfg.get("audio_offset_ms", 0)) / 1000.0
        for au in audios:
            port = free_port()
            ports.append(port)
            if off:
                cmd += ["-itsoffset", f"{off:.3f}"]
            cmd += ["-f", "s16le", "-ar", str(au.rate), "-ac", str(au.ch),
                    "-i", f"tcp://127.0.0.1:{port}?listen=1"]
        graph = f"{chain}[v]"
        if audios:
            for i in range(len(audios)):
                graph += f";[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]"
            if len(audios) > 1:
                graph += (";" + "".join(f"[a{i}]" for i in range(len(audios)))
                          + f"amix=inputs={len(audios)}:normalize=0:dropout_transition=0,"
                            "alimiter=limit=0.95:level=0[aout]")
            else:
                graph += ";[a0]anull[aout]"
        cmd += ["-filter_complex", graph, "-map", "[v]"]
        if audios:
            cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"]
        cmd += self._encoder_args(enc)
        cmd += ["-f", "segment", "-segment_time", str(SEG), "-segment_format", "mpegts",
                "-reset_timestamps", "1", str(session / "seg_%06d.ts")]
        log = open(session / "ffmpeg.log", "wb")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log, stderr=log,
                                creationflags=CREATE_NO_WINDOW | BELOW_NORMAL)
        pump_stop = threading.Event()

        def connect(au, port):
            deadline = time.time() + 15
            while time.time() < deadline and proc.poll() is None and not pump_stop.is_set():
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=1)
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    au.flush()
                    audio_pump(s, au, pump_stop)
                    return
                except OSError:
                    time.sleep(0.05)
        for au, port in zip(audios, ports):
            threading.Thread(target=connect, args=(au, port), daemon=True).start()
        return proc, log, pump_stop

    def _segments(self, d):
        if not d or not Path(d).exists():
            return []
        return sorted(Path(d).glob("seg_*.ts"))

    def _cleanup(self):
        segs = self._segments(self.session_dir)
        keep = math.ceil(max(int(self.cfg.get("clip_seconds", 30)), 10) / SEG) + 3
        for p in segs[:-keep]:
            idx = int(p.stem[4:])
            if self.rec and self.rec["dir"] == self.session_dir and idx >= self.rec["start"]:
                continue
            if str(p) in self.pinned:
                continue
            try:
                p.unlink()
            except OSError:
                pass

    def _supervise(self, src, stop_evt):
        audios = build_audio(self.cfg, src, self.emit)
        self.emit("log", "Audio: " + (", ".join(a.label for a in audios) if audios else "none"))
        pls = self._pipelines()
        idx = min(int(self.cfg.get("pipeline_hint", 0)), len(pls) - 1)
        tries = 0
        try:
            while not stop_evt.is_set():
                if not source_alive(src):
                    self.emit("log", f"{src['name']} was closed.")
                    break
                label, chain, enc = pls[idx]
                session = self.buffer_root / datetime.now().strftime("s%H%M%S%f")
                session.mkdir(parents=True, exist_ok=True)
                with self.lock:
                    self.session_dir = session
                    self.last_session_dir = session
                self._state("starting", src["name"])
                proc, log, pump_stop = self._launch(chain, enc, session, audios)
                self.proc = proc
                t0 = time.time()
                produced = False
                while proc.poll() is None and not stop_evt.is_set():
                    time.sleep(0.25)
                    if not produced and self._segments(session):
                        produced = True
                        self.cfg["pipeline_hint"] = idx
                        self.emit("log", f"Capturing {src['name']} ({label})")
                        self._state("running", src["name"])
                    if not produced and time.time() - t0 > 12:
                        self._quit_proc()
                        break
                    if produced:
                        self._cleanup()
                    if not source_alive(src):
                        self._quit_proc()
                        break
                pump_stop.set()
                if proc.poll() is None:
                    self._quit_proc()
                log.close()
                if stop_evt.is_set():
                    break
                if produced:
                    if self.rec:
                        self.stop_recording()
                    if not source_alive(src):
                        self.emit("log", f"{src['name']} was closed.")
                        break
                    tries += 1
                    if tries > 5:
                        self.emit("error", "Capture keeps stopping. Check ffmpeg.log in the buffer folder.")
                        break
                    self.emit("log", "Capture stopped unexpectedly - restarting...")
                    time.sleep(1)
                    continue
                tail = (session / "ffmpeg.log").read_text(errors="ignore").strip().splitlines()[-3:]
                self.emit("log", f"{label} did not work: {' | '.join(tail)[:300]}")
                idx += 1
                if idx >= len(pls):
                    self.emit("error", "Could not capture that source with any method. "
                                       "Try running the game in borderless/windowed mode, "
                                       "or pick the monitor instead.")
                    break
                self.emit("log", f"Trying {pls[idx][0]}...")
        finally:
            for au in audios:
                au.close()
            self.proc = None
            if self.rec:
                self.stop_recording()
            if not stop_evt.is_set():
                self._state("idle")

    # ---------------- saving
    def _concat(self, segs, out_path):
        lst = out_path.with_suffix(".txt")
        lst.write_text("".join(f"file '{str(p).replace(chr(39), '')}'\n" for p in segs),
                       encoding="utf-8")
        cmd = [self.ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
               "-i", str(lst), "-map", "0", "-c", "copy", "-movflags", "+faststart", str(out_path)]
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        try:
            lst.unlink()
        except OSError:
            pass
        ok = out_path.exists() and out_path.stat().st_size > 1000
        if not ok:
            raise RuntimeError((r.stderr or "unknown error").strip()[-300:])

    def _out_path(self, name, kind):
        folder = Path(os.path.expandvars(os.path.expanduser(self.cfg["save_folder"])))
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        p = folder / f"{safe_name(name)} {kind} {stamp}.mp4"
        i = 2
        while p.exists():
            p = folder / f"{safe_name(name)} {kind} {stamp} {i}.mp4"
            i += 1
        return p

    def _save_async(self, segs, out, kind):
        def work():
            with self.save_lock:
                try:
                    # let the segment that is still being written finish first
                    last = segs[-1]
                    deadline = time.time() + SEG + 3
                    while time.time() < deadline:
                        p = self.proc
                        if p is None or p.poll() is not None or last.parent != self.session_dir:
                            break
                        if any(int(s.stem[4:]) > int(last.stem[4:])
                               for s in self._segments(last.parent)):
                            break
                        time.sleep(0.1)
                    self._concat(segs, out)
                    self.emit("saved", (kind, str(out)))
                except Exception as e:
                    self.emit("error", f"Saving {kind.lower()} failed: {e}")
                finally:
                    for p in segs:
                        self.pinned.discard(str(p))
                    if kind == "Recording":
                        for p in segs:
                            try:
                                if p.parent != self.session_dir or not self.running:
                                    p.unlink()
                            except OSError:
                                pass
        t = threading.Thread(target=work, daemon=True)
        self.save_threads = [x for x in getattr(self, "save_threads", []) if x.is_alive()] + [t]
        t.start()

    def wait_saves(self, timeout=30):
        for t in list(getattr(self, "save_threads", [])):
            t.join(timeout=timeout)

    def save_clip(self, seconds=None):
        seconds = int(seconds or self.cfg.get("clip_seconds", 30))
        with self.lock:
            d = self.session_dir if self.running else self.last_session_dir
            segs = self._segments(d)
            if not segs:
                return "Nothing captured yet - start capture first."
            n = math.ceil(seconds / SEG) + 1        # full segments + the one being written
            segs = segs[-n:]
            for p in segs:
                self.pinned.add(str(p))
        name = self.source["name"] if self.source else "Capture"
        self._save_async(segs, self._out_path(name, "Clip"), "Clip")
        return None

    def start_recording(self):
        with self.lock:
            if self.rec:
                return
            segs = self._segments(self.session_dir)
            start = int(segs[-1].stem[4:]) if segs else 0
            self.rec = {"dir": self.session_dir, "start": start,
                        "name": self.source["name"] if self.source else "Capture",
                        "t0": time.time()}
        self.emit("state", ("recording", self.rec["name"]))

    def stop_recording(self):
        with self.lock:
            rec, self.rec = self.rec, None
            if not rec:
                return
            segs = [p for p in self._segments(rec["dir"]) if int(p.stem[4:]) >= rec["start"]]
            for p in segs:
                self.pinned.add(str(p))
        self.emit("state", ("rec_stopped", rec["name"]))
        if not segs:
            self.emit("error", "Recording was empty.")
            return
        self._save_async(segs, self._out_path(rec["name"], "Recording"), "Recording")

"""
Mic Buddy - A cute always-on-top mic status overlay for OBS.
Shows a kawaii face indicating whether microphones are muted or live.

PIL/Pillow-free version: tray icon is generated with stdlib only.
"""

import json
import math
import os
import struct
import threading
import time
import tkinter as tk
import zlib
from pathlib import Path

import pystray
import psutil
from PIL import Image, ImageDraw  # pystray needs PIL for its Icon on Windows

# ---------------------------------------------------------------------------
# OBS WebSocket helper
# ---------------------------------------------------------------------------
try:
    import obsws_python as obsws
except ImportError:
    obsws = None

# ---------------------------------------------------------------------------
# Colours
# ---------------------------------------------------------------------------
PINK        = "#FF69B4"
PINK_DARK   = "#E0559E"
PURPLE      = "#9B59B6"
PURPLE_DARK = "#7D3C98"
BG_TRANSPARENT = "#010101"

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
CONFIG_DIR  = Path(os.environ.get("APPDATA", Path.home())) / "MicBuddy"
CONFIG_FILE = CONFIG_DIR / "config.json"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return {}


def save_config(cfg: dict):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Tray icon  —  drawn with Pillow (bundled by PyInstaller via pystray anyway)
# ---------------------------------------------------------------------------
def _hex_to_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


def make_tray_icon(colour: str, size: int = 64) -> Image.Image:
    """
    Draw a filled circle on a transparent background.
    Pillow IS available because pystray pulls it in on Windows; we keep
    the import at the top so PyInstaller can see it clearly.
    """
    img  = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    m    = 4
    draw.ellipse([m, m, size - m, size - m], fill=_hex_to_rgb(colour) + (255,))
    return img


# ---------------------------------------------------------------------------
# OBS connection manager
# ---------------------------------------------------------------------------
class OBSManager:
    def __init__(self, on_state_change, on_connection_change):
        self._on_state = on_state_change
        self._on_conn  = on_connection_change
        self._ws        = None
        self._connected = False
        self._running   = True
        self._thread    = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._disconnect()

    @property
    def connected(self):
        return self._connected

    @staticmethod
    def _obs_running() -> bool:
        for p in psutil.process_iter(["name"]):
            try:
                if p.info["name"] and p.info["name"].lower() in (
                    "obs64.exe", "obs32.exe", "obs.exe",
                    "obs64", "obs32", "obs",
                ):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def _connect(self):
        if obsws is None:
            return
        try:
            self._ws        = obsws.ReqClient(host="localhost", port=4455,
                                               password="", timeout=5)
            self._connected = True
            self._on_conn(True)
        except Exception:
            self._ws        = None
            self._connected = False

    def _disconnect(self):
        self._connected = False
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.base_client.ws.close()
            except Exception:
                pass
        self._on_conn(False)

    def _poll_mute(self):
        if not self._ws:
            return None
        try:
            resp   = self._ws.get_input_list()
            inputs = resp.inputs if hasattr(resp, "inputs") else []

            mic_inputs = [
                inp for inp in inputs
                if any(k in (inp.get("inputKind") or "")
                       for k in ("wasapi_input", "pulse_input",
                                 "coreaudio_input", "alsa_input",
                                 "jack_input", "audio_input"))
            ]

            if not mic_inputs:
                return False

            for inp in mic_inputs:
                try:
                    muted = self._ws.get_input_mute(
                        name=inp.get("inputName", "")).input_muted
                except Exception:
                    muted = True
                if muted:
                    return False
            return True
        except Exception:
            self._disconnect()
            return None

    def _loop(self):
        while self._running:
            obs_up = self._obs_running()

            if obs_up and not self._connected:
                self._connect()
            elif not obs_up and self._connected:
                self._disconnect()

            if self._connected:
                result = self._poll_mute()
                if result is not None:
                    self._on_state(result)

            time.sleep(1)


# ---------------------------------------------------------------------------
# Overlay window
# ---------------------------------------------------------------------------
class OverlayWindow:
    SIZE          = 100
    ANIM_FPS      = 30
    BREATHE_SPEED = 2.0
    BREATHE_AMOUNT = 0.04

    def __init__(self, root: tk.Tk):
        self.root          = root
        self._visible      = False
        self._display_live = 0.0
        self._target_live  = 0.0
        self._breathe_t    = 0.0
        self._drag_start_x = 0
        self._drag_start_y = 0

        self.root.title("Mic Buddy")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", BG_TRANSPARENT)
        self.root.configure(bg=BG_TRANSPARENT)
        self.root.geometry(f"{self.SIZE}x{self.SIZE}")

        cfg = load_config()
        x, y = cfg.get("x"), cfg.get("y")
        if x is not None and y is not None:
            self.root.geometry(f"+{x}+{y}")
        else:
            self._reset_position()

        self.canvas = tk.Canvas(
            self.root, width=self.SIZE, height=self.SIZE,
            bg=BG_TRANSPARENT, highlightthickness=0,
        )
        self.canvas.pack()

        self.canvas.bind("<ButtonPress-1>",   self._on_drag_start)
        self.canvas.bind("<B1-Motion>",       self._on_drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_drag_end)

        self.root.withdraw()
        self._animate()

    # -- public API ----------------------------------------------------------
    def show(self):
        if not self._visible:
            self._visible = True
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)

    def hide(self):
        if self._visible:
            self._visible = False
            self.root.withdraw()

    def set_state(self, all_live: bool):
        self._target_live = 1.0 if all_live else 0.0

    def reset_position(self):
        self._reset_position()

    # -- internals -----------------------------------------------------------
    def _reset_position(self):
        sw = self.root.winfo_screenwidth()
        self.root.geometry(f"+{sw - self.SIZE - 20}+20")
        self._save_position()

    def _save_position(self):
        try:
            cfg = load_config()
            cfg["x"] = self.root.winfo_x()
            cfg["y"] = self.root.winfo_y()
            save_config(cfg)
        except Exception:
            pass

    def _on_drag_start(self, event):
        self._drag_start_x = event.x
        self._drag_start_y = event.y

    def _on_drag_motion(self, event):
        x = self.root.winfo_x() + (event.x - self._drag_start_x)
        y = self.root.winfo_y() + (event.y - self._drag_start_y)
        self.root.geometry(f"+{x}+{y}")

    def _on_drag_end(self, _event):
        self._save_position()

    @staticmethod
    def _lerp_colour(c1: str, c2: str, t: float) -> str:
        r1,g1,b1 = int(c1[1:3],16), int(c1[3:5],16), int(c1[5:7],16)
        r2,g2,b2 = int(c2[1:3],16), int(c2[3:5],16), int(c2[5:7],16)
        return f"#{int(r1+(r2-r1)*t):02x}{int(g1+(g2-g1)*t):02x}{int(b1+(b2-b1)*t):02x}"

    def _draw_face(self):
        c    = self.canvas
        c.delete("all")
        t    = self._display_live
        half = self.SIZE / 2
        scale = 1.0 + math.sin(self._breathe_t * 2 * math.pi / self.BREATHE_SPEED) * self.BREATHE_AMOUNT
        r    = (self.SIZE / 2 - 4) * scale

        face_col    = self._lerp_colour(PURPLE,      PINK,      t)
        outline_col = self._lerp_colour(PURPLE_DARK, PINK_DARK, t)

        # Face circle
        c.create_oval(half-r, half-r, half+r, half+r,
                      fill=face_col, outline=outline_col, width=2)

        # Blush cheeks
        blush_col = self._lerp_colour(face_col, "#FF8FAF", 0.3 + 0.4*t)
        br = r * 0.15
        for bx in (half - r*0.55, half + r*0.55):
            c.create_oval(bx-br, half+r*0.05-br, bx+br, half+r*0.05+br,
                          fill=blush_col, outline="")

        # Eyes
        eye_y  = half - r * 0.15
        eye_w  = r * 0.2
        eye_lw = max(2, r * 0.06)
        arc_h  = r * 0.18 * t

        for ex in (half - r*0.28, half + r*0.28):
            if t > 0.1:
                pts = []
                for i in range(11):
                    frac = i / 10
                    pts.extend([ex - eye_w + 2*eye_w*frac,
                                 eye_y - arc_h * math.sin(frac * math.pi)])
                c.create_line(*pts, fill=outline_col, width=eye_lw,
                              smooth=True, capstyle="round")
            if t < 0.9:
                c.create_line(ex-eye_w, eye_y, ex+eye_w, eye_y,
                              fill=self._lerp_colour(face_col, outline_col, 1-t),
                              width=eye_lw, capstyle="round")

        # Mouth
        mouth_y    = half + r * 0.3
        mouth_w    = r * 0.35
        mouth_lw   = max(2, r * 0.06)
        smile_dep  = r * 0.2 * t

        if t > 0.05:
            pts = []
            for i in range(13):
                frac = i / 12
                pts.extend([half - mouth_w + 2*mouth_w*frac,
                             mouth_y + smile_dep * math.sin(frac * math.pi)])
            c.create_line(*pts, fill=outline_col, width=mouth_lw,
                          smooth=True, capstyle="round")
        if t < 0.95:
            c.create_line(half-mouth_w, mouth_y, half+mouth_w, mouth_y,
                          fill=self._lerp_colour(face_col, outline_col, 1-t),
                          width=mouth_lw, capstyle="round")

    def _animate(self):
        dt         = 1.0 / self.ANIM_FPS
        fade_speed = 3.0
        diff       = self._target_live - self._display_live
        step       = fade_speed * dt
        if abs(diff) < step:
            self._display_live = self._target_live
        else:
            self._display_live += step if diff > 0 else -step

        self._breathe_t += dt
        if self._visible:
            self._draw_face()
        self.root.after(int(dt * 1000), self._animate)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
class MicBuddyApp:
    def __init__(self):
        self._all_live  = False
        self._connected = False

        self.root = tk.Tk()
        self.root.withdraw()

        self.overlay = OverlayWindow(self.root)
        self.obs     = OBSManager(
            on_state_change=self._on_state_change,
            on_connection_change=self._on_connection_change,
        )
        self._build_tray()

    def _on_state_change(self, all_live: bool):
        self._all_live = all_live
        try:
            self.root.after_idle(self._update_ui)
        except Exception:
            pass

    def _on_connection_change(self, connected: bool):
        self._connected = connected
        try:
            if connected:
                self.root.after_idle(self.overlay.show)
            else:
                self.root.after_idle(self.overlay.hide)
            self.root.after_idle(self._update_tray_menu)
        except Exception:
            pass

    def _update_ui(self):
        self.overlay.set_state(self._all_live)
        self._update_tray_icon()
        self._update_tray_menu()

    def _update_tray_icon(self):
        try:
            self._tray.icon = make_tray_icon(PINK if self._all_live else PURPLE)
        except Exception:
            pass

    def _update_tray_menu(self):
        try:
            self._tray.menu = self._make_menu()
        except Exception:
            pass

    def _make_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem("Mic Buddy", None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "OBS Status: Connected" if self._connected else "OBS Status: Waiting…",
                None, enabled=False),
            pystray.MenuItem(
                "Mic Status: Live" if self._all_live else "Mic Status: Muted",
                None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Reset Position", self._on_reset_position),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._on_quit),
        )

    def _build_tray(self):
        self._tray = pystray.Icon(
            "mic_buddy",
            icon=make_tray_icon(PURPLE),
            title="Mic Buddy",
            menu=self._make_menu(),
        )
        threading.Thread(target=self._tray.run, daemon=True).start()

    def _on_reset_position(self, _icon=None, _item=None):
        try:
            self.root.after_idle(self.overlay.reset_position)
        except Exception:
            pass

    def _on_quit(self, _icon=None, _item=None):
        self.obs.stop()
        try:
            self._tray.stop()
        except Exception:
            pass
        try:
            self.root.after_idle(self.root.destroy)
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


def main():
    app = MicBuddyApp()
    app.run()


if __name__ == "__main__":
    main()

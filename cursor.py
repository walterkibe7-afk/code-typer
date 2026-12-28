"""Real-cursor mouse control for code-typer (Windows).

Moves the actual system pointer along human-looking curves and clicks, so a run reads as
someone driving the editor rather than a script dumping text. Everything here is best
effort: if the window cannot be found, or the user grabs the mouse, the typing job
carries on untouched.

Timing note: the pointer is moved in ~8ms steps, which needs a 1ms timer resolution
(``timeBeginPeriod``). That is process-wide but restored when the run ends.
"""

from __future__ import annotations

import ctypes
import json
import math
import random
import threading
import time
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    winmm = ctypes.WinDLL("winmm")
except OSError:  # pragma: no cover - winmm is part of every Windows install
    winmm = None

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

TERMINAL_STATES = {"done", "stopped", "error", "untrusted"}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("mi", MOUSEINPUT)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]


user32.SendInput.argtypes = (w.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = w.UINT
user32.GetCursorPos.argtypes = (ctypes.POINTER(w.POINT),)
user32.GetCursorPos.restype = w.BOOL
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetLastInputInfo.argtypes = (ctypes.POINTER(LASTINPUTINFO),)
user32.GetLastInputInfo.restype = w.BOOL
user32.GetForegroundWindow.argtypes = ()
user32.GetForegroundWindow.restype = w.HWND
user32.EnumWindows.argtypes = (ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM), w.LPARAM)
user32.EnumWindows.restype = w.BOOL
user32.GetWindowTextLengthW.argtypes = (w.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (w.HWND, w.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.IsWindowVisible.argtypes = (w.HWND,)
user32.IsWindowVisible.restype = w.BOOL
user32.GetWindowRect.argtypes = (w.HWND, ctypes.POINTER(w.RECT))
user32.GetWindowRect.restype = w.BOOL
kernel32.GetTickCount.argtypes = ()
kernel32.GetTickCount.restype = w.DWORD


def _enable_dpi_awareness() -> None:
    """Physical pixels everywhere; without this the pointer lands off target on scaled
    displays because GetWindowRect would report virtualized coordinates."""
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass


_enable_dpi_awareness()


def _begin_precise_timing() -> None:
    if winmm is not None:
        try:
            winmm.timeBeginPeriod(1)
        except OSError:
            pass


def _end_precise_timing() -> None:
    if winmm is not None:
        try:
            winmm.timeEndPeriod(1)
        except OSError:
            pass


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass(frozen=True)
class Window:
    hwnd: int
    rect: Rect

    def is_foreground(self) -> bool:
        return user32.GetForegroundWindow() == self.hwnd


def window_rect(hwnd: int) -> Rect | None:
    r = w.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return Rect(r.left, r.top, r.right, r.bottom)


def _visible_windows() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def _callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                out.append((hwnd, buf.value))
        return True

    user32.EnumWindows(_callback, 0)
    return out


def find_window(
    needle: str,
    timeout: float = 30.0,
    hints: tuple[str, ...] = ("visual studio code", "antigravity", "vscodium", "cursor"),
) -> Window | None:
    """Wait for a visible editor window whose title contains `needle` (the workspace name)."""
    needle = needle.lower()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for hwnd, title in _visible_windows():
            low = title.lower()
            if needle in low and any(hint in low for hint in hints):
                rect = window_rect(hwnd)
                if rect is not None and rect.width >= 400 and rect.height >= 300:
                    return Window(hwnd, rect)
        time.sleep(0.25)
    return None


# --------------------------------------------------------------------------- path


def _smoothstep(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def _bezier(p0, p1, p2, p3, t: float) -> tuple[float, float]:
    u = 1.0 - t
    x = u * u * u * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t * t * t * p3[0]
    y = u * u * u * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t * t * t * p3[1]
    return x, y


def plan_move(
    start: tuple[int, int],
    end: tuple[int, int],
    rng: random.Random,
    speed: float,
    overshoot: bool = True,
) -> tuple[list[tuple[int, int]], float]:
    """Points for a human-looking move and its duration in seconds.

    A cubic curve with random bend, a bell-shaped velocity profile, sub-pixel jitter that
    fades out on approach, and (often) a small overshoot that is then corrected.
    """
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 2.0:
        return [(round(ex), round(ey))], 0.05

    ux, uy = dx / dist, dy / dist
    px, py = -uy, ux  # perpendicular
    bend1 = rng.uniform(-0.16, 0.16) * dist
    bend2 = rng.uniform(-0.16, 0.16) * dist
    c1 = (sx + dx * 0.33 + px * bend1, sy + dy * 0.33 + py * bend1)
    c2 = (sx + dx * 0.67 + px * bend2, sy + dy * 0.67 + py * bend2)

    aim = (ex, ey)
    if overshoot and dist > 80.0 and rng.random() < 0.6:
        back = rng.uniform(2.0, min(8.0, dist * 0.08))
        side = rng.uniform(-3.0, 3.0)
        aim = (ex + ux * back + px * side, ey + uy * back + py * side)

    duration = max(0.15, min(1.5, dist / speed)) * rng.uniform(0.85, 1.2)
    steps = max(10, int(duration / 0.008))

    points: list[tuple[int, int]] = []
    for k in range(1, steps + 1):
        t = _smoothstep(k / steps)
        x, y = _bezier((sx, sy), c1, c2, aim, t)
        fade = 1.0 - t
        jitter = rng.gauss(0.0, 0.8) * fade
        points.append((round(x + px * jitter), round(y + py * jitter)))

    if aim != (ex, ey):
        corr_dist = math.hypot(ex - aim[0], ey - aim[1])
        corr = max(0.08, min(0.22, corr_dist / speed * 2.0))
        count = max(4, int(corr / 0.01))
        for k in range(1, count + 1):
            t = _smoothstep(k / count)
            points.append(
                (round(aim[0] + (ex - aim[0]) * t), round(aim[1] + (ey - aim[1]) * t))
            )
        duration += corr

    points.append((round(ex), round(ey)))
    return points, duration


# --------------------------------------------------------------------------- mouse


class Mouse:
    """Thin wrapper over SendInput with human-move and takeover detection."""

    def __init__(self, speed: float = 1000.0):
        self.speed = float(speed)
        self._inject_tick = 0
        self._expected = self.position()

    def position(self) -> tuple[int, int]:
        pt = w.POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
        return pt.x, pt.y

    def _send(self, dx: int, dy: int, flags: int) -> None:
        inp = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(dx=dx, dy=dy, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=0),
        )
        sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        if sent != 1:
            raise OSError(ctypes.get_last_error(), "SendInput failed")
        self._inject_tick = kernel32.GetTickCount()

    def _move_abs(self, x: int, y: int) -> None:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        ax = int(round((x - vx) * 65535.0 / max(1, vw - 1)))
        ay = int(round((y - vy) * 65535.0 / max(1, vh - 1)))
        self._send(ax, ay, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)

    def moved_by_user(self, tolerance: int = 8) -> bool:
        try:
            x, y = self.position()
        except OSError:
            return False
        return math.hypot(x - self._expected[0], y - self._expected[1]) > tolerance

    def user_active(self, window_ms: float = 1200.0) -> bool:
        """True when input arrived that did not come from us."""
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return False
        age = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
        if age > window_ms:
            return False
        # Recent input that is newer than our own last injection is the user's.
        return ((info.dwTime - self._inject_tick) & 0xFFFFFFFF) > 80

    def wait_until_idle(self, stop: threading.Event, pause_ms: float, max_wait: float) -> bool:
        """Block until the user has left the mouse alone. False if stopping or timed out."""
        deadline = time.monotonic() + max_wait
        last_position = self.position()
        last_move = time.monotonic() if self.moved_by_user() else 0.0
        while time.monotonic() < deadline:
            if stop.is_set():
                return False
            position = self.position()
            if position != last_position:
                last_position = position
                last_move = time.monotonic()
            if not self.user_active(pause_ms) and (time.monotonic() - last_move) * 1000 >= pause_ms:
                self._expected = position
                return True
            time.sleep(0.15)
        return False

    def move_to(
        self,
        x: int,
        y: int,
        rng: random.Random | None = None,
        overshoot: bool = True,
        stop: threading.Event | None = None,
    ) -> bool:
        """Glide to (x, y). Returns False if the user took the mouse mid-move."""
        rng = rng or random
        points, duration = plan_move(self.position(), (int(x), int(y)), rng, self.speed, overshoot)
        interval = duration / max(1, len(points))
        for n, (px, py) in enumerate(points):
            if stop is not None and stop.is_set():
                return False
            if n % 8 == 0 and n > 0 and self.moved_by_user(24):
                return False
            self._move_abs(px, py)
            self._expected = (px, py)
            time.sleep(interval)
        return True

    def click(self, rng: random.Random | None = None) -> None:
        rng = rng or random
        time.sleep(rng.uniform(0.03, 0.08))
        self._send(0, 0, MOUSEEVENTF_LEFTDOWN)
        time.sleep(rng.uniform(0.05, 0.11))
        self._send(0, 0, MOUSEEVENTF_LEFTUP)
        time.sleep(rng.uniform(0.04, 0.09))


# --------------------------------------------------------------------------- choreography


class Choreographer(threading.Thread):
    """Moves only when the editor has paused and acknowledges each request."""

    def __init__(
        self,
        *,
        job: dict,
        cfg: dict,
        status_file: Path,
        stop: threading.Event,
        log_path: Path | None = None,
    ):
        super().__init__(name="code-typer-mouse", daemon=True)
        self.job = job
        self.cfg = cfg
        self.status_file = Path(status_file)
        self.stop = stop
        self.log_path = Path(log_path) if log_path else None
        self.mouse: Mouse | None = None
        self.window: Window | None = None
        self._rng = random.Random()

    # -- plumbing ----------------------------------------------------------

    def log(self, message: str) -> None:
        if not self.log_path:
            return
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {message}\n")
        except OSError:
            pass

    def _status(self) -> dict | None:
        try:
            return json.loads(self.status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _rect(self) -> Rect | None:
        if self.window is None:
            return None
        return window_rect(self.window.hwnd) or self.window.rect

    def _home(self) -> tuple[float, float]:
        rect = self._rect()
        if rect is None:
            return 0.0, 0.0
        return rect.left + rect.width * 0.56, rect.top + rect.height * 0.42

    def _clamp(self, x: float, y: float) -> tuple[float, float]:
        rect = self._rect()
        if rect is None:
            return x, y
        margin_x = min(120.0, rect.width * 0.1)
        margin_y = min(120.0, rect.height * 0.12)
        return (
            min(max(x, rect.left + margin_x), rect.right - margin_x),
            min(max(y, rect.top + margin_y), rect.bottom - margin_y),
        )

    # -- actions -----------------------------------------------------------

    def _focus_click(self) -> None:
        rect = self._rect()
        if rect is None or self.mouse is None:
            return
        status = self._status()
        if not status or status.get("state") != "ready":
            self.log("focus click skipped: typing already started")
            return
        # Upper-middle of the editor: empty at this point, and above any terminal panel
        # that a previous step may have opened. Clicking the panel would move focus there.
        target = self._clamp(rect.left + rect.width * 0.56, rect.top + rect.height * 0.35)
        if not self.mouse.wait_until_idle(self.stop, self.cfg["pause_on_user_ms"], max_wait=2.0):
            self.log("focus click skipped: user is active")
            return
        self.log(f"focus click -> {target[0]:.0f},{target[1]:.0f}")
        if not self.mouse.move_to(*target, rng=self._rng, stop=self.stop):
            self.log("focus click aborted: mouse taken")
            return
        if self.stop.is_set():
            return
        self.mouse.click(self._rng)
        time.sleep(0.18)
        if not self.stop.is_set() and self.window is not None and not self.window.is_foreground():
            # The first click may only have activated the window; click again like a human.
            self.log("window not focused after first click; clicking again")
            self.mouse.click(self._rng)

    def _drift(self, index: int) -> None:
        status = self._status()
        if (
            not status
            or status.get("id") != self.job["id"]
            or status.get("step") != index + 1
            or status.get("state") not in ("ready", "mouse")
        ):
            return
        home = self._home()
        radius = float(self.cfg["drift_radius_px"])
        if self.mouse is None or not self.mouse.wait_until_idle(
            self.stop, self.cfg["pause_on_user_ms"], max_wait=2.0
        ):
            return
        angle = self._rng.uniform(0.0, math.tau)
        distance = radius * math.sqrt(self._rng.random()) * self._rng.uniform(0.35, 1.0)
        target = self._clamp(
            home[0] + math.cos(angle) * distance, home[1] + math.sin(angle) * distance
        )
        self.log(f"drift -> {target[0]:.0f},{target[1]:.0f}")
        if not self.mouse.move_to(*target, rng=self._rng, stop=self.stop):
            self.log("drift aborted: mouse taken")

    def _acknowledge(self, index: int, request: int, error: str | None = None) -> None:
        ready = self.status_file.parent / "mouse-ready.json"
        temporary = ready.with_suffix(".tmp")
        payload = json.dumps({"id": self.job["id"], "step": index + 1,
                              "request": request, "error": error})
        # The editor polls this file every 50 ms. On Windows an open read handle can make
        # the atomic replace fail with PermissionError; retry briefly, then fall back to
        # an in-place write so typing is never left waiting forever for an acknowledgement.
        deadline = time.monotonic() + 5.0
        last_error: OSError | None = None
        while True:
            try:
                temporary.write_text(payload, encoding="utf-8")
                temporary.replace(ready)
                return
            except OSError as exc:
                last_error = exc
            try:
                ready.write_text(payload, encoding="utf-8")
                return
            except OSError as exc:
                last_error = exc
            if time.monotonic() >= deadline:
                self.log(f"could not acknowledge mouse request {request}: {last_error!r}")
                return
            time.sleep(0.02)

    # -- thread body -------------------------------------------------------

    def _run(self) -> None:
        if not self.job.get("mouseSync"):
            self.log("mouse disabled: editor synchronization not enabled")
            return
        workspace = Path(self.job["workspace"]).name
        self.log(f"looking for a window of {workspace!r}")
        self.window = find_window(workspace, timeout=30.0)
        if self.window is None:
            self.log("window not found")
        else:
            self.log(f"window found: {self.window.rect}")
            self.mouse = Mouse(speed=self.cfg["speed_px_per_second"])

        _begin_precise_timing()
        try:
            handled: tuple[int, int] | None = None
            while not self.stop.is_set():
                status = self._status()
                if not status or status.get("id") != self.job["id"]:
                    self.stop.wait(0.05)
                    continue
                state = status.get("state")
                if state in TERMINAL_STATES:
                    return
                step, request = status.get("step"), status.get("request")
                if (
                    state not in ("ready", "mouse")
                    or not isinstance(step, int)
                    or not isinstance(request, int)
                    or (step, request) == handled
                ):
                    self.stop.wait(0.05)
                    continue
                handled = (step, request)
                if self.window is None:
                    self._acknowledge(step - 1, request, "editor window not found")
                    continue
                try:
                    if state == "ready" and self.cfg["focus_click"]:
                        self._focus_click()
                    if self.cfg["drift"]:
                        self._drift(step - 1)
                except Exception as exc:
                    # Mouse work is best effort; a failed move must not kill this thread
                    # and leave the editor waiting for an acknowledgement.
                    self.log(f"mouse action failed: {exc!r}")
                if not self.stop.is_set():
                    self._acknowledge(step - 1, request)
        finally:
            _end_precise_timing()
            self.log("mouse done")

    def run(self) -> None:
        try:
            self._run()
        except Exception as exc:  # never let the mouse thread kill a typing run
            self.log(f"mouse error: {exc!r}")

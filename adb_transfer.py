#!/usr/bin/env python3
"""
ADB File Transfer - move files and folders between your PC and an Android phone
over USB or Wi-Fi, using adb.

Requirements:
  * Python 3.8+ (tkinter is included with the standard installer)
  * adb (Android platform-tools) on PATH, next to this file, or picked in the app
  * On the phone: Developer options -> USB debugging (or Wireless debugging)
  * Optional: `pip install qrcode` for QR pairing, `pip install windnd` for
    drag and drop on Windows

Run:  python adb_transfer.py
"""

import ctypes
import json
import math
import os
import platform
import posixpath
import queue
import re
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
import tkinter as tk
from tkinter import filedialog, font as tkfont, ttk

try:  # optional: only needed for the QR pairing window
    import qrcode
except ImportError:  # pragma: no cover
    qrcode = None

try:  # optional: photo thumbnails in the file lists
    from PIL import Image, ImageDraw, ImageOps
except Exception:  # pragma: no cover
    Image = ImageDraw = ImageOps = None

try:  # optional: the Wi-Fi (FTP) share in Tools
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import ThreadedFTPServer
except Exception:  # pragma: no cover
    DummyAuthorizer = FTPHandler = ThreadedFTPServer = None

try:  # optional: drag and drop from Explorer (Windows only)
    import windnd
except Exception:  # pragma: no cover
    windnd = None

APP_TITLE = "ADB File Transfer"
APP_BUILD = 0  # stamped with the CI run number when the release is built
UPDATE_API = os.environ.get("ADB_UPDATE_API") or \
    "https://api.github.com/repos/nicolous260/adb/releases/tags/latest"
DEFAULT_DEST = "/sdcard/Download/"
PRESETS = [
    ("Download", "/sdcard/Download/"),
    ("DCIM", "/sdcard/DCIM/"),
    ("Pictures", "/sdcard/Pictures/"),
    ("Movies", "/sdcard/Movies/"),
    ("Music", "/sdcard/Music/"),
    ("Documents", "/sdcard/Documents/"),
]

# Hide the console window that would flash on Windows for each adb call.
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# Make adb use its built-in mDNS so the QR pairing can discover the phone
# (needed on Windows when Bonjour isn't installed).
ADB_ENV = dict(os.environ, ADB_MDNS_OPENSCREEN="1")

# ---------------------------------------------------------------- design tokens
# Deep ink-blue surfaces, one periwinkle accent, status colours kept for state.
BG = "#08090A"
SURFACE = "#0C0D0F"
RAISED = "#121316"
RAISED_HI = "#1A1C20"
LINE = "#1D1F23"
LINE_HI = "#363940"
HAIR = "#131417"
TEXT = "#ECEDEF"
MUTED = "#9A9DA5"
FAINT = "#5F626A"
ACCENT = "#E9A23B"  # signal amber: live transfer, progress, selection mark
ACCENT_HI = "#F2B65C"
ACCENT_PRESS = "#D18F2F"
ACCENT_INK = "#1A1204"
ACCENT_WASH = "#1A1C20"
LINK_IDLE = "#363940"
OK = "#6FCF97"
OK_WASH = "#16261D"
WARN = "#D9C06A"
BAD = "#F07582"
BAD_WASH = "#2A1A1D"
BAD_HI = "#3A2226"
BAD_PRESS = "#4A2A2F"
PRIMARY = "#ECEDEF"
PRIMARY_HI = "#FFFFFF"
PRIMARY_PRESS = "#C5C7CC"
PRIMARY_FG = "#111214"
DISABLED = "#0F1012"
LOGFG = "#B4B7BE"

SCALE = 1.0
FAMILY = "Helvetica"
MONO = "Courier"
SEMI = None  # semibold family when the system has one
_FONTS = {}


def px(n):
    return max(1, int(round(n * SCALE)))


def enable_dpi_awareness():
    """Render crisp text on high-DPI Windows displays."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def init_fonts(root):
    global FAMILY, MONO, SEMI
    avail = set(tkfont.families(root))
    for name in ("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Inter",
                 "Helvetica Neue", "Cantarell", "Noto Sans", "DejaVu Sans"):
        if name in avail:
            FAMILY = name
            break
    if FAMILY.startswith("Segoe UI") and "Segoe UI Semibold" in avail:
        SEMI = "Segoe UI Semibold"
    for name in ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono"):
        if name in avail:
            MONO = name
            break


def font(size=10, weight="normal", mono=False):
    key = (size, weight, mono)
    if key not in _FONTS:
        if weight == "bold" and SEMI and not mono:
            _FONTS[key] = tkfont.Font(family=SEMI, size=size, weight="normal")
        else:
            _FONTS[key] = tkfont.Font(family=MONO if mono else FAMILY, size=size, weight=weight)
    return _FONTS[key]


def _colorref(hex_):
    r, g, b = int(hex_[1:3], 16), int(hex_[3:5], 16), int(hex_[5:7], 16)
    return (b << 16) | (g << 8) | r


def style_titlebar(win):
    """Title bar that matches the app theme on Windows 10/11."""
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        dwm = ctypes.windll.dwmapi

        def setattr_(attr, value):
            v = ctypes.c_int(value)
            return dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))

        if setattr_(20, 1) != 0:
            setattr_(19, 1)
        setattr_(35, _colorref(BG))  # caption colour
        setattr_(36, _colorref(TEXT))  # caption text colour
    except Exception:
        pass


ZIP_APPS = (".apks", ".xapk", ".apkm")  # bundles of split APKs
APK_EXTS = (".apk",) + ZIP_APPS
INSTALL_OPTIONS = [
    ("replace", "Replace if already installed", "Keeps the app's data", True),
    ("grant", "Grant all permissions", "Skips the permission prompts", False),
    ("downgrade", "Allow older versions", "Install over a newer version", False),
    ("test", "Allow test builds", "For debug and test-only APKs", False),
    ("combine", "Combine into one app", "For split APKs added together", False),
]
INSTALL_ERRORS = {
    "INSTALL_FAILED_ALREADY_EXISTS": "Already installed. Turn on Replace if already installed",
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "Signed differently from the installed app. Uninstall that app first",
    "INSTALL_FAILED_VERSION_DOWNGRADE": "A newer version is installed. Turn on Allow older versions",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "Not enough storage on the phone",
    "INSTALL_FAILED_OLDER_SDK": "This app needs a newer version of Android",
    "INSTALL_FAILED_TEST_ONLY": "Test build. Turn on Allow test builds",
    "INSTALL_FAILED_USER_RESTRICTED": "Blocked by the phone. Allow installs over USB in Developer options",
    "INSTALL_FAILED_NO_MATCHING_ABIS": "This app doesn't support the phone's processor",
    "INSTALL_FAILED_MISSING_SPLIT": "Split APKs are missing. Add them all and turn on Combine into one app",
    "INSTALL_FAILED_VERIFICATION_FAILURE": "Blocked by Play Protect or app verification",
    "INSTALL_PARSE_FAILED_NO_CERTIFICATES": "The APK isn't signed",
    "INSTALL_PARSE_FAILED_NOT_APK": "Not a valid APK file",
    "INSTALL_FAILED_INVALID_APK": "Not a valid APK file",
}


def explain_install_error(text):
    m = re.search(r"(INSTALL_[A-Z_]+)", text)
    if m:
        return INSTALL_ERRORS.get(m.group(1), m.group(1).replace("_", " ").capitalize())
    last = [ln for ln in text.splitlines() if ln.strip()]
    return last[-1][:120] if last else "Install failed"


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(a, b))


# ------------------------------------------------------------------ app icon
# 64px PNGs of assets/icon-dark.png and icon-light.png (see assets/make_icons.py).
ICON_DARK = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAK+0lEQVR42u2be4ycVd3HP+fyPPPMZbe73WWWlhRqW9qKbYG3"
    "1E15QxdtKjeDickUDVHjBYJEI/5lJCi+hhjgJb4akLxvMQU0Ae0W8QoajTDahkRYi5WuYLUVFyj0Mrs795nnOef4x8xOt5e9"
    "wEvo7MZf8uwkmzN55vc9v9/3fM/vnB/M3sTAwICGAQ0I2tNU4zciZ+3U7MZkJAya1j+EYNO113Yx1h5ed3XB9ddfX9i6dauZ"
    "DAbgAPv/ACCjJhzvf//7+0pH89fU69XLojB6T2Si8wFwZzgaBA5ASXVIafWir2O/jy8Inhx65pkXJwFh3goACjAbN25J58YO"
    "31yrVW4Kw7DPRCHGWpy1bRX7QgiklCil0Z6uxfzgkQWdnd987rlnXmimhGs+swFgQEM2WrduwxWF4vj2aq26OKzXcc4ZIYQT"
    "Qog3k2fvkDmcc80/WnsesVhQTyQ7v/TS8J5vOedOC4I6JegzGTU8/IRZfcHaGwqF/A9LpWKHNSYSDZNCCNl0XrTd0/x9Qghn"
    "rTX1ek07a65M9y0+J5c7+tPTTZo6yXs1PDhoVq9ee0OhWNhWKZeNlBIhhGpj5p8iI4QUQhCG9cgas+HsRYvPGc0d+ymZjGJ4"
    "2J0KQCajGBw0ay5av6VYLOxoOi/bMNTfLBAqiqJQwIZFi5eIY9mnnmpEeQMEMYkLxIbNm7uPHBzZVyzk00IIN8edP4EfrLUm"
    "mUypzu7u973w/HPZiQmXzdmXgM2/cvjz9Vq1r7lszBfnAYSUUlSrVVEuFr+GAAYHWxEgALdx48b0odePDheLhYUNkp9TOT8r"
    "s9baRDIpu3t6N+/94x9+m8lklBwYGFAA48Xa1VEU9jjn7Hx0vkkINqyHVEvFTwAcPnxYyGw2C0C9Vrs8iiInpXTMUxNCSGMi"
    "6vVw44033uhls1kjATswMKBNFK4zxop5lvunYOCcc8bYJUND+xYBTgLWmFSHMWZ5I/rbL/yFECilaGqSaR+lFE0OmxIAhwvC"
    "sLICQAMopR2Itgx9KSVhGFIsFgmCYEagqtUq8XicWCyGnWa/IoSwLQDa1aSUVMoVenoXcsstX6C/v39i0Tpllp1zKKV4fs8e"
    "Hv7e9zlw4ACpVGpaENoaACklpVKJtWvX8N0HHmDlqtXUatXpwhvnHJs2bWLrdddx82dv5qmnn6ajowNjzNTvaVO2xlpLPB7n"
    "jjvuYOWqVYyO5hACjDFYa7HWTHosxhiEgHw+T29vL3fedSfpdJp6vT4taLpdASiVSmzZsoX+/n7G83lyuRy33PJFxsbG8TxN"
    "Y1PqGhURZzHGorXi1lu/zPLlK1i58nyuvPIKHnzwIbq6uqaMgrYFIIoizjt3CVJKUokkO58e5NFHf0BPTy/lcolyuYIQAucc"
    "QRCjs7OTw2+8wZo1a/jqV2/DGMvSpe+auxwAEEVRk/IcWmu6u7tRSnL11Vfx6U9/inK5TDKZ4Cc/+RmPPfYjurq78X0f5xok"
    "GYbhjO/Qba7cTiC4KIoIgoCDBw/yyCOPEoYhvufz9wMH0FpTLpdxzp32+3MSgNOxvOd5jIy8wkt/3Y8UAmsbKZBKpU5wfrY2"
    "pwCYAMH3fYIghnMgBFjr3pLzcxKACRCMeXuE66wAUBJEswBvncPNo/2inp6EGp/5iiWMHFIIkoHAUwLr5jkAQkBkHMbCVRen"
    "WHtuQK5g+NlQgaMFQ8I/DoIApBQ4TowOMaHqJkWNampPO8O4MwqAoOF8Mia55xNnc81FSbRspMBnr+jmiw+9zq4XKyRjAuca"
    "h2/jRYNWoNXxpcc6qIeGREzi68bY8XJDmPj6+DhjHWHkSAYKrdoAACmhXHHc9uEetvZ38GoubAoSOHeh5p6P9/HBO0coVCzO"
    "QUwLPrO5i1dHIw68XsfXgtA4ulOKde8KeGpviX8cDtEKMhs7cQ72vlzFU41xfd2aVefEePKPBY6MGxLBGQRACKiFjqVpjw9d"
    "kuJoPkIr0aqSjJYMy87yufriFNt/O0YykHz9I2fxmfd1caxgqNRtS6JqJejtVDz/nzWuvXuE6y9bwJ0fPYti1VGomNY4X0t6"
    "OhXXXJjkk/cfwrrj/HNGIsBYSAWSZEyeQnZCgBSwMKmIrCPwBJeuTFCqGpxzdASyuUVpcMRY0bDuvBh9CzSXLAuQAqp1S0dc"
    "NtZxBMZCoRRxybKA7pTkjbw7gyngIOYJRo5F/O2NOuuWxMhXbYv5hYNq5NjzcpW4JylVLV/feYTbM72EUYNARKsMDUEg+d/f"
    "HGP/oRr3/XKUpWmfZExg7fFZdg5ivuT/fp3jlWMRqbim6M4QAK7J1ONlw7efyPHQ5xbTKSTV0OFJQU+35qGnx/ndvjKJWAOU"
    "J/YU+f1fyi2GP9nyFUvcl+x9ucqH7vonMU9i3YkXCxyQL1t8751dYqdMgc645Jd/KvKxe1/jC1ctZHnao1A13P/rUe7/VQ7f"
    "E60lK+ELatHUvzrWHBv3BcZBqWpPW3qN+++8vphSB1gHCV/yZHN2z+7SFKuW13IRHXGJkrQAsA6UmE66Hh8np6lDnQlxNa0S"
    "tA4WJCTGwsjRECkF3SnV3Hycmjqzu8Uwh6TwRDoA+J5oiZb5ZHr2OzDmpc3nY7B/AzCvABCz1MbiTWroOVEUnajwCgFKnX67"
    "OHEoOrkSPOeLopExOMBEEel0migy5HK5VlnsZACq1Sp9fX0YY5FSYq2ZmwA0DjsCnv3Ds+TzeZTSXH755ezcuYOxsTG01qcA"
    "4KwjiAdceumlFAoFUqkku3btxvO8aQumuk3v8hCPx9k3PMy2bdv4ym23ciw3xqZNl6GUmnJJds5RqZTpWbiQ7Q8+zO7du2c8"
    "IW7bFDDWkkwmuffe+4iiiJtuuol4PD6jHrHWcu9993PXXXe3TolmlwKizVSqc808ttz93/fw+OM/5qKLLkRKOSUIQsC+fcMM"
    "Dw8TBMFpU2USQboWAMZEAud0O3KBlJKuBQsYGRlh//79M34nFovR0dFB89r0dCuMngBAKNVbkVIeEkKc3zpzbqtDENM8DQpm"
    "xR8znAgLAXWQr00IIZXNPlzVnv6zlMq14YbtBCBmembIeSeEFFLKI52dqw8CQq5fv14AaO3t1loJ59y8vScIGKWU8zxvKJt9"
    "uAooOTQ0ZAD8ZOfPldY155xq1yh4G5ZX4fmeiMWTOwEGBgaQgCWTUXuf3fVX34/90PM84Zwz89F/KaX0tH6ptzs5CIhsNhs1"
    "NkMXXOAA0dXZ9Q0/FhjnnJhvUWCtNbEgEIlU8hvZbLbavCHfbJjIZh2ZjHrtN786suicJXnn7FVhvR41O0XmvDnnQt/3vWQi"
    "+dh1mQ9/JZ1Oy+HBRjecOLllhp2DZsX579lWKhZuqNdroZRSz+Xb487ZUErtpVKpZxcvWnHFrl2/GJtcnjzZsYn+Abti5bu3"
    "VSqVG6qVipFSAHMuGqy11vi+78XjiQnnR5tLv52qIDKhA+Tf9//lxo6Orq8lkyklhFTWWuuci5pfbkd+aHaJOmMb+2AZTyS8"
    "VEfXjvTy867ctesXo7fffrs8uZN0qtBuRcLaizdsLhdLX6rXqlvCMMSYaEJm2nbrBZioC3iej+f5+5KpxDdf2Ltn+6TJtm+5"
    "dfbC9e/9QKVU/mhYD/uNiZZaZ+PtQQ0OXOP2t1LqVa39oVg8ePyCVR/8weDgf9Wn6xqdZW9ARsFgK+x37Nih7vnO9kW1sdEV"
    "EJ35qhGg0WgdvL5s2X+8PDj4P5WTWwHfnjdlMup0naa0bwv9rMLzX7EQNd7H8wlsAAAAAElFTkSuQmCC"
)
# ------------------------------------------------------------------- helpers
def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_time(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def path_size(path):
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def ellipsize(text, fnt, maxw, keep="start"):
    """Shorten text to fit maxw pixels. keep='end' keeps the tail (paths)."""
    if maxw <= 0:
        return ""
    if fnt.measure(text) <= maxw:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = text[:mid] + "…" if keep == "start" else "…" + text[len(text) - mid:]
        if fnt.measure(cand) <= maxw:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…" if keep == "start" else "…" + text[len(text) - lo:]


def rrect(c, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


LS_RE = re.compile(
    r"^([\-dlcbps])[rwxsStT\-]{9}\S*\s+(?:\d+\s+)?\S+\s+\S+\s+(?:(\d+)\s+)?"
    r"(\d{4}-\d\d-\d\d)\s+(\d\d:\d\d)\s+(.*)$")


def parse_ls(text):
    """Parse `adb shell ls -lA` output into (entries, error lines)."""
    entries, errors = [], []
    for line in text.splitlines():
        line = line.rstrip("\r")
        if not line.strip() or line.startswith("total "):
            continue
        m = LS_RE.match(line)
        if not m:
            errors.append(line.strip())
            continue
        kind, size, date, tm, name = m.groups()
        if kind == "l" and " -> " in name:
            name = name.split(" -> ")[0]
        entries.append({"name": name, "dir": kind in ("d", "l"),
                        "size": int(size or 0), "meta": f"{date} {tm}"})
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return entries, errors


def pc_places():
    home = os.path.expanduser("~")
    out = [(n, os.path.join(home, n)) for n in ("Downloads", "Desktop", "Documents", "Pictures")
           if os.path.isdir(os.path.join(home, n))]
    return out or [("Home", home)]


ADB_URL = os.environ.get("ADB_TOOLS_URL") or (
    "https://dl.google.com/android/repository/platform-tools-latest-"
    + {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux") + ".zip")


def managed_dir():
    """Where the app keeps the platform-tools it downloads itself."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
    else:
        base = os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base or os.path.expanduser("~"), "ADBFileTransfer")


def ssl_context():
    """TLS settings that work from the packaged exe: Windows' own certificates plus the bundled Mozilla set."""
    import ssl
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return ctx


def open_url(req, timeout=30):
    import urllib.request
    return urllib.request.urlopen(req, timeout=timeout, context=ssl_context())


def net_error_text(e):
    text = str(e)
    if "CERTIFICATE_VERIFY_FAILED" in text or "SSL" in text:
        return (text + "\nThe secure connection was rejected. Check that this PC's date and time are right, "
                "and that an antivirus or VPN is not inspecting HTTPS.")
    return text


def is_installed():
    """True when running from a copy that the Setup program installed (it leaves unins000.exe)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    return os.path.isfile(os.path.join(os.path.dirname(sys.executable), "unins000.exe"))


def find_scrcpy():
    exe = "scrcpy.exe" if sys.platform == "win32" else "scrcpy"
    for root, _dirs, files in os.walk(os.path.join(managed_dir(), "scrcpy")):
        if exe in files:
            return os.path.join(root, exe)
    return shutil.which("scrcpy") or ""


def adb_exe_name():
    return "adb.exe" if sys.platform == "win32" else "adb"


def find_adb():
    exe = adb_exe_name()
    base = os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                           else os.path.abspath(__file__))
    for cand in (os.path.join(base, exe), os.path.join(base, "platform-tools", exe),
                 os.path.join(managed_dir(), "platform-tools", exe)):
        if os.path.isfile(cand):
            return cand
    return shutil.which("adb") or ""


# file badge colours: (tint, foreground)
BADGES = {
    "video": ("#2A2447", "#B7A6FF"),
    "image": ("#133A33", "#6FE0B8"),
    "audio": ("#3A2A14", "#F2C27A"),
    "archive": ("#3A1F2B", "#FF9AAE"),
    "doc": ("#14303F", "#7FCBF2"),
    "apk": ("#1E3A22", "#9BE58A"),
    "folder": ("#26282C", "#A9ACB3"),
    "other": ("#222428", "#A9ACB3"),
}
EXT_KIND = {}
for _kind, _exts in {
    "video": "mp4 mkv mov avi webm m4v 3gp flv wmv",
    "image": "jpg jpeg png gif webp heic bmp svg raw dng",
    "audio": "mp3 flac wav m4a aac ogg opus wma",
    "archive": "zip rar 7z tar gz xz iso",
    "doc": "pdf doc docx txt md xls xlsx ppt pptx csv epub",
    "apk": "apk xapk apks apkm aab obb",
}.items():
    for _e in _exts.split():
        EXT_KIND[_e] = _kind


PALETTE_KEYS = (
    "BG SURFACE RAISED RAISED_HI LINE LINE_HI HAIR TEXT MUTED FAINT ACCENT ACCENT_HI ACCENT_PRESS "
    "ACCENT_INK ACCENT_WASH LINK_IDLE OK OK_WASH WARN BAD BAD_WASH BAD_HI BAD_PRESS PRIMARY "
    "PRIMARY_HI PRIMARY_PRESS PRIMARY_FG DISABLED LOGFG BADGES"
).split()

PREFS_PATH = os.path.join(os.path.expanduser("~"), ".adb_file_transfer.json")


def load_prefs():
    try:
        with open(PREFS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_prefs(prefs):
    try:
        with open(PREFS_PATH, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
    except Exception:
        pass


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")


def make_thumb(path, size):
    """Rounded square PNG (base64) for a photo, or raise."""
    import base64
    import io
    im = Image.open(path)
    try:
        im.draft("RGB", (size * 2, size * 2))
    except Exception:  # noqa: BLE001
        pass
    im = ImageOps.exif_transpose(im).convert("RGBA")
    im = ImageOps.fit(im, (size, size))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=px(10), fill=255)
    im.putalpha(mask)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def badge_for(path, is_dir):
    if is_dir:
        return BADGES["folder"], ""
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return BADGES[EXT_KIND.get(ext, "other")], (ext[:4] or "file")


# ------------------------------------------------------------------- widgets
class RButton(tk.Canvas):
    """Pill button drawn on a canvas: hover, press, focus ring, disabled."""

    @staticmethod
    def _kinds():
        return {
            "primary": dict(fill=PRIMARY, hover=PRIMARY_HI, press=PRIMARY_PRESS, fg=PRIMARY_FG, line=None),
            "ghost": dict(fill=RAISED, hover=RAISED_HI, press=LINE, fg=TEXT, line=None),
            "quiet": dict(fill=None, hover=RAISED, press=LINE, fg=MUTED, fgh=TEXT, line=None),
            "danger": dict(fill=BAD_WASH, hover=BAD_HI, press=BAD_PRESS, fg=BAD, line=None),
            "chip": dict(fill=None, hover=RAISED, press=LINE, fg=MUTED, fgh=TEXT, line=LINE),
            "chip_on": dict(fill=RAISED_HI, hover=RAISED_HI, press=RAISED_HI, fg=TEXT, line=LINE_HI),
        }

    def __init__(self, master, text, command=None, kind="ghost", height=36, pad=16,
                 size=10, weight="normal", bg=None, width=None, anchor="center"):
        bg = BG if bg is None else bg
        self.fnt = font(size, weight)
        self.text = text
        self.pad = pad
        self.anchor_ = anchor
        w = width or (self.fnt.measure(text) + 2 * px(pad))
        super().__init__(master, width=w, height=px(height), bg=bg, highlightthickness=0,
                         bd=0, cursor="hand2", takefocus=1)
        self.command = command
        self.kind = kind
        self._bw, self._bh = w, px(height)
        self._hover = self._down = self._focus = False
        self._enabled = True
        self.bind("<Configure>", self._on_conf)
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False, down=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(down=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", lambda e: self._set(focus=True))
        self.bind("<FocusOut>", lambda e: self._set(focus=False))
        self.bind("<Return>", lambda e: self._invoke())
        self.bind("<space>", lambda e: self._invoke())
        self._draw()

    def _on_conf(self, e):
        self._bw, self._bh = e.width, e.height
        self._draw()

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, "_" + k, v)
        self._draw()

    def _release(self, e):
        was = self._down
        self._set(down=False)
        if was and 0 <= e.x <= self._bw and 0 <= e.y <= self._bh:
            self._invoke()

    def _invoke(self):
        if self._enabled and self.command:
            self.command()

    def set_text(self, text):
        self.text = text
        self.configure(width=self.fnt.measure(text) + 2 * px(self.pad))
        self._draw()

    def set_kind(self, kind):
        if kind != self.kind:
            self.kind = kind
            self._draw()

    def set_enabled(self, on):
        self._enabled = on
        self.configure(cursor="hand2" if on else "arrow")
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h, k = self._bw, self._bh, self._kinds()[self.kind]
        if self._enabled:
            fill = k["press"] if self._down else (k["hover"] if self._hover else k["fill"])
            fg = k.get("fgh", k["fg"]) if self._hover else k["fg"]
            line = k["line"]
            if self.kind == "chip" and self._hover:
                line = FAINT
        else:
            fill = DISABLED if k["fill"] else None
            fg, line = FAINT, (HAIR if k["line"] else None)
        if fill or line:
            rrect(self, 1, 1, w - 1, h - 1, min(h / 2, px(10)), fill=fill or "", outline=line or "", width=1)
        if self._focus:
            rrect(self, 2, 2, w - 2, h - 2, min(h / 2, px(10)), fill="", outline=ACCENT_HI, width=2)
        if self.anchor_ == "w":
            self.create_text(px(self.pad), h / 2, text=self.text, font=self.fnt, fill=fg, anchor="w")
        else:
            self.create_text(w / 2, h / 2, text=self.text, font=self.fnt, fill=fg)


class Field(tk.Canvas):
    """Rounded text field with a focus outline and optional placeholder."""

    def __init__(self, master, textvariable=None, placeholder=None, bg=None, fill=None, mono=False):
        bg = BG if bg is None else bg
        fill = RAISED if fill is None else fill
        super().__init__(master, height=px(40), bg=bg, highlightthickness=0, bd=0)
        self._fill, self._focus = fill, False
        self._ph_text, self._ph = placeholder, False
        self.entry = tk.Entry(
            self, relief="flat", bd=0, highlightthickness=0, bg=fill, fg=TEXT,
            insertbackground=TEXT, selectbackground=ACCENT, selectforeground=ACCENT_INK,
            font=font(10, mono=mono), textvariable=textvariable,
        )
        self._win = self.create_window(px(14), px(20), window=self.entry, anchor="w")
        self.bind("<Configure>", self._layout)
        self.entry.bind("<FocusIn>", self._focus_in)
        self.entry.bind("<FocusOut>", self._focus_out)
        if placeholder and textvariable is None:
            self._show_ph()

    def _layout(self, e):
        self.itemconfigure(self._win, width=max(10, e.width - px(28)))
        self.coords(self._win, px(14), e.height / 2)
        self._paint(e.width, e.height)

    def _paint(self, w=None, h=None):
        w = w or self.winfo_width()
        h = h or self.winfo_height()
        self.delete("bg")
        rrect(self, 1, 1, w - 1, h - 1, px(11), fill=self._fill,
              outline=ACCENT if self._focus else LINE, width=1, tags="bg")
        self.tag_lower("bg")

    def _show_ph(self):
        self._ph = True
        self.entry.delete(0, "end")
        self.entry.insert(0, self._ph_text)
        self.entry.configure(fg=FAINT)

    def _focus_in(self, _e):
        self._focus = True
        if self._ph:
            self._ph = False
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)
        self._paint()

    def _focus_out(self, _e):
        self._focus = False
        if self._ph_text and not self.entry.get():
            self._show_ph()
        self._paint()

    def value(self):
        return "" if self._ph else self.entry.get().strip()

    def set_value(self, text):
        self._ph = False
        self.entry.configure(fg=TEXT)
        self.entry.delete(0, "end")
        self.entry.insert(0, text)

    def focus_field(self):
        self.entry.focus_set()


class ProgressBar(tk.Canvas):
    def __init__(self, master, bg=None):
        bg = SURFACE if bg is None else bg
        super().__init__(master, height=px(4), bg=bg, highlightthickness=0, bd=0)
        self.frac, self.color = 0.0, ACCENT
        self.phase = None  # set to a 0..1 value for an indeterminate sweep (installs)
        self.bind("<Configure>", lambda e: self.draw())

    def set(self, frac, color=None):
        self.frac = min(max(frac, 0.0), 1.0)
        if color:
            self.color = color
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 4:
            return
        rrect(self, 0, 0, w, h, h / 2, fill=RAISED, outline="")
        if self.frac > 0:
            rrect(self, 0, 0, max(w * self.frac, h), h, h / 2, fill=self.color, outline="")
        if self.phase is not None:
            fw = w * self.frac
            span = w - fw
            if span > h * 2:
                seg = span * 0.3
                start = fw + self.phase * (span + seg) - seg
                x0, x1 = max(start, fw), min(start + seg, w)
                if x1 - x0 > 2:
                    rrect(self, x0, 0, x1, h, h / 2, fill=mix(RAISED, ACCENT, 0.6), outline="")


class Route(tk.Canvas):
    """Header: this PC -> phone. The link is the one animated element; it flows
    while a transfer is running."""

    def __init__(self, master, hostname):
        super().__init__(master, height=px(136), bg=BG, highlightthickness=0, bd=0)
        self.host = hostname or "Computer"
        self.model = None
        self.sub = ""
        self.mode = "idle"  # idle | ready | sending | done | error
        self.center = "Not connected"
        self.offset = 0
        self.reverse = False  # True when data flows phone -> PC
        self.bind("<Configure>", lambda e: self.draw())

    def set_device(self, model, sub=""):
        self.model, self.sub = model, sub
        if self.mode in ("idle", "ready"):
            self.mode = "ready" if model else "idle"
            self.center = "Ready to send" if model else "Not connected"
        self.draw()

    def set_mode(self, mode, center):
        self.mode, self.center = mode, center
        self.draw()

    def set_center(self, text):
        self.center = text
        self.draw()

    def advance(self):
        self.offset += px(2) if self.reverse else -px(2)
        try:
            self.itemconfigure("flow", dashoffset=self.offset)
        except tk.TclError:
            pass

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 200:
            return
        pad, cy = px(32), (h - 1) // 2
        connected = self.model is not None
        name_f, sub_f = font(12, "bold"), font(9)

        # this PC
        mw, mh = px(46), px(30)
        mx, my = pad, cy - mh // 2 - px(2)
        rrect(self, mx, my, mx + mw, my + mh, px(6), fill="", outline=MUTED, width=2)
        self.create_line(mx + mw / 2, my + mh, mx + mw / 2, my + mh + px(5), fill=MUTED, width=2)
        self.create_line(mx + mw * 0.3, my + mh + px(5), mx + mw * 0.7, my + mh + px(5),
                         fill=MUTED, width=2, capstyle="round")
        lx = pad + mw + px(16)
        host = ellipsize(self.host, sub_f, px(150))
        self.create_text(lx, cy - px(9), text="This PC", anchor="w", font=name_f, fill=TEXT)
        self.create_text(lx, cy + px(11), text=host, anchor="w", font=sub_f, fill=MUTED)

        # phone
        pw, ph = px(26), px(46)
        phx = w - pad - pw
        rrect(self, phx, cy - ph // 2, phx + pw, cy + ph // 2, px(7),
              fill=RAISED if connected else "", outline=TEXT if connected else FAINT, width=2)
        self.create_line(phx + pw * 0.34, cy - ph // 2 + px(7), phx + pw * 0.66, cy - ph // 2 + px(7),
                         fill=TEXT if connected else FAINT, width=2, capstyle="round")
        rx = phx - px(16)
        title = ellipsize(self.model or "No phone connected", name_f, px(240))
        sub = ellipsize(self.sub if connected else "Connect by USB or Wi-Fi", sub_f, px(240))
        self.create_text(rx, cy - px(9), text=title, anchor="e", font=name_f,
                         fill=TEXT if connected else MUTED)
        self.create_text(rx, cy + px(11), text=sub, anchor="e", font=sub_f, fill=MUTED)

        # link
        x1 = lx + max(name_f.measure("This PC"), sub_f.measure(host)) + px(26)
        x2 = rx - max(name_f.measure(title), sub_f.measure(sub)) - px(26)
        if x2 - x1 > px(90):
            if self.mode == "sending":
                self.create_line(x1, cy, x2, cy, fill=ACCENT, width=3, dash=(12, 9),
                                 dashoffset=self.offset, tags="flow")
                col = ACCENT
            elif self.mode == "done":
                self.create_line(x1, cy, x2, cy, fill=OK, width=2)
                col = OK
            elif self.mode == "error":
                self.create_line(x1, cy, x2, cy, fill=BAD, width=2)
                col = BAD
            elif connected:
                self.create_line(x1, cy, x2, cy, fill=LINK_IDLE, width=2)
                col = MUTED
            else:
                self.create_line(x1, cy, x2, cy, fill=FAINT, width=2, dash=(2, 7), capstyle="round")
                col = FAINT
            r = px(4)
            for x in (x1, x2):
                self.create_oval(x - r, cy - r, x + r, cy + r, fill=col, outline="")
            tone = {"sending": TEXT, "done": OK, "error": BAD}.get(self.mode, MUTED)
            self.create_text((x1 + x2) / 2, cy - px(16), text=self.center, font=font(10), fill=tone)
        self.create_line(0, h - 1, w, h - 1, fill=LINE)


class DropZone(tk.Canvas):
    def __init__(self, master, on_files, on_folder, can_drop, labels=None):
        super().__init__(master, bg=BG, highlightthickness=0, bd=0)
        self.can_drop = can_drop
        self.labels = dict(drop="Drop files or folders here", add="Add files or folders",
                           sub="They go to the phone folder chosen on the right",
                           b1="Add files", b2="Add folder")
        self.labels.update(labels or {})
        self.b1 = RButton(self, self.labels["b1"], on_files, "primary", height=40, pad=20, weight="bold")
        self.b2 = RButton(self, self.labels["b2"], on_folder, "ghost", height=40, pad=20)
        self.bind("<Configure>", lambda e: self.draw())

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 120 or h < 120:
            return
        rrect(self, 1, 1, w - 1, h - 1, px(16), fill=SURFACE, outline=LINE, width=1)
        x0 = px(44)
        top = max(px(26), h / 2 - px(60))
        title = self.labels["drop"] if self.can_drop else self.labels["add"]
        self.create_text(x0, top, text=title, anchor="w", font=font(18, "bold"), fill=TEXT)
        self.create_text(x0, top + px(34), anchor="w", font=font(10), fill=MUTED,
                         text=self.labels["sub"])
        by = top + px(90)
        gap = px(10)
        self.create_window(x0, by, window=self.b1, anchor="w")
        self.create_window(x0 + int(self.b1["width"]) + gap, by, window=self.b2, anchor="w")


class Row(tk.Canvas):
    """One queued file or folder (on the PC), or one entry on the phone."""

    def __init__(self, master, path, on_remove, remote=False, is_dir=False, meta="",
                 size_text="…", on_toggle=None, on_open=None):
        super().__init__(master, height=px(64), bg=BG, highlightthickness=0, bd=0)
        self.path = path
        self.on_remove, self.on_toggle, self.on_open = on_remove, on_toggle, on_open
        self.remote = remote
        self.thumb = None
        if remote:
            self.is_dir = bool(is_dir)
            self.name = posixpath.basename(path.rstrip("/")) or path
            self.parent = meta
        else:
            self.is_dir = os.path.isdir(path)
            stripped = path.rstrip("/\\")
            self.name = os.path.basename(stripped) or path
            self.parent = os.path.dirname(stripped)
        self.size_text = size_text
        self.state = "queued"
        self.removable = True
        self.selected = False
        self.note = ""
        self.hover = False
        self.phase = 0
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._click)
        self.bind("<Double-Button-1>", self._double)

    def _hover(self, on):
        self.hover = on
        if not on:
            self.configure(cursor="")
        self.redraw()

    def _in_tail(self, x):
        return x > self.winfo_width() - px(52)

    def _can_remove(self):
        return self.state == "queued" and self.removable

    def _motion(self, e):
        if self.remote:
            self.configure(cursor="hand2" if self._can_remove() else "")
        else:
            self.configure(cursor="hand2" if self._in_tail(e.x) and self._can_remove() else "")

    def _click(self, e):
        if not self._can_remove():
            return
        if self.remote:
            if self.is_dir and self._in_tail(e.x):
                if self.on_open:
                    self.on_open(self.path)
            elif self.on_toggle:
                self.on_toggle(self.path)
        elif self._in_tail(e.x):
            self.on_remove(self.path)

    def _double(self, e):
        if self.remote and self.is_dir and self._can_remove() and self.on_open:
            self.on_open(self.path)

    def set_state(self, state):
        self.state = state
        self.redraw()

    def set_thumb(self, img):
        self.thumb = img
        self.redraw()

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 60:
            return
        if self.selected:
            rrect(self, 0, 3, w, h - 3, px(12), fill=RAISED, outline=LINE_HI, width=1)
        elif self.hover:
            rrect(self, 0, 3, w, h - 3, px(12), fill=SURFACE, outline="")
        else:
            self.create_line(px(62), h - 1, w - px(6), h - 1, fill=HAIR)
        lead = px(30) if self.remote else 0
        if self.remote:  # selection marker
            cx, cy, r = px(22), h / 2, px(8)
            if self.selected:
                self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=ACCENT, outline="")
                self.create_line(cx - px(3.5), cy, cx - px(1), cy + px(3), cx + px(4), cy - px(3),
                                 fill=ACCENT_INK, width=2, capstyle="round", joinstyle="round")
            else:
                self.create_oval(cx - r, cy - r, cx + r, cy + r, outline=FAINT if self.hover else LINE, width=2)
        # badge
        bs = px(40)
        bx, by = px(12) + lead, (h - bs) // 2
        (tint, fg), label = badge_for(self.path, self.is_dir)
        rrect(self, bx, by, bx + bs, by + bs, px(10), fill=tint, outline="")
        if self.thumb is not None and not self.is_dir:
            self.create_image(bx + bs / 2, by + bs / 2, image=self.thumb)
        elif self.is_dir:
            x0, x1, y0, y1 = bx + px(9), bx + bs - px(9), by + px(11), by + bs - px(10)
            self.create_polygon(x0, y1, x0, y0, x0 + (x1 - x0) * 0.42, y0, x0 + (x1 - x0) * 0.56, y0 + px(4),
                                x1, y0 + px(4), x1, y1, fill="", outline=fg, width=2, joinstyle="round")
        else:
            self.create_text(bx + bs / 2, by + bs / 2, text=label, font=font(9, "bold"), fill=fg)
        # text
        tx = bx + bs + px(14)
        size_right = w - px(58)
        maxw = size_right - px(84) - tx
        self.create_text(tx, h / 2 - px(9), text=ellipsize(self.name, font(10), maxw), anchor="w",
                         font=font(10), fill=TEXT)
        if self.remote:
            sub = self.parent
        else:
            sub = self.parent or ("Folder" if self.is_dir else "")
        if self.note and self.state == "failed":
            self.create_text(tx, h / 2 + px(11), text=ellipsize(self.note, font(9), maxw),
                             anchor="w", font=font(9), fill=BAD)
        else:
            self.create_text(tx, h / 2 + px(11), text=ellipsize(sub, font(9), maxw, keep="end"),
                             anchor="w", font=font(9), fill=MUTED)
        self.create_text(size_right, h / 2, text=self.size_text, anchor="e", font=font(9, mono=True), fill=MUTED)
        # tail
        cx, cy, r = w - px(26), h / 2, px(9)
        st = self.state
        if st == "sending":
            self.create_oval(cx - r, cy - r, cx + r, cy + r, outline=LINE, width=2)
            self.create_arc(cx - r, cy - r, cx + r, cy + r, start=-self.phase * 18, extent=110,
                            style="arc", outline=ACCENT, width=2)
        elif st == "done":
            self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=OK_WASH, outline="")
            self.create_line(cx - px(4), cy, cx - px(1), cy + px(3), cx + px(4), cy - px(3),
                             fill=OK, width=2, capstyle="round", joinstyle="round")
        elif st == "failed":
            self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=BAD_WASH, outline="")
            self.create_line(cx, cy - px(4), cx, cy + px(1), fill=BAD, width=2, capstyle="round")
            self.create_oval(cx - 1, cy + px(3) - 1, cx + 1, cy + px(3) + 1, fill=BAD, outline="")
        elif self.remote:
            if self.is_dir:  # chevron: open this folder
                d = px(4)
                self.create_line(cx - d / 2, cy - d - 1, cx + d / 2, cy, cx - d / 2, cy + d + 1,
                                 fill=TEXT if self.hover else MUTED, width=2, capstyle="round",
                                 joinstyle="round")
        elif self.hover and self.removable:
            d = px(4)
            self.create_line(cx - d, cy - d, cx + d, cy + d, fill=TEXT, width=2, capstyle="round")
            self.create_line(cx - d, cy + d, cx + d, cy - d, fill=TEXT, width=2, capstyle="round")
        else:
            self.create_oval(cx - px(3), cy - px(3), cx + px(3), cy + px(3), fill=FAINT, outline="")


class Segmented(tk.Canvas):
    """Two-way switch (To phone / From phone)."""

    def __init__(self, master, options, command, bg=None):
        bg = BG if bg is None else bg
        self.fnt = font(10, "bold")
        self.options, self.command, self.value = options, command, options[0][0]
        self.seg_w = [self.fnt.measure(lbl) + px(36) for _k, lbl in options]
        super().__init__(master, width=sum(self.seg_w) + px(8), height=px(40), bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2", takefocus=1)
        self._focus = False
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Button-1>", self._click)
        self.bind("<FocusIn>", lambda e: self._set_focus(True))
        self.bind("<FocusOut>", lambda e: self._set_focus(False))
        self.bind("<Left>", lambda e: self._step(-1))
        self.bind("<Right>", lambda e: self._step(1))

    def _set_focus(self, on):
        self._focus = on
        self.draw()

    def _step(self, d):
        keys = [k for k, _l in self.options]
        i = min(max(keys.index(self.value) + d, 0), len(keys) - 1)
        self.command(keys[i])

    def set(self, key):
        self.value = key
        self.draw()

    def _click(self, e):
        x = px(4)
        for (key, _lbl), w in zip(self.options, self.seg_w):
            if x <= e.x < x + w:
                self.command(key)
                return
            x += w

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        rrect(self, 1, 1, w - 1, h - 1, px(11), fill=SURFACE,
              outline=ACCENT_HI if self._focus else LINE, width=2 if self._focus else 1)
        x = px(4)
        for (key, lbl), sw in zip(self.options, self.seg_w):
            on = key == self.value
            if on:
                rrect(self, x, px(4), x + sw, h - px(4), px(8), fill=RAISED_HI, outline=LINE_HI, width=1)
            self.create_text(x + sw / 2, h / 2, text=lbl, font=self.fnt, fill=TEXT if on else MUTED)
            x += sw


class FileList(tk.Frame):
    def __init__(self, master, on_remove):
        super().__init__(master, bg=BG)
        self.on_remove = on_remove
        self.rows = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        self.sb = ttk.Scrollbar(self, orient="vertical", style="Dark.Vertical.TScrollbar",
                                command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win, width=e.width))
        self.bind("<Enter>", self._bind_wheel)
        self.bind("<Leave>", self._unbind_wheel)

    def _on_scroll(self, lo, hi):
        self.sb.set(lo, hi)
        if float(lo) <= 0 and float(hi) >= 1:
            self.sb.grid_remove()
        else:
            self.sb.grid(row=0, column=1, sticky="ns", padx=(px(8), 0))

    def _bind_wheel(self, _e):
        self.canvas.bind_all("<MouseWheel>", self._wheel)
        self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-2, "units"))
        self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(2, "units"))

    def _unbind_wheel(self, _e):
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.unbind_all(ev)

    def _wheel(self, e):
        if self.sb.winfo_ismapped():
            self.canvas.yview_scroll(int(-e.delta / 120) * 2 or (-2 if e.delta > 0 else 2), "units")

    def add(self, path, **kw):
        row = Row(self.inner, path, self.on_remove, **kw)
        row.pack(fill="x")
        self.rows[path] = row
        return row

    def remove(self, path):
        row = self.rows.pop(path, None)
        if row:
            row.destroy()

    def clear(self):
        for row in self.rows.values():
            row.destroy()
        self.rows.clear()

    def set_size(self, path, text):
        row = self.rows.get(path)
        if row:
            row.size_text = text
            row.redraw()

    def set_note(self, path, text):
        row = self.rows.get(path)
        if row:
            row.note = text
            row.redraw()

    def set_state(self, path, state):
        row = self.rows.get(path)
        if not row:
            return
        row.set_state(state)
        if state == "sending":
            self.update_idletasks()
            top = self.canvas.canvasy(0)
            bottom = top + self.canvas.winfo_height()
            y, rh = row.winfo_y(), row.winfo_height()
            total = max(self.inner.winfo_height(), 1)
            if y < top or y + rh > bottom:
                self.canvas.yview_moveto(max(0.0, (y - rh) / total))

    def set_removable(self, on):
        for row in self.rows.values():
            row.removable = on
            row.redraw()

    def reset_states(self):
        for row in self.rows.values():
            row.note = ""
            row.set_state("queued")

    def pulse(self):
        for row in self.rows.values():
            if row.state == "sending":
                row.phase = (row.phase + 1) % 20
                row.redraw()


class CheckRow(tk.Canvas):
    """Checkbox with a label and a one-line hint."""

    def __init__(self, master, text, hint, variable, command=None):
        super().__init__(master, height=px(44), bg=BG, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1)
        self.text, self.hint, self.var, self.command = text, hint, variable, command
        self._hover = self._focus = False
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Enter>", lambda e: self._set(_hover=True))
        self.bind("<Leave>", lambda e: self._set(_hover=False))
        self.bind("<ButtonRelease-1>", lambda e: self.toggle())
        self.bind("<FocusIn>", lambda e: self._set(_focus=True))
        self.bind("<FocusOut>", lambda e: self._set(_focus=False))
        self.bind("<space>", lambda e: self.toggle())
        self.bind("<Return>", lambda e: self.toggle())

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.draw()

    def toggle(self):
        self.var.set(not self.var.get())
        if self.command:
            self.command()
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 40:
            return
        if self._focus:
            rrect(self, 0, 2, w, h - 2, px(10), fill="", outline=ACCENT_HI, width=2)
        bs, bx, by = px(20), px(8), (h - px(20)) // 2
        if self.var.get():
            rrect(self, bx, by, bx + bs, by + bs, px(6), fill=PRIMARY, outline="")
            self.create_line(bx + px(5), by + px(10), bx + px(8.5), by + px(13.5), bx + px(15), by + px(6.5),
                             fill=PRIMARY_FG, width=2, capstyle="round", joinstyle="round")
        else:
            rrect(self, bx + 1, by + 1, bx + bs - 1, by + bs - 1, px(6), fill="",
                  outline=TEXT if self._hover else LINE_HI, width=2)
        tx = bx + bs + px(12)
        self.create_text(tx, h / 2 - px(7), text=ellipsize(self.text, font(10), w - tx), anchor="w",
                         font=font(10), fill=TEXT)
        self.create_text(tx, h / 2 + px(9), text=ellipsize(self.hint, font(9), w - tx), anchor="w",
                         font=font(9), fill=MUTED)


class Modal(tk.Toplevel):
    def __init__(self, app, title, width=440):
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.title(title)
        self.configure(bg=BG)
        self.transient(app)
        self.resizable(False, False)
        self.min_w = px(width)
        self.body = tk.Frame(self, bg=BG, padx=px(28), pady=px(24))
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda e: self.destroy())

    def fit_loop(self):
        """Grow or shrink to the content as it changes."""
        try:
            if not self.winfo_exists():
                return
            h = self.winfo_reqheight()
            if h != self.winfo_height():
                self.geometry(f"{self.winfo_width()}x{h}")
            self.after(150, self.fit_loop)
        except tk.TclError:
            pass

    def present(self):
        self.update_idletasks()
        w = max(self.winfo_reqwidth(), self.min_w)
        h = self.winfo_reqheight()
        x = self.app.winfo_rootx() + (self.app.winfo_width() - w) // 2
        y = self.app.winfo_rooty() + max(px(40), (self.app.winfo_height() - h) // 3)
        self.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")
        style_titlebar(self)
        self.deiconify()
        self.update()
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_set()


# ----------------------------------------------------------------------- app
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self._prefs = load_prefs()
        self._status = ("Add files to get started", "normal")
        self._log_history = []
        global SCALE
        SCALE = max(1.0, self.winfo_fpixels("1i") / 96.0)
        init_fonts(self)
        if sys.platform == "win32":
            try:  # own taskbar identity, so the pinned icon is ours and not python's
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("nicolous.ADBFileTransfer")
            except Exception:  # noqa: BLE001
                pass
        self.title(APP_TITLE)
        self.configure(bg=BG)
        self._set_icon()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(px(1060), sw - 60), min(px(780), sh - 90)
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(0, (sh - h) // 3)}")
        self.minsize(min(px(960), w), min(px(640), h))

        saved_adb = self._prefs.get("adb_path", "")
        self.adb_path = tk.StringVar(value=saved_adb if saved_adb and os.path.isfile(saved_adb) else find_adb())
        self.device_var = tk.StringVar()
        self.dest_var = tk.StringVar(value=DEFAULT_DEST)
        self.save_var = tk.StringVar(value=pc_places()[0][1])
        self.mode = "push"  # push: PC -> phone, pull: phone -> PC
        self.remote_path = "/sdcard/"
        self.sel = []  # selected phone paths (pull)
        self.rsizes = {}
        self.rdirs = set()
        self._browse_gen = 0

        self.items = []  # absolute paths to transfer
        self.apks = []  # APK files queued for install
        saved = self._prefs.get("install_opts", {})
        self.opt_vars = {k: tk.BooleanVar(value=saved.get(k, default)) for k, _l, _h, default in INSTALL_OPTIONS}
        for var in self.opt_vars.values():
            var.trace_add("write", lambda *_: self._save_opts())
        self.sizes = {}  # path -> bytes (once known)
        self.devices = {}  # display label -> serial
        self.models = {}  # serial -> nice model name
        self.q = queue.Queue()
        self.worker = None
        self.proc = None
        self.cancel_flag = threading.Event()
        self.sending = False
        self._bytes = self._total = 0
        self._disp = 0.0
        self._t0 = self._last_t = 0.0
        self._last_bytes = 0
        self._speed = 0.0
        self._index = (0, 0)

        self.can_drop = False
        if windnd is not None:
            try:
                windnd.hook_dropfiles(self, func=self._on_drop)
                self.can_drop = True
            except Exception:
                pass

        self._style()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.dest_var.trace_add("write", lambda *_: self._sync_chips())
        self.save_var.trace_add("write", lambda *_: self._sync_chips())
        self.device_var.trace_add("write", lambda *_: self._apply_device())
        self._sync_chips()
        self._update_adb_label()
        style_titlebar(self)
        self.after(50, self._drain_queue)
        self.after(300, self.refresh_devices)
        self._thumbs = {}
        self._watching, self._wserials, self._offered, self._last_auto = False, set(), set(), 0.0
        self.after(3500, self._watch_tick)
        self._ipc_start()
        if not self._adb_ok():
            self.after(500, self.offer_adb_download)
        if APP_BUILD or os.environ.get("ADB_UPDATE_API"):
            self._upd = None
            threading.Thread(target=self._check_update, daemon=True).start()
            self.after(1500, self._poll_update)

    def _set_icon(self):
        try:
            self._icon = tk.PhotoImage(data="".join(ICON_DARK))
            self.iconphoto(True, self._icon)
        except tk.TclError:
            pass

    def _save_opts(self):
        self._prefs["install_opts"] = {k: v.get() for k, v in self.opt_vars.items()}
        save_prefs(self._prefs)

    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.layout("Dark.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        s.configure("Dark.Vertical.TScrollbar", troughcolor=BG, background=RAISED_HI,
                    bordercolor=BG, lightcolor=RAISED_HI, darkcolor=RAISED_HI, width=px(8))
        s.map("Dark.Vertical.TScrollbar", background=[("active", FAINT)])
        s.configure("TCombobox", fieldbackground=RAISED, background=RAISED, foreground=TEXT,
                    arrowcolor=MUTED, bordercolor=LINE, lightcolor=RAISED, darkcolor=RAISED,
                    padding=px(8), arrowsize=px(14))
        s.map("TCombobox",
              fieldbackground=[("readonly", RAISED)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", RAISED)], selectforeground=[("readonly", TEXT)],
              bordercolor=[("focus", ACCENT)], arrowcolor=[("hover", TEXT)])
        self.option_add("*TCombobox*Listbox.background", RAISED)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", RAISED_HI)
        self.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        self.option_add("*TCombobox*Listbox.font", font(10))

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self.route = Route(self, platform.node())
        self.route.grid(row=0, column=0, sticky="ew")

        body = tk.Frame(self, bg=BG)
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self._build_files(body).grid(row=0, column=0, sticky="nsew")
        tk.Frame(body, bg=LINE, width=1).grid(row=0, column=1, sticky="ns")
        self._build_side(body).grid(row=0, column=2, sticky="ns")

        self._build_bar()
        self._build_log()

    def _build_files(self, parent):
        f = tk.Frame(parent, bg=BG, padx=px(28), pady=px(24))
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        bar = tk.Frame(f, bg=BG)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, px(12)))
        self.seg = Segmented(bar, [("push", "To phone"), ("pull", "From phone"), ("install", "Install apps")],
                             self.set_direction)
        self.seg.pack(side="left")
        self.tools = tk.Frame(bar, bg=BG)
        RButton(self.tools, "Clear", self.clear_items, "quiet", height=32, pad=12).pack(side="right")
        RButton(self.tools, "Add folder", self.add_folder, "ghost", height=32, pad=14).pack(
            side="right", padx=px(8))
        RButton(self.tools, "Add files", self.add_files, "ghost", height=32, pad=14).pack(side="right")
        self.apk_tools = tk.Frame(bar, bg=BG)
        RButton(self.apk_tools, "Clear", self.clear_apks, "quiet", height=32, pad=12).pack(side="right")
        RButton(self.apk_tools, "Add folder", self.add_apk_folder, "ghost", height=32, pad=14).pack(
            side="right", padx=px(8))
        RButton(self.apk_tools, "Add APKs", self.add_apks, "ghost", height=32, pad=14).pack(side="right")

        stage = self.push_stage = tk.Frame(f, bg=BG)
        stage.grid(row=1, column=0, sticky="nsew")
        stage.columnconfigure(0, weight=1)
        stage.rowconfigure(0, weight=1)
        self.dropzone = DropZone(stage, self.add_files, self.add_folder, self.can_drop)
        self.filelist = FileList(stage, self.remove_path)
        self.dropzone.grid(row=0, column=0, sticky="nsew")

        # install apps
        astage = self.apk_stage = tk.Frame(f, bg=BG)
        astage.columnconfigure(0, weight=1)
        astage.rowconfigure(0, weight=1)
        self.apk_drop = DropZone(astage, self.add_apks, self.add_apk_folder, self.can_drop, labels=dict(
            drop="Drop APK files here", add="Add APK files",
            sub="Also works with .apks, .xapk and .apkm bundles",
            b1="Add APKs", b2="Add folder"))
        self.apklist = FileList(astage, self.remove_apk)
        self.apk_drop.grid(row=0, column=0, sticky="nsew")

        # phone browser (From phone)
        ps = self.pull_stage = tk.Frame(f, bg=BG)
        ps.columnconfigure(0, weight=1)
        ps.rowconfigure(1, weight=1)
        pbar = tk.Frame(ps, bg=BG)
        pbar.grid(row=0, column=0, sticky="ew", pady=(0, px(8)))
        self.up_btn = RButton(pbar, "Up", self.browse_up, "ghost", height=32, pad=16)
        self.up_btn.pack(side="left")
        RButton(pbar, "Reload", lambda: self.browse(self.remote_path), "quiet", height=32, pad=12).pack(side="right")
        self.path_lbl = tk.Label(pbar, text="", font=font(10, mono=True), bg=BG, fg=MUTED, anchor="w")
        self.path_lbl.pack(side="left", fill="x", expand=True, padx=px(12))
        self.phonelist = FileList(ps, None)
        self.phonelist.grid(row=1, column=0, sticky="nsew")
        self.browse_msg = tk.Label(ps, text="", font=font(10), bg=BG, fg=MUTED, justify="center")
        return f

    def _section(self, parent, title, first=False):
        lbl = tk.Label(parent, text=title, font=font(12, "bold"), bg=BG, fg=TEXT, anchor="w")
        lbl.pack(fill="x", pady=(0 if first else px(24), px(8)))
        return lbl

    def _build_side(self, parent):
        side = tk.Frame(parent, bg=BG, width=px(344))
        side.pack_propagate(False)
        inner = tk.Frame(side, bg=BG)
        inner.pack(fill="both", expand=True, padx=px(24), pady=px(24))

        # destination (phone folder when sending, PC folder when saving)
        self.side_title = self._section(inner, "Send to", first=True)
        holder = tk.Frame(inner, bg=BG)
        holder.pack(fill="x")

        self.push_dest = tk.Frame(holder, bg=BG)
        grid = tk.Frame(self.push_dest, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="chips")
        self.chips = {}
        for i, (label, path) in enumerate(PRESETS):
            b = RButton(grid, label, lambda p=path: self.dest_var.set(p), "chip", height=36, pad=12)
            b.grid(row=i // 2, column=i % 2, sticky="ew",
                   padx=(0, px(4)) if i % 2 == 0 else (px(4), 0), pady=px(4))
            self.chips[path] = b
        tk.Label(self.push_dest, text="Folder on the phone", font=font(9), bg=BG, fg=MUTED,
                 anchor="w").pack(fill="x", pady=(px(16), px(8)))
        Field(self.push_dest, textvariable=self.dest_var, mono=True).pack(fill="x")
        self.push_dest.pack(fill="x")

        self.pull_dest = tk.Frame(holder, bg=BG)
        pgrid = tk.Frame(self.pull_dest, bg=BG)
        pgrid.pack(fill="x")
        pgrid.columnconfigure((0, 1), weight=1, uniform="pchips")
        self.save_chips = {}
        for i, (label, path) in enumerate(pc_places()):
            b = RButton(pgrid, label, lambda p=path: self.save_var.set(p), "chip", height=36, pad=12)
            b.grid(row=i // 2, column=i % 2, sticky="ew",
                   padx=(0, px(4)) if i % 2 == 0 else (px(4), 0), pady=px(4))
            self.save_chips[path] = b
        tk.Label(self.pull_dest, text="Folder on this PC", font=font(9), bg=BG, fg=MUTED,
                 anchor="w").pack(fill="x", pady=(px(16), px(8)))
        prow = tk.Frame(self.pull_dest, bg=BG)
        prow.pack(fill="x")
        prow.columnconfigure(0, weight=1)
        Field(prow, textvariable=self.save_var, mono=True).grid(row=0, column=0, sticky="ew")
        RButton(prow, "Browse", self.browse_save, "ghost", height=40, pad=16).grid(
            row=0, column=1, padx=(px(8), 0))

        self.apk_opts = tk.Frame(holder, bg=BG)
        for key, label, hint, _d in INSTALL_OPTIONS:
            CheckRow(self.apk_opts, label, hint, self.opt_vars[key]).pack(fill="x")

        # connection
        head = tk.Frame(inner, bg=BG)
        head.pack(fill="x", pady=(px(24), px(8)))
        tk.Label(head, text="Phone", font=font(12, "bold"), bg=BG, fg=TEXT).pack(side="left")
        RButton(head, "Refresh", self.refresh_devices, "quiet", height=28, pad=10, size=9).pack(side="right")
        self.device_combo = ttk.Combobox(inner, textvariable=self.device_var, state="readonly",
                                         font=font(10))
        self.device_combo.pack(fill="x", ipady=px(4))

        row = tk.Frame(inner, bg=BG)
        row.pack(fill="x", pady=(px(8), 0))
        row.columnconfigure((0, 1), weight=1, uniform="pair")
        RButton(row, "Scan QR", self.qr_connect, "ghost", height=36).grid(
            row=0, column=0, sticky="ew", padx=(0, px(4)))
        RButton(row, "Pair with code", self.pair_with_code, "ghost", height=36).grid(
            row=0, column=1, sticky="ew", padx=(px(4), 0))

        tk.Label(inner, text="Wi-Fi address", font=font(9), bg=BG, fg=MUTED, anchor="w").pack(
            fill="x", pady=(px(16), px(8)))
        wrow = tk.Frame(inner, bg=BG)
        wrow.pack(fill="x")
        wrow.columnconfigure(0, weight=1)
        self.wifi_field = Field(wrow, placeholder="192.168.1.5:5555", mono=True)
        self.wifi_field.grid(row=0, column=0, sticky="ew")
        RButton(wrow, "Connect", self.wifi_connect, "ghost", height=40, pad=16).grid(
            row=0, column=1, padx=(px(8), 0))

        # adb location, at the bottom
        foot = tk.Frame(inner, bg=BG)
        foot.pack(side="bottom", fill="x")
        self.adb_lbl = tk.Label(foot, text="", font=font(9), bg=BG, fg=MUTED, anchor="w")
        self.adb_lbl.pack(side="left", fill="x", expand=True)
        self.adb_btn = RButton(foot, "Change", self.browse_adb, "quiet", height=28, pad=10, size=9)
        self.adb_btn.pack(side="right")
        self.adb_get_btn = RButton(foot, "Download", self.download_adb, "quiet", height=28, pad=10, size=9)
        return side

    def _build_bar(self):
        bar = tk.Frame(self, bg=SURFACE)
        bar.grid(row=2, column=0, sticky="ew")
        tk.Frame(bar, bg=LINE, height=1).pack(fill="x")
        inner = tk.Frame(bar, bg=SURFACE, padx=px(28), pady=px(16))
        inner.pack(fill="x")
        inner.columnconfigure(0, weight=1)

        top = tk.Frame(inner, bg=SURFACE)
        top.grid(row=0, column=0, sticky="ew")
        self.status_lbl = tk.Label(top, text="Add files to get started", font=font(10),
                                   bg=SURFACE, fg=TEXT, anchor="w")
        self.status_lbl.pack(side="left", fill="x", expand=True)
        self.act_btn = RButton(top, "Activity", self.toggle_log, "quiet", height=26, pad=10, size=9, bg=SURFACE)
        self.act_btn.pack(side="right")
        self.tools_btn = RButton(top, "Tools", self.open_tools, "quiet", height=26, pad=10, size=9, bg=SURFACE)
        self.tools_btn.pack(side="right", padx=(0, px(4)))
        self.stats_lbl = tk.Label(top, text="", font=font(9, mono=True), bg=SURFACE, fg=MUTED)
        self.stats_lbl.pack(side="right", padx=(0, px(8)))
        self.progress = ProgressBar(inner, bg=SURFACE)
        self.progress.grid(row=1, column=0, sticky="ew", pady=(px(8), 0))

        btns = tk.Frame(inner, bg=SURFACE)
        btns.grid(row=0, column=1, rowspan=2, padx=(px(24), 0))
        self.cancel_btn = RButton(btns, "Cancel", self.cancel_transfer, "danger", height=44, pad=22, bg=SURFACE)
        self.send_btn = RButton(btns, "Send to phone", self.start_transfer, "primary", height=44,
                                pad=32, size=10, weight="bold", bg=SURFACE)
        self.send_btn.pack(side="right")

    def _build_log(self):
        self.log_frame = tk.Frame(self, bg=SURFACE)
        wrap = tk.Frame(self.log_frame, bg=SURFACE, padx=px(28), pady=px(4))
        wrap.pack(fill="both", expand=True)
        wrap.columnconfigure(0, weight=1)
        self.log = tk.Text(wrap, height=9, state="disabled", wrap="word", bg=SURFACE, fg=LOGFG,
                           font=font(9, mono=True), relief="flat", bd=0, highlightthickness=0,
                           padx=0, pady=px(8), selectbackground=RAISED_HI, spacing1=px(2))
        sb = ttk.Scrollbar(wrap, orient="vertical", style="Dark.Vertical.TScrollbar", command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.grid(row=0, column=0, sticky="ew")
        sb.grid(row=0, column=1, sticky="ns", padx=(px(8), 0))
        for tag, color in (("err", BAD), ("warn", WARN), ("cmd", TEXT), ("ok", OK)):
            self.log.tag_configure(tag, foreground=color)
        self._log_open = False

    # ------------------------------------------------------------- helpers
    def toggle_log(self):
        self._log_open = not self._log_open
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        if self._log_open:
            self.log_frame.grid(row=3, column=0, sticky="ew")
            self.act_btn.set_text("Hide activity")
            self.update_idletasks()
            self._log_h = self.log_frame.winfo_reqheight()
            self.geometry(f"{w}x{h + self._log_h}")  # grow so the side panel keeps its room
            self.log.see("end")
        else:
            self.log_frame.grid_remove()
            self.act_btn.set_text("Activity")
            self.geometry(f"{w}x{max(self.minsize()[1], h - getattr(self, '_log_h', 0))}")

    def log_write(self, msg):
        msg = msg.rstrip("\n")
        low = msg.lower()
        tag = None
        if msg.startswith(("[error]", "[failed]")) or low.startswith(("pairing failed", "error")):
            tag = "err"
        elif msg.startswith("[warn]"):
            tag = "warn"
        elif msg.startswith(">"):
            tag = "cmd"
        elif low.startswith(("done", "sent", "connected")):
            tag = "ok"
        self._log_history.append((msg, tag))
        del self._log_history[:-500]
        self._log_insert(msg, tag)

    def _log_insert(self, msg, tag):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n", tag or ())
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_status(self, text, tone="normal"):
        color = {"normal": TEXT, "ok": OK, "bad": BAD, "dim": MUTED}[tone]
        self._status = (text, tone)
        self.status_lbl.configure(text=text, fg=color)

    def alert(self, title, body, tone="info"):
        m = Modal(self, title, 420)
        color = {"info": MUTED, "error": BAD, "warn": WARN, "ok": OK}[tone]
        head = tk.Frame(m.body, bg=BG)
        head.pack(fill="x")
        dot = tk.Canvas(head, width=px(12), height=px(12), bg=BG, highlightthickness=0)
        dot.create_oval(1, 1, px(11), px(11), fill=color, outline="")
        dot.pack(side="left", padx=(0, px(8)))
        tk.Label(head, text=title, font=font(14, "bold"), bg=BG, fg=TEXT).pack(side="left")
        tk.Label(m.body, text=body, font=font(10), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(360)).pack(fill="x", pady=(px(12), px(20)))
        RButton(m.body, "OK", m.destroy, "primary", height=40, pad=28, weight="bold").pack(anchor="e")
        m.bind("<Return>", lambda e: m.destroy())
        m.present()
        m.wait_window()

    def adb(self):
        path = self.adb_path.get().strip()
        if not path or not (os.path.isfile(path) or shutil.which(path)):
            raise FileNotFoundError(
                "adb not found. Use Download at the bottom right to get it, "
                "or Locate to pick an adb you already have."
            )
        return path

    def run_adb(self, args, timeout=30):
        return subprocess.run(
            [self.adb()] + args,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            env=ADB_ENV,
            creationflags=CREATE_NO_WINDOW,
        )

    def selected_serial(self):
        return self.devices.get(self.device_var.get())

    def _update_adb_label(self):
        path = self.adb_path.get().strip()
        if path and (os.path.isfile(path) or shutil.which(path)):
            self.adb_lbl.configure(text=ellipsize("adb: " + path, font(9), px(220), keep="end"), fg=MUTED)
            self.adb_btn.set_text("Change")
            self.adb_get_btn.pack_forget()
        else:
            self.adb_lbl.configure(text="adb not found", fg=BAD)
            self.adb_btn.set_text("Locate")
            self.adb_get_btn.pack(side="right", after=self.adb_btn)

    def _sync_chips(self):
        cur = self.dest_var.get().strip().rstrip("/")
        for path, chip in self.chips.items():
            chip.set_kind("chip_on" if path.rstrip("/") == cur else "chip")
        save = os.path.normcase(os.path.normpath(self.save_var.get().strip() or "."))
        for path, chip in self.save_chips.items():
            chip.set_kind("chip_on" if os.path.normcase(os.path.normpath(path)) == save else "chip")

    @staticmethod
    def _conn_type(serial):
        if serial.startswith("emulator-"):
            return "Emulator"
        if ":" in serial or "_adb" in serial or "." in serial:
            return "Wi-Fi"
        return "USB"

    def _apply_device(self):
        serial = self.selected_serial()
        if not serial:
            self.route.set_device(None)
            return
        short = serial if len(serial) <= 22 else serial[:10] + "…"
        self.route.set_device(self.models.get(serial, "Android device"),
                              f"{self._conn_type(serial)} · {short}")
        if self.mode == "pull" and not self.sending:
            self.browse(self.remote_path)

    # ---------------------------------------------------------- ADB / device
    def _ipc_start(self):
        """Listen on localhost so a second launch (Explorer's Send to) can pass its files to this window."""
        import socket
        self._incoming, self._incoming_t = [], 0.0
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if sys.platform != "win32":
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", IPC_PORT))
            srv.listen(5)
        except OSError:
            return

        def serve():
            while True:
                try:
                    conn, _addr = srv.accept()
                    with conn:
                        conn.settimeout(2)
                        data = b""
                        while not data.endswith(b"\n") and len(data) < 1_000_000:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data += chunk
                        paths = json.loads(data.decode("utf-8") or "{}").get("paths", [])
                        self._incoming.append([p for p in paths if isinstance(p, str)])
                        self._incoming_t = time.time()
                        conn.sendall(b"ok\n")
                except Exception:  # noqa: BLE001
                    continue

        threading.Thread(target=serve, daemon=True).start()
        self.after(300, self._ipc_poll)

    def _ipc_poll(self):
        try:
            self.after(300, self._ipc_poll)
        except tk.TclError:
            return
        if self._incoming and time.time() - self._incoming_t > 0.5:
            batch, self._incoming = self._incoming, []
            self._open_with([p for group in batch for p in group])

    def _open_with(self, paths):
        """Bring the window forward and queue files that came from Explorer."""
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(300, lambda: self.attributes("-topmost", False))
            self.focus_force()
        except tk.TclError:
            pass
        paths = [p for p in paths if os.path.exists(p)]
        if paths and not self.sending:
            if self.mode != "push":
                self.set_direction("push")
            self.after(250, lambda: self._add_paths(paths))

    def _start_thumbs(self, gen, paths):
        if Image is None or not paths:
            return
        todo = []
        for p in paths:
            img = self._thumbs.get((False, p))
            row = self.phonelist.rows.get(p)
            if img is not None and row is not None:
                row.set_thumb(img)
            elif img is None:
                todo.append(p)
        todo = todo[:60]
        serial = self.selected_serial()
        if not todo or not serial:
            return
        try:
            adb = self.adb()
        except FileNotFoundError:
            return
        threading.Thread(target=self._thumb_worker, args=(adb, serial, gen, todo), daemon=True).start()

    def _thumb_worker(self, adb, serial, gen, todo):
        tmpdir = tempfile.mkdtemp(prefix="adbthumb_")
        try:
            for p in todo:
                if gen != self._browse_gen:
                    break
                local = os.path.join(tmpdir, "t" + os.path.splitext(p)[1])
                try:
                    r = subprocess.run([adb, "-s", serial, "pull", p, local], capture_output=True, timeout=60,
                                       env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                    if r.returncode == 0 and os.path.isfile(local):
                        self.q.put(("thumb", gen, p, make_thumb(local, px(40))))
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        os.remove(local)
                    except OSError:
                        pass
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _local_thumbs(self, paths):
        if Image is None:
            return
        todo = [p for p in paths if p.lower().endswith(IMG_EXT) and os.path.isfile(p)
                and os.path.getsize(p) < 30_000_000][:60]
        if not todo:
            return

        def work():
            for p in todo:
                try:
                    self.q.put(("thumb", None, p, make_thumb(p, px(40))))
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=work, daemon=True).start()

    def _watch_tick(self):
        """Every few seconds: notice phones coming and going, and reconnect known Wi-Fi phones."""
        try:
            self.after(4000, self._watch_tick)
        except tk.TclError:
            return
        if self.sending or self._watching or not self._adb_ok():
            return
        adb = self.adb()
        self._watching = True
        auto = self._prefs.get("auto_wifi", True) and time.time() - self._last_auto > 20

        def listing():
            r = subprocess.run([adb, "devices"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=ADB_ENV,
                               creationflags=CREATE_NO_WINDOW)
            return [ln.split()[0] for ln in r.stdout.splitlines()[1:] if ln.split()[1:2] == ["device"]]

        def work():
            now = listing()
            if not now and auto:
                self._last_auto = time.time()
                try:
                    out = subprocess.run([adb, "mdns", "services"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                                         env=ADB_ENV, creationflags=CREATE_NO_WINDOW).stdout
                    for host in re.findall(r"_adb-tls-connect\._tcp\.?\s+(\d+\.\d+\.\d+\.\d+:\d+)", out):
                        subprocess.run([adb, "connect", host], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                                       env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                    now = listing()
                except Exception:  # noqa: BLE001
                    pass
            return now

        def done(res, err):
            self._watching = False
            if err or res is None:
                return
            fresh = [s for s in res if s not in self._wserials]
            changed = set(res) != set(self.devices.values())
            self._wserials = set(res)
            if changed and not self.sending:
                self.refresh_devices()
            for s in fresh:
                self.on_new_device(s)

        self._bg(work, done)

    def on_new_device(self, serial):
        if self._prefs.get("auto_backup") == "never" or serial in self._offered or self.sending:
            return
        self._offered.add(serial)
        self.after(500, lambda: self.offer_backup(serial))

    def offer_backup(self, serial):
        if self.sending or serial not in self.devices.values():
            return
        name = self.models.get(serial, "your phone")
        base = self._prefs.get("backup_dir") or os.path.join(os.path.expanduser("~"), "Documents", "Phone backup")
        m = Modal(self, "Back up phone?", 440)
        self._head(m, f"Back up {name}?", f"New photos, videos and WhatsApp media are copied to "
                   f"{ellipsize(self.backup_target(serial, base), font(10), px(380), keep='end')}. "
                   "Files you already saved are skipped.")
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x", pady=(px(8), 0))

        def never():
            self._prefs["auto_backup"] = "never"
            save_prefs(self._prefs)
            m.destroy()

        def go():
            m.destroy()
            self.device_var.set(next((k for k, v in self.devices.items() if v == serial), self.device_var.get()))
            self._apply_device()
            keys = [k for k, v in (self._prefs.get("backup_sets") or {}).items() if v] or ["cam", "pics", "wa"]
            chosen = [(k, p, first) for k, _l, p, first in self.BACKUP_SETS if k in keys]

            def found(res, err):
                if res:
                    self.begin_backup(res, self.backup_target(serial, base))

            self._bg(lambda: self.find_backup_paths(serial, chosen), found)

        RButton(bar, "Back up now", go, "primary", height=40, pad=24, weight="bold").pack(side="right")
        RButton(bar, "Not now", m.destroy, "ghost", height=40, pad=20).pack(side="right", padx=(0, px(8)))
        RButton(bar, "Don't ask again", never, "quiet", height=40, pad=12).pack(side="left")
        m.present()

    def _adb_ok(self):
        path = self.adb_path.get().strip()
        return bool(path) and (os.path.isfile(path) or bool(shutil.which(path)))

    def _check_update(self):
        """Background: ask GitHub for the newest build; offer it when it is newer than this one."""
        import urllib.request
        try:
            req = urllib.request.Request(UPDATE_API, headers={"User-Agent": "ADBFileTransfer",
                                                              "Accept": "application/vnd.github+json"})
            with open_url(req, timeout=15) as r:
                rel = json.load(r)
            m = re.search(r"#(\d+)", rel.get("name") or "")
            build = int(m.group(1)) if m else 0
            assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
            url = assets.get("ADBFileTransfer-Setup.exe")
            if build > APP_BUILD and url:
                self._upd = (build, url, rel.get("html_url", ""))
        except Exception:  # noqa: BLE001 - offline or rate limited: stay quiet
            pass

    def _poll_update(self):
        if self._upd:
            args, self._upd = self._upd, None
            self.offer_update(*args)
        elif threading.active_count() > 1:
            self.after(500, self._poll_update)

    def offer_update(self, build, url, page):
        if self.sending:
            self.after(30000, lambda: self.offer_update(build, url, page))
            return
        m = Modal(self, "Update available", 440)
        head = tk.Frame(m.body, bg=BG)
        head.pack(fill="x")
        dot = tk.Canvas(head, width=px(12), height=px(12), bg=BG, highlightthickness=0)
        dot.create_oval(1, 1, px(11), px(11), fill=ACCENT, outline="")
        dot.pack(side="left", padx=(0, px(8)))
        tk.Label(head, text="Update available", font=font(14, "bold"), bg=BG, fg=TEXT).pack(side="left")
        installed = is_installed()
        msg = ("A newer version is ready. The app will close, update and open again."
               if installed else
               "A newer version is ready. Open the download page to get it.")
        tk.Label(m.body, text=msg, font=font(10), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(380)).pack(fill="x", pady=(px(12), px(24)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        if installed:
            RButton(bar, "Update now", lambda: (m.destroy(), self.install_update(url)), "primary",
                    height=40, pad=24, weight="bold").pack(side="right")
        else:
            RButton(bar, "Open page", lambda: (m.destroy(), __import__("webbrowser").open(page)),
                    "primary", height=40, pad=24, weight="bold").pack(side="right")
        RButton(bar, "Later", m.destroy, "ghost", height=40, pad=20).pack(side="right", padx=(0, px(8)))
        m.present()

    def install_update(self, url):
        m = Modal(self, "Updating", 440)
        b = m.body
        tk.Label(b, text="Updating", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        tk.Label(b, text="Downloading the new version", font=font(10), bg=BG, fg=MUTED,
                 anchor="w").pack(fill="x", pady=(px(4), px(16)))
        bar = ProgressBar(b, bg=BG)
        bar.pack(fill="x")
        status = tk.Label(b, text="Starting…", font=font(9, mono=True), bg=BG, fg=MUTED, anchor="w",
                          wraplength=px(380), justify="left")
        status.pack(fill="x", pady=(px(12), px(24)))
        cancel = threading.Event()
        qq = queue.Queue()

        def close():
            cancel.set()
            try:
                m.destroy()
            except tk.TclError:
                pass

        btn = RButton(b, "Cancel", close, "ghost", height=40, pad=22)
        btn.pack(anchor="e")
        m.protocol("WM_DELETE_WINDOW", close)

        def poll():
            try:
                if not m.winfo_exists():
                    return
                while True:
                    msg = qq.get_nowait()
                    if msg[0] == "prog":
                        _k, got, total = msg
                        if total:
                            bar.set(got / total)
                            status.configure(text=f"{human_size(got)} of {human_size(total)}")
                    elif msg[0] == "done":
                        _k, ok, text = msg
                        if ok:
                            bar.set(1.0, OK)
                            status.configure(text="Restarting…", fg=OK)
                            try:
                                flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
                                subprocess.Popen([text, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                                                  "/CLOSEAPPLICATIONS"], close_fds=True,
                                                 creationflags=flags if sys.platform == "win32" else 0)
                            except Exception as e:  # noqa: BLE001
                                status.configure(text=f"Could not start the installer: {e}", fg=BAD)
                                btn.set_text("Close")
                                return
                            m.after(600, self.destroy)
                        else:
                            status.configure(text=text, fg=BAD)
                            btn.set_text("Close")
                        return
            except queue.Empty:
                pass
            except tk.TclError:
                return
            m.after(100, poll)

        def work():
            import urllib.request
            tmp = os.path.join(tempfile.mkdtemp(prefix="adbupdate_"), "ADBFileTransfer-Setup.exe")
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "ADBFileTransfer"})
                with open_url(req, timeout=30) as r, open(tmp, "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        if cancel.is_set():
                            return
                        chunk = r.read(64 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        qq.put(("prog", got, total))
                if sys.platform != "win32":
                    os.chmod(tmp, 0o755)
                qq.put(("done", True, tmp))
            except Exception as e:  # noqa: BLE001
                qq.put(("done", False, f"Update failed: {e}"))

        m.present()
        m.after(100, poll)
        threading.Thread(target=work, daemon=True).start()

    # ---------------------------------------------------------------- tools
    def _bg(self, work, done):
        """Run work() off the UI thread, then done(result, error) on it."""
        box = {}

        def run():
            try:
                box["r"] = work()
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()

        def poll():
            if t.is_alive():
                self.after(80, poll)
            else:
                done(box.get("r"), box.get("e"))

        self.after(80, poll)

    @staticmethod
    def _lan_ip():
        import socket
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
                so.connect(("10.255.255.255", 1))  # no packet is sent
                return so.getsockname()[0]
        except OSError:
            try:
                return socket.gethostbyname(socket.gethostname())
            except OSError:
                return "127.0.0.1"

    def open_tools(self):
        if getattr(self, "_tools_modal", None) is not None:
            try:
                if self._tools_modal.winfo_exists():
                    self._tools_modal.lift()
                    return
            except tk.TclError:
                pass
        m = self._tools_modal = Modal(self, "Tools", 600)
        b = m.body
        tk.Label(b, text="Tools", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x", pady=(0, px(12)))
        grid = tk.Frame(b, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1, uniform="t")
        grid.columnconfigure(1, weight=1, uniform="t")
        out = tk.Label(b, text="", font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left", wraplength=px(540))

        def show(text, color=MUTED, mono=False):
            out.configure(text=text, fg=color, font=font(9, mono=mono))
            if text:
                out.pack(fill="x", pady=(px(12), 0), after=grid)
            else:
                out.pack_forget()

        tiles = []

        def tile(title, desc, cmd):
            idx = len(tiles)
            fr = tk.Frame(grid, bg=RAISED, cursor="hand2", highlightthickness=1, highlightbackground=LINE)
            fr.grid(row=idx // 2, column=idx % 2, sticky="nsew", padx=(0, px(8)) if idx % 2 == 0 else 0,
                    pady=(0, px(8)))
            t = tk.Label(fr, text=title, font=font(10, "bold"), bg=RAISED, fg=TEXT, anchor="w")
            t.pack(fill="x", padx=px(12), pady=(px(10), 0))
            d = tk.Label(fr, text=desc, font=font(9), bg=RAISED, fg=MUTED, anchor="w", justify="left",
                         wraplength=px(240), height=2)
            d.pack(fill="x", padx=px(12), pady=(px(2), px(10)))

            def paint(col):
                for w in (fr, t, d):
                    w.configure(bg=col)

            for w in (fr, t, d):
                w.bind("<Enter>", lambda e: paint(RAISED_HI))
                w.bind("<Leave>", lambda e: paint(RAISED))
                w.bind("<ButtonRelease-1>", lambda e: cmd())
            tiles.append(t)
            return t

        def need_phone():
            serial = self.selected_serial()
            if not serial:
                show("Connect a phone first.", BAD)
            return serial

        def go(fn):
            return lambda: (m.destroy(), fn())

        tile("Back up phone", "Copy new photos, WhatsApp and downloads to this PC.", go(self.open_backup))
        tile("Apps", "See installed apps. Uninstall them or save their APK files.", go(self.open_apps))

        tile("Mirror screen", "Show and control the phone on this PC (scrcpy).", go(self.open_mirror))
        tile("Phone files over FTP", "Browse a phone running an FTP server app.", go(self.open_ftp_client))
        ftp_t = tile("Share PC folder over Wi-Fi", "Start an FTP server so the phone can fetch files.", lambda: ftp_toggle())

        def ftp_toggle():
            if getattr(self, "_ftp", None) is not None:
                self.stop_ftp()
                ftp_t.configure(text="Share PC folder over Wi-Fi")
                show("FTP share stopped.")
                return
            if ThreadedFTPServer is None:
                show("FTP needs the pyftpdlib package:  pip install pyftpdlib", BAD)
                return
            folder = filedialog.askdirectory(title="Choose the folder to share")
            if not folder:
                return
            try:
                text = self.start_ftp(os.path.normpath(folder))
            except OSError as e:
                show(f"Could not start: {e}", BAD)
                return
            show(text + "\nClick the tile again to stop.", TEXT, mono=True)
            ftp_t.configure(text="Sharing… (click to stop)")

        def shot_go():
            serial = need_phone()
            if not serial:
                return
            show("Capturing…")

            def done(res, err):
                if err or not res:
                    show(f"Screenshot failed: {err or 'no image'}", BAD)
                else:
                    show("Saved " + res, OK)
                    self.log_write(f"Screenshot saved to {res}")

            self._bg(lambda: self.take_screenshot(serial), done)

        tile("Screenshot", "Save the phone screen to Pictures\\ADB Screenshots.", shot_go)

        def info_go():
            serial = need_phone()
            if not serial:
                return
            show("Reading…")
            self._bg(lambda: self.phone_info(serial),
                     lambda r, e: show(f"Could not read the phone: {e or 'no answer'}", BAD) if e or not r
                     else show(r, TEXT, mono=True))

        tile("Phone info", "Model, Android version, battery and storage.", info_go)
        tile("Send text or link", "Type text on the phone or open a link there.", go(self.open_text_tool))
        tile("Notifications", "See phone notifications and messages on this PC.", go(self.open_notifications))
        tile("History", "What you sent and saved before. Open folders, send again.", go(self.open_history))
        if getattr(self, "_ftp", None) is not None:
            show(self._ftp_text + "\nClick the tile again to stop.", TEXT, mono=True)
            ftp_t.configure(text="Sharing… (click to stop)")

        bar = tk.Frame(b, bg=BG)
        bar.pack(fill="x", pady=(px(8), 0))
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=22).pack(side="right")
        m.present()
        m.fit_loop()

    def open_folder(self, path):
        try:
            if sys.platform == "win32":
                os.startfile(path)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:  # noqa: BLE001
            self.log_write(f"[warn] could not open {path}: {e}")

    # ---- history
    def open_history(self):
        import datetime
        m = Modal(self, "History", 600)
        self._head(m, "History", "Your last transfers on this PC.")
        hist = list(reversed(self._prefs.get("history") or []))
        fr, lb = self._listbox(m.body, height=12, mode="browse")
        fr.pack(fill="x")
        verb = {"push": "Sent", "pull": "Saved", "backup": "Backed up", "install": "Installed"}
        for h in hist:
            when = datetime.datetime.fromtimestamp(h.get("t", 0)).strftime("%d %b  %H:%M")
            what = f"{verb.get(h.get('kind'), 'Done')} {h.get('ok', 0)}"
            if h.get("failed"):
                what += f", {h['failed']} failed"
            if h.get("cancelled"):
                what += " (cancelled)"
            size = f"  {human_size(h['bytes'])}" if h.get("bytes") else ""
            lb.insert("end", f"{when}   {what}{size}   {h.get('device', '')}")
        info = tk.Label(m.body, text="" if hist else "Nothing yet. Transfers show up here.", font=font(9), bg=BG,
                        fg=MUTED, anchor="w", justify="left", wraplength=px(540))
        info.pack(fill="x", pady=(px(8), px(12)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")

        def current():
            sel = lb.curselection()
            return hist[sel[0]] if sel else None

        def open_dest():
            h = current()
            if not h:
                info.configure(text="Select a row first.", fg=BAD)
            elif h["kind"] in ("pull", "backup") and h.get("dest") and os.path.isdir(h["dest"]):
                self.open_folder(h["dest"])
            else:
                info.configure(text="That entry has no folder on this PC.", fg=BAD)

        def again():
            h = current()
            if not h:
                info.configure(text="Select a row first.", fg=BAD)
                return
            have = [p for p in h.get("sources", []) if h["kind"] == "push" and os.path.exists(p)]
            if not have:
                info.configure(text="Only sent files that still exist on this PC can be sent again.", fg=BAD)
                return
            if self.sending:
                info.configure(text="Wait for the current transfer to finish.", fg=BAD)
                return
            m.destroy()
            self.set_direction("push")
            self.after(300, lambda: self._add_paths(have))

        def clear():
            self._prefs["history"] = []
            save_prefs(self._prefs)
            lb.delete(0, "end")
            hist.clear()
            info.configure(text="History cleared.", fg=MUTED)

        RButton(bar, "Clear", clear, "quiet", height=40, pad=16).pack(side="left")
        RButton(bar, "Open folder", open_dest, "quiet", height=40, pad=18).pack(side="right", padx=(0, px(8)))
        RButton(bar, "Send again", again, "quiet", height=40, pad=18).pack(side="right", padx=(0, px(8)))
        m.present()

    # ---- send text or a link
    def open_text_tool(self):
        m = Modal(self, "Send text or link", 480)
        self._head(m, "Send text or link", "Type into the field that is open on the phone, or open a web address there.")
        v = tk.StringVar()
        fld = Field(m.body, textvariable=v)
        fld.pack(fill="x")
        fld.entry.focus_set()
        fld.entry.bind("<Return>", lambda e: type_btn.command())
        info = tk.Label(m.body, text="Tip: open the app and tap the text box on the phone first. A link without a dot "
                                     "is searched on Google.", font=font(9), bg=BG, fg=MUTED, anchor="w",
                        justify="left", wraplength=px(420))
        info.pack(fill="x", pady=(px(8), px(14)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")
        link_btn = RButton(bar, "Open link", None, "quiet", height=40, pad=18)
        link_btn.pack(side="right", padx=(0, px(8)))
        type_btn = RButton(bar, "Type text", None, "primary", height=40, pad=18, weight="bold")
        type_btn.pack(side="right", padx=(0, px(8)))

        def run(kind):
            serial = self.selected_serial()
            text = v.get().strip()
            if not serial:
                info.configure(text="Connect a phone first.", fg=BAD)
                return
            if not text:
                info.configure(text="Type something first.", fg=BAD)
                return
            if kind == "type" and not text.isascii():
                info.configure(text="Only English letters, numbers and symbols can be typed. "
                                    "Use Open link for other text, or paste it on the phone.", fg=BAD)
                return
            type_btn.set_enabled(False)
            link_btn.set_enabled(False)
            info.configure(text="Sending…", fg=MUTED)

            def work():
                if kind == "type":
                    lines = text.replace("\r\n", "\n").split("\n")
                    for n, line in enumerate(lines):
                        if line:
                            rc, out = self._adb_run(serial, "input text " + shlex.quote(line.replace(" ", "%s")))
                            if rc != 0 or "xception" in out or "rror" in out:
                                return False, out or "the phone refused the text"
                        if n < len(lines) - 1:
                            self._adb_run(serial, "input keyevent 66")
                    return True, ""
                if re.match(r"^[a-z][a-z0-9+.-]*:", text, re.I):
                    url = text
                elif "." in text and " " not in text:
                    url = "https://" + text
                else:
                    from urllib.parse import quote_plus
                    url = "https://www.google.com/search?q=" + quote_plus(text)
                self._adb_run(serial, "input keyevent 224")  # wake the screen
                rc, out = self._adb_run(serial, "am start -a android.intent.action.VIEW -d " + shlex.quote(url))
                if rc != 0 or "Error" in out or "xception" in out:
                    return False, out or "no app on the phone could open it"
                return True, ""

            def done(res, err):
                type_btn.set_enabled(True)
                link_btn.set_enabled(True)
                if err:
                    info.configure(text=f"Failed: {err}", fg=BAD)
                elif not res[0]:
                    info.configure(text=f"Failed: {ellipsize(res[1].strip(), font(9), px(400))}", fg=BAD)
                else:
                    info.configure(text="Typed on the phone." if kind == "type" else "Opened on the phone.", fg=OK)

            self._bg(work, done)

        type_btn.command = lambda: run("type")
        link_btn.command = lambda: run("link")
        m.present()

    # ---- notifications
    @staticmethod
    def parse_notifications(text):
        """[(package, title, text)] from `dumpsys notification --noredact`."""
        out, seen = [], set()
        blocks = re.split(r"(?:^|\n)\s*NotificationRecord\(", text)[1:]
        for blk in blocks:
            pm = re.search(r"pkg=(\S+)", blk)
            tm = re.search(r"android\.title=(?:\w+ \()?(.*?)\)?\s*$", blk, re.M)
            xm = re.search(r"android\.text=(?:\w+ \()?(.*?)\)?\s*$", blk, re.M)
            if not pm or not (tm or xm):
                continue
            item = (pm.group(1), (tm.group(1) if tm else "").strip(), (xm.group(1) if xm else "").strip())
            if item[1] in ("", "null") and item[2] in ("", "null"):
                continue
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def open_notifications(self):
        serial = self.selected_serial()
        if not serial:
            self.alert("No phone selected", "Connect a phone first, then open Notifications again.", "info")
            return
        m = Modal(self, "Notifications", 560)
        self._head(m, "Notifications", "What the phone is showing now. New ones appear at the top while this window is open.")
        fr, lb = self._listbox(m.body, height=12, mode="browse")
        fr.pack(fill="x")
        info = tk.Label(m.body, text="Reading…", font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left",
                        wraplength=px(500))
        info.pack(fill="x", pady=(px(8), px(12)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")
        state = {"seen": set(), "lines": [], "busy": False}

        def refresh():
            if state["busy"]:
                return
            state["busy"] = True

            def work():
                return self.parse_notifications(self._adb_shell(serial, "dumpsys notification --noredact", 20))

            def done(res, err):
                state["busy"] = False
                if err:
                    info.configure(text=f"Could not read notifications: {err}", fg=BAD)
                    return
                now = time.strftime("%H:%M")
                fresh = [it for it in (res or []) if it not in state["seen"]]
                for it in reversed(fresh):
                    state["seen"].add(it)
                    pkg = it[0].split(".")[-1]
                    body = " - ".join(x for x in (it[1], it[2]) if x and x != "null")
                    state["lines"].insert(0, f"{now}   {pkg}:  {body}")
                if fresh:
                    lb.delete(0, "end")
                    for ln in state["lines"][:200]:
                        lb.insert("end", ln)
                info.configure(text=f"{len(state['lines'])} notifications" if state["lines"]
                               else "No notifications right now.", fg=MUTED)

            self._bg(work, done)

        def loop():
            try:
                if not m.winfo_exists():
                    return
                refresh()
                m.after(5000, loop)
            except tk.TclError:
                pass

        loop()
        m.present()

    # ---- shared helpers for the tool windows
    def _listbox(self, parent, height=10, mode="extended"):
        fr = tk.Frame(parent, bg=LINE, padx=1, pady=1)
        lb = tk.Listbox(fr, height=height, selectmode=mode, bg=RAISED, fg=TEXT, relief="flat", bd=0,
                        highlightthickness=0, activestyle="none", selectbackground=ACCENT,
                        selectforeground=ACCENT_INK, font=font(10), exportselection=False)
        sb = ttk.Scrollbar(fr, orient="vertical", style="Dark.Vertical.TScrollbar", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        lb.pack(side="left", fill="both", expand=True)
        return fr, lb

    def _head(self, m, title, sub=None):
        tk.Label(m.body, text=title, font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        if sub:
            tk.Label(m.body, text=sub, font=font(10), bg=BG, fg=MUTED, anchor="w", justify="left",
                     wraplength=px(480)).pack(fill="x", pady=(px(4), px(14)))

    def confirm(self, title, body, ok_text="OK"):
        m = Modal(self, title, 420)
        res = {"v": False}
        tk.Label(m.body, text=title, font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        tk.Label(m.body, text=body, font=font(10), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(360)).pack(fill="x", pady=(px(12), px(20)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, ok_text, lambda: (res.update(v=True), m.destroy()), "primary", height=40, pad=24,
                weight="bold").pack(side="right")
        RButton(bar, "Cancel", m.destroy, "ghost", height=40, pad=20).pack(side="right", padx=(0, px(8)))
        m.present()
        m.wait_window()
        return res["v"]

    def _adb_run(self, serial, cmd, timeout=20):
        """(return code, stdout + stderr) of one command on the phone."""
        r = subprocess.run([self.adb(), "-s", serial, "shell", cmd], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
        return r.returncode, (r.stdout + r.stderr).strip()

    def _adb_shell(self, serial, cmd, timeout=30):
        r = subprocess.run([self.adb(), "-s", serial, "shell", cmd], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
        return r.stdout.strip()

    def run_download(self, title, sub, worker, on_ok):
        """Progress window for a download. worker(qq, cancel) reports prog/status/done messages."""
        m = Modal(self, title, 440)
        b = m.body
        tk.Label(b, text=title, font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        tk.Label(b, text=sub, font=font(10), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(px(4), px(16)))
        bar = ProgressBar(b, bg=BG)
        bar.pack(fill="x")
        status = tk.Label(b, text="Starting…", font=font(9, mono=True), bg=BG, fg=MUTED, anchor="w",
                          wraplength=px(380), justify="left")
        status.pack(fill="x", pady=(px(12), px(24)))
        cancel = threading.Event()
        qq = queue.Queue()

        def close():
            cancel.set()
            try:
                m.destroy()
            except tk.TclError:
                pass

        btn = RButton(b, "Cancel", close, "ghost", height=40, pad=22)
        btn.pack(anchor="e")
        m.protocol("WM_DELETE_WINDOW", close)

        def poll():
            try:
                if not m.winfo_exists():
                    return
                while True:
                    msg = qq.get_nowait()
                    if msg[0] == "prog":
                        _k, got, total = msg
                        if total:
                            bar.set(got / total)
                            status.configure(text=f"{human_size(got)} of {human_size(total)}")
                        else:
                            status.configure(text=human_size(got))
                    elif msg[0] == "status":
                        status.configure(text=msg[1])
                    elif msg[0] == "done":
                        _k, ok, text = msg
                        if ok:
                            bar.set(1.0, OK)
                            status.configure(text="Ready", fg=OK)
                            on_ok(text)
                            m.after(700, close)
                        else:
                            status.configure(text=text, fg=BAD)
                            btn.set_text("Close")
                        return
            except queue.Empty:
                pass
            except tk.TclError:
                return
            m.after(100, poll)

        m.present()
        m.after(100, poll)
        threading.Thread(target=worker, args=(qq, cancel), daemon=True).start()

    # ---- back up
    BACKUP_SETS = [
        ("cam", "Camera photos and videos", ["/sdcard/DCIM"], False),
        ("pics", "Pictures and screenshots", ["/sdcard/Pictures"], False),
        ("wa", "WhatsApp media", ["/sdcard/Android/media/com.whatsapp/WhatsApp", "/sdcard/WhatsApp"], True),
        ("dl", "Downloads", ["/sdcard/Download"], False),
        ("docs", "Documents", ["/sdcard/Documents"], False),
        ("music", "Music and recordings", ["/sdcard/Music", "/sdcard/Recordings"], False),
    ]

    def open_backup(self):
        import datetime
        if self.sending:
            self.alert("Transfer running", "Wait for the current transfer to finish, then start the backup.", "info")
            return
        m = Modal(self, "Back up phone", 500)
        self._head(m, "Back up phone", "Choose what to copy. Folders the phone does not have are skipped.")
        vars_ = {}
        saved = self._prefs.get("backup_sets") or {}
        for key, label, paths, _first in self.BACKUP_SETS:
            vars_[key] = tk.BooleanVar(value=saved.get(key, key in ("cam", "pics", "wa")))
            CheckRow(m.body, label, paths[0], vars_[key]).pack(fill="x")
        tk.Label(m.body, text="Save to", font=font(9), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(px(14), px(4)))
        dest = tk.StringVar(value=self._prefs.get("backup_dir") or
                            os.path.join(os.path.expanduser("~"), "Documents", "Phone backup"))
        row = tk.Frame(m.body, bg=BG)
        row.pack(fill="x")
        Field(row, textvariable=dest, mono=True).pack(side="left", fill="x", expand=True)

        def pick():
            p = filedialog.askdirectory(title="Choose where to keep backups", initialdir=dest.get() or None)
            if p:
                dest.set(os.path.normpath(p))

        RButton(row, "Browse", pick, "quiet", height=40, pad=14).pack(side="left", padx=(px(8), 0))
        msg = tk.Label(m.body, text="Each phone gets its own folder. Files already saved are skipped, so the "
                                    "next backup only copies what is new.",
                       font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left", wraplength=px(440))
        msg.pack(fill="x", pady=(px(8), px(8)))
        offer = tk.BooleanVar(value=self._prefs.get("auto_backup") != "never")
        CheckRow(m.body, "Offer a backup when a phone connects", "Asks first, every time a new phone is plugged in",
                 offer).pack(fill="x", pady=(0, px(8)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        go_btn = RButton(bar, "Start backup", None, "primary", height=40, pad=24, weight="bold")
        go_btn.pack(side="right")
        RButton(bar, "Cancel", m.destroy, "ghost", height=40, pad=20).pack(side="right", padx=(0, px(8)))

        def found(res, err):
            go_btn.set_enabled(True)
            if err or not res:
                msg.configure(text=f"Nothing to back up: {err or 'none of those folders exist on the phone'}.",
                              fg=BAD)
                return
            self._prefs["backup_sets"] = {k: v.get() for k, v in vars_.items()}
            self._prefs["backup_dir"] = dest.get().strip()
            self._prefs["auto_backup"] = "ask" if offer.get() else "never"
            save_prefs(self._prefs)
            m.destroy()
            self.begin_backup(res, self.backup_target(self.selected_serial(), dest.get().strip()))

        def start():
            serial = self.selected_serial()
            if not serial:
                msg.configure(text="Connect a phone first.", fg=BAD)
                return
            chosen = [(k, p, first) for k, _l, p, first in self.BACKUP_SETS if vars_[k].get()]
            if not chosen:
                msg.configure(text="Pick at least one thing to back up.", fg=BAD)
                return
            if not dest.get().strip():
                msg.configure(text="Choose where to save the backup.", fg=BAD)
                return
            go_btn.set_enabled(False)
            msg.configure(text="Looking for folders on the phone…", fg=MUTED)

            self._bg(lambda: self.find_backup_paths(serial, chosen), found)

        go_btn.command = start
        m.present()

    def find_backup_paths(self, serial, chosen):
        out = []
        for _k, paths, first in chosen:
            hit = [p for p in paths if "y" in self._adb_shell(serial, f"test -d {shlex.quote(p)} && echo y")]
            out += hit[:1] if first else hit
        return out

    def backup_target(self, serial, base):
        name = re.sub(r'[<>:"/\\|?*]+', "", self.models.get(serial, "") or "Phone").strip() or "Phone"
        return os.path.join(base or os.path.join(os.path.expanduser("~"), "Documents", "Phone backup"), name)

    def begin_backup(self, paths, target):
        self.save_var.set(target)
        self.set_direction("pull")
        self.after(700, lambda: self._start_sync(paths, target))

    def _start_sync(self, roots, dest):
        if self.sending or (self.worker and self.worker.is_alive()):
            return
        serial = self.selected_serial()
        if not serial:
            self.alert("No phone selected", "Connect a phone first.", "error")
            return
        try:
            adb = self.adb()
            os.makedirs(dest, exist_ok=True)
        except (OSError, FileNotFoundError) as e:
            self.alert("Can't start the backup", str(e), "error")
            return
        self._run_kind, self._run_sources = "backup", list(roots)
        self.cancel_flag.clear()
        self.sending = True
        self.phonelist.reset_states()
        self.phonelist.set_removable(False)
        self.send_btn.set_text("Backing up…")
        self.send_btn.set_enabled(False)
        self.cancel_btn.pack(side="right", padx=(0, px(8)))
        self._bytes = self._last_bytes = 0
        self._total = 0
        self._disp, self._speed = 0.0, 0.0
        self._t0 = self._last_t = time.time()
        self._index = (0, 0)
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self.route.set_mode("sending", "Looking for new files…")
        self.set_status("Looking for new files…")
        self.worker = threading.Thread(target=self._sync_worker, args=(adb, serial, list(roots), dest), daemon=True)
        self.worker.start()
        self.after(33, self._tick)

    def _sync_worker(self, adb, serial, roots, dest):
        q = self.q
        ok = failed = 0
        try:
            todo, bulk = [], []
            for root in roots:
                if self.cancel_flag.is_set():
                    break
                parent = posixpath.dirname(root.rstrip("/"))
                base_local = os.path.join(dest, posixpath.basename(root.rstrip("/")))
                if not os.path.isdir(base_local):
                    size = self._remote_du(adb, serial, root)
                    bulk.append((root, size))
                    continue
                out = self._adb_shell(serial, "find " + shlex.quote(root) +
                                      " -type f -exec stat -c '%s %n' {} +", 600)
                for line in out.splitlines():
                    try:
                        sz, rp = line.split(" ", 1)
                        sz = int(sz)
                    except ValueError:
                        continue
                    if "/.thumbnails/" in rp or "/.trashed-" in rp:
                        continue
                    local = os.path.join(dest, *rp[len(parent):].strip("/").split("/"))
                    if os.path.isfile(local) and os.path.getsize(local) == sz:
                        continue
                    todo.append((rp, local, sz))
            total_bytes = sum(s for _r, _l, s in todo) + sum(s for _r, s in bulk)
            count = len(todo) + len(bulk)
            q.put(("total", total_bytes))
            q.put(("log", f"Backup: {len(todo)} new file(s) and {len(bulk)} new folder(s) to copy"))
            if not count:
                q.put(("status", "Everything is already backed up"))
                q.put(("done", 0, 0, False, dest))
                return
            base = 0
            n = 0
            for rp, size in bulk:
                if self.cancel_flag.is_set():
                    break
                n += 1
                q.put(("index", n, count))
                q.put(("status", f"Saving {posixpath.basename(rp)}"))
                local = os.path.join(dest, posixpath.basename(rp.rstrip("/")))
                stop = threading.Event()
                threading.Thread(target=self._poll_local, args=(local, size, base, stop, q), daemon=True).start()
                self.proc = subprocess.Popen([adb, "-s", serial, "pull", "-a", rp, dest], stdout=subprocess.DEVNULL,
                                             stderr=subprocess.STDOUT, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                self.proc.wait()
                stop.set()
                if self.cancel_flag.is_set():
                    break
                base += size
                if self.proc.returncode == 0:
                    ok += 1
                else:
                    failed += 1
                    q.put(("log", f"[failed] {rp}"))
                q.put(("bytes", base))
            for rp, local, size in todo:
                if self.cancel_flag.is_set():
                    break
                n += 1
                q.put(("index", n, count))
                q.put(("status", f"Saving {posixpath.basename(rp)}"))
                os.makedirs(os.path.dirname(local), exist_ok=True)
                self.proc = subprocess.Popen([adb, "-s", serial, "pull", "-a", rp, local],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, env=ADB_ENV,
                                             creationflags=CREATE_NO_WINDOW)
                self.proc.wait()
                if self.cancel_flag.is_set():
                    try:
                        os.remove(local)
                    except OSError:
                        pass
                    break
                base += size
                if self.proc.returncode == 0:
                    ok += 1
                else:
                    failed += 1
                    q.put(("log", f"[failed] {rp}"))
                q.put(("bytes", base))
            q.put(("done", ok, failed, self.cancel_flag.is_set(), dest))
        except Exception as e:  # noqa: BLE001
            q.put(("log", f"[error] {e}"))
            q.put(("done", ok, failed + 1, False, dest))

    # ---- apps
    SYSTEM_BLOCKED = {"android", "com.android.systemui", "com.android.settings", "com.android.phone",
                      "com.android.shell", "com.android.providers.settings"}
    SYSTEM_RISKY = ("com.google.android.gms", "com.android.vending", "com.android.launcher3",
                    "com.android.providers.", "com.android.bluetooth", "com.android.nfc", "com.android.server.",
                    "com.android.permissioncontroller", "com.google.android.packageinstaller",
                    "com.android.packageinstaller", "com.android.inputmethod", "com.google.android.inputmethod",
                    "com.android.wifi", "com.android.networkstack", "com.android.location", "com.google.android.gsf",
                    "com.android.dialer", "com.google.android.dialer", "com.android.mms", "com.android.contacts")

    SU_CANDIDATES = ("su -c", "/data/adb/ksu/bin/su -c", "/data/adb/ap/bin/su -c", "/system/xbin/su -c",
                     "/system/bin/su -c")

    def _su(self, serial, cmd, timeout=30):
        return self._adb_run(serial, f"{getattr(self, '_su_prefix', None) or 'su -c'} " + shlex.quote(cmd), timeout)

    def find_su(self, serial):
        """(prefix or None, reason). Works with Magisk, KernelSU / KernelSU Next and APatch."""
        why = "su was not found on the phone"
        for prefix in self.SU_CANDIDATES:
            try:
                rc, out = self._adb_run(serial, f"{prefix} id", 12)
            except subprocess.TimeoutExpired:
                why = "root did not answer in time. Approve the request on the phone if one appeared"
                continue
            if "uid=0" in out:
                self._su_prefix = prefix
                return prefix, "root works"
            low = out.lower()
            if "denied" in low or "not allowed" in low or "permission" in low or "granted" in low:
                why = ("root is installed but not allowed for adb. In KernelSU Next open Superuser and switch on "
                       "Shell (com.android.shell). In Magisk, allow Shell in Superuser")
        self._su_prefix = None
        return None, why

    def _delete_system_files(self, serial, folder):
        """Root only: erase an app's folder from a system partition. (ok, message)"""
        top = "/" + folder.strip("/").split("/")[0]
        if top not in ("/system", "/product", "/vendor", "/system_ext", "/odm"):
            return False, "not stored on a system partition"
        for mnt in (top, "/"):
            self._su(serial, "mount -o rw,remount " + mnt)
        self._su(serial, "rm -rf " + shlex.quote(folder))
        _rc, out = self._su(serial, "ls -d " + shlex.quote(folder))
        if "No such file" in out or not out.strip():
            return True, "files deleted"
        return False, "the system partition is read-only on this phone"

    def open_apps(self):
        serial = self.selected_serial()
        if not serial:
            self.alert("No phone selected", "Connect a phone first, then open Apps again.", "info")
            return
        m = Modal(self, "Apps", 540)
        sub = tk.Label(m.body, text="", font=font(10), bg=BG, fg=MUTED, anchor="w", justify="left",
                       wraplength=px(480))
        tk.Label(m.body, text="Apps", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        sub.pack(fill="x", pady=(px(4), px(12)))
        mode = {"v": "user"}
        root = {"checked": False, "ok": False}
        subs = {"user": "Apps you installed.",
                "system": "Built-in apps. Removing one hides it for your user, which is reversible. "
                          "With root you can also delete its files.",
                "removed": "System apps you removed for your user. Restore brings them back."}
        seg = Segmented(m.body, [("user", "Installed"), ("system", "System"), ("removed", "Removed")],
                        lambda k: set_mode(k))
        seg.pack(anchor="w", pady=(0, px(12)))
        q = tk.StringVar()
        tk.Label(m.body, text="Search", font=font(9), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(0, px(4)))
        Field(m.body, textvariable=q).pack(fill="x")
        fr, lb = self._listbox(m.body, height=11)
        fr.pack(fill="x", pady=(px(10), px(8)))
        rootbox = tk.Frame(m.body, bg=BG)
        use_root = tk.BooleanVar(value=True)
        del_files = tk.BooleanVar(value=False)
        CheckRow(rootbox, "Use root when needed", "Tries su if the normal removal is refused", use_root).pack(fill="x")
        CheckRow(rootbox, "Also delete the app's files (root, riskier)",
                 "Frees space. Needs a restart and cannot be undone here", del_files).pack(fill="x")
        rootrow = tk.Frame(rootbox, bg=BG)
        rootrow.pack(fill="x", pady=(px(4), 0))
        root_btn = RButton(rootrow, "Check root", None, "quiet", height=32, pad=14, size=9)
        root_btn.pack(side="left")
        root_lbl = tk.Label(rootrow, text="", font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left",
                            wraplength=px(340))
        root_lbl.pack(side="left", padx=(px(10), 0), fill="x", expand=True)
        info = tk.Label(m.body, text="Loading…", font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left",
                        wraplength=px(480))
        info.pack(fill="x", pady=(px(8), px(14)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")
        un_btn = RButton(bar, "Uninstall", None, "danger", height=40, pad=20)
        un_btn.pack(side="right", padx=(0, px(8)))
        apk_btn = RButton(bar, "Save APK", None, "quiet", height=40, pad=20)
        apk_btn.pack(side="right", padx=(0, px(8)))
        pk = {"all": [], "shown": [], "gen": 0}

        def refill(*_):
            needle = q.get().strip().lower()
            pk["shown"] = [p for p in pk["all"] if needle in p.lower()]
            lb.delete(0, "end")
            for p in pk["shown"]:
                lb.insert("end", p)
            info.configure(text=f"{len(pk['shown'])} of {len(pk['all'])} apps", fg=MUTED)

        q.trace_add("write", refill)

        def parse(out):
            return {l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("package:")}

        def load_list(kind):
            if kind == "user":
                return sorted(parse(self._adb_shell(serial, "pm list packages -3")))
            if kind == "system":
                return sorted(parse(self._adb_shell(serial, "pm list packages -s")))
            everything = parse(self._adb_shell(serial, "pm list packages -u"))
            return sorted(everything - parse(self._adb_shell(serial, "pm list packages")))

        def reload():
            pk["gen"] += 1
            gen, kind = pk["gen"], mode["v"]
            info.configure(text="Loading…", fg=MUTED)
            lb.delete(0, "end")

            def done(res, err):
                if gen != pk["gen"]:
                    return
                if err:
                    info.configure(text=f"Could not read apps: {err}", fg=BAD)
                    return
                pk["all"] = res or []
                refill()

            self._bg(lambda: load_list(kind), done)

        def check_root(force=False):
            if root["checked"] and not force:
                return
            root["checked"] = True
            root_lbl.configure(text="Checking root…", fg=MUTED)
            root_btn.set_enabled(False)

            def done(res, err):
                root_btn.set_enabled(True)
                ok = bool(res and res[0])
                root["ok"] = ok
                if err:
                    root_lbl.configure(text=f"Could not check root: {err}", fg=BAD)
                elif ok:
                    root_lbl.configure(text="Root works. Removal can go further.", fg=OK)
                else:
                    root_lbl.configure(text="No root access: " + res[1] + ".", fg=BAD)

            self._bg(lambda: self.find_su(serial), done)

        root_btn.command = lambda: check_root(True)

        def set_mode(k):
            mode["v"] = k
            seg.set(k)
            sub.configure(text=subs[k])
            un_btn.set_text({"user": "Uninstall", "system": "Remove", "removed": "Restore"}[k])
            apk_btn.set_enabled(k != "removed")
            if k == "system":
                rootbox.pack(fill="x", before=info)
                check_root()
            else:
                rootbox.pack_forget()
            reload()

        def picked():
            return [pk["shown"][i] for i in lb.curselection()]

        def busy(on):
            un_btn.set_enabled(not on)
            apk_btn.set_enabled(not on and mode["v"] != "removed")

        def run_batch(names, work, verb, remove_from_list):
            busy(True)
            info.configure(text=verb + "…", fg=MUTED)

            def fin(res, err):
                busy(False)
                if err:
                    info.configure(text=f"Failed: {err}", fg=BAD)
                    return
                done, bad, extra = res
                if remove_from_list:
                    pk["all"] = [p for p in pk["all"] if p not in done]
                refill()
                text = f"{len(done)} done" + (f", {len(bad)} failed" if bad else "")
                if extra:
                    text += ". " + extra
                info.configure(text=text, fg=BAD if bad else OK)
                self.log_write(f"Apps ({verb.lower()}): " + text)

            self._bg(work, fin)

        def uninstall():
            names = picked()
            if not names:
                info.configure(text="Select one or more apps first.", fg=BAD)
                return
            kind = mode["v"]
            what = names[0] if len(names) == 1 else f"{len(names)} apps"
            if kind == "removed":
                def restore():
                    done, bad = [], []
                    for n in names:
                        out = self._adb_run(serial, "cmd package install-existing --user 0 " + shlex.quote(n))[1]
                        if "installed for user" not in out and root["ok"]:
                            out = self._su(serial, "cmd package install-existing --user 0 " + shlex.quote(n))[1]
                        (done if "installed for user" in out else bad).append(n)
                    return done, bad, ""
                run_batch(names, restore, "Restoring", True)
                return
            if kind == "user":
                if not self.confirm("Uninstall?", f"Remove {what} from the phone? Their data is deleted too.",
                                    "Uninstall"):
                    return

                def work():
                    done, bad = [], []
                    for n in names:
                        r = subprocess.run([self.adb(), "-s", serial, "uninstall", n], capture_output=True,
                                           text=True, encoding="utf-8", errors="replace", timeout=60, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                        (done if "Success" in r.stdout else bad).append(n)
                    return done, bad, ""
                run_batch(names, work, "Uninstalling", True)
                return
            # system apps
            blocked = [n for n in names if n in self.SYSTEM_BLOCKED]
            if blocked:
                info.configure(text=f"{blocked[0]} is needed to run the phone and will not be removed. "
                                    "Deselect it and try again.", fg=BAD)
                return
            risky = [n for n in names if n.startswith(self.SYSTEM_RISKY)]
            rooted = use_root.get() and root["ok"]
            wipe = del_files.get() and rooted
            body = f"Remove {what} for this user? You can bring it back from the Removed tab."
            if wipe:
                body += " Its files are also erased from the system, which cannot be undone here."
            if risky:
                body += (f"\\n\\n{risky[0]} is a core part of Android or Google services. Removing it can "
                         "break calls, messages, Wi-Fi or the Play Store, or stop the phone starting.")
            if del_files.get() and not rooted:
                body += "\\n\\nRoot was not found, so the files will not be deleted."
            if not self.confirm("Remove system apps?", body, "Remove"):
                return

            def work():
                done, bad, wiped, notes = [], [], 0, []
                for n in names:
                    folder = ""
                    if wipe:
                        out = self._adb_shell(serial, f"pm path {shlex.quote(n)}")
                        paths = [l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("package:")]
                        folder = posixpath.dirname(paths[0]) if paths else ""
                        if folder.rstrip("/") in ("/system/app", "/system/priv-app", "/product/app",
                                                  "/product/priv-app", "/system_ext/app", "/vendor/app"):
                            folder = ""  # the app sits loose in a shared folder: never delete that
                    cmd = "pm uninstall -k --user 0 " + shlex.quote(n)
                    out = self._adb_run(serial, cmd)[1]
                    ok = "Success" in out
                    if not ok and rooted:
                        ok = "Success" in self._su(serial, cmd)[1]
                    if ok:
                        done.append(n)
                        if folder:
                            fok, msg_ = self._delete_system_files(serial, folder)
                            wiped += 1 if fok else 0
                            if not fok:
                                notes.append(msg_)
                    else:
                        bad.append(n)
                        low = out.lower()
                        if "only root can delete" in low or "delete_failed_internal_error" in low:
                            notes.append("this phone needs root for that app. Allow Shell in your root manager "
                                         "(KernelSU Next: Superuser, Shell), then press Check root and try again")
                        else:
                            notes.append(out.splitlines()[-1][:80] if out else "refused")
                extra = ""
                if wipe:
                    extra = f"Files deleted for {wiped}."
                    if notes:
                        extra += " " + notes[0].capitalize() + "."
                    if wiped:
                        extra += " Restart the phone to finish."
                elif notes:
                    extra = notes[0]
                return done, bad, extra
            run_batch(names, work, "Removing", True)

        def save_apk():
            names = picked()
            if not names:
                info.configure(text="Select one or more apps first.", fg=BAD)
                return
            base = filedialog.askdirectory(title="Save APK files to")
            if not base:
                return
            busy(True)
            info.configure(text="Saving…", fg=MUTED)

            def work():
                count = 0
                for n in names:
                    out = self._adb_shell(serial, f"pm path {shlex.quote(n)}")
                    paths = [l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("package:")]
                    folder = os.path.join(base, n)
                    os.makedirs(folder, exist_ok=True)
                    for rp in paths:
                        subprocess.run([self.adb(), "-s", serial, "pull", rp, folder], capture_output=True,
                                       timeout=300, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                        count += 1
                return count, base

            def fin(res, err):
                busy(False)
                if err:
                    info.configure(text=f"Failed: {err}", fg=BAD)
                else:
                    info.configure(text=f"Saved {res[0]} file(s) to {res[1]}", fg=OK)

            self._bg(work, fin)

        un_btn.command = uninstall
        apk_btn.command = save_apk
        set_mode("user")
        m.present()
        m.fit_loop()

    # ---- mirror
    MIRROR_QUALITY = {
        "smooth": ("Smooth", ["-m", "1024", "-b", "4M", "--max-fps", "60"], "720p-class, light on Wi-Fi"),
        "balanced": ("Balanced", ["-m", "1600", "-b", "8M", "--max-fps", "60"], "good for most phones"),
        "sharp": ("Sharp", ["-b", "20M", "--max-fps", "60"], "full resolution, best over USB"),
    }

    def open_mirror(self):
        serial = self.selected_serial()
        if not serial:
            self.alert("No phone selected", "Connect a phone first, then open Mirror screen again.", "info")
            return
        m = Modal(self, "Mirror screen", 500)
        self._head(m, "Mirror screen", "Watch and control the phone from this PC. Click the mirror window to use "
                   "the mouse and keyboard on the phone.")
        saved = self._prefs.get("mirror") or {}
        quality = {"v": saved.get("quality", "balanced")}
        hint = tk.Label(m.body, text="", font=font(9), bg=BG, fg=MUTED, anchor="w")

        def set_quality(k):
            quality["v"] = k
            seg.set(k)
            hint.configure(text=self.MIRROR_QUALITY[k][2])

        seg = Segmented(m.body, [(k, v[0]) for k, v in self.MIRROR_QUALITY.items()], set_quality)
        seg.pack(anchor="w")
        set_quality(quality["v"])
        hint.pack(fill="x", pady=(px(6), px(10)))
        opts = {
            "screen_off": ("Turn the phone screen off", "Saves battery. The mirror keeps working", False),
            "awake": ("Keep the phone awake", "Stops the phone from locking while mirrored", True),
            "top": ("Keep the mirror window on top", "Stays above your other windows", False),
            "view_only": ("View only", "Watch without sending clicks or keys", False),
            "audio": ("Play the phone's sound on the PC", "Needs Android 11 or newer", True),
            "record": ("Record to a video file", "Saved in Videos\\ADB Recordings", False),
        }
        vars_ = {}
        for k, (t, d, default) in opts.items():
            vars_[k] = tk.BooleanVar(value=saved.get(k, default))
            CheckRow(m.body, t, d, vars_[k]).pack(fill="x")
        info = tk.Label(m.body, text="Shortcuts in the mirror window: Alt+F full screen, Alt+R rotate, "
                                     "Alt+O screen off, Alt+H home, Alt+B back.",
                        font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left", wraplength=px(440))
        info.pack(fill="x", pady=(px(12), px(14)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")
        go_btn = RButton(bar, "Start mirror", None, "primary", height=40, pad=24, weight="bold")
        go_btn.pack(side="right", padx=(0, px(8)))
        st = {"proc": getattr(self, "_mirror_proc", None), "tail": []}

        def running():
            pr = st["proc"]
            return pr is not None and pr.poll() is None

        def sync():
            go_btn.set_text("Stop mirror" if running() else "Start mirror")

        def watch():
            try:
                if not m.winfo_exists():
                    return
            except tk.TclError:
                return
            pr = st["proc"]
            if pr is not None and pr.poll() is not None:
                st["proc"] = self._mirror_proc = None
                sync()
                if pr.returncode not in (0, None) and st["tail"]:
                    info.configure(text="Mirror stopped: " + ellipsize(" ".join(st["tail"][-3:]), font(9), px(420)),
                                   fg=BAD)
                else:
                    info.configure(text="Mirror closed.", fg=MUTED)
            m.after(500, watch)

        def launch(exe):
            args = [exe, "-s", serial, "--window-title", "Phone screen"] + self.MIRROR_QUALITY[quality["v"]][1]
            if vars_["screen_off"].get():
                args.append("--turn-screen-off")
            if vars_["awake"].get():
                args.append("--stay-awake")
            if vars_["top"].get():
                args.append("--always-on-top")
            if vars_["view_only"].get():
                args.append("--no-control")
            if not vars_["audio"].get():
                args.append("--no-audio")
            if vars_["record"].get():
                import datetime
                folder = os.path.join(os.path.expanduser("~"), "Videos", "ADB Recordings")
                os.makedirs(folder, exist_ok=True)
                args += ["--record", os.path.join(folder, "phone-" + datetime.datetime.now().strftime(
                    "%Y%m%d-%H%M%S") + ".mkv")]
            self._prefs["mirror"] = dict({k: v.get() for k, v in vars_.items()}, quality=quality["v"])
            save_prefs(self._prefs)
            env = dict(ADB_ENV)
            try:
                env["ADB"] = self.adb()
                pr = subprocess.Popen(args, env=env, cwd=os.path.dirname(exe), stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                      creationflags=CREATE_NO_WINDOW)
            except (OSError, FileNotFoundError) as e:
                info.configure(text=f"Could not start scrcpy: {e}", fg=BAD)
                return
            st["proc"] = self._mirror_proc = pr
            st["tail"] = []

            def reader():
                for line in pr.stdout:
                    line = line.strip()
                    if line:
                        st["tail"].append(line)
                        del st["tail"][:-20]

            threading.Thread(target=reader, daemon=True).start()
            info.configure(text="Mirror started. Close its window or press Stop to end it.", fg=OK)
            self.log_write("Screen mirroring started")
            sync()

        def go():
            if running():
                try:
                    st["proc"].terminate()
                except OSError:
                    pass
                return
            exe = find_scrcpy()
            if exe:
                launch(exe)
            else:
                self.run_download("Downloading scrcpy", "Screen mirroring tool", self._scrcpy_worker, launch)

        go_btn.command = go
        sync()
        m.after(500, watch)
        m.present()

    def _scrcpy_worker(self, qq, cancel):
        import urllib.request
        tmp = None
        try:
            url = os.environ.get("ADB_SCRCPY_URL")
            if not url:
                if sys.platform != "win32":
                    raise RuntimeError("Install scrcpy and add it to PATH. The built-in download is for Windows.")
                req = urllib.request.Request("https://api.github.com/repos/Genymobile/scrcpy/releases/latest",
                                             headers={"User-Agent": "ADBFileTransfer"})
                with open_url(req, timeout=20) as r:
                    rel = json.load(r)
                for a in rel.get("assets", []):
                    if a["name"].startswith("scrcpy-win64-") and a["name"].endswith(".zip"):
                        url = a["browser_download_url"]
                        break
                if not url:
                    raise RuntimeError("no Windows build found in the latest scrcpy release")
            req = urllib.request.Request(url, headers={"User-Agent": "ADBFileTransfer"})
            with open_url(req, timeout=30) as r:
                total = int(r.headers.get("Content-Length") or 0)
                f = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
                tmp = f.name
                got = 0
                with f:
                    while True:
                        if cancel.is_set():
                            return
                        chunk = r.read(64 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        qq.put(("prog", got, total))
            qq.put(("status", "Unpacking…"))
            dest = os.path.join(managed_dir(), "scrcpy")
            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(dest, exist_ok=True)
            with zipfile.ZipFile(tmp) as z:
                z.extractall(dest)
            exe = find_scrcpy()
            if not exe:
                raise RuntimeError("scrcpy was not found inside the download")
            if sys.platform != "win32":
                os.chmod(exe, 0o755)
            qq.put(("done", True, exe))
        except Exception as e:  # noqa: BLE001
            qq.put(("done", False, f"Download failed: {net_error_text(e)}"))
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # ---- ftp client
    @staticmethod
    def _ftp_list(ftp, path):
        """[(name, is_dir, size)] for a remote folder, using MLSD when the server has it."""
        import ftplib
        out = []
        try:
            for name, facts in ftp.mlsd(path, facts=["type", "size"]):
                t = facts.get("type", "")
                if t in ("file", "dir"):
                    out.append((name, t == "dir", int(facts.get("size") or 0)))
        except (ftplib.error_perm, AttributeError):
            lines = []
            ftp.cwd(path)
            ftp.retrlines("LIST", lines.append)
            for ln in lines:
                mt = re.match(r"^([\-dl])[rwxsStT\-]{9}\S*\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$", ln)
                if mt:
                    name = mt.group(3).split(" -> ")[0]
                    out.append((name, mt.group(1) != "-", int(mt.group(2))))
        safe = [e for e in out if e[0] not in (".", "..") and "/" not in e[0] and "\\" not in e[0]]
        return sorted(safe, key=lambda e: (not e[1], e[0].lower()))

    def _ftp_get(self, ftp, rpath, is_dir, local_dir, prog):
        name = posixpath.basename(rpath.rstrip("/"))
        if is_dir:
            dest = os.path.join(local_dir, name)
            os.makedirs(dest, exist_ok=True)
            for n, d, _s in self._ftp_list(ftp, rpath):
                self._ftp_get(ftp, posixpath.join(rpath, n), d, dest, prog)
        else:
            prog["name"] = name
            with open(os.path.join(local_dir, name), "wb") as f:
                def cb(chunk):
                    f.write(chunk)
                    prog["bytes"] += len(chunk)
                ftp.retrbinary("RETR " + rpath, cb, 64 * 1024)
            prog["files"] += 1

    def open_ftp_client(self):
        import ftplib
        m = Modal(self, "Phone over FTP", 560)
        self._head(m, "Phone over FTP", "Start an FTP server app on the phone, then enter the address it shows. "
                   "Phone and PC must be on the same Wi-Fi.")
        saved = self._prefs.get("ftp") or {}
        v_host = tk.StringVar(value=saved.get("host", ""))
        v_port = tk.StringVar(value=saved.get("port", "2121"))
        v_user = tk.StringVar(value=saved.get("user", ""))
        v_pass = tk.StringVar()
        grid = tk.Frame(m.body, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=3)
        grid.columnconfigure(1, weight=1)

        def labelled(r, c, text, var, secret=False, span=1):
            f = tk.Frame(grid, bg=BG)
            f.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else px(8), 0), pady=(0, px(8)), columnspan=span)
            tk.Label(f, text=text, font=font(9), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(0, px(4)))
            fld = Field(f, textvariable=var, mono=True)
            fld.pack(fill="x")
            if secret:
                fld.entry.configure(show="•")
            return fld

        labelled(0, 0, "Address", v_host)
        labelled(0, 1, "Port", v_port)
        labelled(1, 0, "User (blank for anonymous)", v_user)
        labelled(1, 1, "Password", v_pass, secret=True)
        top = tk.Frame(m.body, bg=BG)
        top.pack(fill="x", pady=(px(4), px(8)))
        path_lbl = tk.Label(top, text="Not connected", font=font(10, mono=True), bg=BG, fg=MUTED, anchor="w")
        path_lbl.pack(side="left", fill="x", expand=True)
        conn_btn = RButton(top, "Connect", None, "primary", height=36, pad=18, weight="bold")
        conn_btn.pack(side="right")
        up_btn = RButton(top, "Up", None, "quiet", height=36, pad=14)
        up_btn.pack(side="right", padx=(0, px(8)))
        fr, lb = self._listbox(m.body, height=11)
        fr.pack(fill="x")
        info = tk.Label(m.body, text="", font=font(9), bg=BG, fg=MUTED, anchor="w", justify="left", wraplength=px(500))
        info.pack(fill="x", pady=(px(8), px(12)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=20).pack(side="right")
        dl_btn = RButton(bar, "Download", None, "quiet", height=40, pad=20)
        dl_btn.pack(side="right", padx=(0, px(8)))
        ul_btn = RButton(bar, "Upload files", None, "quiet", height=40, pad=20)
        ul_btn.pack(side="right", padx=(0, px(8)))

        st = {"ftp": None, "path": "/", "rows": [], "busy": False}

        def set_busy(on):
            st["busy"] = on
            for bt in (dl_btn, ul_btn, up_btn, conn_btn):
                bt.set_enabled(not on)

        def close_conn():
            f, st["ftp"] = st["ftp"], None
            if f is not None:
                try:
                    f.close()
                except Exception:  # noqa: BLE001
                    pass

        m.bind("<Destroy>", lambda e: close_conn() if e.widget is m else None)

        def show_list(res, err, note=None):
            set_busy(False)
            if err:
                info.configure(text=f"Failed: {err}", fg=BAD)
                return
            st["path"], rows = res
            st["rows"] = rows
            lb.delete(0, "end")
            for n, d, s in rows:
                lb.insert("end", n + "/" if d else f"{n}    {human_size(s)}")
            path_lbl.configure(text=ellipsize(st["path"], font(10, mono=True), px(300), keep="end"), fg=TEXT)
            if note:
                info.configure(text=note, fg=OK)
            else:
                info.configure(text=f"{len(rows)} items" if rows else "This folder is empty", fg=MUTED)

        def list_dir(path, note=None):
            ftp = st["ftp"]
            if ftp is None:
                return
            set_busy(True)

            def work():
                rows = self._ftp_list(ftp, path)
                try:
                    here = ftp.pwd() if not path.startswith("/") else path
                except ftplib.all_errors:
                    here = path
                return here, rows

            self._bg(work, lambda r, e: show_list(r, e, note))

        def connected(res, err):
            if err:
                set_busy(False)
                info.configure(text=f"Could not connect: {err}", fg=BAD)
                return
            st["ftp"] = res
            conn_btn.set_text("Reconnect")
            self._prefs["ftp"] = {"host": v_host.get().strip(), "port": v_port.get().strip(),
                                  "user": v_user.get().strip()}
            save_prefs(self._prefs)
            list_dir("/")

        def connect():
            host = v_host.get().strip()
            if not host:
                info.configure(text="Enter the address shown by the FTP app on the phone.", fg=BAD)
                return
            try:
                port = int(v_port.get().strip() or "21")
            except ValueError:
                info.configure(text="Port must be a number.", fg=BAD)
                return
            close_conn()
            set_busy(True)
            info.configure(text="Connecting…", fg=MUTED)

            def work():
                f = ftplib.FTP()
                f.connect(host, port, timeout=12)
                f.login(v_user.get().strip() or "anonymous", v_pass.get())
                f.encoding = "utf-8"
                return f

            self._bg(work, connected)

        def go_up():
            if st["ftp"] and st["path"] != "/":
                list_dir(posixpath.dirname(st["path"].rstrip("/")) or "/")

        def opened(_e=None):
            sel = lb.curselection()
            if st["busy"] or not sel:
                return
            n, d, _s = st["rows"][sel[0]]
            if d:
                list_dir(posixpath.join(st["path"], n))

        lb.bind("<Double-Button-1>", opened)

        def track(prog, fin_text):
            def tick():
                if not st["busy"]:
                    return
                info.configure(text=fin_text(prog), fg=MUTED)
                m.after(250, tick)
            tick()

        def download():
            sel = [st["rows"][i] for i in lb.curselection()]
            if not st["ftp"] or not sel:
                info.configure(text="Select files or folders to download first.", fg=BAD)
                return
            base = filedialog.askdirectory(title="Save to")
            if not base:
                return
            prog = {"bytes": 0, "files": 0, "name": ""}
            set_busy(True)
            track(prog, lambda p: f"Downloading {p['name']}   {human_size(p['bytes'])}")

            def work():
                for n, d, _s in sel:
                    self._ftp_get(st["ftp"], posixpath.join(st["path"], n), d, base, prog)
                return prog["files"], base

            def fin(res, err):
                set_busy(False)
                if err:
                    info.configure(text=f"Download failed: {err}", fg=BAD)
                else:
                    info.configure(text=f"Saved {res[0]} file(s) to {res[1]}", fg=OK)
                    self.log_write(f"FTP download: {res[0]} file(s) to {res[1]}")

            self._bg(work, fin)

        def upload():
            if not st["ftp"]:
                info.configure(text="Connect first.", fg=BAD)
                return
            files = filedialog.askopenfilenames(title="Choose files to upload")
            if not files:
                return
            prog = {"bytes": 0, "name": ""}
            set_busy(True)
            track(prog, lambda p: f"Uploading {p['name']}   {human_size(p['bytes'])}")

            def work():
                ftp = st["ftp"]
                ftp.cwd(st["path"])
                for fp in files:
                    prog["name"] = os.path.basename(fp)
                    with open(fp, "rb") as f:
                        ftp.storbinary("STOR " + prog["name"], f, 64 * 1024,
                                       callback=lambda blk: prog.__setitem__("bytes", prog["bytes"] + len(blk)))
                return len(files)

            def fin(res, err):
                if err:
                    set_busy(False)
                    info.configure(text=f"Upload failed: {err}", fg=BAD)
                    return
                self.log_write(f"FTP upload: {res} file(s)")
                list_dir(st["path"], f"Uploaded {res} file(s)")

            self._bg(work, fin)

        conn_btn.command = connect
        up_btn.command = go_up
        dl_btn.command = download
        ul_btn.command = upload
        m.api = dict(connect=connect, download=download, upload=upload, st=st, lb=lb, info=info,
                     host=v_host, port=v_port, opened=opened, go_up=go_up)
        m.present()

    def start_ftp(self, folder):
        user = "phone"
        pw = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(6))
        auth = DummyAuthorizer()
        auth.add_user(user, pw, folder, perm="elradfmw")

        class Handler(FTPHandler):
            banner = "ADB File Transfer"

        Handler.authorizer = auth
        Handler.passive_ports = range(52100, 52140)
        server = ThreadedFTPServer(("0.0.0.0", 2121), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._ftp = server
        ip = self._lan_ip()
        self._ftp_text = (f"Address   ftp://{ip}:2121\nUser      {user}\nPassword  {pw}\n"
                          f"Folder    {ellipsize(folder, font(9, mono=True), px(330), keep='end')}")
        self.log_write(f"FTP share started on {ip}:2121")
        return self._ftp_text

    def stop_ftp(self):
        srv, self._ftp = getattr(self, "_ftp", None), None
        if srv is not None:
            try:
                srv.close_all()
            except Exception:  # noqa: BLE001
                pass
            self.log_write("FTP share stopped")

    def take_screenshot(self, serial):
        import datetime
        r = subprocess.run([self.adb(), "-s", serial, "exec-out", "screencap", "-p"], capture_output=True,
                           timeout=30, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
        data = r.stdout.replace(b"\r\n", b"\n") if sys.platform == "win32" else r.stdout
        if r.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise RuntimeError((r.stderr or b"no image returned").decode("utf-8", "replace").strip()[:200])
        base = os.path.join(os.path.expanduser("~"), "Pictures", "ADB Screenshots")
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, "screenshot-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".png")
        with open(path, "wb") as f:
            f.write(data)
        return path

    def phone_info(self, serial):
        def sh(cmd):
            r = subprocess.run([self.adb(), "-s", serial, "shell", cmd], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=20, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
            return r.stdout.strip()

        brand, model = sh("getprop ro.product.brand"), sh("getprop ro.product.model")
        ver, sdk = sh("getprop ro.build.version.release"), sh("getprop ro.build.version.sdk")
        batt = ""
        for line in sh("dumpsys battery").splitlines():
            line = line.strip()
            if line.startswith("level:"):
                batt = line.split(":", 1)[1].strip() + "%"
        stor = ""
        df = sh("df /sdcard").splitlines()
        if len(df) > 1:
            parts = df[-1].split()
            try:
                total, used = int(parts[1]) * 1024, int(parts[2]) * 1024
                stor = f"{human_size(used)} used of {human_size(total)}"
            except (IndexError, ValueError):
                pass
        if not (model or ver or batt or stor):
            return ""
        rows = [("Phone", f"{brand} {model}".strip()), ("Android", f"{ver} (API {sdk})" if ver else ""),
                ("Battery", batt), ("Storage", stor)]
        return "\n".join(f"{k:<9} {v}" for k, v in rows if v)

    def offer_adb_download(self):
        if self._adb_ok() or self.sending:
            return
        m = Modal(self, "adb is missing", 440)
        head = tk.Frame(m.body, bg=BG)
        head.pack(fill="x")
        dot = tk.Canvas(head, width=px(12), height=px(12), bg=BG, highlightthickness=0)
        dot.create_oval(1, 1, px(11), px(11), fill=WARN, outline="")
        dot.pack(side="left", padx=(0, px(8)))
        tk.Label(head, text="adb is missing", font=font(14, "bold"), bg=BG, fg=TEXT).pack(side="left")
        tk.Label(m.body, text="This app uses Google's platform-tools (adb) to talk to your phone. "
                              "Download them now? It is about 10 MB from dl.google.com and is kept "
                              "for this app only.",
                 font=font(10), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(380)).pack(fill="x", pady=(px(12), px(24)))
        bar = tk.Frame(m.body, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Download", lambda: (m.destroy(), self.download_adb()), "primary",
                height=40, pad=24, weight="bold").pack(side="right")
        RButton(bar, "Not now", m.destroy, "ghost", height=40, pad=20).pack(side="right", padx=(0, px(8)))
        RButton(bar, "Locate…", lambda: (m.destroy(), self.browse_adb()), "quiet", height=40, pad=12).pack(side="left")
        m.present()

    def download_adb(self):
        m = Modal(self, "Downloading adb", 440)
        b = m.body
        tk.Label(b, text="Downloading adb", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        tk.Label(b, text="Google's platform-tools for this PC", font=font(10), bg=BG, fg=MUTED,
                 anchor="w").pack(fill="x", pady=(px(4), px(16)))
        bar = ProgressBar(b, bg=BG)
        bar.pack(fill="x")
        status = tk.Label(b, text="Starting…", font=font(9, mono=True), bg=BG, fg=MUTED, anchor="w",
                          wraplength=px(380), justify="left")
        status.pack(fill="x", pady=(px(12), px(24)))
        cancel = threading.Event()
        qq = queue.Queue()

        def close():
            cancel.set()
            try:
                m.destroy()
            except tk.TclError:
                pass

        btn = RButton(b, "Cancel", close, "ghost", height=40, pad=22)
        btn.pack(anchor="e")
        m.protocol("WM_DELETE_WINDOW", close)

        def poll():
            try:
                if not m.winfo_exists():
                    return
                while True:
                    msg = qq.get_nowait()
                    if msg[0] == "prog":
                        _k, got, total = msg
                        if total:
                            bar.set(got / total)
                            status.configure(text=f"{human_size(got)} of {human_size(total)}")
                        else:
                            status.configure(text=human_size(got))
                    elif msg[0] == "status":
                        status.configure(text=msg[1])
                    elif msg[0] == "done":
                        _k, ok, text = msg
                        if ok:
                            bar.set(1.0, OK)
                            status.configure(text="adb is ready", fg=OK)
                            self.log_write(f"Downloaded adb to {text}")
                            self._use_adb(text)
                            m.after(900, close)
                        else:
                            status.configure(
                                text=text + "\nYou can also download platform-tools yourself and pick "
                                            "adb.exe with Locate.", fg=BAD)
                            btn.set_text("Close")
                        return
            except queue.Empty:
                pass
            except tk.TclError:
                return
            m.after(100, poll)

        m.present()
        m.after(100, poll)
        threading.Thread(target=self._dl_worker, args=(qq, cancel), daemon=True).start()

    def _dl_worker(self, qq, cancel):
        import urllib.request
        tmp = None
        try:
            req = urllib.request.Request(ADB_URL, headers={"User-Agent": "ADBFileTransfer"})
            with open_url(req, timeout=30) as r:
                total = int(r.headers.get("Content-Length") or 0)
                f = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
                tmp = f.name
                got = 0
                with f:
                    while True:
                        if cancel.is_set():
                            return
                        chunk = r.read(64 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        qq.put(("prog", got, total))
            qq.put(("status", "Unpacking…"))
            dest = managed_dir()
            os.makedirs(dest, exist_ok=True)
            target = os.path.join(dest, "platform-tools")
            shutil.rmtree(target, ignore_errors=True)
            with zipfile.ZipFile(tmp) as z:
                z.extractall(dest)
            exe = os.path.join(target, adb_exe_name())
            if not os.path.isfile(exe):
                raise RuntimeError("adb was not found inside the download")
            if sys.platform != "win32":
                for name in os.listdir(target):
                    p = os.path.join(target, name)
                    if os.path.isfile(p):
                        os.chmod(p, 0o755)
            qq.put(("done", True, exe))
        except Exception as e:  # noqa: BLE001
            qq.put(("done", False, f"Download failed: {net_error_text(e)}"))
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def browse_adb(self):
        p = filedialog.askopenfilename(title="Select adb executable")
        if p:
            self._use_adb(p)

    def _use_adb(self, path):
        self.adb_path.set(path)
        self._prefs["adb_path"] = path
        save_prefs(self._prefs)
        self._update_adb_label()
        self.refresh_devices()

    def refresh_devices(self):
        try:
            res = self.run_adb(["devices", "-l"])
        except Exception as e:
            self.device_combo["values"] = []
            self.device_var.set("")
            self.devices = {}
            self.set_status(str(e), "bad")
            self.log_write(f"[error] {e}")
            self._update_adb_label()
            self._apply_device()
            return

        self.devices, self.models = {}, {}
        unauthorized = []
        for line in res.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            if state == "device":
                model = ""
                for p in parts[2:]:
                    if p.startswith("model:"):
                        model = p.split(":", 1)[1].replace("_", " ")
                nice = model or "Android device"
                self.models[serial] = nice
                self.devices[f"{nice}  ({serial})"] = serial
            elif state == "unauthorized":
                unauthorized.append(serial)

        labels = list(self.devices)
        self.device_combo["values"] = labels
        if labels:
            if self.device_var.get() not in labels:
                self.device_var.set(labels[0])
            if not self.sending and not self.items:
                self.set_status(("1 phone connected" if len(labels) == 1 else f"{len(labels)} phones connected"), "dim")
        else:
            self.device_var.set("")
            msg = "No phone found. Plug it in and turn on USB debugging"
            if unauthorized:
                msg = "Phone is locked out. Accept the Allow USB debugging prompt on the phone"
            self.set_status(msg, "bad" if unauthorized else "dim")
            self.log_write(f"[info] {msg}")
        self._apply_device()

    def wifi_connect(self):
        addr = self.wifi_field.value()
        if not addr:
            self.alert("Enter an address", "Type the phone's IP and port, for example 192.168.1.5:5555.", "info")
            return
        try:
            res = self.run_adb(["connect", addr], timeout=15)
            self.log_write((res.stdout + res.stderr).strip())
        except Exception as e:
            self.log_write(f"[error] {e}")
        self.refresh_devices()

    # --------------------------------------------------------- QR pairing
    def qr_connect(self):
        """Show a QR code; scan it from Developer options -> Wireless debugging
        -> Pair device with QR code. Then pair + connect automatically."""
        if qrcode is None:
            self.alert("QR needs one more package",
                       "Install it with:  pip install qrcode\n\nOr use Pair with code, which needs nothing extra.",
                       "warn")
            return
        try:
            adb = self.adb()
        except FileNotFoundError as e:
            self.alert("adb not found", str(e), "error")
            return

        # Same shape Android Studio uses for its pairing QR code.
        name = "studio-" + "".join(
            secrets.choice(string.ascii_lowercase + string.digits) for _ in range(10)
        )
        password = "".join(
            secrets.choice(string.ascii_letters + string.digits) for _ in range(12)
        )
        qr_text = f"WIFI:T:ADB;S:{name};P:{password};;"

        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
        qr.add_data(qr_text)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        n = len(matrix)
        quiet = 3
        cell = max(px(4), px(250) // (n + 2 * quiet))
        size = (n + 2 * quiet) * cell

        m = Modal(self, "Pair over Wi-Fi", 460)
        b = m.body
        tk.Label(b, text="Pair over Wi-Fi", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        steps = [
            "Open Settings > Developer options > Wireless debugging on the phone.",
            "Tap Pair device with QR code.",
            "Scan the code below.",
        ]
        for i, text in enumerate(steps, 1):
            r = tk.Frame(b, bg=BG)
            r.pack(fill="x", pady=(px(12) if i == 1 else px(8), 0))
            c = tk.Canvas(r, width=px(24), height=px(24), bg=BG, highlightthickness=0)
            c.create_oval(1, 1, px(24) - 1, px(24) - 1, fill=RAISED_HI, outline="")
            c.create_text(px(12), px(12), text=str(i), font=font(9, "bold"), fill=TEXT)
            c.pack(side="left", padx=(0, px(12)), anchor="n")
            tk.Label(r, text=text, font=font(10), bg=BG, fg=TEXT, justify="left", anchor="w",
                     wraplength=px(370)).pack(side="left", fill="x")
        tk.Label(b, text="The phone and this PC must be on the same Wi-Fi.", font=font(9), bg=BG,
                 fg=MUTED, anchor="w").pack(fill="x", pady=(px(12), px(16)))

        canvas = tk.Canvas(b, width=size, height=size, bg=BG, highlightthickness=0)
        canvas.pack()
        rrect(canvas, 0, 0, size, size, px(16), fill="white", outline="")
        for r_, row in enumerate(matrix):
            for c_, filled in enumerate(row):
                if filled:
                    x, y = (c_ + quiet) * cell, (r_ + quiet) * cell
                    canvas.create_rectangle(x, y, x + cell, y + cell, fill="#0F1012", outline="")

        status = tk.StringVar(value="Waiting for the phone to scan…")
        status_lbl = tk.Label(b, textvariable=status, font=font(10), bg=BG, fg=MUTED,
                              wraplength=max(size, px(380)), justify="center")
        status_lbl.pack(pady=(px(16), px(16)))

        cancel = threading.Event()
        qq = queue.Queue()

        def close():
            cancel.set()
            try:
                m.destroy()
            except tk.TclError:
                pass

        bar = tk.Frame(b, bg=BG)
        bar.pack(fill="x")
        RButton(bar, "Pair with code instead", lambda: (close(), self.pair_with_code()), "quiet",
                height=40, pad=12).pack(side="left")
        btn = RButton(bar, "Cancel", close, "ghost", height=40, pad=22)
        btn.pack(side="right")
        m.protocol("WM_DELETE_WINDOW", close)

        def poll():
            try:
                if not m.winfo_exists():
                    return
                while True:
                    msg = qq.get_nowait()
                    if msg[0] == "status":
                        status.set(msg[1])
                    elif msg[0] == "log":
                        self.log_write(msg[1])
                    elif msg[0] == "done":
                        _kind, ok, text = msg
                        status.set(text)
                        status_lbl.configure(fg=OK if ok else BAD)
                        self.log_write(text)
                        self.refresh_devices()
                        if ok:
                            m.after(1500, close)
                        else:
                            btn.set_text("Close")
                        return
            except queue.Empty:
                pass
            except tk.TclError:
                return
            m.after(200, poll)

        m.present()
        m.after(200, poll)
        threading.Thread(
            target=self._qr_worker, args=(adb, name, password, cancel, qq), daemon=True
        ).start()

    def _qr_worker(self, adb, name, password, cancel, qq):
        def run(args, timeout=20):
            return subprocess.run(
                [adb] + args,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
                env=ADB_ENV,
                creationflags=CREATE_NO_WINDOW,
            )

        def services():
            out = run(["mdns", "services"], 10).stdout
            found = []
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and "_adb" in parts[1]:
                    found.append((parts[0], parts[1], parts[-1]))
            return found

        try:
            # An adb server that was started earlier (outside this app) may use a
            # discovery backend that can't see phones. Restart it with ours.
            chk = run(["mdns", "check"], 15)
            chk_text = (chk.stdout + chk.stderr).strip()
            if "openscreen" not in chk_text.lower():
                qq.put(("status", "Restarting adb for Wi-Fi discovery…"))
                run(["kill-server"], 15)
                run(["start-server"], 30)
                chk = run(["mdns", "check"], 15)
                chk_text = (chk.stdout + chk.stderr).strip()
            qq.put(("log", f"mDNS check: {chk_text or 'no output'}"))
            qq.put(("status", "Waiting for the phone to scan…"))

            pair_addr = None
            seen = set()
            deadline = time.time() + 180
            while time.time() < deadline and not cancel.is_set():
                for sname, stype, addr in services():
                    if (sname, stype) not in seen:
                        seen.add((sname, stype))
                        qq.put(("log", f"mDNS: {sname} {stype} {addr}"))
                    if "pairing" in stype and sname.lower() == name.lower():
                        pair_addr = addr
                        break
                if pair_addr:
                    break
                time.sleep(1.5)
            if cancel.is_set():
                return
            if not pair_addr:
                qq.put((
                    "done", False,
                    "Timed out: the PC never saw the phone's pairing service. Check that both "
                    "devices are on the same Wi-Fi (not a guest network) and that Windows "
                    "Firewall allows adb.exe on private networks. You can also use "
                    "Pair with code instead.",
                ))
                return

            qq.put(("status", "Phone found. Pairing…"))
            r = run(["pair", pair_addr, password], 30)
            text = (r.stdout + r.stderr).strip()
            qq.put(("log", text))
            if "successfully paired" not in text.lower():
                qq.put(("done", False, f"Pairing failed: {text or 'no response from adb'}"))
                return

            qq.put(("status", "Paired. Connecting…"))
            host = pair_addr.rsplit(":", 1)[0]
            for _ in range(10):
                if cancel.is_set():
                    return
                for _sname, stype, addr in services():
                    if "connect" in stype and addr.startswith(host + ":"):
                        r = run(["connect", addr], 15)
                        out = (r.stdout + r.stderr).strip()
                        qq.put(("log", out))
                        if "connected" in out.lower():
                            qq.put(("done", True, f"Connected to {addr}"))
                            return
                time.sleep(1.5)

            qq.put((
                "done", False,
                "Paired, but the phone's connect address wasn't found. Enter the IP:port shown "
                "on the Wireless debugging screen and press Connect.",
            ))
        except Exception as e:  # noqa: BLE001
            qq.put(("done", False, f"Error: {e}"))

    def pair_with_code(self):
        """Manual pairing: works even when mDNS discovery doesn't."""
        try:
            self.adb()
        except FileNotFoundError as e:
            self.alert("adb not found", str(e), "error")
            return

        m = Modal(self, "Pair with code", 440)
        b = m.body
        tk.Label(b, text="Pair with code", font=font(14, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")
        tk.Label(b, text="On the phone, open Developer options > Wireless debugging > Pair device "
                         "with pairing code, then enter what it shows.",
                 font=font(10), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(380)).pack(fill="x", pady=(px(8), px(8)))

        def labelled(text, placeholder):
            tk.Label(b, text=text, font=font(9), bg=BG, fg=MUTED, anchor="w").pack(
                fill="x", pady=(px(16), px(8)))
            f = Field(b, placeholder=placeholder, mono=True)
            f.pack(fill="x")
            return f

        f_pair = labelled("Pairing address", "192.168.1.5:37123")
        f_code = labelled("Pairing code", "123456")
        f_conn = labelled("Connect address (optional)", "192.168.1.5:41234")
        tk.Label(b, text="The connect address is on the main Wireless debugging screen. Its port "
                         "differs from the pairing port.",
                 font=font(9), bg=BG, fg=MUTED, justify="left", anchor="w",
                 wraplength=px(380)).pack(fill="x", pady=(px(16), px(24)))

        def go():
            pair, code, conn = f_pair.value(), f_code.value(), f_conn.value()
            if not pair or not code:
                self.alert("Missing details", "Enter the pairing address and the pairing code.", "info")
                m.grab_set()
                return
            go_btn.set_text("Pairing…")
            go_btn.set_enabled(False)
            m.update_idletasks()
            try:
                r = self.run_adb(["pair", pair, code], timeout=30)
                text = (r.stdout + r.stderr).strip()
                self.log_write(text)
                if "successfully paired" not in text.lower():
                    self.alert("Pairing failed", text or "No response from adb.", "error")
                    return
                if not conn:
                    host = pair.rsplit(":", 1)[0]
                    for _ in range(4):
                        out = self.run_adb(["mdns", "services"], timeout=10).stdout
                        for line in out.splitlines():
                            parts = line.split()
                            if (
                                len(parts) >= 3
                                and "connect" in parts[1]
                                and parts[-1].startswith(host + ":")
                            ):
                                conn = parts[-1]
                        if conn:
                            break
                        time.sleep(1.0)
                if conn:
                    r = self.run_adb(["connect", conn], timeout=15)
                    out = (r.stdout + r.stderr).strip()
                    self.log_write(out)
                    if "connected" in out.lower():
                        self.refresh_devices()
                        m.destroy()
                        return
                    self.alert("Paired, but not connected", out, "warn")
                else:
                    self.alert("Paired",
                               "Now enter the connect address from the Wireless debugging screen "
                               "and press Connect in the main window", "ok")
            except Exception as e:  # noqa: BLE001
                self.alert("Something went wrong", str(e), "error")
            finally:
                try:
                    go_btn.set_text("Pair and connect")
                    go_btn.set_enabled(True)
                    m.grab_set()
                except tk.TclError:
                    pass
                self.refresh_devices()

        bar = tk.Frame(b, bg=BG)
        bar.pack(fill="x")
        go_btn = RButton(bar, "Pair and connect", go, "primary", height=40, pad=22, weight="bold")
        go_btn.pack(side="right")
        RButton(bar, "Close", m.destroy, "ghost", height=40, pad=22).pack(side="right", padx=(0, px(8)))
        m.present()
        f_pair.focus_field()

    # ----------------------------------------------------------- file list
    def _on_drop(self, files):
        paths = []
        for f in files:
            if isinstance(f, bytes):
                try:
                    f = f.decode("utf-8")
                except UnicodeDecodeError:
                    f = f.decode("mbcs", "replace")
            paths.append(f)
        self.after(0, lambda: self._add_paths(paths))

    def _add_paths(self, paths):
        if self.mode == "install":
            self._add_apks(paths)
            return
        if self.mode != "push":
            self.set_status("Switch to To phone to send files", "dim")
            return
        if self.sending:
            self.set_status("Wait for the current transfer to finish before adding more", "dim")
            return
        fresh = []
        for p in paths:
            p = os.path.abspath(p)
            if os.path.exists(p) and p not in self.items:
                self.items.append(p)
                self.filelist.add(p)
                fresh.append(p)
        if not fresh:
            return
        self._local_thumbs(fresh)
        self._show_stage()
        self.filelist.reset_states()
        self.route.set_mode("ready" if self.selected_serial() else "idle",
                            "Ready to send" if self.selected_serial() else "Not connected")
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        threading.Thread(target=self._measure, args=(fresh,), daemon=True).start()
        self._update_count()

    def _measure(self, paths):
        for p in paths:
            self.q.put(("size", p, path_size(p)))

    def _update_count(self):
        """Selection summary lives in the status line."""
        if self.sending:
            return
        if self.mode == "pull":
            n = len(self.sel)
            if not n:
                self.set_status("Click files or folders on the phone to select them", "dim")
                return
            known = [self.rsizes[p] for p in self.sel if p in self.rsizes]
            text = f"{n} selected"
            if len(known) == n:
                text += f" · {human_size(sum(known))}"
            self.set_status(text, "normal")
            return
        if self.mode == "install":
            lst, noun, tail, empty = self.apks, "APK", "ready to install", "Add APK files to get started"
        else:
            lst, noun, tail, empty = self.items, "item", "ready to send", "Add files to get started"
        if not lst:
            self.set_status(empty, "dim")
            return
        known = [self.sizes[p] for p in lst if p in self.sizes]
        text = f"{len(lst)} {noun}{'s' if len(lst) != 1 else ''}"
        if len(known) == len(lst):
            text += f" · {human_size(sum(known))}"
        self.set_status(f"{text} {tail}", "normal")

    def _show_stage(self):
        if self.items:
            self.dropzone.grid_remove()
            self.filelist.grid(row=0, column=0, sticky="nsew")
            if self.mode == "push":
                self.tools.pack(side="right")
        else:
            self.filelist.grid_remove()
            self.tools.pack_forget()
            self.dropzone.grid(row=0, column=0, sticky="nsew")

    def add_files(self):
        paths = filedialog.askopenfilenames(title="Choose files to send")
        if paths:
            self._add_paths(paths)

    def add_folder(self):
        p = filedialog.askdirectory(title="Choose a folder to send")
        if p:
            self._add_paths([p])

    def remove_path(self, path):
        if self.sending or path not in self.items:
            return
        self.items.remove(path)
        self.sizes.pop(path, None)
        self.filelist.remove(path)
        self._show_stage()
        self._update_count()

    def clear_items(self):
        if self.sending:
            return
        self.items.clear()
        self.sizes.clear()
        self.filelist.clear()
        self._show_stage()
        self._update_count()
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self.route.set_mode("ready" if self.selected_serial() else "idle",
                            "Ready to send" if self.selected_serial() else "Not connected")

    # ------------------------------------------------------------ transfer
    def start_transfer(self):
        if self.mode == "pull":
            self._start_pull()
            return
        if self.mode == "install":
            self._start_install()
            return
        if self.worker and self.worker.is_alive():
            return
        if not self.items:
            self.alert("Nothing to send", "Add at least one file or folder first.", "info")
            return
        serial = self.selected_serial()
        if not serial:
            self.refresh_devices()
            serial = self.selected_serial()
            if not serial:
                self.alert("No phone selected",
                           "Connect a phone with USB debugging on, or pair one over Wi-Fi, then try again.",
                           "error")
                return
        dest = self.dest_var.get().strip() or DEFAULT_DEST
        if not dest.endswith("/"):
            dest += "/"
        try:
            adb = self.adb()
        except FileNotFoundError as e:
            self.alert("adb not found", str(e), "error")
            return

        if not self._preflight(serial, sum(self.sizes.get(p, 0) for p in self.items)):
            return
        self.cancel_flag.clear()
        self.sending = True
        self.filelist.reset_states()
        self.filelist.set_removable(False)
        self.send_btn.set_text("Sending…")
        self.send_btn.set_enabled(False)
        self.cancel_btn.pack(side="right", padx=(0, px(8)))
        self._bytes = self._last_bytes = 0
        self._total = sum(self.sizes.get(p, 0) for p in self.items)
        self._disp, self._speed = 0.0, 0.0
        self._t0 = self._last_t = time.time()
        self._index = (0, len(self.items))
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self.route.set_mode("sending", f"0 of {len(self.items)}")
        items = list(self.items)
        self.worker = threading.Thread(
            target=self._transfer_worker, args=(adb, serial, dest, items), daemon=True
        )
        self.worker.start()
        self.after(33, self._tick)

    def cancel_transfer(self):
        self.cancel_flag.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def _close(self):
        self.cancel_transfer()
        self.stop_ftp()
        self.destroy()

    def _poll_remote(self, adb, serial, remote, is_dir, size, base, stop, q):
        """Read how much of the current item has reached the phone."""
        quoted = shlex.quote(remote)
        cmd = ["shell", "du", "-sk", quoted] if is_dir else ["shell", "stat", "-c", "%s", quoted]
        while not stop.wait(0.7):
            try:
                r = subprocess.run([adb, "-s", serial] + cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=6, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                n = int(r.stdout.split()[0]) * (1024 if is_dir else 1)
            except Exception:
                continue
            q.put(("bytes", base + min(n, size)))

    def _transfer_worker(self, adb, serial, dest, items):
        q = self.q
        ok = failed = skipped = 0
        try:
            sizes = {p: self.sizes.get(p) if p in self.sizes else path_size(p) for p in items}
            q.put(("total", sum(sizes.values())))
            # Make sure destination exists on the phone.
            r = subprocess.run(
                [adb, "-s", serial, "shell", "mkdir", "-p", shlex.quote(dest)],
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                env=ADB_ENV,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode != 0:
                q.put(("log", f"[warn] mkdir: {(r.stdout + r.stderr).strip()}"))

            total = len(items)
            base = 0
            for i, path in enumerate(items, 1):
                if self.cancel_flag.is_set():
                    q.put(("log", "[cancelled]"))
                    break
                name = os.path.basename(path.rstrip("/\\")) or path
                size = sizes[path]
                if not os.path.isdir(path) and self._same_on_phone(adb, serial, dest + name, path, size):
                    skipped += 1
                    ok += 1
                    base += size
                    q.put(("file", path, "done"))
                    q.put(("index", i, total))
                    q.put(("log", f"= {name} is already on the phone, skipped"))
                    q.put(("bytes", base))
                    continue
                q.put(("file", path, "sending"))
                q.put(("index", i, total))
                q.put(("status", f"Sending {name}"))
                q.put(("log", f"> {path}  ->  {dest}"))
                self.proc = subprocess.Popen(
                    [adb, "-s", serial, "push", path, dest],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    env=ADB_ENV,
                    creationflags=CREATE_NO_WINDOW,
                )
                stop = threading.Event()
                threading.Thread(
                    target=self._poll_remote,
                    args=(adb, serial, dest + name, os.path.isdir(path), size, base, stop, q),
                    daemon=True,
                ).start()
                last = ""
                for line in self.proc.stdout:
                    line = line.strip()
                    if line:
                        last = line
                        # Skip the noisy per-file progress lines; keep the summary.
                        if not line.startswith("[") or "pushed" in line:
                            q.put(("log", line))
                self.proc.wait()
                stop.set()
                if self.cancel_flag.is_set():
                    q.put(("file", path, "queued"))
                    q.put(("log", "[cancelled]"))
                    break
                base += size
                if self.proc.returncode == 0:
                    ok += 1
                    q.put(("file", path, "done"))
                else:
                    failed += 1
                    q.put(("file", path, "failed"))
                    q.put(("log", f"[failed] {name}: {last}"))
                q.put(("bytes", base))

            if skipped:
                q.put(("log", f"{skipped} file(s) skipped because they were already on the phone"))
            q.put(("done", ok, failed, self.cancel_flag.is_set(), dest))
        except Exception as e:
            q.put(("log", f"[error] {e}"))
            q.put(("done", ok, failed + 1, False, dest))

    @staticmethod
    def _same_on_phone_cmd(adb, serial, remote):
        return [adb, "-s", serial, "shell", "stat", "-c", "'%s %Y'", shlex.quote(remote)]

    def _same_on_phone(self, adb, serial, remote, local, size):
        """True when the phone already has this file with the same size and modified time."""
        try:
            r = subprocess.run(self._same_on_phone_cmd(adb, serial, remote), capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=10, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
            a, b = r.stdout.split()[:2]
            return int(a) == size and abs(int(b) - int(os.path.getmtime(local))) <= 2
        except Exception:  # noqa: BLE001
            return False

    def phone_status(self, serial):
        """(free bytes on /sdcard or None, battery percent or None, charging)."""
        free = level = None
        charging = False
        try:
            df = self._adb_shell(serial, "df /sdcard", 10).splitlines()
            if len(df) > 1:
                free = int(df[-1].split()[3]) * 1024
        except Exception:  # noqa: BLE001
            pass
        try:
            for line in self._adb_shell(serial, "dumpsys battery", 10).splitlines():
                line = line.strip()
                if line.startswith("level:"):
                    level = int(line.split(":", 1)[1])
                elif line.startswith(("AC powered: true", "USB powered: true", "Wireless powered: true")):
                    charging = True
        except Exception:  # noqa: BLE001
            pass
        return free, level, charging

    def _preflight(self, serial, total):
        """Warn before sending when the phone is nearly full or about to die."""
        free, level, charging = self.phone_status(serial)
        if free is not None and total and total > free:
            return self.confirm("Not enough space",
                                f"These files need {human_size(total)} but the phone has {human_size(free)} free. "
                                "The transfer will probably fail.", "Send anyway")
        if level is not None and level < 15 and not charging and total > 200 * 1024 * 1024:
            return self.confirm("Battery is low",
                                f"The phone is at {level}% and not charging. A long transfer may be cut off.",
                                "Send anyway")
        return True

    def _tick(self):
        """Animation + live stats while a transfer is running."""
        if not self.sending:
            return
        now = time.time()
        self.route.advance()
        self._active_list().pulse()
        target = self._bytes / self._total if self._total else 0
        self._disp += (target - self._disp) * 0.2
        if self.mode == "install":
            self.progress.phase = ((self.progress.phase or 0.0) + 0.012) % 1.0
        self.progress.set(self._disp, ACCENT)
        if now - self._last_t >= 0.7:
            inst = (self._bytes - self._last_bytes) / (now - self._last_t)
            self._speed = inst if self._speed == 0 else self._speed * 0.6 + inst * 0.4
            self._last_t, self._last_bytes = now, self._bytes
            i, n = self._index
            speed = f" · {human_size(self._speed)}/s" if self._speed > 0 and self.mode != "install" else ""
            self.route.set_center(f"{i} of {n}{speed}")
            self.stats_lbl.configure(text=f"{human_size(self._bytes)} of {human_size(self._total)}")
        self.after(33, self._tick)

    # ------------------------------------------------------ Install apps
    def _show_apk_stage(self):
        if self.apks:
            self.apk_drop.grid_remove()
            self.apklist.grid(row=0, column=0, sticky="nsew")
            if self.mode == "install":
                self.apk_tools.pack(side="right")
        else:
            self.apklist.grid_remove()
            self.apk_tools.pack_forget()
            self.apk_drop.grid(row=0, column=0, sticky="nsew")

    def add_apks(self):
        paths = filedialog.askopenfilenames(
            title="Choose apps to install",
            filetypes=[("Android apps", "*.apk *.apks *.xapk *.apkm"), ("All files", "*.*")])
        if paths:
            self._add_apks(paths)

    def add_apk_folder(self):
        p = filedialog.askdirectory(title="Choose a folder with APK files")
        if p:
            self._add_apks([p])

    def _add_apks(self, paths):
        if self.sending:
            self.set_status("Wait for the current install to finish before adding more", "dim")
            return
        found, skipped = [], 0
        for p in paths:
            p = os.path.abspath(p)
            if os.path.isdir(p):
                for root, _dirs, files in os.walk(p):
                    found += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(APK_EXTS)]
            elif p.lower().endswith(APK_EXTS):
                found.append(p)
            else:
                skipped += 1
        fresh = []
        for p in found:
            if p not in self.apks:
                self.apks.append(p)
                self.apklist.add(p)
                try:
                    self.sizes[p] = os.path.getsize(p)
                except OSError:
                    self.sizes[p] = 0
                self.apklist.set_size(p, human_size(self.sizes[p]))
                fresh.append(p)
        if not fresh:
            if skipped:
                self.set_status("Only .apk, .apks, .xapk and .apkm files can be installed", "dim")
            return
        self._show_apk_stage()
        self.apklist.reset_states()
        self._reset_route()
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self._update_count()

    def remove_apk(self, path):
        if self.sending or path not in self.apks:
            return
        self.apks.remove(path)
        self.apklist.remove(path)
        self._show_apk_stage()
        self._update_count()

    def clear_apks(self):
        if self.sending:
            return
        self.apks.clear()
        self.apklist.clear()
        self._show_apk_stage()
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self._reset_route()
        self._update_count()

    def _start_install(self):
        if self.worker and self.worker.is_alive():
            return
        if not self.apks:
            self.alert("Nothing to install", "Add at least one APK file first.", "info")
            return
        serial = self.selected_serial()
        if not serial:
            self.refresh_devices()
            serial = self.selected_serial()
            if not serial:
                self.alert("No phone selected",
                           "Connect a phone with USB debugging on, or pair one over Wi-Fi, then try again.",
                           "error")
                return
        try:
            adb = self.adb()
        except FileNotFoundError as e:
            self.alert("adb not found", str(e), "error")
            return
        items = list(self.apks)
        opts = {k: v.get() for k, v in self.opt_vars.items()}
        self.cancel_flag.clear()
        self.sending = True
        self.apklist.reset_states()
        self.apklist.set_removable(False)
        self.send_btn.set_text("Installing…")
        self.send_btn.set_enabled(False)
        self.cancel_btn.pack(side="right", padx=(0, px(8)))
        self._bytes = self._last_bytes = 0
        self._total = sum(self.sizes.get(p, 0) for p in items)
        self._disp, self._speed = 0.0, 0.0
        self._t0 = self._last_t = time.time()
        self._index = (0, len(items))
        self.progress.set(0, ACCENT)
        self.progress.phase = 0.0
        self.stats_lbl.configure(text="")
        self.route.set_mode("sending", f"0 of {len(items)}")
        self.worker = threading.Thread(target=self._install_worker, args=(adb, serial, items, opts), daemon=True)
        self.worker.start()
        self.after(33, self._tick)

    @staticmethod
    def _unpack_bundle(path, tmp):
        """Extract an .apks/.xapk/.apkm; returns (apk files, [(local obb, phone path)])."""
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            z.extractall(tmp)
            apks = sorted(os.path.join(tmp, n) for n in names if n.lower().endswith(".apk"))
            obbs = []
            if "manifest.json" in names:
                try:
                    with z.open("manifest.json") as mf:
                        manifest = json.load(mf)
                    for e in manifest.get("expansions", []):
                        if e.get("file") and e.get("install_path"):
                            obbs.append((os.path.join(tmp, e["file"]), "/sdcard/" + e["install_path"].lstrip("/")))
                except Exception:
                    pass
        return apks, obbs

    def _install_worker(self, adb, serial, items, opts):
        q = self.q
        ok = failed = 0
        flags = [f for key, f in (("replace", "-r"), ("grant", "-g"), ("downgrade", "-d"), ("test", "-t"))
                 if opts.get(key)]
        plain = [p for p in items if not p.lower().endswith(ZIP_APPS)]
        combine = bool(opts.get("combine")) and len(plain) > 1
        jobs, placed = [], False
        for p in items:
            if p.lower().endswith(ZIP_APPS):
                jobs.append(("bundle", [p]))
            elif combine:
                if not placed:
                    jobs.append(("multi", plain))
                    placed = True
            else:
                jobs.append(("single", [p]))
        try:
            q.put(("total", sum(self.sizes.get(p, 0) for p in items)))
            base = 0
            for i, (kind, paths) in enumerate(jobs, 1):
                if self.cancel_flag.is_set():
                    q.put(("log", "[cancelled]"))
                    break
                name = os.path.basename(paths[0]) if kind != "multi" else f"{len(paths)} APKs"
                for p in paths:
                    q.put(("file", p, "sending"))
                q.put(("index", i, len(jobs)))
                q.put(("status", f"Installing {name}"))
                q.put(("log", f"> install {name}"))
                tmp, obbs, success, out = None, [], False, ""
                try:
                    if kind == "single":
                        cmd = [adb, "-s", serial, "install"] + flags + [paths[0]]
                    elif kind == "multi":
                        cmd = [adb, "-s", serial, "install-multiple"] + flags + paths
                    else:
                        tmp = tempfile.mkdtemp(prefix="adbx_")
                        apks, obbs = self._unpack_bundle(paths[0], tmp)
                        if not apks:
                            raise RuntimeError("No APK files found inside this bundle")
                        cmd = [adb, "-s", serial, "install-multiple"] + flags + apks
                    self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                 text=True, encoding="utf-8", errors="replace", env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                    lines = [ln.strip() for ln in self.proc.stdout if ln.strip()]
                    self.proc.wait()
                    out = "\n".join(lines)
                    for ln in lines:
                        q.put(("log", ln))
                    success = self.proc.returncode == 0 and "success" in out.lower()
                    if success and obbs and not self.cancel_flag.is_set():
                        for local, remote in obbs:
                            q.put(("status", f"Copying game data for {name}"))
                            subprocess.run([adb, "-s", serial, "shell", "mkdir", "-p",
                                            shlex.quote(posixpath.dirname(remote))],
                                           capture_output=True, env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                            r = subprocess.run([adb, "-s", serial, "push", local, remote], capture_output=True,
                                               text=True, encoding="utf-8", errors="replace", env=ADB_ENV, creationflags=CREATE_NO_WINDOW)
                            q.put(("log", (r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout + r.stderr).strip() else ""))
                            if r.returncode != 0:
                                q.put(("log", f"[warn] could not copy {os.path.basename(local)}"))
                except Exception as e:  # noqa: BLE001
                    out = str(e)
                finally:
                    if tmp:
                        shutil.rmtree(tmp, ignore_errors=True)
                if self.cancel_flag.is_set():
                    for p in paths:
                        q.put(("file", p, "queued"))
                    q.put(("log", "[cancelled]"))
                    break
                base += sum(self.sizes.get(p, 0) for p in paths)
                if success:
                    ok += 1
                    for p in paths:
                        q.put(("file", p, "done"))
                else:
                    failed += 1
                    reason = explain_install_error(out)
                    for p in paths:
                        q.put(("note", p, reason))
                        q.put(("file", p, "failed"))
                    q.put(("log", f"[failed] {name}: {reason}"))
                q.put(("bytes", base))
            q.put(("done", ok, failed, self.cancel_flag.is_set(), ""))
        except Exception as e:  # noqa: BLE001
            q.put(("log", f"[error] {e}"))
            q.put(("done", ok, failed + 1, False, ""))

    # --------------------------------------------------- From phone (pull)
    def _active_list(self):
        return {"pull": self.phonelist, "install": self.apklist}.get(self.mode, self.filelist)

    def _action_text(self):
        return {"pull": "Save to PC", "install": "Install on phone"}.get(self.mode, "Send to phone")

    def _reset_route(self):
        has = bool(self.selected_serial())
        self.route.set_mode("ready" if has else "idle",
                            {"pull": "Ready to save", "install": "Ready to install"}.get(self.mode, "Ready to send") if has else "Not connected")

    def set_direction(self, mode):
        if self.sending or mode == self.mode:
            self.seg.set(self.mode)
            return
        self.mode = mode
        self.seg.set(mode)
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self._reset_route()
        self.route.reverse = mode == "pull"
        self.send_btn.set_text(self._action_text())
        stages = {"push": self.push_stage, "pull": self.pull_stage, "install": self.apk_stage}
        dests = {"push": self.push_dest, "pull": self.pull_dest, "install": self.apk_opts}
        titles = {"push": "Send to", "pull": "Save to", "install": "Install options"}
        for key in stages:
            if key != mode:
                stages[key].grid_remove()
                dests[key].pack_forget()
        self.tools.pack_forget()
        self.apk_tools.pack_forget()
        stages[mode].grid(row=1, column=0, sticky="nsew")
        dests[mode].pack(fill="x")
        self.side_title.configure(text=titles[mode])
        if mode == "pull":
            self.browse(self.remote_path)
        elif mode == "push":
            self._show_stage()
        else:
            self._show_apk_stage()
        self._update_count()

    def browse_save(self):
        p = filedialog.askdirectory(title="Choose where to save", initialdir=self.save_var.get() or None)
        if p:
            self.save_var.set(os.path.normpath(p))

    def _browse_message(self, text):
        if text:
            self.browse_msg.configure(text=text)
            self.browse_msg.place(in_=self.phonelist, relx=0.5, rely=0.4, anchor="center")
            self.browse_msg.lift()
        else:
            self.browse_msg.place_forget()

    def browse(self, path):
        if self.sending:
            return
        self.sel = []
        self._update_count()
        serial = self.selected_serial()
        if not path.endswith("/"):
            path += "/"
        self.remote_path = path
        self.path_lbl.configure(text=ellipsize(path, font(10, mono=True), px(340), keep="end"))
        self.up_btn.set_enabled(path != "/")
        self._browse_gen += 1
        gen = self._browse_gen
        self.phonelist.clear()
        if not serial:
            self._browse_message("Connect a phone to browse its files")
            return
        self._browse_message("Loading…")
        threading.Thread(target=self._ls_worker, args=(serial, path, gen), daemon=True).start()

    def browse_up(self):
        if self.sending:
            return
        parent = posixpath.dirname(self.remote_path.rstrip("/")) or "/"
        self.browse(parent)

    def _open_remote(self, path):
        if not self.sending:
            self.browse(path + "/")

    def _ls_worker(self, serial, path, gen):
        try:
            r = subprocess.run([self.adb(), "-s", serial, "shell", "ls", "-lA", shlex.quote(path)],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25, env=ADB_ENV,
                               creationflags=CREATE_NO_WINDOW)
            entries, errors = parse_ls((r.stdout or "") + "\n" + (r.stderr or ""))
            self.q.put(("ls", gen, path, entries, " ".join(errors[:2])))
        except Exception as e:  # noqa: BLE001
            self.q.put(("ls", gen, path, [], str(e)))

    def _toggle_remote(self, path):
        row = self.phonelist.rows.get(path)
        if not row or self.sending:
            return
        row.selected = not row.selected
        row.redraw()
        if row.selected:
            if path not in self.sel:
                self.sel.append(path)
            if row.is_dir and path not in self.rsizes:
                threading.Thread(target=self._du_bg, args=(path,), daemon=True).start()
        elif path in self.sel:
            self.sel.remove(path)
        self._update_count()
        n = len(self.sel)
        self.set_status(f"{n} selected" if n else "Click files or folders on the phone to select them",
                        "normal" if n else "dim")

    def _remote_du(self, adb, serial, path):
        try:
            r = subprocess.run([adb, "-s", serial, "shell", "du", "-sk", shlex.quote(path)],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=ADB_ENV,
                               creationflags=CREATE_NO_WINDOW)
            return int(r.stdout.split()[0]) * 1024
        except Exception:
            return 0

    def _du_bg(self, path):
        serial = self.selected_serial()
        if serial:
            self.q.put(("rsize", path, self._remote_du(self.adb(), serial, path)))

    def _start_pull(self):
        if self.worker and self.worker.is_alive():
            return
        if not self.sel:
            self.alert("Nothing selected",
                       "Click the files or folders you want to save. Double-click a folder to open it.", "info")
            return
        serial = self.selected_serial()
        if not serial:
            self.refresh_devices()
            serial = self.selected_serial()
            if not serial:
                self.alert("No phone selected",
                           "Connect a phone with USB debugging on, or pair one over Wi-Fi, then try again.",
                           "error")
                return
        dest = self.save_var.get().strip()
        if not dest:
            self.alert("Choose a folder", "Pick the folder on this PC where the files should be saved.", "info")
            return
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            self.alert("Can't use that folder", str(e), "error")
            return
        try:
            adb = self.adb()
        except FileNotFoundError as e:
            self.alert("adb not found", str(e), "error")
            return

        items = list(self.sel)
        self.cancel_flag.clear()
        self.sending = True
        self.phonelist.reset_states()
        self.phonelist.set_removable(False)
        self.send_btn.set_text("Saving…")
        self.send_btn.set_enabled(False)
        self.cancel_btn.pack(side="right", padx=(0, px(8)))
        self._bytes = self._last_bytes = 0
        self._total = sum(self.rsizes.get(p, 0) for p in items)
        self._disp, self._speed = 0.0, 0.0
        self._t0 = self._last_t = time.time()
        self._index = (0, len(items))
        self.progress.set(0, ACCENT)
        self.stats_lbl.configure(text="")
        self.route.set_mode("sending", f"0 of {len(items)}")
        self.worker = threading.Thread(target=self._pull_worker, args=(adb, serial, dest, items), daemon=True)
        self.worker.start()
        self.after(33, self._tick)

    def _poll_local(self, local, size, base, stop, q):
        """Watch the file or folder growing on the PC."""
        while not stop.wait(0.5):
            try:
                n = path_size(local) if os.path.exists(local) else 0
            except Exception:
                continue
            q.put(("bytes", base + min(n, size)))

    def _pull_worker(self, adb, serial, dest, items):
        q = self.q
        ok = failed = 0
        try:
            sizes = {p: (self.rsizes[p] if p in self.rsizes else self._remote_du(adb, serial, p)) for p in items}
            q.put(("total", sum(sizes.values())))
            base = 0
            total = len(items)
            for i, path in enumerate(items, 1):
                if self.cancel_flag.is_set():
                    q.put(("log", "[cancelled]"))
                    break
                name = posixpath.basename(path.rstrip("/"))
                size = sizes[path]
                q.put(("file", path, "sending"))
                q.put(("index", i, total))
                q.put(("status", f"Saving {name}"))
                q.put(("log", f"> {path}  ->  {dest}"))
                self.proc = subprocess.Popen(
                    [adb, "-s", serial, "pull", path, dest],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=ADB_ENV,
                    creationflags=CREATE_NO_WINDOW)
                stop = threading.Event()
                threading.Thread(target=self._poll_local,
                                 args=(os.path.join(dest, name), size, base, stop, q), daemon=True).start()
                last = ""
                for line in self.proc.stdout:
                    line = line.strip()
                    if line:
                        last = line
                        if not line.startswith("[") or "pulled" in line:
                            q.put(("log", line))
                self.proc.wait()
                stop.set()
                if self.cancel_flag.is_set():
                    q.put(("file", path, "queued"))
                    q.put(("log", "[cancelled]"))
                    break
                base += size
                if self.proc.returncode == 0:
                    ok += 1
                    q.put(("file", path, "done"))
                else:
                    failed += 1
                    q.put(("file", path, "failed"))
                    q.put(("log", f"[failed] {name}: {last}"))
                q.put(("bytes", base))
            q.put(("done", ok, failed, self.cancel_flag.is_set(), dest))
        except Exception as e:  # noqa: BLE001
            q.put(("log", f"[error] {e}"))
            q.put(("done", ok, failed + 1, False, dest))

    def _record_history(self, ok, failed, cancelled, dest, elapsed):
        kind = getattr(self, "_run_kind", None) or self.mode
        self._run_kind = None
        sources = getattr(self, "_run_sources", None)
        if sources is None:
            sources = list(self.items) if kind == "push" else []
        self._run_sources = None
        entry = {"t": int(time.time()), "kind": kind, "ok": ok, "failed": failed, "cancelled": bool(cancelled),
                 "bytes": int(self._total or 0), "secs": round(elapsed, 1), "dest": dest or "",
                 "device": self.models.get(self.selected_serial() or "", "") if hasattr(self, "models") else "",
                 "sources": sources[:20]}
        hist = (self._prefs.get("history") or [])[-99:]
        hist.append(entry)
        self._prefs["history"] = hist
        save_prefs(self._prefs)

    def _finish(self, ok, failed, cancelled, dest):
        word = {"pull": "Saved", "install": "Installed"}.get(self.mode, "Sent")
        self.progress.phase = None
        self.sending = False
        elapsed = max(time.time() - self._t0, 0.1)
        try:
            self._record_history(ok, failed, cancelled, dest, elapsed)
        except Exception:  # noqa: BLE001
            pass
        self._active_list().set_removable(True)
        self.send_btn.set_text(self._action_text())
        self.send_btn.set_enabled(True)
        self.cancel_btn.pack_forget()
        avg = f" · {human_size(self._total / elapsed)}/s" if self._total and ok and self.mode != "install" else ""
        summary = f"{human_size(self._total)} in {human_time(elapsed)}{avg}"
        if cancelled:
            self.route.set_mode("ready", "Cancelled")
            self.progress.set(self._disp, FAINT)
            self.set_status(f"Cancelled. {ok} {word.lower()}, {failed} failed", "dim")
        elif failed:
            self.route.set_mode("error", f"{failed} failed")
            self.progress.set(1.0, BAD)
            self.set_status(f"Finished with errors: {ok} {word.lower()}, {failed} failed", "bad")
            self.stats_lbl.configure(text=summary)
        else:
            self.route.set_mode("done", word)
            self.progress.set(1.0, OK)
            noun = ("app" if self.mode == "install" else "item") + ("" if ok == 1 else "s")
            where = f" to {dest}" if dest else ""
            self.set_status(f"{word} {ok} {noun}{where}", "ok")
            self.stats_lbl.configure(text=summary)
            self.log_write(f"{word} {ok} {noun}{where}")

    def _drain_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log_write(msg[1])
                elif kind == "status":
                    self.set_status(msg[1])
                elif kind == "size":
                    _k, path, n = msg
                    if path in self.filelist.rows:
                        self.sizes[path] = n
                        self.filelist.set_size(path, human_size(n))
                        self._update_count()
                elif kind == "file":
                    self._active_list().set_state(msg[1], msg[2])
                elif kind == "note":
                    self._active_list().set_note(msg[1], msg[2])
                elif kind == "rsize":
                    _k, path, n = msg
                    self.rsizes[path] = n
                    self.phonelist.set_size(path, human_size(n))
                    self._update_count()
                elif kind == "ls":
                    _k, gen, path, entries, err = msg
                    if gen == self._browse_gen and self.mode == "pull":
                        self.phonelist.clear()
                        self.sel, self.rsizes, self.rdirs = [], {}, set()
                        for e in entries:
                            p = path + e["name"]
                            if e["dir"]:
                                self.rdirs.add(p)
                            else:
                                self.rsizes[p] = e["size"]
                            self.phonelist.add(p, remote=True, is_dir=e["dir"], meta=e["meta"],
                                               size_text="" if e["dir"] else human_size(e["size"]),
                                               on_toggle=self._toggle_remote, on_open=self._open_remote)
                        self._start_thumbs(gen, [path + e["name"] for e in entries if not e["dir"]
                                                 and e["name"].lower().endswith(IMG_EXT) and e["size"] < 15_000_000])
                        if entries:
                            self._browse_message("")
                        elif err:
                            self._browse_message("Can't open this folder.\n" + ellipsize(err, font(9), px(380)))
                        else:
                            self._browse_message("This folder is empty")
                        self._update_count()
                elif kind == "thumb":
                    _k, gen, path, b64 = msg
                    lst = self.phonelist if gen is not None else self.filelist
                    row = lst.rows.get(path)
                    if row is not None and (gen is None or gen == self._browse_gen):
                        try:
                            img = tk.PhotoImage(data=b64)
                        except tk.TclError:
                            img = None
                        if img is not None:
                            self._thumbs[(gen is None, path)] = img
                            row.set_thumb(img)
                elif kind == "index":
                    self._index = (msg[1], msg[2])
                elif kind == "total":
                    self._total = msg[1]
                elif kind == "bytes":
                    self._bytes = max(self._bytes, msg[1])
                elif kind == "done":
                    _k, ok, failed, cancelled, dest = msg
                    self._finish(ok, failed, cancelled, dest)
        except queue.Empty:
            pass
        self.after(50, self._drain_queue)


IPC_PORT = 47631


def send_to_running(paths):
    """Hand files to an already running copy of the app. True when one answered."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", IPC_PORT), timeout=0.8) as c:
            c.settimeout(1.5)
            c.sendall((json.dumps({"paths": paths}) + "\n").encode("utf-8"))
            return c.recv(8).startswith(b"ok")
    except OSError:
        return False


def main():
    enable_dpi_awareness()
    paths = [os.path.abspath(a) for a in sys.argv[1:] if os.path.exists(a)]
    if send_to_running(paths):
        return
    app = App()
    if paths:
        app.after(700, lambda: app._open_with(paths))
    app.mainloop()


if __name__ == "__main__":
    main()

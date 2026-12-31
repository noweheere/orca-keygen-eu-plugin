# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "KeyGen EU Studio"
# description = "3D Parametric Key Generator Studio for Flipper Zero Key Copier EU (77 fixed profiles and 13 adjustable templates, direct Flipper USB .keycopy import, one-click STL build plate handoff)."
# author = "noweheere"
# version = "1.3.0"
# ///
"""KeyGen EU Studio — Single-file OrcaSlicer Hub Pages plugin by noweheere.

Features:
- Loads KeyGen EU Studio from Cloudflare Pages (https://keygen-eu.pages.dev/)
  with lightweight version.json SHA-256 auto-updates, local cache, and
  bundled offline fallback (assets/KeyGen-EU.html).
- Intercepts STL / SCAD / .keycopy exports from the embedded 3D Studio and
  sends exported STLs straight onto the active OrcaSlicer Prepare build plate
  (single-instance WM_COPYDATA on Windows, --single-instance on Linux/macOS).
- Built-in Flipper Zero USB Serial Bridge (/api/flipper/*) so
  you can import .keycopy files directly from your Flipper Zero inside
  OrcaSlicer's embedded WebView (native on Windows, pyserial on other systems).
"""

from __future__ import annotations

import ctypes
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

try:
    import orca
except ImportError:  # Allow standalone unit testing outside OrcaSlicer host
    orca = None


PLUGIN_TAG = "KeyGen EU Studio"
PLUGIN_VERSION = "1.3.0"
DEFAULT_REMOTE_URL = "https://keygen-eu.pages.dev/"
ALLOWED_HOST_SUFFIXES = (".pages.dev",)
ALLOWED_EXTERNAL_URLS = frozenset({
    "https://keygen-eu.pages.dev",
    "https://github.com/noweheere/KeyCopier-EU",
    "https://github.com/noweheere/keygen-eu-studio",
    "https://github.com/noweheere/orca-keygen-eu-plugin",
})

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#1e2430"/><stop offset="100%" stop-color="#0f1217"/>'
    '</linearGradient><linearGradient id="ac" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#fb923c"/><stop offset="100%" stop-color="#ea580c"/>'
    '</linearGradient></defs>'
    '<rect x="2" y="2" width="60" height="60" rx="14" fill="url(#bg)" stroke="url(#ac)" stroke-width="3"/>'
    '<circle cx="21" cy="32" r="11" fill="none" stroke="url(#ac)" stroke-width="4.5"/>'
    '<circle cx="17.5" cy="32" r="2.8" fill="#0f1217" stroke="#fb923c" stroke-width="1.5"/>'
    '<path d="M31 29h23l3 3-3 3h-4v-3h-4v3h-5v-2.5h-4v2.5h-6z" fill="url(#ac)"/>'
    '<circle cx="51" cy="14" r="3" fill="#14b8a6"/>'
    '</svg>'
)
FAVICON_DATA_URI = "data:image/svg+xml;utf8," + urllib.parse.quote(FAVICON_SVG)

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_ASSETS_HTML = os.path.join(PLUGIN_DIR, "assets", "KeyGen-EU.html")
MAX_HTML_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_BYTES = 80 * 1024 * 1024
WM_COPYDATA = 0x004A
KEYCOPY_DIRS = ("/ext/apps_data/key_copier_eu", "/ext/apps_data/key_copier")

DEFAULT_CONFIG = {
    "auto_load_into_plate": True,
    "single_instance_handoff": True,
    "remote_url": DEFAULT_REMOTE_URL,
    "output_dir": "",
}


# --------------------------------------------------------------------------- #
# Persistent Storage & URL Validation
# --------------------------------------------------------------------------- #
def _storage_root() -> str:
    try:
        if orca and hasattr(orca, "host") and hasattr(orca.host, "plugin"):
            root = orca.host.plugin.storage()
            if root:
                os.makedirs(root, exist_ok=True)
                return root
    except Exception:
        pass
    fallback = os.path.join(PLUGIN_DIR, "plugin_data")
    os.makedirs(fallback, exist_ok=True)
    return fallback


def _cache_dir() -> str:
    d = os.path.join(_storage_root(), "cache")
    os.makedirs(d, exist_ok=True)
    return d


def _cache_html_path() -> str:
    return os.path.join(_cache_dir(), "KeyGen-EU.html")


def _cache_sha_path() -> str:
    return os.path.join(_cache_dir(), "version.sha256")


def _output_root(cfg: dict) -> str:
    custom = str(cfg.get("output_dir") or "").strip()
    root = os.path.abspath(custom) if custom else os.path.join(_storage_root(), "generated")
    os.makedirs(root, exist_ok=True)
    return root


def _inside(root: str, target: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(root), os.path.abspath(target)]) == os.path.abspath(root)
    except ValueError:
        return False


def _sanitize_filename(name: str, default: str = "key.stl") -> str:
    base = os.path.basename(str(name or "")).strip()
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return clean or default


def _normalize_remote_url(url: str) -> str:
    u = str(url or DEFAULT_REMOTE_URL).strip()
    if not u:
        u = DEFAULT_REMOTE_URL
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host.endswith(sfx) for sfx in ALLOWED_HOST_SUFFIXES):
        raise RuntimeError(f"Blocked non-Cloudflare-Pages studio URL: {u}")
    return f"https://{host}/"


def _fetch_bytes(url: str, timeout: float = 15.0, max_bytes: int = MAX_HTML_BYTES) -> bytes:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host.endswith(sfx) for sfx in ALLOWED_HOST_SUFFIXES):
        raise RuntimeError(f"Blocked host: {host}")
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"OrcaSlicer-KeyGenEU/{PLUGIN_VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        if _normalize_remote_url(resp.geturl()) != _normalize_remote_url(url):
            raise RuntimeError("Unexpected update origin.")
        chunks = []
        total = 0
        while True:
            chunk = resp.read(128 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError("Remote studio bundle exceeded size limit.")
            chunks.append(chunk)
        return b"".join(chunks)


# --------------------------------------------------------------------------- #
# Zero-Dependency Flipper Zero USB Serial Client (Win32 ctypes / POSIX)
# --------------------------------------------------------------------------- #
def _detect_flipper_port() -> tuple[str, str]:
    """Return (port_name, label) for a connected Flipper Zero (VID 0483, PID 5740)."""
    if sys.platform.startswith("win"):
        # Fast PowerShell PnP query for STM32 Virtual COM Port (Flipper Zero)
        try:
            ps = (
                "Get-PnpDevice -Class Ports -Status OK -ErrorAction SilentlyContinue | "
                "Where-Object { $_.InstanceId -match 'VID_0483&PID_5740' } | "
                "Select-Object -First 1 -ExpandProperty FriendlyName"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps],
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=0x08000000,
            ).decode("utf-8", errors="replace").strip()
            m = re.search(r"\((COM\d+)\)", out, re.IGNORECASE)
            if m:
                return m.group(1).upper(), f"Flipper Zero ({m.group(1).upper()})"
        except Exception:
            pass
    else:
        import glob as _glob
        for pattern in ("/dev/serial/by-id/*Flipper*", "/dev/tty.usbmodemflip_*", "/dev/ttyACM*"):
            matches = sorted(_glob.glob(pattern))
            if matches:
                return matches[0], f"Flipper Zero ({os.path.basename(matches[0])})"
    return "", ""


class _WinSerialPort:
    """Minimal zero-dependency Windows COM port reader/writer via kernel32."""

    def __init__(self, port: str, baud: int = 230400, timeout_ms: int = 350):
        self._port = port
        self._baud = baud
        self._timeout_ms = timeout_ms
        self._handle = None
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.GetCommState.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.GetCommState.restype = ctypes.c_int
        k32.SetCommState.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.SetCommState.restype = ctypes.c_int
        k32.SetCommTimeouts.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.SetCommTimeouts.restype = ctypes.c_int
        k32.EscapeCommFunction.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.EscapeCommFunction.restype = ctypes.c_int
        k32.PurgeComm.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.PurgeComm.restype = ctypes.c_int
        k32.WriteFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        k32.WriteFile.restype = ctypes.c_int
        k32.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        k32.ReadFile.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        self._k32 = k32

    def __enter__(self):
        GENERIC_READ = 0x80000000
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        path = f"\\\\.\\{self._port}"
        h = self._k32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if h == INVALID_HANDLE_VALUE or not h:
            err = ctypes.get_last_error()
            raise RuntimeError(f"Could not open {self._port} (Win32 error {err}). Close Flipper Lab / qFlipper if open.")
        self._handle = h

        class _DCB(ctypes.Structure):
            _fields_ = [
                ("DCBlength", ctypes.c_uint32),
                ("BaudRate", ctypes.c_uint32),
                ("fBits", ctypes.c_uint32),
                ("wReserved", ctypes.c_uint16),
                ("XonLim", ctypes.c_uint16),
                ("XoffLim", ctypes.c_uint16),
                ("ByteSize", ctypes.c_uint8),
                ("Parity", ctypes.c_uint8),
                ("StopBits", ctypes.c_uint8),
                ("XonChar", ctypes.c_char),
                ("XoffChar", ctypes.c_char),
                ("ErrorChar", ctypes.c_char),
                ("EofChar", ctypes.c_char),
                ("EvtChar", ctypes.c_char),
                ("wReserved1", ctypes.c_uint16),
            ]

        dcb = _DCB()
        dcb.DCBlength = ctypes.sizeof(_DCB)
        self._k32.GetCommState(self._handle, ctypes.byref(dcb))
        dcb.BaudRate = self._baud
        dcb.ByteSize = 8
        dcb.Parity = 0
        dcb.StopBits = 0
        # fBinary=1 (bit 0), fDtrControl=1 (bit 4), fRtsControl=1 (bit 12), no CTS/DSR/XON flow control
        dcb.fBits = (1 << 0) | (1 << 4) | (1 << 12)
        self._k32.SetCommState(self._handle, ctypes.byref(dcb))

        class _COMMTIMEOUTS(ctypes.Structure):
            _fields_ = [
                ("ReadIntervalTimeout", ctypes.c_uint32),
                ("ReadTotalTimeoutMultiplier", ctypes.c_uint32),
                ("ReadTotalTimeoutConstant", ctypes.c_uint32),
                ("WriteTotalTimeoutMultiplier", ctypes.c_uint32),
                ("WriteTotalTimeoutConstant", ctypes.c_uint32),
            ]

        timeouts = _COMMTIMEOUTS(40, 0, self._timeout_ms, 0, 1000)
        self._k32.SetCommTimeouts(self._handle, ctypes.byref(timeouts))
        self._k32.EscapeCommFunction(self._handle, 5)
        self._k32.EscapeCommFunction(self._handle, 3)
        self._k32.PurgeComm(self._handle, 0x000F)
        return self

    def __exit__(self, *_exc):
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None

    def write(self, data: bytes) -> None:
        written = ctypes.c_uint32(0)
        buf = ctypes.create_string_buffer(data, len(data))
        ok = self._k32.WriteFile(self._handle, buf, len(data), ctypes.byref(written), None)
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"Serial write failed on {self._port} (Win32 error {err})")

    def read_until_prompt(self, max_wait: float = 2.0) -> bytes:
        buf = bytearray()
        tmp = ctypes.create_string_buffer(4096)
        nread = ctypes.c_uint32(0)
        deadline = time.time() + max_wait
        while time.time() < deadline:
            ok = self._k32.ReadFile(self._handle, tmp, 4096, ctypes.byref(nread), None)
            if ok and nread.value > 0:
                buf.extend(tmp.raw[: nread.value])
                if b"\n>: " in buf or buf.endswith(b">: "):
                    break
            elif len(buf) > 0:
                time.sleep(0.03)
        return bytes(buf)


def _run_flipper_cli(command: str) -> tuple[str, str]:
    """Execute one Flipper CLI command and return (port_label, cleaned_output)."""
    port, label = _detect_flipper_port()
    if not port:
        raise RuntimeError("No Flipper Zero detected over USB. Connect Flipper Zero and try again.")

    if sys.platform.startswith("win"):
        with _WinSerialPort(port) as sp:
            sp.write(b"\r")
            sp.read_until_prompt(1.0)
            sp.write((command + "\r").encode("utf-8"))
            raw = sp.read_until_prompt(3.0)
    else:
        import serial  # type: ignore
        with serial.Serial(port, baudrate=230400, timeout=0.5) as sp:
            sp.write(b"\r")
            time.sleep(0.2)
            sp.read(sp.in_waiting or 1)
            sp.write((command + "\r").encode("utf-8"))
            raw_buf = bytearray()
            t0 = time.time()
            while time.time() - t0 < 3.0:
                chunk = sp.read(sp.in_waiting or 1)
                if chunk:
                    raw_buf.extend(chunk)
                    if b">: " in raw_buf:
                        break
            raw = bytes(raw_buf)

    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    # Strip echoed command and trailing ">: " prompt
    lines = text.split("\n")
    if lines and command.strip() in lines[0]:
        lines = lines[1:]
    while lines and lines[-1].strip() in ("", ">:"):
        lines.pop()
    return label, "\n".join(lines)


def flipper_list_keycopy_files() -> dict:
    files = []
    label = ""
    for d in KEYCOPY_DIRS:
        label, out = _run_flipper_cli(f"storage list {d}")
        for line in out.splitlines():
            m = re.match(r"^\s*\[F\]\s+(.+?)\s+(\d+)b\s*$", line.strip())
            if m:
                fname, fsize = m.group(1).strip(), int(m.group(2))
                if fname.lower().endswith(".keycopy"):
                    files.append({
                        "name": fname,
                        "path": f"{d}/{fname}",
                        "dir": d,
                        "size": fsize,
                    })
    return {"ok": True, "device": label, "files": files}


def flipper_read_keycopy_file(path: str) -> dict:
    clean_path = str(path or "")
    folder, _, name = clean_path.rpartition("/")
    if folder not in KEYCOPY_DIRS or not re.fullmatch(r'[^/\\\x00-\x1f\x7f":]+\.keycopy', name, re.I):
        raise RuntimeError("Expected a .keycopy file in a Key Copier directory.")
    label, out = _run_flipper_cli(f'storage read "{clean_path}"')
    lines = out.splitlines()
    size = lines and re.fullmatch(r"Size: (\d+)", lines[0])
    if not size or not 0 < int(size[1]) <= 4096 or len(lines) < 2:
        raise RuntimeError("Missing or invalid Key Copier file.")
    return {"ok": True, "device": label, "path": clean_path, "content": "\n".join(lines[1:])}


# --------------------------------------------------------------------------- #
# Cross-platform OrcaSlicer Build-Plate Handoff (same as Camper Studio)
# --------------------------------------------------------------------------- #
def _escape_strings_cstyle(items: list[str]) -> str:
    out = []
    for text in items:
        if any(c in text for c in ('"', ";", "\n", "\\", " ")):
            body = []
            for ch in text:
                if ch in ('"', "\\", ";"):
                    body.append("\\" + ch)
                elif ch == "\n":
                    body.append("\\n")
                else:
                    body.append(ch)
            out.append('"' + "".join(body) + '"')
        else:
            out.append(text)
    return ";".join(out)


def _host_executable() -> str:
    if sys.platform.startswith("win"):
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            buf = ctypes.create_unicode_buffer(32768)
            if k32.GetModuleFileNameW(None, buf, len(buf)) > 0:
                return buf.value
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        appimage = os.environ.get("APPIMAGE")
        if appimage and os.path.isfile(appimage):
            return appimage
        try:
            exe = os.readlink("/proc/self/exe")
            if exe and os.path.isfile(exe):
                return exe
        except Exception:
            pass
    return sys.executable or ""


def _win_main_window():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    user32.GetPropW.restype = ctypes.c_void_p
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    our_pid = kernel32.GetCurrentProcessId()
    found = []

    def callback(hwnd, _lparam):
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != our_pid:
            return True
        buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, buf, 256) == 0 or buf.value != "wxWindowNR":
            return True
        if not user32.GetPropW(hwnd, "Instance_Hash_Minor") or not user32.GetPropW(hwnd, "Instance_Hash_Major"):
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        found.append(hwnd)
        return False

    user32.EnumWindows(enum_proc(callback), 0)
    return found[0] if found else None


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_void_p),
        ("cbData", ctypes.c_ulong),
        ("lpData", ctypes.c_void_p),
    ]


def _load_into_running_window(path: str) -> bool:
    if not sys.platform.startswith("win"):
        return False
    hwnd = _win_main_window()
    if not hwnd:
        return False
    payload = _escape_strings_cstyle([_host_executable() or "orca-slicer", path])
    buf = ctypes.create_unicode_buffer(payload)
    data = _COPYDATASTRUCT(1, ctypes.sizeof(ctypes.c_wchar) * (len(payload) + 1), ctypes.cast(buf, ctypes.c_void_p))
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    user32.SendMessageW(hwnd, WM_COPYDATA, None, ctypes.byref(data))
    return True


def open_in_orca(path: str, root: str, single_instance: bool = True) -> str:
    ap = os.path.abspath(path)
    if not _inside(root, ap) or not os.path.isfile(ap):
        raise RuntimeError("Refused to open a file outside the plugin output folder.")
    if single_instance:
        try:
            if _load_into_running_window(ap):
                return "window"
        except Exception:
            pass
    exe = _host_executable()
    if not exe or not os.path.isfile(exe) or "python" in os.path.basename(exe).lower():
        raise RuntimeError("Could not resolve OrcaSlicer executable.")
    flag = "--single-instance" if single_instance else "--no-single-instance"
    subprocess.Popen([exe, flag, ap], shell=False, close_fds=True)
    return exe


def reveal_folder(folder: str) -> None:
    folder = os.path.abspath(folder)
    os.makedirs(folder, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(folder)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder], shell=False)
    else:
        subprocess.Popen(["xdg-open", folder], shell=False)


# --------------------------------------------------------------------------- #
# Injected Bridge Script (STL -> Build Plate + Flipper USB Bridge)
# --------------------------------------------------------------------------- #
INJECTED_BRIDGE_SCRIPT = r"""
<script id="orcaslicer-keygen-bridge">
(function () {
  const blobRegistry = new Map();
  const origCreateObjectURL = URL.createObjectURL.bind(URL);
  const origRevokeObjectURL = URL.revokeObjectURL.bind(URL);
  let lastExportKey = "";
  let lastExportTs = 0;

  URL.createObjectURL = function (obj) {
    const url = origCreateObjectURL(obj);
    if (obj instanceof Blob) blobRegistry.set(url, obj);
    return url;
  };
  URL.revokeObjectURL = function (url) {
    setTimeout(() => blobRegistry.delete(url), 15000);
    return origRevokeObjectURL(url);
  };

  function showToast(text, isErr) {
    let el = document.getElementById("orca-bridge-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "orca-bridge-toast";
      el.style.cssText =
        "position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:420px;" +
        "padding:10px 14px;border-radius:10px;font:600 13px/1.35 system-ui,sans-serif;" +
        "box-shadow:0 10px 28px rgba(0,0,0,.45);transition:opacity .25s ease;pointer-events:none;";
      document.body.appendChild(el);
    }
    el.style.background = isErr ? "#7f1d1d" : "#064e3b";
    el.style.color = isErr ? "#fecaca" : "#d1fae5";
    el.style.border = isErr ? "1px solid #ef4444" : "1px solid #10b981";
    el.textContent = text;
    el.style.opacity = "1";
    clearTimeout(el._timer);
    el._timer = setTimeout(() => { el.style.opacity = "0"; }, 4500);
  }

  function notifyParent(payload) {
    try {
      window.parent.postMessage(Object.assign({ source: "keygen-studio-bridge" }, payload), "*");
    } catch (e) {}
  }

  const bridge = {
    autoLoad: true,
    openFolder() { notifyParent({ event: "orca_cmd", payload: { command: "open_folder" } }); },
    toggleAutoLoad() {
      bridge.autoLoad = !bridge.autoLoad;
      notifyParent({ event: "orca_cmd", payload: { command: "set_auto_load", enabled: bridge.autoLoad } });
      window.dispatchEvent(new Event("orca-bridge-updated"));
    },
    refreshStudio() {
      showToast("Suche Studio-Update (Cloudflare Pages)...", false);
      notifyParent({ event: "orca_cmd", payload: { command: "refresh" } });
    },
    flipper: {
      async connect() {
        const r = await fetch("/api/flipper/connect");
        return r.json();
      },
      async listFiles() {
        const r = await fetch("/api/flipper/files");
        return r.json();
      },
      async readFile(path) {
        const r = await fetch("/api/flipper/read?path=" + encodeURIComponent(path));
        return r.json();
      }
    }
  };
  window.__ORCA_BRIDGE__ = bridge;

  window.addEventListener("message", function (ev) {
    const d = ev.data || {};
    if (d.target !== "keygen-studio-bridge") return;
    if (d.command === "orca_state") {
      if (typeof d.auto_load === "boolean") bridge.autoLoad = d.auto_load;
      window.dispatchEvent(new Event("orca-bridge-updated"));
    } else if (d.command === "orca_toast") {
      showToast(d.text || "", d.kind === "err");
    }
  });

  const origAnchorClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    try {
      const filename = (this.getAttribute("download") || this.download || "").trim();
      const href = this.getAttribute("href") || this.href || "";
      if (filename && href.startsWith("blob:") && blobRegistry.has(href)) {
        const blob = blobRegistry.get(href);
        const now = Date.now();
        const key = filename + ":" + blob.size;
        if (key === lastExportKey && (now - lastExportTs) < 800) return;
        lastExportKey = key;
        lastExportTs = now;

        const lower = filename.toLowerCase();
        const isModel = lower.endsWith(".stl") || lower.endsWith(".3mf") || lower.endsWith(".obj");
        const endpoint = isModel
          ? "/api/load_model?name=" + encodeURIComponent(filename)
          : "/api/save_file?name=" + encodeURIComponent(filename);

        fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: blob
        })
          .then(r => r.json())
          .then(res => {
            if (res && res.ok) {
              const msg = isModel
                ? (res.loaded ? ("✓ " + res.filename + " -> OrcaSlicer!") : ("✓ Saved " + res.filename))
                : ("✓ Saved " + res.filename);
              showToast(msg, false);
            } else {
              showToast("✗ " + ((res && res.error) || "Export failed"), true);
            }
          })
          .catch(err => showToast("✗ " + String(err), true));
        return;
      }
    } catch (e) {}
    return origAnchorClick.apply(this, arguments);
  };

  window.addEventListener("load", () => notifyParent({ event: "bridge_ready" }));
  setTimeout(() => notifyParent({ event: "bridge_ready" }), 300);
})();
</script>
"""


# --------------------------------------------------------------------------- #
# Local Loopback Studio Server (serves patched HTML + /api/load_model + /api/flipper/*)
# --------------------------------------------------------------------------- #
class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LocalStudioServer:
    def __init__(self, page):
        self._page = page
        self._lock = threading.Lock()
        self._httpd = None
        self._port = 0
        self._cached_patched_bytes: bytes | None = None
        self._cached_source = ""
        self.session = secrets.token_urlsafe(32)

    def ensure_started(self) -> int:
        with self._lock:
            if self._httpd is not None:
                return self._port
            server_ref = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send_json(self, obj: dict, code: int = 200):
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)

                def _allowed(self):
                    host = f"127.0.0.1:{server_ref._port}"
                    origin = self.headers.get("Origin")
                    if self.headers.get("Host") != host or (origin and origin != "http://" + host):
                        self._send_json({"ok": False, "error": "Invalid origin."}, 403)
                        return False
                    return True

                def do_GET(self):
                    if not self._allowed():
                        return
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)

                    if parsed.path in ("/", "/index.html"):
                        try:
                            data = server_ref.get_patched_html(force_refresh=False)
                            if qs.get("session") == [server_ref.session]:
                                data = server_ref._with_local_heads(data)
                            self.send_response(200)
                            self.send_header("Referrer-Policy", "no-referrer")
                            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'unsafe-inline'; img-src 'self' data: blob:; media-src blob:; connect-src 'self'; base-uri 'none'; form-action 'none'")
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Content-Length", str(len(data)))
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                            self.wfile.write(data)
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 500)
                        return

                    if parsed.path == "/favicon.svg":
                        raw = FAVICON_SVG.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "image/svg+xml")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    if parsed.path == "/api/prepare":
                        try:
                            server_ref.get_patched_html(force_refresh=False)
                            self._send_json({"ok": True, "source": server_ref._cached_source})
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 500)
                        return

                    if parsed.path == "/api/flipper/connect":
                        try:
                            port, label = _detect_flipper_port()
                            if not port:
                                self._send_json({"ok": False, "error": "No Flipper Zero found on USB ports."}, 404)
                            else:
                                self._send_json({"ok": True, "port": port, "device": label})
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 500)
                        return

                    if parsed.path == "/api/flipper/files":
                        try:
                            self._send_json(flipper_list_keycopy_files())
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 500)
                        return

                    if parsed.path == "/api/flipper/read":
                        try:
                            p = (qs.get("path") or [""])[0]
                            self._send_json(flipper_read_keycopy_file(p))
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, 500)
                        return

                    self._send_json({"ok": False, "error": "Not found"}, 404)

                def do_POST(self):
                    if not self._allowed():
                        return
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path not in ("/api/load_model", "/api/save_file"):
                        self._send_json({"ok": False, "error": "Not found"}, 404)
                        return

                    try:
                        length = int(self.headers.get("Content-Length") or "0")
                        if length <= 0 or length > MAX_UPLOAD_BYTES:
                            self._send_json({"ok": False, "error": "Invalid upload size."}, 400)
                            return
                        body = self.rfile.read(length)
                        cfg = server_ref._page.current_config()
                        root = _output_root(cfg)
                        fname = _sanitize_filename((qs.get("name") or ["key.stl"])[0])
                        allowed = (".stl", ".3mf", ".obj") if parsed.path == "/api/load_model" else (".keycopy", ".scad")
                        if (parsed.path == "/api/save_file" and length <= 500000 and
                                re.fullmatch(r"keygen-heads-[a-z0-9]+\.json", fname)):
                            allowed = (".json",)
                        if not fname.lower().endswith(allowed) or len(body) != length:
                            self._send_json({"ok": False, "error": "Invalid export."}, 400)
                            return
                        dest = os.path.join(root, fname)
                        with open(dest, "xb") as f:
                            f.write(body)

                        loaded = False
                        if parsed.path == "/api/load_model" and cfg.get("auto_load_into_plate", True):
                            open_in_orca(dest, root, single_instance=bool(cfg.get("single_instance_handoff", True)))
                            loaded = True

                        self._send_json({
                            "ok": True,
                            "filename": fname,
                            "path": dest,
                            "loaded": loaded,
                            "size_kb": round(len(body) / 1024.0, 1),
                        })
                    except Exception as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 500)

            self._httpd = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
            self._port = self._httpd.server_address[1]
            threading.Thread(target=self._httpd.serve_forever, name="KeyGenEUServer", daemon=True).start()
            return self._port

    def _with_local_heads(self, data: bytes) -> bytes:
        # Personalize only the bundled build for this WebView. Keep both caches generic.
        local = os.environ.get("LOCALAPPDATA")
        marker = b'<script id="local-heads" type="application/json">[]</script>'
        if not local or data.count(marker) != 1:
            return data
        path = Path(local) / "KeyGenEUStudio" / "heads.json"
        try:
            if not path.is_file() or path.stat().st_size > 500000:
                return data
            trusted = self._patch(Path(LOCAL_ASSETS_HTML).read_bytes())
            if data.replace(b"\r\n", b"\n") != trusted.replace(b"\r\n", b"\n"):
                return data
            refs = json.loads(path.read_bytes())
            if not isinstance(refs, list) or not 1 <= len(refs) <= 12:
                return data
            payload = json.dumps(refs, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            payload = payload.replace("<", r"\u003c").encode("ascii")
            return data.replace(marker, marker.replace(b"[]", payload), 1)
        except (OSError, ValueError, RecursionError):
            return data

    def _patch(self, raw_html: bytes) -> bytes:
        text = raw_html.decode("utf-8", errors="replace")
        if "</body>" in text:
            text = text.replace("</body>", INJECTED_BRIDGE_SCRIPT + "\n</body>", 1)
        else:
            text = text + "\n" + INJECTED_BRIDGE_SCRIPT
        return text.encode("utf-8")

    def _load_verified(self, refresh: bool) -> tuple[bytes, str]:
        cfg = self._page.current_config()
        base = _normalize_remote_url(cfg.get("remote_url") or DEFAULT_REMOTE_URL)
        meta = json.loads(_fetch_bytes(base + "version.json", timeout=4.0, max_bytes=8192))
        expected = meta.get("sha256", "")
        if not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise RuntimeError("Missing update checksum.")
        cache = Path(_cache_html_path())
        if not refresh and cache.is_file() and cache.stat().st_size <= MAX_HTML_BYTES:
            raw = cache.read_bytes()
            if hashlib.sha256(raw).hexdigest() == expected:
                return raw, "cache"
        raw = _fetch_bytes(base, timeout=20.0)
        if b"<html" not in raw[:4096].lower() or hashlib.sha256(raw).hexdigest() != expected:
            raise RuntimeError("Studio update checksum or format mismatch.")
        part = cache.with_suffix(".part")
        part.write_bytes(raw)
        part.replace(cache)
        Path(_cache_sha_path()).write_text(expected, encoding="ascii")
        return raw, "remote"

    def get_patched_html(self, force_refresh: bool = False) -> bytes:
        with self._lock:
            if self._cached_patched_bytes is not None and not force_refresh:
                return self._cached_patched_bytes
            try:
                raw, source = self._load_verified(force_refresh)
            except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
                if force_refresh:
                    # Keep the running page and let the host report the failed refresh.
                    raise
                if Path(LOCAL_ASSETS_HTML).is_file():
                    raw, source = Path(LOCAL_ASSETS_HTML).read_bytes(), "local-offline"
                else:
                    cache = Path(_cache_html_path())
                    if not cache.is_file() or cache.stat().st_size > MAX_HTML_BYTES:
                        raise
                    raw, source = cache.read_bytes(), "cache-offline"
                    if hashlib.sha256(raw).hexdigest() != Path(_cache_sha_path()).read_text().strip():
                        raise RuntimeError("Offline cache failed validation.")
            self._cached_source = source
            self._cached_patched_bytes = self._patch(raw)
            return self._cached_patched_bytes


def _build_wrapper_html(port: int, session: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<link rel="icon" type="image/svg+xml" href="{FAVICON_DATA_URI}">
<style>
  html, body {{ margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; background: #0b0f17; color: #e5e7eb; font-family: system-ui, sans-serif; }}
  iframe {{ width: 100%; height: 100%; border: 0; display: block; background: #0b0f17; }}
  .overlay {{ position: fixed; inset: 0; z-index: 20; background: rgba(11,15,23,0.96); display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 14px; }}
  .overlay.hidden {{ display: none; }}
  .spinner {{ width: 34px; height: 34px; border-radius: 50%; border: 3px solid #263449; border-top-color: #f97316; animation: spin 0.85s linear infinite; }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
</style>
</head>
<body>
  <iframe id="studio-frame" src="about:blank" allow="camera; clipboard-write"></iframe>
  <div id="boot-overlay" class="overlay">
    <img src="{FAVICON_DATA_URI}" width="44" height="44" style="border-radius:10px;" />
    <div class="spinner"></div>
    <div style="font-size:15px;font-weight:700;">KeyGen EU Studio • v{PLUGIN_VERSION}</div>
    <div id="boot-sub" style="font-size:12px;color:#94a3b8;">Loading 3D Key Studio...</div>
  </div>
<script>
  const frame = document.getElementById("studio-frame");
  const overlay = document.getElementById("boot-overlay");
  let loaded = false;
  let lastState = null;

  function postOrca(obj) {{
    try {{ if (window.orca && window.orca.postMessage) window.orca.postMessage(obj); }} catch (e) {{}}
  }}
  function pushToFrame(obj) {{
    try {{ if (frame.contentWindow) frame.contentWindow.postMessage(Object.assign({{ target: "keygen-studio-bridge" }}, obj), "*"); }} catch (e) {{}}
  }}
  function loadFrame() {{
    frame.src = "http://127.0.0.1:{port}/?session={session}&t=" + Date.now();
    setTimeout(() => {{
      if (!loaded) {{ loaded = true; overlay.classList.add("hidden"); }}
    }}, 2000);
  }}

  window.addEventListener("message", (ev) => {{
    const d = ev.data || {{}};
    if (ev.source !== frame.contentWindow || ev.origin !== "http://127.0.0.1:{port}") return;
    if (d.source !== "keygen-studio-bridge") return;
    if (d.event === "bridge_ready") {{
      loaded = true;
      overlay.classList.add("hidden");
      if (lastState) pushToFrame(Object.assign({{ command: "orca_state" }}, lastState));
      else postOrca({{ command: "ready" }});
    }} else if (d.event === "orca_cmd" && d.payload) {{
      postOrca(d.payload);
    }}
  }});

  if (window.orca && window.orca.onMessage) {{
    window.orca.onMessage((msg) => {{
      if (!msg) return;
      if (msg.command === "prepared") {{
        if (msg.ok) loadFrame();
      }} else if (msg.command === "refreshed") {{
        if (msg.ok) {{
          frame.src = "http://127.0.0.1:{port}/?session={session}&t=" + Date.now();
          setTimeout(() => pushToFrame({{ command: "orca_toast", text: "✓ Studio updated from Cloudflare Pages!", kind: "ok" }}), 600);
        }} else {{
          pushToFrame({{ command: "orca_toast", text: "Offline — kept local Studio copy.", kind: "err" }});
        }}
      }} else if (msg.command === "state") {{
        lastState = msg;
        pushToFrame(Object.assign({{ command: "orca_state" }}, msg));
      }} else if (msg.command === "status") {{
        pushToFrame({{ command: "orca_toast", text: msg.text || "", kind: msg.kind || "ok" }});
      }}
    }});
  }}
  postOrca({{ command: "ready" }});
  postOrca({{ command: "prepare" }});
  setTimeout(() => {{ if (!loaded) loadFrame(); }}, 1500);
</script>
</body>
</html>"""


CONFIG_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><style>
  body { font-family: system-ui, sans-serif; background: #1e222a; color: #e5e7eb; padding: 16px; font-size: 13px; }
  label { display: block; margin: 10px 0; }
  input[type=text] { width: 100%; box-sizing: border-box; padding: 6px 8px; background: #14171c; color: #fff; border: 1px solid #39465c; border-radius: 6px; margin-top: 4px; }
  button { margin-top: 14px; background: #ea580c; color: #fff; border: 0; border-radius: 6px; padding: 7px 14px; font-weight: 600; cursor: pointer; }
</style></head><body>
  <h3>KeyGen EU Studio — Settings</h3>
  <label><input type="checkbox" id="auto_load_into_plate"> Automatically load exported STLs onto the active OrcaSlicer build plate</label>
  <label><input type="checkbox" id="single_instance_handoff"> Deliver into running OrcaSlicer window (no second window)</label>
  <label>Cloudflare Pages URL (*.pages.dev):<input type="text" id="remote_url" placeholder="https://keygen-eu.pages.dev/"></label>
  <label>Output folder (blank = persistent plugin storage):<input type="text" id="output_dir" placeholder="Default: OrcaSlicer plugin_data generated/"></label>
  <button id="save">Save</button>
<script>
  function post(o){ if(window.orca && orca.postMessage) orca.postMessage(o); }
  if(window.orca && orca.onMessage){
    orca.onMessage(m => {
      if(m && m.command === "settings" && m.settings){
        document.getElementById("auto_load_into_plate").checked = !!m.settings.auto_load_into_plate;
        document.getElementById("single_instance_handoff").checked = !!m.settings.single_instance_handoff;
        document.getElementById("remote_url").value = m.settings.remote_url || "";
        document.getElementById("output_dir").value = m.settings.output_dir || "";
      }
    });
  }
  document.getElementById("save").addEventListener("click", () => {
    post({
      command: "save_settings",
      settings: {
        auto_load_into_plate: document.getElementById("auto_load_into_plate").checked,
        single_instance_handoff: document.getElementById("single_instance_handoff").checked,
        remote_url: document.getElementById("remote_url").value.trim(),
        output_dir: document.getElementById("output_dir").value.trim()
      }
    });
  });
  post({ command: "get_settings" });
</script>
</body></html>"""


if orca is not None and hasattr(orca, "pages") and hasattr(orca.pages, "PagesPluginCapabilityBase"):
    class KeyGenEUStudioPage(orca.pages.PagesPluginCapabilityBase):
        def __init__(self):
            super().__init__()
            self._lock = threading.Lock()
            self._cfg = {}  # Only overrides made during the current session.
            self._server = _LocalStudioServer(self)

        def get_name(self):
            return PLUGIN_TAG

        def get_icon(self):
            try:
                icon_path = os.path.join(_storage_root(), "keygen_eu_icon.svg")
                raw = FAVICON_SVG.encode("utf-8")
                if not os.path.isfile(icon_path) or Path(icon_path).read_bytes() != raw:
                    with open(icon_path, "wb") as f:
                        f.write(raw)
                return icon_path
            except Exception:
                return "topbar_store"

        def get_default_config(self):
            return dict(DEFAULT_CONFIG)

        def has_config_ui(self):
            return True

        def get_config_ui(self):
            return CONFIG_PAGE

        def current_config(self) -> dict:
            with self._lock:
                merged = dict(DEFAULT_CONFIG)
                try:
                    if hasattr(self, "get_config"):
                        host_cfg = self.get_config()
                        if isinstance(host_cfg, dict):
                            merged.update(host_cfg)
                except Exception:
                    pass
                merged.update(self._cfg)
                return merged

        def get_ui(self):
            port = self._server.ensure_started()
            return _build_wrapper_html(port, self._server.session)

        def _post(self, payload: dict) -> None:
            try:
                self.post_message(payload)
            except Exception:
                pass

        def _persist_cfg(self) -> None:
            try:
                if hasattr(self, "set_config"):
                    self.set_config(self.current_config())
            except Exception:
                pass

        def on_message(self, msg):
            msg = msg if isinstance(msg, dict) else {}
            cmd = msg.get("command")
            try:
                if cmd == "ready":
                    cfg = self.current_config()
                    self._post({
                        "command": "state",
                        "auto_load": bool(cfg.get("auto_load_into_plate", True)),
                    })
                elif cmd == "prepare":
                    def _do_prepare():
                        try:
                            self._server.get_patched_html(force_refresh=False)
                            self._post({"command": "prepared", "ok": True})
                        except Exception as exc:
                            self._post({"command": "prepared", "ok": False, "error": str(exc)})
                    threading.Thread(target=_do_prepare, name="KeyGenPrepare", daemon=True).start()
                elif cmd == "refresh":
                    def _do_refresh():
                        try:
                            self._server.get_patched_html(force_refresh=True)
                            self._post({"command": "refreshed", "ok": True})
                        except Exception as exc:
                            self._post({"command": "refreshed", "ok": False, "error": str(exc)})
                    threading.Thread(target=_do_refresh, name="KeyGenRefresh", daemon=True).start()
                elif cmd == "set_auto_load":
                    val = bool(msg.get("enabled", True))
                    with self._lock:
                        self._cfg["auto_load_into_plate"] = val
                    self._persist_cfg()
                    self._post({"command": "status", "text": f"Auto-Load {'ON' if val else 'OFF'}.", "kind": "ok"})
                elif cmd == "open_folder":
                    reveal_folder(_output_root(self.current_config()))
                    self._post({"command": "status", "text": "Opened output folder.", "kind": "ok"})
                elif cmd == "open_external":
                    url = str(msg.get("url") or "").strip()
                    if url in ALLOWED_EXTERNAL_URLS:
                        webbrowser.open(url, new=2)
                elif cmd == "get_settings":
                    self._post({"command": "settings", "settings": self.current_config()})
                elif cmd == "save_settings":
                    new_cfg = msg.get("settings") or {}
                    with self._lock:
                        for k in DEFAULT_CONFIG:
                            if k in new_cfg:
                                self._cfg[k] = new_cfg[k]
                    self._persist_cfg()
                    self._post({"command": "settings", "settings": self.current_config()})
                    self._post({"command": "status", "text": "Settings saved.", "kind": "ok"})
            except Exception as exc:
                self._post({"command": "status", "text": f"Error: {exc}", "kind": "err"})


    @orca.plugin
    class KeyGenEUStudioPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(KeyGenEUStudioPage)

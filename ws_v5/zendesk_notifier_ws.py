"""
Zendesk Notifier (WebSocket) — push notifications via Cloudflare Worker + Durable Object.

Receives ticket.open / ticket.pending from the worker (Zendesk status webhooks) to toast on OPEN
and drop SLA tracking on PENDING without extra API calls when possible. A per-ticket SLA scheduler
keeps reminder timing aligned without polling all tracked tickets.

Run: pythonw zendesk_notifier_ws.py (no console) or python zendesk_notifier_ws.py
PyInstaller: pyinstaller --windowed --onefile --icon=icon.ico zendesk_notifier_ws.py
"""

from __future__ import annotations

from datetime import datetime, timezone
import heapq
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser
import xml.sax.saxutils as saxutils
from tkinter import simpledialog
from typing import Any, Callable, List, Optional

import requests
import tkinter as tk
import tkinter.ttk as ttk
import winreg
from PIL import Image
from pystray import MenuItem as item
import pystray
from winsdk.windows.data.xml.dom import XmlDocument
from winsdk.windows.ui.notifications import ToastNotification, ToastNotificationManager

try:
    import websocket
except ImportError as e:
    exe = sys.executable
    print(
        "Could not import the `websocket` module (from PyPI package `websocket-client`).\n"
        f"  Python: {exe}\n"
        f"  Error: {e}\n"
        "Install for *this* interpreter:\n"
        f'  CMD:        "{exe}" -m pip install websocket-client\n'
        f'  PowerShell: & "{exe}" -m pip install websocket-client',
        file=sys.stderr,
    )
    sys.exit(1)

# ----- App identity (same protocol / branding as classic notifier; separate AppData) -----
APP_NAME = "Zendesk Notifier"
APP_ID = "com.mycompany.zendesknotifier"
APP_VERSION = "2.0.0-ws"
TOAST_ACTIVATOR_CLSID = "aeae5e3a-93c1-48e1-8ab7-845fcbef104c"
TOAST_ACTIVATOR_EXE_NAME = "ZendeskToastActivator.exe"
TOAST_ACTIVATOR_LAUNCH_ARG = "-ToastActivated"
# Toast group per ticket — used with ToastNotificationHistory.remove_group to dismiss banners / action center.
TOAST_GROUP_PREFIX = "zd-ws-ticket-"

APP_DATA_DIR = os.path.join(os.getenv("APPDATA", "."), f"{APP_NAME} WebSocket")
os.makedirs(APP_DATA_DIR, exist_ok=True)
LOG_FILE_PATH = os.path.join(APP_DATA_DIR, "notifier_ws.log")
CONFIG_FILE_PATH = os.path.join(APP_DATA_DIR, "config.json")
PENDING_IGNORE_FILE = os.path.join(APP_DATA_DIR, "pending_ignore.json")
USERS_CACHE_FILE = os.path.join(APP_DATA_DIR, "users_cache.json")

DEFAULT_WS_URL = "wss://zendesk-notifier-hub.oleg-velikanov.workers.dev/ws"
NOTIFICATION_DURATION = "long"
DEFAULT_SLA_INTERVAL_SECONDS = 180  # same as former 3-minute default
SLA_EXPIRY_SECONDS = 900  # 15 minutes — after this, reminders keep the same interval but title stays "EXPIRED SLA"
SLA_FOCUS_SUPPRESS_RETRY_SECONDS = 30  # focused ticket tabs retry soon without consuming the SLA interval
SLA_FIRST_REMINDER_REFRESH = False  # re-fetch enrichment from Worker on the first SLA reminder
DEV_MODE_UNLOCK_TOGGLE_COUNT = 7
DEV_MODE_UNLOCK_WINDOW_SECONDS = 30
MIN_SLA_INTERVAL_SECONDS = 1

ZENDESK_SUBDOMAIN_DEFAULT = "teltel"  # used only for open_ticket_in_chrome URL

logger = logging.getLogger("zendesk_ws")

# Flip to True for step-by-step debug logs (urllib3/requests stay at INFO when False).
VERBOSE_LOGGING = False


def _v(msg: str, *args: Any) -> None:
    """Verbose log — guarded by VERBOSE_LOGGING so every call can be silenced centrally."""
    if VERBOSE_LOGGING:
        logger.debug(msg, *args)


FOCUS_MATCH_LEN = 37


def _toasts_suppressed() -> bool:
    return notifications_paused


def _focused_ticket_subject() -> str | None:
    """Read the foreground window title; return the subject snippet if a Zendesk ticket tab is focused."""
    import ctypes
    u32 = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(512)
    hwnd = u32.GetForegroundWindow()
    length = u32.GetWindowTextW(hwnd, buf, 512)
    title = buf.value if length > 0 else ""
    TICKET_PREFIX = "Ticket: "
    if not title.startswith(TICKET_PREFIX):
        return None
    raw = title[len(TICKET_PREFIX):]
    cut = len(raw)
    for d in (" \u2014 ", " \u2013 ", " - "):
        idx = raw.find(d)
        if 0 <= idx < cut:
            cut = idx
    subj = raw[:cut]
    if subj.endswith("..."):
        subj = subj[:-3]
    elif subj.endswith("\u2026"):
        subj = subj[:-1]
    return subj[:FOCUS_MATCH_LEN] or None


def _is_focus_suppressed(subject: str | None) -> bool:
    if not subject:
        return False
    snippet = _focused_ticket_subject()
    if snippet is None:
        return False
    matched = subject[:len(snippet)] == snippet
    if matched:
        _v("_is_focus_suppressed: match — tab=%r vs subject=%r", snippet, subject[:len(snippet)])
    return matched

# ----- Runtime globals -----
config: dict[str, Any] = {}
selected_users: list[dict[str, Any]] = []
ALL_USERS: list[dict[str, Any]] = []
notifications_paused = False
auto_start_enabled = False
ws_connected = False
ws_connecting = False
enable_sla_reminders = True
sla_interval_seconds = DEFAULT_SLA_INTERVAL_SECONDS
dev_mode_enabled = False
disable_enrichment = False
show_ignore_button = False
show_pending_button = True
show_onhold_button = True

# Reuse TCP connections across Zendesk API calls.
_session = requests.Session()

if sys.platform == "win32":
    subprocess.SW_HIDE = 0
    subprocess.STARTF_USESHOWWINDOW = 0x00000001
    if not hasattr(subprocess, "CREATE_NO_WINDOW"):
        subprocess.CREATE_NO_WINDOW = 0x08000000


def win_gui_python_executable() -> str:
    """Use pythonw.exe for URL-handler and Run-key launches so Windows does not allocate a console."""
    if getattr(sys, "frozen", False):
        return sys.executable
    if sys.platform != "win32":
        return sys.executable
    exe = sys.executable
    low = exe.lower()
    if low.endswith("python.exe"):
        cand = exe[: -len("python.exe")] + "pythonw.exe"
        if os.path.isfile(cand):
            return cand
    return exe


def detach_or_hide_win_console() -> None:
    """Drop or hide the console when launched via python.exe (protocol handler, shortcuts)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        cw = k32.GetConsoleWindow()
        if not cw:
            return
        if not k32.FreeConsole():
            u32.ShowWindow(cw, 0)
    except Exception:
        pass


def protocol_handler_open_command() -> str:
    """Exact shell\\open\\command string written to HKCU for zendeskticket://."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" "%1"'
    py = win_gui_python_executable()
    return f'"{py}" "{os.path.abspath(__file__)}" "%1"'


def _verbose_log_path() -> str:
    """Return a timestamped log file path for verbose/debug sessions."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(APP_DATA_DIR, f"notifier_ws_{ts}.log")


def setup_logging() -> None:
    root = logging.getLogger()
    file_level = logging.DEBUG if VERBOSE_LOGGING else logging.INFO
    log_path = _verbose_log_path() if VERBOSE_LOGGING else LOG_FILE_PATH
    root.setLevel(file_level)
    root.handlers.clear()
    fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    fh.setLevel(file_level)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    root.addHandler(fh)
    if sys.stdout and hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        root.addHandler(ch)
    logger.info("=== %s v%s logging started → %s ===", APP_NAME, APP_VERSION, log_path)


def _apply_verbose_logging(enabled: bool) -> None:
    global VERBOSE_LOGGING
    VERBOSE_LOGGING = bool(enabled)
    new_level = logging.DEBUG if VERBOSE_LOGGING else logging.INFO
    new_path = _verbose_log_path() if VERBOSE_LOGGING else LOG_FILE_PATH
    root = logging.getLogger()
    root.setLevel(new_level)
    for h in list(root.handlers):
        if isinstance(h, logging.FileHandler):
            h.close()
            root.removeHandler(h)
    fh = logging.FileHandler(new_path, mode="a", encoding="utf-8")
    fh.setLevel(new_level)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    root.addHandler(fh)
    logger.info("Enable logging %s → %s", "ON" if VERBOSE_LOGGING else "OFF", new_path)


def resource_path(relative_path: str) -> str:
    if getattr(sys, "_MEIPASS", None):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    for p in (
        os.path.join(base, relative_path),
        os.path.join(base, "resources", relative_path),
        os.path.join(base, "..", relative_path),
    ):
        if os.path.exists(p):
            return p
    return os.path.join(base, relative_path)


def toast_activator_executable_path() -> str | None:
    """Best-effort lookup for the native toast activator helper."""
    candidates: list[str] = []
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(sys.executable), TOAST_ACTIVATOR_EXE_NAME))
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates.extend([
            os.path.join(here, TOAST_ACTIVATOR_EXE_NAME),
            os.path.join(here, "dist", TOAST_ACTIVATOR_EXE_NAME),
            os.path.join(here, "toast_activator", "publish", TOAST_ACTIVATOR_EXE_NAME),
            os.path.join(
                here,
                "toast_activator",
                "bin",
                "Release",
                "net8.0-windows10.0.17763.0",
                "win-x64",
                "publish",
                TOAST_ACTIVATOR_EXE_NAME,
            ),
            os.path.join(
                here,
                "toast_activator",
                "bin",
                "Release",
                "net8.0-windows10.0.17763.0",
                TOAST_ACTIVATOR_EXE_NAME,
            ),
        ])
    seen: set[str] = set()
    for path in candidates:
        norm = os.path.normcase(os.path.normpath(path))
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(path):
            return path
    return None


def _ensure_toast_activator_registration() -> bool:
    helper_path = toast_activator_executable_path()
    if not helper_path:
        logger.warning("Toast activator helper not found — inline comment input unavailable")
        return False
    clsid_braced = "{" + TOAST_ACTIVATOR_CLSID + "}"
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\CLSID\\{clsid_braced}") as key:
            winreg.SetValue(key, "", winreg.REG_SZ, "Zendesk Toast Activator")
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            f"Software\\Classes\\CLSID\\{clsid_braced}\\LocalServer32",
        ) as key:
            winreg.SetValue(key, "", winreg.REG_SZ, f'"{helper_path}" {TOAST_ACTIVATOR_LAUNCH_ARG}')
        return True
    except Exception as e:
        logger.error("_ensure_toast_activator_registration: %s", e)
        return False


def default_config() -> dict[str, Any]:
    return {
        "ws_url": DEFAULT_WS_URL,
        "zendesk_subdomain": ZENDESK_SUBDOMAIN_DEFAULT,
        "selected_user_ids": [],
        "auto_start": False,
        "dev_mode_enabled": False,
        "dev_logging_enabled": False,
        "notifications_paused": False,
        "enable_sla_reminders": True,
        "sla_interval_seconds": DEFAULT_SLA_INTERVAL_SECONDS,
        "disable_enrichment": False,
        "show_ignore_button": False,
        "show_pending_button": True,
        "show_onhold_button": True,
    }


def normalize_assignee_id_list(raw: Any) -> list[int]:
    out: list[int] = []
    if not isinstance(raw, list):
        return out
    for x in raw:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def configured_assignee_ids() -> list[int]:
    return normalize_assignee_id_list(config.get("selected_user_ids"))


def _coerce_sla_interval_seconds(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SLA_INTERVAL_SECONDS
    return max(MIN_SLA_INTERVAL_SECONDS, value)


def preload_startup_runtime_flags() -> None:
    """Read only the startup flags needed before full config/logging setup."""
    global VERBOSE_LOGGING
    VERBOSE_LOGGING = False
    if not os.path.isfile(CONFIG_FILE_PATH):
        return
    try:
        with open(CONFIG_FILE_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            return
        dev_enabled = bool(loaded.get("dev_mode_enabled", False))
        VERBOSE_LOGGING = dev_enabled and bool(loaded.get("dev_logging_enabled", False))
    except Exception:
        VERBOSE_LOGGING = False


def hydrate_selected_users() -> None:
    """Rebuild selected_users from config + ALL_USERS (stubs only if id is missing from directory)."""
    global selected_users
    ids = normalize_assignee_id_list(config.get("selected_user_ids"))
    config["selected_user_ids"] = ids
    selected_users = []
    for uid in ids:
        found: dict[str, Any] | None = None
        for u in ALL_USERS:
            try:
                if int(u["id"]) == uid:
                    found = u
                    break
            except (TypeError, ValueError):
                continue
        if found is not None:
            selected_users.append(found)
        else:
            selected_users.append({"id": uid, "name": f"User {uid}", "email": ""})


def load_config() -> None:
    global config, selected_users, auto_start_enabled, notifications_paused, enable_sla_reminders
    global VERBOSE_LOGGING, dev_mode_enabled
    global sla_interval_seconds, disable_enrichment, show_ignore_button, show_pending_button, show_onhold_button
    _v("load_config: reading %s", CONFIG_FILE_PATH)
    config = default_config()
    disk: dict[str, Any] | None = None
    if os.path.isfile(CONFIG_FILE_PATH):
        try:
            with open(CONFIG_FILE_PATH, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                disk = loaded
                config.update(loaded)
                _v("load_config: merged %d key(s) from disk", len(loaded))
        except Exception as e:
            logger.error("load_config: %s", e)
    else:
        _v("load_config: no config file on disk, using defaults")
    if not str(config.get("zendesk_subdomain") or "").strip():
        config["zendesk_subdomain"] = ZENDESK_SUBDOMAIN_DEFAULT
    auto_start_enabled = bool(config.get("auto_start", False))
    dev_mode_enabled = bool(config.get("dev_mode_enabled", False))
    VERBOSE_LOGGING = dev_mode_enabled and bool(config.get("dev_logging_enabled", False))
    notifications_paused = bool(config.get("notifications_paused", False))
    enable_sla_reminders = bool(config.get("enable_sla_reminders", True))
    sla_interval_seconds = (
        _coerce_sla_interval_seconds(config.get("sla_interval_seconds", DEFAULT_SLA_INTERVAL_SECONDS))
        if dev_mode_enabled else DEFAULT_SLA_INTERVAL_SECONDS
    )
    config.pop("sla_interval_minutes", None)
    disable_enrichment = False  # enrichment now handled by Worker; option soft-deleted
    show_ignore_button = False  # toast Ignore action soft-deleted; tray toggle removed
    show_pending_button = True  # toast status actions are now always visible
    show_onhold_button = True
    config.pop("zendesk_focus_pause", None)
    config.pop("startup_user_prompt_done", None)
    config["dev_mode_enabled"] = dev_mode_enabled
    config["dev_logging_enabled"] = VERBOSE_LOGGING if dev_mode_enabled else False
    config["sla_interval_seconds"] = sla_interval_seconds
    config["show_pending_button"] = True
    config["show_onhold_button"] = True
    hydrate_selected_users()
    _v("load_config: done — paused=%s, sla=%s, dev=%s, sla_sec=%d, selected_users=%d",
       notifications_paused, enable_sla_reminders, dev_mode_enabled, sla_interval_seconds, len(selected_users))


def save_config() -> None:
    global config
    try:
        config["selected_user_ids"] = normalize_assignee_id_list([u["id"] for u in selected_users])
        config["auto_start"] = auto_start_enabled
        config["dev_mode_enabled"] = dev_mode_enabled
        config["dev_logging_enabled"] = VERBOSE_LOGGING if dev_mode_enabled else False
        config["notifications_paused"] = notifications_paused
        config["enable_sla_reminders"] = enable_sla_reminders
        config["sla_interval_seconds"] = sla_interval_seconds if dev_mode_enabled else DEFAULT_SLA_INTERVAL_SECONDS
        config.pop("sla_interval_minutes", None)
        config["disable_enrichment"] = disable_enrichment
        config["show_ignore_button"] = show_ignore_button
        config["show_pending_button"] = True
        config["show_onhold_button"] = True
        config.pop("zendesk_focus_pause", None)
        with open(CONFIG_FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except Exception as e:
        logger.error("save_config: %s", e)


def get_zendesk_subdomain() -> str:
    return (config.get("zendesk_subdomain") or "").strip() or ZENDESK_SUBDOMAIN_DEFAULT


def _worker_base_url() -> str:
    """Derive ``https://…workers.dev`` from the ``wss://…workers.dev/ws`` config."""
    ws = (config.get("ws_url") or DEFAULT_WS_URL).strip()
    base = ws.replace("wss://", "https://").replace("ws://", "http://")
    if base.endswith("/ws"):
        base = base[:-3]
    return base


def run_hidden_subprocess(cmd: list[str]) -> subprocess.Popen:
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return subprocess.Popen(
        cmd,
        startupinfo=startupinfo,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def open_ticket_in_chrome(ticket_id: int | str) -> bool:
    sub = get_zendesk_subdomain()
    url = f"https://{sub}.zendesk.com/agent/tickets/{ticket_id}"
    logger.info("Open ticket: %s", url)
    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for cp in chrome_paths:
        if cp and os.path.isfile(cp):
            try:
                run_hidden_subprocess([cp, url])
                return True
            except Exception as e:
                logger.error("Chrome launch: %s", e)
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            webbrowser.open(url)
        return True
    except Exception as e:
        logger.error("Open URL: %s", e)
        return False


def register_protocol_handler() -> bool:
    try:
        command = protocol_handler_open_command()
        protocol_name = "zendeskticket"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\{protocol_name}") as key:
            winreg.SetValue(key, "", winreg.REG_SZ, "URL:Zendesk Ticket Protocol")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
            with winreg.CreateKey(key, "DefaultIcon") as icon_key:
                winreg.SetValue(
                    icon_key,
                    "",
                    winreg.REG_SZ,
                    f"{sys.executable},0" if getattr(sys, "frozen", False) else "",
                )
            with winreg.CreateKey(key, "shell\\open\\command") as cmd_key:
                winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)
        logger.info("Registered protocol %s", protocol_name)
        return True
    except Exception as e:
        logger.error("register_protocol_handler: %s", e)
        return False


def ensure_protocol_handler() -> bool:
    protocol_name = "zendeskticket"
    expected = protocol_handler_open_command()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            f"Software\\Classes\\{protocol_name}\\shell\\open\\command",
        ) as key:
            current = winreg.QueryValue(key, "")
    except OSError:
        return register_protocol_handler()
    if "launcher" in current.lower():
        return register_protocol_handler()
    cur_n = "".join(current.strip().lower().split())
    exp_n = "".join(expected.strip().lower().split())
    if cur_n != exp_n:
        return register_protocol_handler()
    return True


def handle_protocol_url(url: str) -> bool:
    logger.info("handle_protocol_url: %s", url)
    try:
        parsed = urlsplit(url)
        if parsed.scheme:
            path = (parsed.netloc + parsed.path).strip("/").strip()
            qs = parse_qs(parsed.query)
        else:
            path = url.strip("/").strip()
            qs = {}
        comment = (qs.get("comment", [""])[0] or "").strip() or None
        _v("handle_protocol_url: parsed path=%r comment_present=%s", path, bool(comment))
        if path.startswith("ignore/"):
            tid = path.replace("ignore/", "")
            _v("handle_protocol_url: ignore action for ticket %s", tid)
            write_pending_ignore(tid)
            return True
        if path.startswith("pending/"):
            raw_id = path.replace("pending/", "", 1).strip("/").strip()
            _v("handle_protocol_url: set-pending action for ticket %s", raw_id)
            try:
                return set_ticket_status_pending(int(raw_id), comment=comment)
            except ValueError:
                logger.error("handle_protocol_url: bad pending ticket id %r", path)
                return False
        if path.startswith("onhold/"):
            raw_id = path.replace("onhold/", "", 1).strip("/").strip()
            _v("handle_protocol_url: set-onhold action for ticket %s", raw_id)
            try:
                return set_ticket_status_hold(int(raw_id), comment=comment)
            except ValueError:
                logger.error("handle_protocol_url: bad onhold ticket id %r", path)
                return False
        ticket_id = path
        return open_ticket_in_chrome(ticket_id)
    except Exception as e:
        logger.error("handle_protocol_url: %s", e)
        return False


def setup_app_identity() -> None:
    _v("setup_app_identity: APP_ID=%s", APP_ID)
    icon_path = None
    for name in ("icon.ico", "icon.png", "resources/icon.ico", "resources/icon.png"):
        p = resource_path(name)
        if os.path.isfile(p):
            icon_path = p
            break
    if not icon_path and getattr(sys, "frozen", False):
        icon_path = sys.executable
    activator_ready = _ensure_toast_activator_registration()
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\AppUserModelId\\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            if icon_path:
                winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
                winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)
            if activator_ready:
                winreg.SetValueEx(key, "CustomActivator", 0, winreg.REG_SZ, "{" + TOAST_ACTIVATOR_CLSID + "}")
    except Exception as e:
        logger.error("setup_app_identity: %s", e)

    _ensure_start_menu_shortcut(icon_path)


def _ensure_start_menu_shortcut(icon_path: str | None) -> None:
    """Create or refresh the Start Menu .lnk with AUMID and toast activator CLSID."""
    try:
        start_menu = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs")
        if not os.path.isdir(start_menu):
            return
        lnk = os.path.join(start_menu, f"{APP_NAME} WS.lnk")

        exe_path = sys.executable if getattr(sys, "frozen", False) else win_gui_python_executable()
        icon_loc = f"{icon_path},0" if icon_path else f"{exe_path},0"
        args = "" if getattr(sys, "frozen", False) else f'"{os.path.abspath(__file__)}"'

        # Step 1 — create/update the .lnk
        # Step 2 — stamp AppUserModelId and ToastActivatorCLSID via IPropertyStore.
        ps_script = rf"""
$lnk = "{lnk}"
$aumid = "{APP_ID}"
$activator = "{TOAST_ACTIVATOR_CLSID}"

# --- create shortcut ---
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = "{exe_path}"
$s.Arguments = '{args}'
$s.IconLocation = "{icon_loc}"
$s.Description = "{APP_NAME}"
$s.Save()

# --- stamp AUMID + ToastActivatorCLSID via COM IPropertyStore ---
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
public class LnkProps {{
    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {{
        int GetCount(out uint c);
        int GetAt(uint i, out PROPERTYKEY k);
        int GetValue(ref PROPERTYKEY k, out PROPVARIANT v);
        int SetValue(ref PROPERTYKEY k, ref PROPVARIANT v);
        int Commit();
    }}
    [StructLayout(LayoutKind.Sequential, Pack=4)]
    public struct PROPERTYKEY {{ public Guid fmtid; public uint pid; }}
    [StructLayout(LayoutKind.Sequential)]
    public struct PROPVARIANT {{
        ushort vt; ushort r1,r2,r3;
        IntPtr p; int p2;
        public PROPVARIANT(string value) {{
            vt = (ushort)VarEnum.VT_LPWSTR;
            p = Marshal.StringToCoTaskMemUni(value);
            p2 = 0; r1 = 0; r2 = 0; r3 = 0;
        }}
        public PROPVARIANT(Guid value) {{
            vt = (ushort)VarEnum.VT_CLSID;
            byte[] guid = value.ToByteArray();
            p = Marshal.AllocCoTaskMem(guid.Length);
            Marshal.Copy(guid, 0, p, guid.Length);
            p2 = 0; r1 = 0; r2 = 0; r3 = 0;
        }}
    }}
    [DllImport("ole32.dll")] static extern int PropVariantClear(ref PROPVARIANT v);
    public static void Set(string path, string id, string activator) {{
        Type t = Type.GetTypeFromCLSID(new Guid("00021401-0000-0000-C000-000000000046"));
        object o = Activator.CreateInstance(t);
        ((IPersistFile)o).Load(path, 0);
        IPropertyStore ps = (IPropertyStore)o;
        PROPERTYKEY pkAumid; pkAumid.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); pkAumid.pid = 5;
        PROPERTYKEY pkActivator; pkActivator.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); pkActivator.pid = 26;
        PROPVARIANT pvAumid = new PROPVARIANT(id);
        PROPVARIANT pvActivator = new PROPVARIANT(new Guid(activator));
        ps.SetValue(ref pkAumid, ref pvAumid);
        ps.SetValue(ref pkActivator, ref pvActivator);
        ps.Commit();
        PropVariantClear(ref pvAumid);
        PropVariantClear(ref pvActivator);
        ((IPersistFile)o).Save(path, true);
    }}
}}
"@
[LnkProps]::Set($lnk, $aumid, $activator)
"""
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True, text=True,
            startupinfo=startupinfo,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0:
            logger.info("Created Start Menu shortcut with toast activation: %s", lnk)
        else:
            logger.error("Shortcut creation failed (rc=%d): %s", result.returncode, result.stderr.strip())
    except Exception as e:
        logger.error("_ensure_start_menu_shortcut: %s", e)


class TicketTracker:
    ignored_tickets: set[int] = set()
    ignored_tickets_file = os.path.join(APP_DATA_DIR, "ignored_tickets.json")

    @classmethod
    def load_ignored_tickets(cls) -> None:
        try:
            if not os.path.isfile(cls.ignored_tickets_file):
                cls.ignored_tickets = set()
                return
            with open(cls.ignored_tickets_file, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                cls.ignored_tickets = set()
                return
            cls.ignored_tickets = {int(x) for x in data}
        except Exception as e:
            logger.error("load_ignored: %s", e)
            cls.ignored_tickets = set()

    @classmethod
    def save_ignored_tickets(cls) -> None:
        try:
            with open(cls.ignored_tickets_file, "w", encoding="utf-8") as f:
                json.dump([str(x) for x in cls.ignored_tickets], f)
        except Exception as e:
            logger.error("save_ignored: %s", e)


def ticket_left_open_cleanup(ticket_id: int) -> None:
    """Drop ignore once the ticket is not OPEN so a later reopen can toast / SLA again."""
    TicketTracker.load_ignored_tickets()
    if ticket_id not in TicketTracker.ignored_tickets:
        return
    TicketTracker.ignored_tickets.discard(ticket_id)
    TicketTracker.save_ignored_tickets()


sla_lock = threading.Lock()


def _tracker_last_reminder_elapsed_sec(tracker: dict[str, Any]) -> int:
    """Elapsed seconds since open at last SLA toast (migrates legacy last_reminder_min)."""
    if "last_reminder_sec" in tracker:
        try:
            return int(tracker.get("last_reminder_sec") or 0)
        except (TypeError, ValueError):
            return 0
    try:
        return int(tracker.get("last_reminder_min", 0)) * 60
    except (TypeError, ValueError):
        return 0


def _tracker_logical_elapsed_sec(tracker: dict[str, Any]) -> int:
    """Logical SLA elapsed time used for reminder labels/expiry."""
    if "logical_elapsed_sec" in tracker:
        try:
            return int(tracker.get("logical_elapsed_sec") or 0)
        except (TypeError, ValueError):
            return 0
    return _tracker_last_reminder_elapsed_sec(tracker)


def _sla_logical_step_seconds() -> int:
    """Each reminder still counts as a full normal SLA step even in fast dev mode."""
    return DEFAULT_SLA_INTERVAL_SECONDS


def _tracker_open_time(tracker: dict[str, Any]) -> float:
    try:
        return float(tracker.get("open_time") or time.time())
    except (TypeError, ValueError):
        return time.time()


def _tracker_next_reminder_at(tracker: dict[str, Any]) -> float:
    return _tracker_open_time(tracker) + _tracker_last_reminder_elapsed_sec(tracker) + sla_interval_seconds


class SlaOpenTracker:
    """Tracks open tickets for SLA repeat toasts (same idea as zendesk_notifier.TicketTracker)."""

    def __init__(self) -> None:
        self.state_file = os.path.join(APP_DATA_DIR, "ticket_state.json")
        self.tickets: dict[int, dict[str, Any]] = {}
        self.load_state()

    def load_state(self) -> None:
        try:
            if os.path.isfile(self.state_file):
                with open(self.state_file, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.tickets = {int(k): v for k, v in data.items()}
                    logger.info("Loaded SLA state for %d ticket(s)", len(self.tickets))
        except Exception as e:
            logger.error("load SLA state: %s", e)
            self.tickets = {}

    def save_state(self) -> None:
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in self.tickets.items()}, f)
        except Exception as e:
            logger.error("save SLA state: %s", e)


sla_tracker = SlaOpenTracker()


class SlaReminderScheduler:
    """Maintains one logical next-fire time per tracked ticket."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._queue: list[tuple[float, int, int]] = []
        self._versions: dict[int, int] = {}

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def schedule_ticket(self, ticket_id: int, next_fire_at: float | None = None) -> None:
        tracker_snapshot: dict[str, Any] | None = None
        if next_fire_at is None:
            with sla_lock:
                tracker = sla_tracker.tickets.get(ticket_id)
                if tracker is not None:
                    tracker_snapshot = dict(tracker)
            if tracker_snapshot is None:
                self.cancel_ticket(ticket_id)
                return
            next_fire_at = _tracker_next_reminder_at(tracker_snapshot)

        with self._cond:
            version = self._versions.get(ticket_id, 0) + 1
            self._versions[ticket_id] = version
            heapq.heappush(self._queue, (float(next_fire_at), version, ticket_id))
            self._cond.notify_all()

    def cancel_ticket(self, ticket_id: int) -> None:
        with self._cond:
            self._versions.pop(ticket_id, None)
            self._cond.notify_all()

    def rebuild_from_tracker(self) -> None:
        with sla_lock:
            snapshot = {tid: dict(entry) for tid, entry in sla_tracker.tickets.items()}

        with self._cond:
            self._queue.clear()
            self._versions.clear()
            for ticket_id, tracker in snapshot.items():
                version = 1
                self._versions[ticket_id] = version
                heapq.heappush(self._queue, (_tracker_next_reminder_at(tracker), version, ticket_id))
            self._cond.notify_all()

    def wait_for_due_ticket(self, stop: threading.Event) -> int | None:
        while not stop.is_set():
            with self._cond:
                if notifications_paused or not enable_sla_reminders:
                    self._cond.wait()
                    continue

                while self._queue:
                    next_fire_at, version, ticket_id = self._queue[0]
                    if self._versions.get(ticket_id) != version:
                        heapq.heappop(self._queue)
                        continue

                    delay = next_fire_at - time.time()
                    if delay > 0:
                        self._cond.wait(timeout=delay)
                        break

                    heapq.heappop(self._queue)
                    if self._versions.get(ticket_id) != version:
                        break
                    return ticket_id
                else:
                    self._cond.wait()
        return None


sla_scheduler = SlaReminderScheduler()


def _restart_all_sla_timers_from_now() -> None:
    """Restart every tracked SLA countdown from now using the current interval."""
    current_time = time.time()
    dirty = False
    with sla_lock:
        for tracker in sla_tracker.tickets.values():
            tracker["last_reminder_sec"] = max(0, int(current_time - _tracker_open_time(tracker)))
            tracker["logical_elapsed_sec"] = 0
            tracker.pop("last_reminder_min", None)
            tracker.pop("expired", None)
            dirty = True
        if dirty:
            sla_tracker.save_state()
    sla_scheduler.rebuild_from_tracker()
    sla_scheduler.wake()


_startup_open_scan_lock = threading.Lock()
_startup_open_scan_completed = False
_startup_open_scan_in_progress = False


def _scan_open_tickets_for_assignees(assignee_ids: list[int], scan_label: str) -> bool:
    """Call Worker /scan for the supplied assignee ids and seed toast/SLA state."""
    if not assignee_ids:
        logger.info("%s: no assignee ids configured — skipping", scan_label)
        return False

    base = _worker_base_url()
    ids_param = ",".join(str(a) for a in assignee_ids)
    scan_url = f"{base}/scan?assignee_ids={ids_param}"
    logger.info("%s: calling %s", scan_label, scan_url)

    TicketTracker.load_ignored_tickets()
    check_and_process_pending_ignores()

    try:
        r = _session.get(scan_url, timeout=120)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.error("%s: Worker /scan request failed: %s", scan_label, e)
        return False

    tickets_list = data.get("tickets") or []
    logger.info("%s: Worker returned %d ticket(s)", scan_label, len(tickets_list))

    toasts_shown = 0
    for t in tickets_list:
        try:
            tid = int(str(t.get("ticket_id")))
        except (TypeError, ValueError):
            continue
        if tid in TicketTracker.ignored_tickets:
            _v("%s: ticket #%s ignored — skip", scan_label, tid)
            continue
        if notifications_paused:
            _v("%s: ticket #%s — paused, skip", scan_label, tid)
            continue

        subject = str(t.get("subject") or "(No Subject)")
        t_assignee = t.get("assignee_id")
        t_requester = t.get("requester_id")
        assignee_name = assignee_display_name(t_assignee)

        elapsed_sec = 0
        updated_at_str = t.get("updated_at") or ""
        if updated_at_str:
            try:
                updated_dt = datetime.fromisoformat(updated_at_str.replace("Z", "+00:00"))
                elapsed_sec = max(0, int((datetime.now(timezone.utc) - updated_dt).total_seconds()))
            except (ValueError, TypeError):
                pass

        expired = elapsed_sec >= SLA_EXPIRY_SECONDS
        if expired:
            title = f"EXPIRED SLA: {subject}"
            toast_type = "sla"
        elif elapsed_sec >= sla_interval_seconds:
            intervals_passed = elapsed_sec // sla_interval_seconds
            display_min = max(1, round((intervals_passed * sla_interval_seconds) / 60))
            title = f"SLA REMINDER - {display_min} MIN: {subject}"
            toast_type = "sla"
        else:
            title = f"New Zendesk Ticket: {subject}"
            toast_type = "new"

        requester_email = t.get("requester_email") or ""
        requester_name = t.get("requester_name") or ""
        ws_body = t.get("latest_comment_body") or ""
        ws_channel = t.get("latest_comment_channel") or ""

        if t_requester is not None:
            try:
                rid = int(t_requester)
                if requester_email:
                    _requester_email_cache[rid] = requester_email
                if requester_name:
                    _requester_name_cache[rid] = requester_name
            except (TypeError, ValueError):
                pass

        latest_msg = _process_comment_body(ws_body, ws_channel, t_requester) if ws_body else ""
        _v("%s: ticket #%s _process_comment_body(ch=%s) → len=%d",
           scan_label, tid, ws_channel, len(latest_msg))
        latest_msg = _strip_internal_id_lines(latest_msg, (requester_email, requester_name))
        snippet = (latest_msg[:120] + "…") if len(latest_msg) > 120 else latest_msg
        _v("%s: ticket #%s final snippet=%r", scan_label, tid, snippet)

        open_time = time.time() - elapsed_sec
        entry: dict[str, Any] = {
            "open_time": open_time,
            "last_reminder_sec": elapsed_sec if elapsed_sec >= sla_interval_seconds else 0,
            "logical_elapsed_sec": elapsed_sec,
            "subject": subject,
            "assignee_id": t_assignee,
            "assigned_name": assignee_name,
            "requester_id": t_requester,
            "requester_email": requester_email,
            "requester_name": requester_name,
            "latest_msg_snippet": snippet,
        }
        with sla_lock:
            sla_tracker.tickets[tid] = entry

        if _is_focus_suppressed(subject):
            logger.info("%s: ticket #%s SUPPRESSED (focused ticket tab)", scan_label, tid)
            continue

        contact = _format_contact_line(requester_email, t_requester, requester_name)
        lines = [f"Assigned to: {assignee_name}"]
        if contact:
            lines.append(contact)
        if snippet:
            lines.append(f"Latest Message: {snippet}")
        create_toast_notification(tid, title, "\n".join(lines), toast_type)
        toasts_shown += 1
        time.sleep(0.3)

    with sla_lock:
        sla_tracker.save_state()
        scanned_ids = sorted(sla_tracker.tickets.keys())
    sla_scheduler.rebuild_from_tracker()
    logger.info("%s done: %d ticket(s) from Worker, %d toast(s) shown, tracked ids=%s",
                scan_label, len(tickets_list), toasts_shown, scanned_ids)
    return True


def run_startup_open_ticket_scan_once() -> None:
    """One-shot after launch: call Worker /scan endpoint, toast + SLA for every open ticket."""
    global _startup_open_scan_completed, _startup_open_scan_in_progress
    load_config()
    aids = configured_assignee_ids()
    if not aids:
        logger.info("Startup scan: no assignee ids configured — skipping")
        return
    with _startup_open_scan_lock:
        if _startup_open_scan_completed:
            return
        if _startup_open_scan_in_progress:
            _v("Startup scan: already in progress — skip duplicate request")
            return
        _startup_open_scan_in_progress = True

    success = False
    try:
        success = _scan_open_tickets_for_assignees(aids, "Startup scan")
    finally:
        with _startup_open_scan_lock:
            _startup_open_scan_in_progress = False
            if success:
                _startup_open_scan_completed = True


def _set_ticket_status_via_worker(ticket_id: int, status: str, comment: str | None = None) -> bool:
    """Set ticket status via Worker PUT /tickets/{id}/status."""
    load_config()
    base = _worker_base_url()
    url = f"{base}/tickets/{ticket_id}/status"
    payload: dict[str, Any] = {"status": status}
    if comment:
        trimmed = comment.strip()
        if trimmed:
            payload["comment"] = trimmed
            payload["public_comment"] = True
    try:
        r = _session.put(url, json=payload, timeout=30)
        r.raise_for_status()
        logger.info("Set ticket %s to %s via Worker (comment=%s)",
                    ticket_id, status, "yes" if "comment" in payload else "no")
        dismiss_toasts_for_ticket(ticket_id)
        with sla_lock:
            if ticket_id in sla_tracker.tickets:
                del sla_tracker.tickets[ticket_id]
                sla_tracker.save_state()
        sla_scheduler.cancel_ticket(ticket_id)
        ticket_left_open_cleanup(ticket_id)
        return True
    except Exception as e:
        logger.error("set_ticket_status(%s, %s): %s", ticket_id, status, e)
        return False


def set_ticket_status_pending(ticket_id: int, comment: str | None = None) -> bool:
    return _set_ticket_status_via_worker(ticket_id, "pending", comment=comment)


def set_ticket_status_hold(ticket_id: int, comment: str | None = None) -> bool:
    return _set_ticket_status_via_worker(ticket_id, "hold", comment=comment)


def _user_id_eq(a: Any, b: int) -> bool:
    try:
        return int(a) == b
    except (TypeError, ValueError):
        return False


def assignee_display_name(assignee_id: Any) -> str:
    """Resolve name from ALL_USERS / users_cache and selected_users; int-safe id match."""
    if assignee_id is None or assignee_id == "":
        return "Unknown"
    try:
        aid = int(assignee_id)
    except (TypeError, ValueError):
        return "Unknown"

    stub = f"User {aid}"

    def real_name(u: dict[str, Any]) -> str | None:
        n = str(u.get("name") or "").strip()
        if not n or n == stub:
            return None
        return n

    # Directory first — has real names. selected_users may still hold hydrate stubs for the same id.
    for u in ALL_USERS:
        if _user_id_eq(u.get("id"), aid):
            got = real_name(u)
            if got:
                return got
    for u in selected_users:
        if _user_id_eq(u.get("id"), aid):
            got = real_name(u)
            if got:
                return got

    return stub


_requester_email_cache: dict[int, str] = {}
_requester_name_cache: dict[int, str] = {}


def _format_contact_line(email: str, requester_id: Any = None, requester_name: str = "") -> str:
    """Return 'Email: x@y' when email is known, otherwise 'User: Name', or '' if neither exists."""
    if email and email != "Unknown":
        return f"Email: {email}"
    rid = None
    if requester_id is not None:
        try:
            rid = int(requester_id)
        except (TypeError, ValueError):
            pass
    if rid is not None:
        name = _requester_name_cache.get(rid, "")
        if name:
            _v("_format_contact_line: email unknown, using cached name '%s' for requester %s", name, rid)
            return f"User: {name}"
    if requester_name:
        _v("_format_contact_line: email unknown, using explicit name '%s'", requester_name)
        return f"User: {requester_name}"
    _v("_format_contact_line: no email or name available for requester %s", requester_id)
    return ""


def _strip_internal_id_lines(body: str, sender_prefixes: tuple[str, ...] = ()) -> str:
    """Drop ``id:60562`` lines, ``(HH:MM:SS)`` timestamps, and ``sender: `` chat prefixes."""
    if not body:
        return body
    text = body.replace("\r\n", "\n")
    out: list[str] = []
    for ln in text.split("\n"):
        if re.match(r"^\s*id:\s*\d+\s*$", ln, re.IGNORECASE):
            continue
        ln = re.sub(r"^\s*\(\d{1,2}:\d{2}:\d{2}\)\s*", "", ln)
        for pfx in sender_prefixes:
            if pfx and ln.startswith(f"{pfx}: "):
                ln = ln[len(pfx) + 2:]
                break
        out.append(ln)
    return "\n".join(out).strip()


def _looks_like_email_thread(body: str) -> bool:
    """Avoid treating short chat/multiline as email — require quote/thread markers."""
    if not body or len(body) < 60:
        return False
    return bool(
        re.search(
            r"(?m)(^On .+wrote:\s*$|^From:\s|^>{1,2}\s|Original Message|schrieb\s*:|\bécrit\s*:)",
            body,
            re.IGNORECASE,
        )
    )


def _prefix_before_quote_headers(para: str) -> str:
    """Top-posted reply: new text appears above 'On … wrote:' / From / Original Message."""
    if not para.strip():
        return ""
    # First match wins (earliest quote header in the paragraph)
    patterns = [
        r"\nOn .{2,300}?wrote:\s*",
        r"\nFrom:\s",
        r"\n-{3,}\s*Original Message\s*-{3,}",
        r"\nAm .{2,200}schrieb\s*:",
        r"\nLe .{2,200}a écrit\s*:",
    ]
    best: int | None = None
    for pat in patterns:
        m = re.search(pat, para, re.IGNORECASE)
        if m and (best is None or m.start() < best):
            best = m.start()
    if best is not None and best > 0:
        return para[:best].strip()
    return ""


def _tail_nonquoted_lines(para: str) -> str:
    """Bottom-posted lines: real reply is the last run of lines before > or 'On … wrote'."""
    lines = para.split("\n")
    tail: list[str] = []
    for line in reversed(lines):
        s = line.strip()
        if not s:
            if tail:
                break
            continue
        if s.lstrip().startswith(">"):
            break
        if re.match(r"^On .{2,300}?wrote:\s*$", s, re.I):
            break
        if re.match(r"^From:\s*.+", s, re.I):
            break
        if re.search(r"Original Message", s, re.I):
            break
        tail.append(line)
    return "\n".join(reversed(tail)).strip() if tail else ""


def _email_plain_opening_detail(body: str) -> tuple[str, str, str]:
    """First \\n\\n-separated paragraphs for outbound/plain email (no 'On … wrote:' thread)."""
    text = (body or "").strip().replace("\r\n", "\n")
    if not text:
        return ("", "", "empty")
    blocks = [b.strip() for b in re.split(r"\n\s*\n+", text) if b.strip()]
    if not blocks:
        return (text, text, "no_paragraph_split")
    if len(blocks) == 1:
        b = blocks[0]
        return (b, b, "email_plain_first_paragraph")
    first, second = blocks[0], blocks[1]
    chosen = f"{first}\n\n{second}"
    max_chars = 600
    if len(chosen) <= max_chars:
        return (chosen, chosen, "email_plain_opening_two_paragraphs")
    room = max_chars - len(first) - 2
    if room < 40:
        return (first[:max_chars].rsplit(" ", 1)[0] + "…", chosen, "email_plain_opening_truncated")
    tail = second[:room].rsplit(" ", 1)[0] + "…"
    return (f"{first}\n\n{tail}", chosen, "email_plain_opening_truncated")


def _latest_visible_message_in_thread_body_detail(body: str) -> tuple[str, str, str]:
    """Returns (extracted_for_toast, chosen_paragraph_block, parse_path) for logging."""
    text = (body or "").strip().replace("\r\n", "\n")
    if not text:
        return ("", "", "empty")

    blocks = [b.strip() for b in re.split(r"\n\s*\n+", text) if b.strip()]
    if not blocks:
        return (text, text, "no_paragraph_split")

    def is_all_quote(b: str) -> bool:
        lines = [ln for ln in b.split("\n") if ln.strip()]
        return bool(lines) and all(ln.lstrip().startswith(">") for ln in lines)

    chosen = ""
    for block in reversed(blocks):
        if is_all_quote(block):
            continue
        chosen = block
        break
    if not chosen:
        chosen = blocks[-1]

    prefix = _prefix_before_quote_headers(chosen)
    if prefix:
        return (prefix, chosen, "prefix_before_quote_header")

    tail = _tail_nonquoted_lines(chosen)
    if tail:
        return (tail, chosen, "tail_nonquoted_lines")

    return (chosen.strip(), chosen, "full_chosen_paragraph")


def _latest_visible_message_in_thread_body(body: str) -> str:
    """From one Zendesk comment body, pick the newest customer-authored snippet (not the first line of a quote block)."""
    return _latest_visible_message_in_thread_body_detail(body)[0]


def _process_comment_body(raw_body: str, channel: str, requester_id: Any) -> str:
    """Apply email-thread / chat-transcript / plain-email parsing on a raw comment
    body from Worker enrichment, with no API calls."""
    if not raw_body:
        return ""
    if channel == "chat_transcript":
        for line in reversed(raw_body.split("\n")):
            stripped = line.strip()
            if stripped:
                return stripped
    if _looks_like_email_thread(raw_body):
        return _latest_visible_message_in_thread_body(raw_body)
    if channel == "email":
        extracted, _, _ = _email_plain_opening_detail(raw_body)
        return extracted
    return raw_body


def process_ticket_open_push(data: dict[str, Any]) -> None:
    """Background: enrich + toast + SLA tracking.

    All enrichment (requester_email, requester_name, latest_comment_body) comes from
    the Cloudflare Worker — zero Zendesk API calls from the client on this path.
    """
    _v("process_ticket_open_push: received data keys=%s", list(data.keys()))
    if notifications_paused:
        _v("process_ticket_open_push: notifications paused — skip")
        return
    try:
        ticket_id = int(str(data.get("ticket_id")))
    except (TypeError, ValueError):
        logger.error("process_ticket_open_push: bad ticket_id in data: %r", data.get("ticket_id"))
        return

    _v("process_ticket_open_push: ticket #%s, subject=%r", ticket_id, data.get("subject"))
    TicketTracker.load_ignored_tickets()
    check_and_process_pending_ignores()

    assignee_from_push = data.get("assignee_id")
    requester_id_from_push = data.get("requester_id")
    subject_hint = data.get("subject") or "(No Subject)"

    aids = configured_assignee_ids()
    if assignee_from_push is not None and aids:
        try:
            if int(assignee_from_push) not in aids:
                _v("process_ticket_open_push: ticket #%s assignee %s not in selected users %s — skip",
                   ticket_id, assignee_from_push, aids)
                return
        except (TypeError, ValueError):
            logger.error("process_ticket_open_push: bad assignee_id %r", assignee_from_push)

    if ticket_id in TicketTracker.ignored_tickets:
        _v("process_ticket_open_push: ticket #%s is ignored — skip", ticket_id)
        return

    assigned_name_hint = assignee_display_name(assignee_from_push)

    requester_email = data.get("requester_email") or ""
    requester_name = data.get("requester_name") or ""
    ws_body = data.get("latest_comment_body") or ""
    ws_channel = data.get("latest_comment_channel") or ""

    has_enrichment = bool(requester_email or requester_name or ws_body)
    logger.info(
        "process_ticket_open_push: ticket #%s — worker enrichment %s: email=%s, name=%s, body_len=%d, ch=%s",
        ticket_id,
        "present" if has_enrichment else "MISSING",
        requester_email or "(none)",
        requester_name or "(none)",
        len(ws_body),
        ws_channel or "(none)",
    )

    if requester_id_from_push is not None:
        try:
            rid = int(requester_id_from_push)
            if requester_email:
                _requester_email_cache[rid] = requester_email
            if requester_name:
                _requester_name_cache[rid] = requester_name
        except (TypeError, ValueError):
            pass

    latest_msg = _process_comment_body(ws_body, ws_channel, requester_id_from_push) if ws_body else ""
    _v("process_ticket_open_push: ticket #%s _process_comment_body(ch=%s) → len=%d",
       ticket_id, ws_channel, len(latest_msg))
    subject = subject_hint
    assigned_name = assigned_name_hint

    if not latest_msg or latest_msg in ("No client message found", "Error retrieving latest message"):
        latest_msg = ""

    latest_msg = _strip_internal_id_lines(latest_msg, (requester_email, requester_name))
    snippet = (latest_msg[:120] + "…") if len(latest_msg) > 120 else latest_msg
    _v("process_ticket_open_push: ticket #%s final snippet=%r", ticket_id, snippet)

    with sla_lock:
        sla_tracker.tickets[ticket_id] = {
            "open_time": time.time(),
            "last_reminder_sec": 0,
            "logical_elapsed_sec": 0,
            "subject": subject,
            "assignee_id": assignee_from_push,
            "assigned_name": assigned_name,
            "requester_id": requester_id_from_push,
            "requester_email": requester_email,
            "requester_name": requester_name,
            "latest_msg_snippet": snippet,
        }
        sla_tracker.save_state()
    sla_scheduler.schedule_ticket(ticket_id)

    if _is_focus_suppressed(subject):
        logger.info("process_ticket_open_push: ticket #%s SUPPRESSED (focused ticket tab)", ticket_id)
        return

    contact = _format_contact_line(requester_email, requester_id_from_push, requester_name)
    logger.info("process_ticket_open_push: ticket #%s toast — contact=%r, snippet_len=%d",
                ticket_id, contact, len(snippet))
    title = f"New Zendesk Ticket: {subject}"
    lines = [f"Assigned to: {assigned_name}"]
    if contact:
        lines.append(contact)
    if snippet:
        lines.append(f"Latest Message: {snippet}")
    create_toast_notification(ticket_id, title, "\n".join(lines), "new")


def process_ticket_not_open_push(data: dict[str, Any]) -> None:
    """ticket.not_open from hub (pending/hold/solved/closed): dismiss toasts, clear SLA + ignore."""
    try:
        ticket_id = int(str(data.get("ticket_id")))
    except (TypeError, ValueError):
        logger.error("process_ticket_not_open_push: bad ticket_id in data: %r", data.get("ticket_id"))
        return

    status = str(data.get("status") or data.get("type", "")).lower()
    logger.info("ticket.not_open for #%s (status=%s) — clearing SLA/toasts", ticket_id, status)

    dismiss_toasts_for_ticket(ticket_id)

    TicketTracker.load_ignored_tickets()
    check_and_process_pending_ignores()

    with sla_lock:
        had = ticket_id in sla_tracker.tickets
        sla_tracker.tickets.pop(ticket_id, None)
        if had:
            sla_tracker.save_state()
            _v("process_ticket_not_open_push: removed ticket #%s from SLA tracker", ticket_id)
    sla_scheduler.cancel_ticket(ticket_id)

    was_ignored = ticket_id in TicketTracker.ignored_tickets
    ticket_left_open_cleanup(ticket_id)
    if was_ignored:
        _v("process_ticket_not_open_push: cleared ignore flag for ticket #%s", ticket_id)


def _sla_refresh_snippet(ticket_id: int, requester_id: Any, tracker: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """On the first SLA reminder, re-fetch enrichment from the Worker to get an up-to-date comment."""
    try:
        base = _worker_base_url()
        params = f"ticket_id={ticket_id}"
        if requester_id is not None:
            params += f"&requester_id={requester_id}"
        url = f"{base}/enrich?{params}"
        _v("_sla_refresh_snippet: calling %s", url)
        r = _session.get(url, timeout=30)
        r.raise_for_status()
        data = r.json()
        ws_body = data.get("latest_comment_body") or ""
        ws_channel = data.get("latest_comment_channel") or ""
        new_email = data.get("requester_email") or ""
        new_name = data.get("requester_name") or ""

        latest_msg = _process_comment_body(ws_body, ws_channel, requester_id) if ws_body else ""
        latest_msg = _strip_internal_id_lines(latest_msg, (new_email, new_name))
        snippet = (latest_msg[:120] + "\u2026") if len(latest_msg) > 120 else latest_msg

        with sla_lock:
            st = sla_tracker.tickets.get(ticket_id)
            if st is not None:
                if snippet:
                    st["latest_msg_snippet"] = snippet
                if new_email:
                    st["requester_email"] = new_email
                if new_name:
                    st["requester_name"] = new_name
                tracker = dict(st)

        logger.info("_sla_refresh_snippet: ticket #%s refreshed snippet_len=%d", ticket_id, len(snippet))
    except Exception as e:
        logger.error("_sla_refresh_snippet: ticket #%s failed: %s", ticket_id, e)
    return requester_id, tracker


def _handle_due_sla_ticket(ticket_id: int) -> None:
    TicketTracker.load_ignored_tickets()
    check_and_process_pending_ignores()

    with sla_lock:
        current = sla_tracker.tickets.get(ticket_id)
        tracker = dict(current) if current is not None else None
    if tracker is None:
        sla_scheduler.cancel_ticket(ticket_id)
        return

    if notifications_paused or not enable_sla_reminders:
        sla_scheduler.schedule_ticket(ticket_id, time.time())
        return

    cached_aid = tracker.get("assignee_id")
    aids = configured_assignee_ids()
    if aids and cached_aid is not None:
        try:
            if int(cached_aid) not in aids:
                _v("sla_reminder_worker: ticket #%s assignee %s deselected — purging", ticket_id, cached_aid)
                dismiss_toasts_for_ticket(ticket_id)
                with sla_lock:
                    had = ticket_id in sla_tracker.tickets
                    sla_tracker.tickets.pop(ticket_id, None)
                    if had:
                        sla_tracker.save_state()
                sla_scheduler.cancel_ticket(ticket_id)
                return
        except (TypeError, ValueError):
            pass

    if ticket_id in TicketTracker.ignored_tickets:
        _v("sla_reminder_worker: ticket #%s ignored — cancel scheduled reminders until reopen", ticket_id)
        sla_scheduler.cancel_ticket(ticket_id)
        return

    current_time = time.time()
    elapsed_seconds = max(0, int(current_time - _tracker_open_time(tracker)))
    logical_elapsed_before = _tracker_logical_elapsed_sec(tracker)
    logical_elapsed_after = logical_elapsed_before + _sla_logical_step_seconds()
    expired = logical_elapsed_after >= SLA_EXPIRY_SECONDS
    subject = tracker.get("subject") or "(No Subject)"
    assigned_name = tracker.get("assigned_name") or assignee_display_name(cached_aid)

    if expired:
        title = f"EXPIRED SLA: {subject}"
        _v("sla_reminder_worker: ticket #%s EXPIRED SLA (logical_elapsed=%ds)", ticket_id, logical_elapsed_after)
    else:
        elapsed_minutes = max(1, round(logical_elapsed_after / 60))
        title = f"SLA REMINDER - {elapsed_minutes} MIN: {subject}"
        _v("sla_reminder_worker: ticket #%s SLA reminder at logical=%ds (%d min)", ticket_id, logical_elapsed_after, elapsed_minutes)

    cached_rid = tracker.get("requester_id")
    last_rem_val = _tracker_logical_elapsed_sec(tracker)
    is_first_sla = last_rem_val == 0 and not expired
    dirty = False
    logger.info("sla_reminder_worker: ticket #%s is_first_sla=%s (last_rem=%d, expired=%s, REFRESH=%s)",
                ticket_id, is_first_sla, last_rem_val, expired, SLA_FIRST_REMINDER_REFRESH)
    if is_first_sla and SLA_FIRST_REMINDER_REFRESH:
        old_snippet = tracker.get("latest_msg_snippet", "")
        cached_rid, tracker = _sla_refresh_snippet(ticket_id, cached_rid, tracker)
        new_snippet = tracker.get("latest_msg_snippet", "")
        logger.info("sla_reminder_worker: ticket #%s refresh old=%r new=%r changed=%s",
                    ticket_id, old_snippet[:60], new_snippet[:60], old_snippet != new_snippet)
        dirty = True

    if _is_focus_suppressed(subject):
        logger.info("sla_reminder_worker: ticket #%s SUPPRESSED (focused ticket tab)", ticket_id)
        if dirty:
            with sla_lock:
                if ticket_id in sla_tracker.tickets:
                    sla_tracker.save_state()
        sla_scheduler.schedule_ticket(ticket_id, time.time() + SLA_FOCUS_SUPPRESS_RETRY_SECONDS)
        return

    cached_email = tracker.get("requester_email", "")
    cached_snippet = tracker.get("latest_msg_snippet", "")
    cached_rname = tracker.get("requester_name", "")
    contact = _format_contact_line(cached_email, cached_rid, cached_rname)
    sla_lines = [f"Assigned to: {assigned_name}"]
    if contact:
        sla_lines.append(contact)
    if cached_snippet:
        sla_lines.append(f"Latest Message: {cached_snippet}")
    create_toast_notification(ticket_id, title, "\n".join(sla_lines), "sla")

    with sla_lock:
        st = sla_tracker.tickets.get(ticket_id)
        if st is None:
            tracker_exists = False
        else:
            st["last_reminder_sec"] = elapsed_seconds
            st["logical_elapsed_sec"] = logical_elapsed_after
            st.pop("last_reminder_min", None)
            st.pop("expired", None)  # legacy: no longer used to stop reminders
            sla_tracker.save_state()
            tracker_exists = True

    if tracker_exists:
        sla_scheduler.schedule_ticket(ticket_id)
    else:
        sla_scheduler.cancel_ticket(ticket_id)


def sla_reminder_worker(stop: threading.Event) -> None:
    """Wait for each tracked ticket's next due time instead of polling the full tracker."""
    _v("sla_reminder_worker: started (interval=%ds, expiry=%ds)", sla_interval_seconds, SLA_EXPIRY_SECONDS)
    sla_scheduler.rebuild_from_tracker()
    while not stop.is_set():
        ticket_id = sla_scheduler.wait_for_due_ticket(stop)
        if ticket_id is None:
            break
        _handle_due_sla_ticket(ticket_id)




def _purge_deselected_user_state() -> None:
    """After user selection changes, drop SLA tracking and dismiss toasts for tickets not assigned to selected users."""
    _v("_purge_deselected_user_state: checking tracked tickets against selected users")
    aids = configured_assignee_ids()
    if not aids:
        _v("_purge_deselected_user_state: no users selected — clearing all %d tracked tickets", len(sla_tracker.tickets))
        with sla_lock:
            for tid in list(sla_tracker.tickets):
                dismiss_toasts_for_ticket(tid)
            sla_tracker.tickets.clear()
            sla_tracker.save_state()
        sla_scheduler.rebuild_from_tracker()
        return
    to_remove: list[int] = []
    with sla_lock:
        for tid, entry in sla_tracker.tickets.items():
            cached_aid = entry.get("assignee_id")
            if cached_aid is None:
                continue
            try:
                if int(cached_aid) not in aids:
                    to_remove.append(tid)
            except (TypeError, ValueError):
                pass
    if to_remove:
        for tid in to_remove:
            dismiss_toasts_for_ticket(tid)
        with sla_lock:
            for tid in to_remove:
                sla_tracker.tickets.pop(tid, None)
            sla_tracker.save_state()
        sla_scheduler.rebuild_from_tracker()
        logger.info("Purged %d ticket(s) from SLA tracker after user selection change", len(to_remove))



def write_pending_ignore(ticket_id: str | int) -> bool:
    try:
        pending: list[str] = []
        if os.path.isfile(PENDING_IGNORE_FILE):
            with open(PENDING_IGNORE_FILE, encoding="utf-8") as f:
                pending = json.load(f)
            if not isinstance(pending, list):
                pending = []
        s = str(ticket_id)
        if s not in pending:
            pending.append(s)
        with open(PENDING_IGNORE_FILE, "w", encoding="utf-8") as f:
            json.dump(pending, f)
        try:
            tid = int(ticket_id)
            # Protocol handler is often a fresh process; must merge with disk so we do not
            # overwrite ignored_tickets.json with only this id (drops prior ignores).
            TicketTracker.load_ignored_tickets()
            TicketTracker.ignored_tickets.add(tid)
            TicketTracker.save_ignored_tickets()
        except Exception:
            pass
        return True
    except Exception as e:
        logger.error("write_pending_ignore: %s", e)
        return False


def check_and_process_pending_ignores() -> None:
    if not os.path.isfile(PENDING_IGNORE_FILE):
        return
    try:
        with open(PENDING_IGNORE_FILE, encoding="utf-8") as f:
            pending = json.load(f)
        if not isinstance(pending, list):
            pending = []
        TicketTracker.load_ignored_tickets()
        ignored_ids: list[int] = []
        for tid in pending:
            try:
                i = int(tid)
                TicketTracker.ignored_tickets.add(i)
                ignored_ids.append(i)
            except ValueError:
                pass
        TicketTracker.save_ignored_tickets()
        for ticket_id in ignored_ids:
            sla_scheduler.cancel_ticket(ticket_id)
        os.remove(PENDING_IGNORE_FILE)
    except Exception as e:
        logger.error("pending ignore: %s", e)
        try:
            os.remove(PENDING_IGNORE_FILE)
        except OSError:
            pass


def toast_group_for_ticket(ticket_id: int | str) -> str:
    return f"{TOAST_GROUP_PREFIX}{int(ticket_id)}"


def dismiss_toasts_for_ticket(ticket_id: int | str) -> None:
    """Dismiss on-screen toasts and remove this ticket's group from the notification center."""
    try:
        group = toast_group_for_ticket(ticket_id)
    except (TypeError, ValueError):
        return
    try:
        history = ToastNotificationManager.history
    except AttributeError:
        logger.debug("ToastNotificationManager.history not available")
        return
    last_err: BaseException | None = None
    for call in (
        lambda: history.remove_group(group, APP_ID),
        lambda: history.remove_group(group),
    ):
        try:
            call()
            logger.debug("Removed toast group %r", group)
            return
        except Exception as e:
            last_err = e
    logger.debug("remove_group(%r) failed: %s", group, last_err)


def create_toast_notification(
    ticket_id: int | str,
    title: str,
    message: str,
    notification_type: str = "new",
) -> bool:
    global notifications_paused
    if _toasts_suppressed():
        return False
    ensure_protocol_handler()
    activator_ready = _ensure_toast_activator_registration()
    tid = str(ticket_id)
    protocol_url = f"zendeskticket://{tid}"
    title = saxutils.escape(title)
    message = saxutils.escape(message)
    image_name = "sla.png" if notification_type == "sla" else "hold.png" if notification_type == "onhold" else "new.png"
    image_path = None
    for img in (image_name, f"resources/{image_name}"):
        p = resource_path(img)
        if os.path.isfile(p):
            image_path = p
            break
    image_xml = f'<image placement="appLogoOverride" src="{image_path}"/>' if image_path else ""
    toast_group = toast_group_for_ticket(ticket_id)
    toast_tag = saxutils.escape(notification_type)
    toast_group_esc = saxutils.escape(toast_group)
    if activator_ready:
        input_xml = '    <input id="comment" type="text" placeHolderContent="Add comment (optional)..."/>\n'
        action_lines = [
            f'    <action content="Set Pending" arguments="pending/{tid}" activationType="background"/>',
            f'    <action content="Set On-hold" arguments="onhold/{tid}" activationType="background"/>',
        ]
        toast_open = f'<toast launch="view/{tid}" duration="{NOTIFICATION_DURATION}" tag="{toast_tag}" group="{toast_group_esc}">'
    else:
        logger.warning("Toast activator unavailable for ticket #%s — falling back to protocol actions", tid)
        input_xml = ""
        action_lines = [
            f'    <action content="Set Pending" arguments="zendeskticket://pending/{tid}" activationType="protocol"/>',
            f'    <action content="Set On-hold" arguments="zendeskticket://onhold/{tid}" activationType="protocol"/>',
        ]
        toast_open = (
            f'<toast launch="{protocol_url}" activationType="protocol" '
            f'duration="{NOTIFICATION_DURATION}" tag="{toast_tag}" group="{toast_group_esc}">'
        )
    actions = "<actions>\n" + input_xml + "\n".join(action_lines) + "\n  </actions>"
    visual = f"""<binding template="ToastGeneric">
      <text>{title}</text>
      <text>{message}</text>
      {image_xml}
    </binding>"""
    toast_xml = f"""{toast_open}
  <visual>{visual}</visual>
  {actions}
</toast>"""
    try:
        doc = XmlDocument()
        doc.load_xml(toast_xml)
        toast = ToastNotification(doc)
        try:
            toast.tag = notification_type
            toast.group = toast_group
        except Exception:
            pass
        ToastNotificationManager.create_toast_notifier(APP_ID).show(toast)
        _v("create_toast_notification: shown ticket=%s type=%s group=%s", tid, notification_type, toast_group)
        return True
    except Exception as e:
        logger.error("create_toast_notification FAILED: ticket=%s type=%s error=%s", tid, notification_type, e)
        logger.error("create_toast_notification: toast_xml_len=%d, APP_ID=%s", len(toast_xml), APP_ID)
        return False


def parse_stored_support_users(raw: Any) -> list[dict[str, Any]]:
    """Normalize id to int for reliable assignee matching (JSON may use int or str)."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for x in raw:
        if not isinstance(x, dict):
            continue
        try:
            uid = int(x["id"])
        except (TypeError, ValueError, KeyError):
            continue
        out.append(
            {
                "id": uid,
                "name": str(x.get("name") or ""),
                "email": str(x.get("email") or "").strip(),
            }
        )
    return out


def load_support_users_cache_from_disk() -> list[dict[str, Any]]:
    """Last successful user-list snapshot from startup/API — used when API fails or returns nothing."""
    if not os.path.isfile(USERS_CACHE_FILE):
        return []
    try:
        with open(USERS_CACHE_FILE, encoding="utf-8") as f:
            return parse_stored_support_users(json.load(f))
    except Exception as e:
        logger.warning("load_support_users_cache_from_disk: %s", e)
        return []


def get_all_support_users() -> list[dict[str, Any]]:
    """Fetch agents + admins from Worker GET /users (Zendesk creds live server-side)."""
    base = _worker_base_url()
    url = f"{base}/users"
    logger.info("get_all_support_users: calling %s", url)
    try:
        r = _session.get(url, timeout=60)
        r.raise_for_status()
        data = r.json()
        users: list[dict[str, Any]] = []
        for u in data.get("users", []):
            try:
                uid = int(u["id"])
            except (TypeError, ValueError, KeyError):
                continue
            users.append({
                "id": uid,
                "name": u.get("name", "") or "",
                "email": str(u.get("email", "") or "").strip(),
            })
        with open(USERS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2)
        logger.info("get_all_support_users: fetched %d user(s) via Worker", len(users))
        return users
    except Exception as e:
        logger.error("get_all_support_users: %s", e)
        return load_support_users_cache_from_disk()


def setup_auto_start(enable: bool) -> bool:
    global auto_start_enabled
    try:
        if getattr(sys, "frozen", False):
            app_path = f'"{sys.executable}"'
        else:
            py = win_gui_python_executable()
            app_path = f'"{py}" "{os.path.abspath(__file__)}"'
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            if enable:
                winreg.SetValueEx(key, f"{APP_NAME} WS", 0, winreg.REG_SZ, app_path)
                auto_start_enabled = True
            else:
                try:
                    winreg.DeleteValue(key, f"{APP_NAME} WS")
                except FileNotFoundError:
                    pass
                auto_start_enabled = False
        save_config()
        return True
    except Exception as e:
        logger.error("auto_start: %s", e)
        return False


def show_settings_dialog() -> None:
    global config
    d = tk.Tk()
    d.title(f"Settings — {APP_NAME}")
    d.geometry("520x160")
    d.resizable(False, False)
    f = ttk.Frame(d, padding=12)
    f.pack(fill=tk.BOTH, expand=True)

    row = 0

    def add_row(label: str, var: tk.Variable, show: str = ""):
        nonlocal row
        ttk.Label(f, text=label).grid(row=row, column=0, sticky=tk.W, pady=4)
        e = ttk.Entry(f, textvariable=var, width=52, show=show)
        e.grid(row=row, column=1, sticky=tk.EW, pady=4)
        row += 1

    v_url = tk.StringVar(value=config.get("ws_url", DEFAULT_WS_URL))
    v_sub = tk.StringVar(value=config.get("zendesk_subdomain", ZENDESK_SUBDOMAIN_DEFAULT))
    add_row("WebSocket URL (wss://…/ws)", v_url)
    add_row("Zendesk subdomain (for ticket links)", v_sub)

    f.columnconfigure(1, weight=1)

    def ok():
        global config
        config["ws_url"] = v_url.get().strip()
        config["zendesk_subdomain"] = v_sub.get().strip()
        save_config()
        d.destroy()

    ttk.Button(f, text="OK", command=ok).grid(row=row, column=1, sticky=tk.E, pady=12)
    d.mainloop()


def show_user_selection_dialog() -> list[dict[str, Any]]:
    global selected_users, ALL_USERS
    d = tk.Tk()
    d.title(f"Select users — {APP_NAME}")
    d.geometry("440x420")
    f = ttk.Frame(d, padding=10)
    f.pack(fill=tk.BOTH, expand=True)

    vars_map: dict[int, tk.BooleanVar] = {}
    for u in ALL_USERS:
        try:
            uid = int(u["id"])
        except (TypeError, ValueError):
            continue
        vars_map[uid] = tk.BooleanVar(
            value=any(_user_id_eq(s.get("id"), uid) for s in selected_users),
        )

    out: list[dict] = []

    def select_all() -> None:
        for v in vars_map.values():
            v.set(True)

    def clear_all() -> None:
        for v in vars_map.values():
            v.set(False)

    def on_ok() -> None:
        nonlocal out
        out = []
        for u in ALL_USERS:
            try:
                uid = int(u["id"])
            except (TypeError, ValueError):
                continue
            if vars_map.get(uid) and vars_map[uid].get():
                out.append(u)
        d.destroy()

    # Bottom bar first so the list area fills space above it
    bf = ttk.Frame(f)
    bf.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))
    ttk.Button(bf, text="Select all", command=select_all).pack(side=tk.LEFT, padx=(0, 4))
    ttk.Button(bf, text="Clear", command=clear_all).pack(side=tk.LEFT, padx=4)
    ttk.Button(bf, text="OK", command=on_ok).pack(side=tk.RIGHT)

    body = ttk.Frame(f)
    body.pack(fill=tk.BOTH, expand=True)

    ttk.Label(body, text="Assignees to notify (matches Zendesk assignee_id):", font=("Segoe UI", 10)).pack(anchor=tk.W)
    if not ALL_USERS:
        ttk.Label(
            body,
            text="No agents loaded. Set Zendesk email + API token in Settings, then restart the app.",
            wraplength=400,
        ).pack(anchor=tk.W, pady=12)

    list_row = ttk.Frame(body)
    list_row.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
    canvas = tk.Canvas(list_row, height=220)
    sb = ttk.Scrollbar(list_row, orient=tk.VERTICAL, command=canvas.yview)
    inner = ttk.Frame(canvas)
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.create_window((0, 0), window=inner, anchor=tk.NW)
    canvas.configure(yscrollcommand=sb.set)
    canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    sb.pack(side=tk.RIGHT, fill=tk.Y)

    for u in ALL_USERS:
        try:
            uid = int(u["id"])
        except (TypeError, ValueError):
            continue
        bv = vars_map.get(uid)
        if not bv:
            continue
        ttk.Checkbutton(
            inner, text=f"{u['name']} ({u['email']})", variable=bv
        ).pack(anchor=tk.W)

    d.mainloop()
    return out


class HubWebSocketClient:
    def __init__(
        self,
        get_ws_url: Callable[[], str],
        get_assignee_ids: Callable[[], List[int]],
        on_status: Callable[[bool, bool], None],
    ):
        self._get_ws_url = get_ws_url
        self._get_assignee_ids = get_assignee_ids
        self._on_status = on_status
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._ws: Any = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            w = self._ws
        if w:
            try:
                w.close()
            except Exception:
                pass

    def push_subscribe(self) -> None:
        self._send_subscribe()

    def _send_subscribe(self, ws: Any = None) -> None:
        sock = ws
        if sock is None:
            with self._lock:
                sock = self._ws
        if not sock:
            return
        ids = [str(x) for x in self._get_assignee_ids()]
        try:
            sock.send(json.dumps({"type": "subscribe", "assignee_ids": ids}))
            logger.info("Sent subscribe for %d assignee(s)", len(ids))
        except Exception as e:
            logger.warning("subscribe failed: %s", e)

    def _loop(self) -> None:
        while not self._stop.is_set():
            url = (self._get_ws_url() or "").strip()
            if not url:
                self._on_status(False, False)
                for _ in range(50):
                    if self._stop.is_set():
                        return
                    time.sleep(0.1)
                continue

            self._on_status(False, True)
            _v("WS: connecting to %s", url)

            def on_open(ws: Any) -> None:
                with self._lock:
                    self._ws = ws
                logger.info("WS: connected to hub")
                self._on_status(True, False)
                self._send_subscribe(ws)

            def on_message(_ws: Any, message: str) -> None:
                self._handle_push(message)

            def on_error(_ws: Any, err: Any) -> None:
                if err is not None:
                    logger.warning("WS error: %s", err)

            def on_close(_ws: Any, *_a: Any) -> None:
                logger.info("WS: disconnected from hub")
                with self._lock:
                    self._ws = None
                self._on_status(False, False)

            try:
                app = websocket.WebSocketApp(
                    url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                with self._lock:
                    self._ws = None
                app.run_forever(ping_interval=25, ping_timeout=20)
            except Exception as e:
                logger.exception("WebSocket loop: %s", e)
            finally:
                with self._lock:
                    self._ws = None
                self._on_status(False, False)

            if not self._stop.is_set():
                logger.info("Reconnecting in 5s…")
                time.sleep(5)

    def _handle_push(self, message: str) -> None:
        _v("_handle_push: raw len=%d", len(message))
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            logger.error("_handle_push: invalid JSON: %s", message[:200])
            return
        t = data.get("type")
        logger.info(
            "_handle_push: type=%s ticket=#%s status=%s enrichment_keys=[%s]",
            t, data.get("ticket_id"), data.get("status"),
            ", ".join(k for k in ("requester_email", "requester_name", "latest_comment_body", "latest_comment_channel") if data.get(k)),
        )
        if t == "ticket.open":
            threading.Thread(target=process_ticket_open_push, args=(data,), daemon=True).start()
        elif t in ("ticket.not_open", "ticket.pending"):
            threading.Thread(target=process_ticket_not_open_push, args=(data,), daemon=True).start()
        else:
            _v("_handle_push: unknown type %r — ignored", t)


class ZendeskTrayAppWs:
    def __init__(self) -> None:
        global ALL_USERS, selected_users
        logger.info("ZendeskTrayAppWs: initializing")
        setup_app_identity()
        ensure_protocol_handler()
        check_and_process_pending_ignores()
        TicketTracker.load_ignored_tickets()
        _v("ZendeskTrayAppWs: ignored_tickets=%s", TicketTracker.ignored_tickets)

        ALL_USERS = get_all_support_users()
        if not ALL_USERS:
            _v("ZendeskTrayAppWs: API user fetch returned empty, trying disk cache")
            ALL_USERS = load_support_users_cache_from_disk()
        load_config()
        _v("ZendeskTrayAppWs: ALL_USERS=%d, selected_users=%d", len(ALL_USERS), len(selected_users))
        if not ALL_USERS:
            _v("ZendeskTrayAppWs: retrying user fetch after config load")
            ALL_USERS = get_all_support_users()
            if not ALL_USERS:
                ALL_USERS = load_support_users_cache_from_disk()

        self.icon_img: Optional[Image.Image] = None
        for name in ("icon.png", "resources/icon.png", "icon.ico", "resources/icon.ico"):
            p = resource_path(name)
            if os.path.isfile(p):
                self.icon_img = Image.open(p)
                break
        if not self.icon_img:
            self.icon_img = Image.new("RGB", (32, 32), (0, 128, 0))

        self._hub = HubWebSocketClient(
            get_ws_url=lambda: str(config.get("ws_url", "")),
            get_assignee_ids=configured_assignee_ids,
            on_status=self._on_ws_status,
        )

        self._sla_stop = threading.Event()
        self._sla_thread = threading.Thread(target=sla_reminder_worker, args=(self._sla_stop,), daemon=True)
        self._sla_thread.start()
        self._dev_autostart_toggle_times: list[float] = []

        # Soft-deleted by default: Status, Pause, Toggle SLA, Ignore toast button. Dev mode reveals extra items.
        self.menu = self._build_menu()
        self.tray = pystray.Icon(APP_NAME, self.icon_img, APP_NAME, self.menu)
        self._ws_ok = False
        self._ws_pending = False

        if auto_start_enabled:
            setup_auto_start(True)

        if not (config.get("ws_url") or "").strip():
            threading.Thread(target=self._prompt_settings_first_run, daemon=True).start()
        else:
            self._continue_startup_after_ws_ready()

    def _on_ws_status(self, connected: bool, connecting: bool) -> None:
        global ws_connected, ws_connecting
        ws_connected = connected
        ws_connecting = connecting
        self._ws_ok = connected
        self._ws_pending = connecting

    def _build_menu(self) -> pystray.Menu:
        items: list[Any] = [
            item("Select users", self._select_users),
            item("Auto-start with Windows", self._toggle_autostart, checked=lambda _: auto_start_enabled),
        ]
        if dev_mode_enabled:
            items.append(item("Enable logging", self._toggle_verbose, checked=lambda _: VERBOSE_LOGGING))
            items.append(item(f"SLA period ({sla_interval_seconds}s)", self._open_sla_period_dialog))
            items.append(item("Disable dev mode", self._disable_dev_mode))
        items.append(item("Exit", self._exit))
        return pystray.Menu(*items)

    def _refresh_menu(self) -> None:
        self.menu = self._build_menu()
        self.tray.menu = self.menu
        self.tray.update_menu()

    def _record_dev_mode_toggle(self) -> None:
        now = time.time()
        self._dev_autostart_toggle_times = [
            t for t in self._dev_autostart_toggle_times
            if now - t <= DEV_MODE_UNLOCK_WINDOW_SECONDS
        ]
        self._dev_autostart_toggle_times.append(now)
        if not dev_mode_enabled and len(self._dev_autostart_toggle_times) >= DEV_MODE_UNLOCK_TOGGLE_COUNT:
            self._dev_autostart_toggle_times.clear()
            self._enable_dev_mode()

    def _enable_dev_mode(self) -> None:
        global dev_mode_enabled
        if dev_mode_enabled:
            return
        dev_mode_enabled = True
        save_config()
        logger.info("Developer mode enabled")
        self._refresh_menu()

    def _disable_dev_mode(self, _=None) -> None:
        global dev_mode_enabled, sla_interval_seconds, VERBOSE_LOGGING
        self._dev_autostart_toggle_times.clear()
        dev_mode_enabled = False
        sla_interval_seconds = DEFAULT_SLA_INTERVAL_SECONDS
        _restart_all_sla_timers_from_now()
        if VERBOSE_LOGGING:
            _apply_verbose_logging(False)
        else:
            VERBOSE_LOGGING = False
        save_config()
        logger.info("Developer mode disabled and reset to defaults")
        self._refresh_menu()

    def _status_label(self, _):
        if notifications_paused:
            return "NOTIFICATIONS PAUSED"
        if self._ws_pending:
            return "WebSocket: connecting…"
        if self._ws_ok:
            n = len(configured_assignee_ids())
            return f"Connected — {n} assignee(s)" if n else "Connected — select users"
        u = (config.get("ws_url") or "").strip()
        return "WebSocket: offline" if u else "Configure WebSocket URL"

    def _toggle_pause(self, _):
        global notifications_paused
        notifications_paused = not notifications_paused
        save_config()
        sla_scheduler.wake()

    def _toggle_sla(self, _):
        global enable_sla_reminders
        enable_sla_reminders = not enable_sla_reminders
        save_config()
        sla_scheduler.wake()
        logger.info("SLA reminders %s", "on" if enable_sla_reminders else "off")

    def _toggle_enrichment(self, _):
        global disable_enrichment
        disable_enrichment = not disable_enrichment
        save_config()
        logger.info("API enrichment %s", "disabled" if disable_enrichment else "enabled")

    def _toggle_verbose(self, _):
        if not dev_mode_enabled:
            return
        _apply_verbose_logging(not VERBOSE_LOGGING)
        save_config()
        self._refresh_menu()

    def _toggle_ignore_btn(self, _):
        global show_ignore_button
        show_ignore_button = not show_ignore_button
        save_config()
        logger.info("Ignore button %s", "shown" if show_ignore_button else "hidden")

    def _toggle_pending_btn(self, _):
        global show_pending_button
        show_pending_button = not show_pending_button
        save_config()
        logger.info("Set Pending button %s", "shown" if show_pending_button else "hidden")

    def _toggle_onhold_btn(self, _):
        global show_onhold_button
        show_onhold_button = not show_onhold_button
        save_config()
        logger.info("Set On-hold button %s", "shown" if show_onhold_button else "hidden")

    def _settings(self, _=None):
        threading.Thread(target=self._run_settings, daemon=True).start()

    def _run_settings(self):
        time.sleep(0.15)
        show_settings_dialog()
        load_config()
        self._hub.stop()
        time.sleep(0.3)
        self._hub = HubWebSocketClient(
            get_ws_url=lambda: str(config.get("ws_url", "")),
            get_assignee_ids=configured_assignee_ids,
            on_status=self._on_ws_status,
        )
        if configured_assignee_ids() and (config.get("ws_url") or "").strip():
            self._hub.start()

    def _select_users(self, _=None):
        threading.Thread(target=self._run_select_users, daemon=True).start()

    def _run_select_users(self):
        time.sleep(0.15)
        global selected_users
        previous_ids = set(configured_assignee_ids())
        new_sel = show_user_selection_dialog()
        selected_users = new_sel
        save_config()
        current_ids = set(configured_assignee_ids())
        added_ids = sorted(current_ids - previous_ids)
        removed_ids = sorted(previous_ids - current_ids)
        logger.info("User selection changed: previous=%s current=%s added=%s removed=%s",
                    sorted(previous_ids), sorted(current_ids), added_ids, removed_ids)
        _purge_deselected_user_state()
        if current_ids and (config.get("ws_url") or "").strip():
            self._hub.start()
        self._hub.push_subscribe()
        if added_ids:
            _scan_open_tickets_for_assignees(added_ids, "Selection scan")
        else:
            logger.info("Selection scan: no newly added assignee ids — skipping backfill")

    def _toggle_autostart(self, _):
        if setup_auto_start(not auto_start_enabled):
            self._record_dev_mode_toggle()
            self._refresh_menu()

    def _open_sla_period_dialog(self, _=None):
        threading.Thread(target=self._run_sla_period_dialog, daemon=True).start()

    def _run_sla_period_dialog(self) -> None:
        global sla_interval_seconds
        time.sleep(0.15)
        d = tk.Tk()
        d.withdraw()
        try:
            d.attributes("-topmost", True)
        except Exception:
            pass
        try:
            value = simpledialog.askinteger(
                f"Developer SLA Period — {APP_NAME}",
                "Set SLA period in seconds:",
                parent=d,
                initialvalue=sla_interval_seconds,
                minvalue=MIN_SLA_INTERVAL_SECONDS,
            )
        finally:
            d.destroy()
        if value is None:
            return
        sla_interval_seconds = _coerce_sla_interval_seconds(value)
        _restart_all_sla_timers_from_now()
        save_config()
        logger.info("Developer SLA period set to %ds", sla_interval_seconds)
        self._refresh_menu()

    def _exit(self, _=None):
        self._sla_stop.set()
        sla_scheduler.wake()
        self._hub.stop()
        save_config()
        self.tray.stop()

    def _prompt_settings_first_run(self):
        time.sleep(0.8)
        show_settings_dialog()
        load_config()
        self._continue_startup_after_ws_ready()

    def _continue_startup_after_ws_ready(self) -> None:
        """After WS URL exists: prompt for assignees if none saved; otherwise connect."""
        if not configured_assignee_ids():
            threading.Thread(target=self._prompt_users_first_run, daemon=True).start()
        else:
            self._maybe_start_after_setup()

    def _prompt_users_first_run(self):
        time.sleep(0.8)
        global selected_users
        selected_users = show_user_selection_dialog()
        save_config()
        hydrate_selected_users()
        self._maybe_start_after_setup()

    def _maybe_start_after_setup(self):
        if (config.get("ws_url") or "").strip() and configured_assignee_ids():
            self._hub.start()
        threading.Thread(target=self._delayed_startup_open_scan, daemon=True).start()

    def _delayed_startup_open_scan(self) -> None:
        time.sleep(2.0)
        run_startup_open_ticket_scan_once()

    def run(self) -> None:
        ensure_protocol_handler()
        self.tray.run()


def handle_command_line() -> str:
    if len(sys.argv) < 2:
        _v("handle_command_line: no args — normal startup")
        return "normal"
    arg = sys.argv[1]
    logger.info("handle_command_line: arg=%r", arg)
    if arg == "--fix-protocol":
        register_protocol_handler()
        return "exit"
    if arg.startswith("zendeskticket:") or "://" in arg:
        detach_or_hide_win_console()
        handle_protocol_url(arg)
        al = arg.lower()
        if getattr(sys, "frozen", False) or "ignore" in al or "pending/" in al or "onhold/" in al:
            return "exit"
    return "normal"


def main() -> None:
    detach_or_hide_win_console()
    preload_startup_runtime_flags()
    setup_logging()
    logger.info("=== start: argv=%s, frozen=%s, pid=%d ===", sys.argv, getattr(sys, "frozen", False), os.getpid())
    logger.info("Enable logging (debug to file)=%s", VERBOSE_LOGGING)
    mode = handle_command_line()
    if mode == "exit":
        logger.info("Exiting after protocol/command handling")
        sys.exit(0)
    TicketTracker.load_ignored_tickets()
    logger.info("Starting tray application")
    ZendeskTrayAppWs().run()
    logger.info("Tray application exited")


if __name__ == "__main__":
    main()

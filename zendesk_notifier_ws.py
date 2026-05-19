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
APP_VERSION = "2.6.3-ws"
# Toast group per ticket — used with ToastNotificationHistory.remove_group to dismiss banners / action center.
TOAST_GROUP_PREFIX = "zd-ws-ticket-"
APP_STATUS_TOAST_GROUP = "zd-ws-system"

APP_DATA_DIR = os.path.join(os.getenv("APPDATA", "."), f"{APP_NAME} WebSocket")
os.makedirs(APP_DATA_DIR, exist_ok=True)
_SESSION_TS = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE_PATH = os.path.join(APP_DATA_DIR, f"notifier_ws_{_SESSION_TS}.log")
CONFIG_FILE_PATH = os.path.join(APP_DATA_DIR, "config.json")
PENDING_IGNORE_FILE = os.path.join(APP_DATA_DIR, "pending_ignore.json")
PENDING_SLA_CLEAR_FILE = os.path.join(APP_DATA_DIR, "pending_sla_clear.json")
USERS_CACHE_FILE = os.path.join(APP_DATA_DIR, "users_cache.json")

DEFAULT_WS_URL = "wss://zendesk-notifier-hub.oleg-velikanov.workers.dev/ws"
NOTIFICATION_DURATION = "long"
DEFAULT_SLA_INTERVAL_SECONDS = 180  # same as former 3-minute default
SLA_EXPIRY_SECONDS = 900  # 15 minutes — after this, reminders keep the same interval but title stays "EXPIRED SLA"
SLA_FOCUS_SUPPRESS_RETRY_SECONDS = 30  # focused ticket tabs retry soon without consuming the SLA interval
FOCUS_WATCH_POLL_SECONDS = 1.0  # react quickly when the user switches to a ticket tab
SLA_FIRST_REMINDER_REFRESH = False  # re-fetch enrichment from Worker on the first SLA reminder
MIN_SLA_INTERVAL_SECONDS = 1
DEV_DEFAULT_USER_ID = 15259635129116

# Hard ceiling for clean shutdown. If `_exit` cleanup hangs (e.g. inside
# `WebSocketApp.close()` on a half-broken socket, antivirus blocking
# `config.json` writes, or pystray failing to leave its message loop), the
# watchdog forces `os._exit(1)` so the tray icon never lingers as a zombie.
EXIT_WATCHDOG_SECONDS = 6
# Step-level threshold for warning about a slow shutdown step in `_exit` logs.
EXIT_STEP_SLOW_SECONDS = 0.5
# After `on_close` fires, the WS loop must reach `run_forever()` return within
# this window. If it doesn't, the loop watchdog force-shuts the underlying
# socket so the loop unblocks and reconnects.
WS_LOOP_AFTER_CLOSE_TIMEOUT_SECONDS = 10
# How long the WS may be silent (no ping ack, no message, no successful
# reconnect) before the loop watchdog declares the connection a zombie and
# tears it down. Acts as a backstop for `ping_interval` / `ping_timeout`
# whenever websocket-client fails to enforce them on its own.
WS_LOOP_STALL_TIMEOUT_SECONDS = 75
# Cadence for the periodic "WS health" INFO heartbeat written by the loop
# watchdog. Lets a single line in the log answer "was the socket alive at
# 10:35?" without grepping for individual pongs.
WS_HEARTBEAT_INTERVAL_SECONDS = 300

ZENDESK_SUBDOMAIN_DEFAULT = "teltel"  # used only for open_ticket_in_chrome URL

logger = logging.getLogger("zendesk_ws")

# Flip to True for step-by-step debug logs (urllib3/requests stay at INFO when False).
VERBOSE_LOGGING = False


def _v(msg: str, *args: Any) -> None:
    """Verbose log — guarded by VERBOSE_LOGGING so every call can be silenced centrally."""
    if VERBOSE_LOGGING:
        logger.debug(msg, *args)


FOCUS_MATCH_LEN = 37


def _focus_toast_pause_enabled() -> bool:
    # `disable_focus_toast_pause` is a dev-only option: only honour it when
    # dev mode is also enabled. Without this gate, a leftover/manually-edited
    # `dev_disable_focus_toast_pause: true` in config.json would silently change
    # behaviour for normal users.
    return not (dev_mode_enabled and disable_focus_toast_pause)



def _focused_ticket_subject() -> str | None:
    """Read the foreground window title; return the subject snippet if a Zendesk ticket tab is focused."""
    try:
        import ctypes
        u32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(512)
        hwnd = u32.GetForegroundWindow()
        length = u32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value if length > 0 else ""
    except Exception:
        return None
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
    if not _focus_toast_pause_enabled():
        return False
    snippet = _focused_ticket_subject()
    if snippet is None:
        return False
    matched = subject[:len(snippet)] == snippet
    if matched:
        _v("_is_focus_suppressed: match — tab=%r vs subject=%r", snippet, subject[:len(snippet)])
    return matched


def _tracked_ticket_ids_matching_focus_snippet(snippet: str | None) -> list[int]:
    if not snippet:
        return []
    with sla_lock:
        snapshot = [
            (ticket_id, str(entry.get("subject") or ""))
            for ticket_id, entry in sla_tracker.tickets.items()
        ]
    return [ticket_id for ticket_id, subject in snapshot if subject[:len(snippet)] == snippet]


def _dismiss_toasts_for_focused_ticket_snippet(snippet: str | None, source: str) -> None:
    ticket_ids = _tracked_ticket_ids_matching_focus_snippet(snippet)
    if not ticket_ids:
        return
    logger.info(
        "%s: focused ticket tab %r — dismissing existing toasts for ticket(s) %s",
        source,
        snippet,
        ticket_ids,
    )
    for ticket_id in ticket_ids:
        dismiss_toasts_for_ticket(ticket_id)


def _dismiss_toasts_if_focus_suppressed(
    ticket_id: int | str,
    subject: str | None,
    source: str,
) -> bool:
    """Clear any visible toasts for the focused ticket and suppress new ones."""
    if not _is_focus_suppressed(subject):
        return False
    logger.info(
        "%s: ticket #%s SUPPRESSED (focused ticket tab) — dismissing existing toasts",
        source,
        ticket_id,
    )
    dismiss_toasts_for_ticket(ticket_id)
    return True


def focus_toast_cleanup_worker(stop: threading.Event) -> None:
    """Watch foreground ticket-tab changes and clear matching ticket toasts immediately."""
    _v("focus_toast_cleanup_worker: started (poll=%0.1fs)", FOCUS_WATCH_POLL_SECONDS)
    last_snippet: str | None = None
    while not stop.is_set():
        if not _focus_toast_pause_enabled():
            last_snippet = None
            stop.wait(FOCUS_WATCH_POLL_SECONDS)
            continue
        snippet = _focused_ticket_subject()
        if snippet != last_snippet:
            last_snippet = snippet
            _dismiss_toasts_for_focused_ticket_snippet(snippet, "focus_toast_cleanup_worker")
        stop.wait(FOCUS_WATCH_POLL_SECONDS)

# ----- Runtime globals -----
config: dict[str, Any] = {}
selected_users: list[dict[str, Any]] = []
ALL_USERS: list[dict[str, Any]] = []
auto_start_enabled = False
ws_connected = False
ws_connecting = False
enable_sla_reminders = True
sla_interval_seconds = DEFAULT_SLA_INTERVAL_SECONDS
dev_mode_enabled = False
dev_first_toast_only_other_users = False
dev_short_toast_for_other_users = False
disable_enrichment = False
show_ignore_button = False
show_pending_button = True
show_onhold_button = True
disable_focus_toast_pause = False

_thread_local = threading.local()


def _get_session() -> requests.Session:
    """Return a per-thread requests.Session (thread-safe connection pooling)."""
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        _thread_local.session = s
    return s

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
    """Return the session log file path for verbose/debug sessions.
    Reuses the same per-session file (LOG_FILE_PATH) so toggling verbose mode
    mid-session does not split logs across two files.
    """
    return LOG_FILE_PATH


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


def default_config() -> dict[str, Any]:
    return {
        "ws_url": DEFAULT_WS_URL,
        "zendesk_subdomain": ZENDESK_SUBDOMAIN_DEFAULT,
        "selected_user_ids": [],
        "auto_start": False,
        "dev_mode": False,
        "dev_logging_enabled": False,
        "dev_disable_focus_toast_pause": False,
        "dev_first_toast_only_other_users": False,
        "dev_short_toast_for_other_users": False,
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
        VERBOSE_LOGGING = bool(loaded.get("dev_logging_enabled", False))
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
    global config, selected_users, auto_start_enabled, enable_sla_reminders
    global VERBOSE_LOGGING, dev_mode_enabled, dev_first_toast_only_other_users
    global dev_short_toast_for_other_users
    global sla_interval_seconds, disable_enrichment, show_ignore_button
    global show_pending_button, show_onhold_button, disable_focus_toast_pause
    _v("load_config: reading %s", CONFIG_FILE_PATH)
    # Build the new config locally to avoid a race window where concurrent
    # readers (e.g. _send_subscribe on the WS thread) see empty defaults
    # between the old config being replaced and the disk merge completing.
    new_cfg = default_config()
    if os.path.isfile(CONFIG_FILE_PATH):
        try:
            with open(CONFIG_FILE_PATH, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                new_cfg.update(loaded)
                _v("load_config: merged %d key(s) from disk", len(loaded))
        except Exception as e:
            logger.error("load_config: %s", e)
    else:
        _v("load_config: no config file on disk, using defaults")
    if not str(new_cfg.get("zendesk_subdomain") or "").strip():
        new_cfg["zendesk_subdomain"] = ZENDESK_SUBDOMAIN_DEFAULT
    auto_start_enabled = bool(new_cfg.get("auto_start", False))

    # Config key "dev_mode" (renamed from legacy "dev_mode_enabled" so old installs
    # with that key do not accidentally inherit dev mode after upgrade).
    dev_mode_enabled = bool(new_cfg.get("dev_mode", False))
    new_cfg.pop("dev_mode_enabled", None)      # strip the old key on every load
    new_cfg.pop("dev_mode_reset_version", None)  # strip the old migration stamp

    # Enable logging is now available to all users regardless of dev mode.
    VERBOSE_LOGGING = bool(new_cfg.get("dev_logging_enabled", False))
    new_cfg.pop("notifications_paused", None)
    enable_sla_reminders = bool(new_cfg.get("enable_sla_reminders", True))
    # Load values from disk as-is. Dev-only options are gated at the runtime
    # use-site (see _focus_toast_pause_enabled, _handle_due_sla_ticket) so a
    # manual edit of config.json survives across launches even when dev_mode is
    # off — the option simply has no effect until dev_mode is also enabled.
    sla_interval_seconds = _coerce_sla_interval_seconds(
        new_cfg.get("sla_interval_seconds", DEFAULT_SLA_INTERVAL_SECONDS)
    )
    new_cfg.pop("sla_interval_minutes", None)
    disable_enrichment = False  # enrichment now handled by Worker; option soft-deleted
    show_ignore_button = False  # toast Ignore action soft-deleted; tray toggle removed
    show_pending_button = bool(new_cfg.get("show_pending_button", True))
    show_onhold_button = bool(new_cfg.get("show_onhold_button", True))
    disable_focus_toast_pause = bool(new_cfg.get("dev_disable_focus_toast_pause", False))
    dev_first_toast_only_other_users = bool(new_cfg.get("dev_first_toast_only_other_users", False))
    dev_short_toast_for_other_users = bool(new_cfg.get("dev_short_toast_for_other_users", False))
    new_cfg.pop("zendesk_focus_pause", None)
    new_cfg.pop("startup_user_prompt_done", None)
    new_cfg.pop("show_comment_input", None)
    # Atomic swap: concurrent readers always see either the old config
    # (still valid) or the fully-built new config — never empty defaults.
    config = new_cfg
    hydrate_selected_users()
    _v("load_config: done — sla=%s, dev=%s, sla_sec=%d, selected_users=%d",
       enable_sla_reminders, dev_mode_enabled, sla_interval_seconds, len(selected_users))


def save_config() -> None:
    global config
    try:
        config["selected_user_ids"] = normalize_assignee_id_list([u["id"] for u in selected_users])
        config["auto_start"] = auto_start_enabled
        # dev_mode is intentionally NOT overwritten here. load_config() seeds
        # config["dev_mode"] from disk; leaving it untouched means a manual edit
        # of config.json (setting "dev_mode": true while the app is running) is
        # preserved through the next save/exit cycle. _disable_dev_mode() is the
        # only code path that explicitly sets config["dev_mode"] = False.
        config.pop("dev_mode_enabled", None)  # remove legacy key on every save
        config["dev_logging_enabled"] = VERBOSE_LOGGING
        # Dev-only options are written as-is. The dev_mode_enabled gate is
        # applied at the runtime use-site so manual config.json edits are
        # preserved verbatim across save cycles (an option set to true with
        # dev_mode=false simply has no runtime effect until dev_mode is on).
        config["dev_disable_focus_toast_pause"] = disable_focus_toast_pause
        config["dev_first_toast_only_other_users"] = dev_first_toast_only_other_users
        config["dev_short_toast_for_other_users"] = dev_short_toast_for_other_users
        config.pop("notifications_paused", None)
        config["enable_sla_reminders"] = enable_sla_reminders
        config["sla_interval_seconds"] = sla_interval_seconds
        config.pop("sla_interval_minutes", None)
        config["disable_enrichment"] = disable_enrichment
        config["show_ignore_button"] = show_ignore_button
        config["show_pending_button"] = show_pending_button
        config["show_onhold_button"] = show_onhold_button
        config.pop("zendesk_focus_pause", None)
        config.pop("show_comment_input", None)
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
        if path.startswith("comment/"):
            raw_id = path.replace("comment/", "", 1).strip("/").strip()
            _v("handle_protocol_url: add-comment action for ticket %s", raw_id)
            try:
                return add_ticket_public_comment(int(raw_id), comment)
            except ValueError:
                logger.error("handle_protocol_url: bad comment ticket id %r", path)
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
    logger.info("setup_app_identity: APP_ID=%s frozen=%s", APP_ID, getattr(sys, "frozen", False))
    icon_path = None
    for name in ("icon.ico", "icon.png", "resources/icon.ico", "resources/icon.png"):
        p = resource_path(name)
        if os.path.isfile(p):
            icon_path = p
            break
    if not icon_path and getattr(sys, "frozen", False):
        icon_path = sys.executable
    logger.info("setup_app_identity: icon_path=%s", icon_path or "(not found)")
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\AppUserModelId\\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            if icon_path:
                winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
                winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)
            try:
                winreg.DeleteValue(key, "CustomActivator")
            except FileNotFoundError:
                pass
        logger.info("setup_app_identity: HKCU AUMID registry key written successfully")
    except Exception as e:
        logger.error("setup_app_identity: registry write failed: %s", e)

    _legacy_toast_activator_registry_cleanup()

    _ensure_start_menu_shortcut(icon_path)


def _legacy_toast_activator_registry_cleanup() -> None:
    """Remove toast CustomActivator CLSID keys from older installs (helper exe no longer shipped)."""
    clsid = "{aeae5e3a-93c1-48e1-8ab7-845fcbef104c}"
    base = f"Software\\Classes\\CLSID\\{clsid}"
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, f"{base}\\LocalServer32")
    except FileNotFoundError:
        pass
    except OSError:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, base)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _ps_single_quote(value: Any) -> str:
    """Return a PowerShell single-quoted string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def _ensure_start_menu_shortcut(icon_path: str | None) -> None:
    """Ensure Windows can resolve APP_ID to a Start Menu shortcut.

    The elevated Inno installer is the canonical owner of the Start Menu .lnk
    and stamps AppUserModelID there. At runtime we avoid "repairing" existing
    shortcuts because an admin-created / common Start Menu shortcut may be
    read-only for the tray process. If a correct shortcut exists, we are done.
    If shortcuts exist but lack the AUMID, we log a warning and let reinstall
    repair them. Only when no shortcut exists do we create a per-user fallback.
    """
    try:
        appdata = os.environ.get("APPDATA", "")
        programdata = os.environ.get("PROGRAMDATA", "")
        user_start_menu = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs")
        common_start_menu = os.path.join(programdata, "Microsoft", "Windows", "Start Menu", "Programs")
        fallback_lnk = os.path.join(user_start_menu, f"{APP_NAME} WS.lnk")
        candidates = [
            os.path.join(user_start_menu, f"{APP_NAME} WS.lnk"),
            os.path.join(user_start_menu, f"{APP_NAME} WS", f"{APP_NAME} WS.lnk"),
            os.path.join(common_start_menu, f"{APP_NAME} WS.lnk"),
            os.path.join(common_start_menu, f"{APP_NAME} WS", f"{APP_NAME} WS.lnk"),
        ]
        candidates = [p for p in candidates if p and os.path.isfile(p)]
        logger.info(
            "Start Menu AUMID check: user_start_menu=%r common_start_menu=%r candidates=%s",
            user_start_menu,
            common_start_menu,
            candidates,
        )

        exe_path = sys.executable if getattr(sys, "frozen", False) else win_gui_python_executable()
        icon_loc = f"{icon_path},0" if icon_path else f"{exe_path},0"
        args = "" if getattr(sys, "frozen", False) else f'"{os.path.abspath(__file__)}"'

        candidates_ps = ",".join(_ps_single_quote(p) for p in candidates)
        ps_script = rf"""
$aumid = "{APP_ID}"
$candidateLinks = @({candidates_ps})
$fallbackLink = {_ps_single_quote(fallback_lnk)}
$targetPath = {_ps_single_quote(exe_path)}
$shortcutArgs = {_ps_single_quote(args)}
$iconLocation = {_ps_single_quote(icon_loc)}
$description = {_ps_single_quote(APP_NAME)}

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
        public ushort vt; ushort r1,r2,r3;
        public IntPtr p; int p2;
        public PROPVARIANT(string value) {{
            vt = (ushort)VarEnum.VT_LPWSTR;
            p = Marshal.StringToCoTaskMemUni(value);
            p2 = 0; r1 = 0; r2 = 0; r3 = 0;
        }}
    }}
    [DllImport("ole32.dll")] static extern int PropVariantClear(ref PROPVARIANT v);
    public static string Get(string path) {{
        Type t = Type.GetTypeFromCLSID(new Guid("00021401-0000-0000-C000-000000000046"));
        object o = Activator.CreateInstance(t);
        ((IPersistFile)o).Load(path, 0);
        IPropertyStore ps = (IPropertyStore)o;
        PROPERTYKEY pkAumid; pkAumid.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); pkAumid.pid = 5;
        PROPVARIANT pv;
        ps.GetValue(ref pkAumid, out pv);
        if (pv.vt == (ushort)VarEnum.VT_LPWSTR && pv.p != IntPtr.Zero) {{
            string val = Marshal.PtrToStringUni(pv.p);
            PropVariantClear(ref pv);
            return val;
        }}
        return null;
    }}
    public static void Set(string path, string id) {{
        Type t = Type.GetTypeFromCLSID(new Guid("00021401-0000-0000-C000-000000000046"));
        object o = Activator.CreateInstance(t);
        ((IPersistFile)o).Load(path, 0);
        IPropertyStore ps = (IPropertyStore)o;
        PROPERTYKEY pkAumid; pkAumid.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); pkAumid.pid = 5;
        PROPVARIANT pvAumid = new PROPVARIANT(id);
        ps.SetValue(ref pkAumid, ref pvAumid);
        ps.Commit();
        PropVariantClear(ref pvAumid);
        ((IPersistFile)o).Save(path, true);
    }}
}}
"@

foreach ($lnk in @($candidateLinks)) {{
    try {{
        $existing = [LnkProps]::Get($lnk)
        if ($existing -eq $aumid) {{
            Write-Output ("AUMID_OK|" + $lnk)
            exit 0
        }}
        Write-Output ("AUMID_MISMATCH|" + $lnk + "|" + [string]$existing)
    }} catch {{
        Write-Output ("AUMID_READ_FAILED|" + $lnk + "|" + $_.Exception.Message)
    }}
}}

if (@($candidateLinks).Count -gt 0) {{
    Write-Output "AUMID_REINSTALL_REQUIRED"
    exit 2
}}

$fallbackDir = Split-Path -Parent $fallbackLink
if (!(Test-Path $fallbackDir)) {{
    New-Item -ItemType Directory -Force -Path $fallbackDir | Out-Null
}}
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($fallbackLink)
$s.TargetPath = $targetPath
$s.Arguments = $shortcutArgs
$s.IconLocation = $iconLocation
$s.Description = $description
$s.Save()
[LnkProps]::Set($fallbackLink, $aumid)
Write-Output ("AUMID_FALLBACK_CREATED|" + $fallbackLink)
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
        stdout_lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
        if stdout_lines:
            logger.info("Start Menu AUMID check result: %s", " | ".join(stdout_lines))
        if result.returncode == 0:
            marker = stdout_lines[-1] if stdout_lines else ""
            if marker.startswith("AUMID_OK|"):
                _v("Start Menu shortcut has correct AUMID: %s", marker.split("|", 1)[1])
            elif marker.startswith("AUMID_FALLBACK_CREATED|"):
                logger.info("Created per-user fallback Start Menu shortcut with AUMID: %s", marker.split("|", 1)[1])
            else:
                _v("Start Menu shortcut check completed: %s", marker or "(no output)")
            return
        if result.returncode == 2 and any(line == "AUMID_REINSTALL_REQUIRED" for line in stdout_lines):
            logger.warning(
                "Start Menu shortcut exists but is missing/wrong AUMID; skipping runtime repair to avoid access-denied. "
                "Run the elevated installer to recreate shortcuts. Details: %s",
                " | ".join(stdout_lines),
            )
            return
        logger.error(
            "Shortcut AUMID check failed (rc=%d): stdout=%s stderr=%s",
            result.returncode,
            " | ".join(stdout_lines),
            result.stderr.strip(),
        )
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

_ticket_processing_locks: dict[int, threading.Lock] = {}
_ticket_locks_guard = threading.Lock()


def _get_ticket_lock(ticket_id: int) -> threading.Lock:
    """Per-ticket lock that serialises open/not_open processing for the same ticket."""
    with _ticket_locks_guard:
        lock = _ticket_processing_locks.get(ticket_id)
        if lock is None:
            lock = threading.Lock()
            _ticket_processing_locks[ticket_id] = lock
        return lock


def _release_ticket_lock(ticket_id: int) -> None:
    """Evict the per-ticket lock if nobody else is waiting on it."""
    with _ticket_locks_guard:
        lock = _ticket_processing_locks.get(ticket_id)
        if lock is not None and not lock.locked():
            del _ticket_processing_locks[ticket_id]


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
                if not enable_sla_reminders:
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
_startup_open_scan_requested = False
_reconcile_scan_lock = threading.Lock()
_reconcile_scan_in_progress = False
_reconcile_scan_cooldown_until = 0.0
RECONCILE_SCAN_RETRY_DELAYS_SECONDS = [5, 10, 15, 20, 30, 60, 120]
RECONCILE_SCAN_TOTAL_ATTEMPTS = 1 + len(RECONCILE_SCAN_RETRY_DELAYS_SECONDS)
_push_subscribe_callback: Optional[Callable[[], None]] = None
RECONCILE_SCAN_SUCCESS_COOLDOWN_SECONDS = 15
# Set the first time any reconcile scan (Startup / Reconnect / Resume / Selection)
# succeeds. Until then, the SLA reminder worker defers toast fires because the
# local `ticket_state.json` cache may be stale: e.g. the previous session
# missed a `ticket.not_open` while offline / hung, so a startup-time SLA fire
# would notify about a ticket that's actually pending / on-hold / solved.
# The reconcile scan is the authoritative source — once it returns, stale
# tickets have already been removed and only true OPEN tickets remain.
_first_reconcile_scan_completed = threading.Event()
# Hard ceiling for the gate above: if the reconcile scan never succeeds
# (Worker down, no internet for the full retry budget, etc.), the SLA worker
# falls back to local state after this many seconds so legitimate reminders
# still fire eventually. Slightly larger than the worst-case retry budget
# (5 + 10 + 15 + 20 + 30 + 60 + 120 = 260s) so we don't trip mid-retry.
SLA_GATE_MAX_DEFER_SECONDS = 300
# Re-check interval when the SLA worker is gated. Short enough that legitimate
# reminders fire promptly after the scan succeeds (typical case: <5 s gate).
SLA_GATE_RECHECK_SECONDS = 5
# Wall-clock time when `sla_reminder_worker` first ran. Used by the gate to
# compute how long it has been deferring fires so the `SLA_GATE_MAX_DEFER_SECONDS`
# fallback can release reminders even if reconcile permanently fails.
_sla_worker_started_at: Optional[float] = None


def _scan_open_tickets_for_assignees(
    assignee_ids: list[int],
    scan_label: str,
    reconcile_tracked_tickets: bool = False,
    toast_only_new_tickets: bool = False,
) -> bool:
    """Call Worker /scan for the supplied assignee ids and seed toast/SLA state."""
    if not assignee_ids:
        logger.info("%s: no assignee ids configured — skipping", scan_label)
        return False

    base = _worker_base_url()
    ids_param = ",".join(str(a) for a in assignee_ids)
    scan_url = f"{base}/scan?assignee_ids={ids_param}"
    logger.info("%s: calling %s", scan_label, scan_url)

    TicketTracker.load_ignored_tickets()
    check_and_process_pending_local_actions()

    try:
        r = _get_session().get(scan_url, timeout=120)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.error("%s: Worker /scan request failed: %s", scan_label, e)
        return False

    tickets_list = data.get("tickets") or []
    logger.info("%s: Worker returned %d ticket(s)", scan_label, len(tickets_list))

    with sla_lock:
        tracked_ids_before_scan = set(sla_tracker.tickets.keys())

    scanned_ids: set[int] = set()
    scanned_assignee_ids = set(assignee_ids)
    toasts_shown = 0
    for t in tickets_list:
        try:
            tid = int(str(t.get("ticket_id")))
        except (TypeError, ValueError):
            continue
        scanned_ids.add(tid)
        if tid in TicketTracker.ignored_tickets:
            _v("%s: ticket #%s ignored — skip", scan_label, tid)
            continue

        subject = str(t.get("subject") or "(No Subject)")
        t_assignee = t.get("assignee_id")
        t_requester = t.get("requester_id")
        assignee_name = assignee_display_name(t_assignee)

        # Prefer the requester's last public comment time over `updated_at`:
        # `updated_at` is bumped by every change (including a reassignment),
        # which would otherwise make a long-overdue ticket masquerade as
        # fresh after it changes hands. Take whichever signal yields the
        # larger elapsed value so the toast type matches the actual wait.
        elapsed_sec = _elapsed_seconds_since_iso(
            t.get("latest_comment_created_at"),
            t.get("updated_at"),
        )
        toast_type, title, _scan_last_reminder_sec = _resolve_open_toast_state(elapsed_sec, subject)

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
            "last_reminder_sec": _scan_last_reminder_sec,
            "logical_elapsed_sec": elapsed_sec,
            "subject": subject,
            "assignee_id": t_assignee,
            "assigned_name": assignee_name,
            "requester_id": t_requester,
            "requester_email": requester_email,
            "requester_name": requester_name,
            "latest_msg_snippet": snippet,
        }
        already_tracked_now = False
        with sla_lock:
            already_tracked_now = tid in sla_tracker.tickets
            sla_tracker.tickets[tid] = entry

        if toast_only_new_tickets and (tid in tracked_ids_before_scan or already_tracked_now):
            _v("%s: ticket #%s already tracked before/during re-scan — refreshed without toast", scan_label, tid)
            continue

        if _dismiss_toasts_if_focus_suppressed(tid, subject, scan_label):
            continue

        contact = _format_contact_line(requester_email, t_requester, requester_name)
        lines = [f"Assigned to: {assignee_name}"]
        if contact:
            lines.append(contact)
        if snippet:
            lines.append(f"Latest Message: {snippet}")
        create_toast_notification(tid, title, "\n".join(lines), toast_type, assignee_id=t_assignee)
        toasts_shown += 1
        time.sleep(0.3)

    stale_ids: list[int] = []
    with sla_lock:
        if reconcile_tracked_tickets:
            for tid, entry in sla_tracker.tickets.items():
                if tid in scanned_ids:
                    continue
                cached_aid = entry.get("assignee_id")
                if cached_aid is not None:
                    try:
                        if int(cached_aid) not in scanned_assignee_ids:
                            continue
                    except (TypeError, ValueError):
                        continue
                stale_ids.append(tid)
        if stale_ids:
            for tid in stale_ids:
                sla_tracker.tickets.pop(tid, None)
            sla_tracker.save_state()
        else:
            sla_tracker.save_state()
        tracked_ids = sorted(sla_tracker.tickets.keys())

    if stale_ids:
        for tid in stale_ids:
            dismiss_toasts_for_ticket(tid)
            ticket_left_open_cleanup(tid)
        logger.info("%s: cleared %d stale local SLA ticket(s) missing from Worker open scan: %s",
                    scan_label, len(stale_ids), sorted(stale_ids))

    sla_scheduler.rebuild_from_tracker()
    logger.info("%s done: %d ticket(s) from Worker, %d toast(s) shown, tracked ids=%s",
                scan_label, len(tickets_list), toasts_shown, tracked_ids)
    return True


def _run_reconcile_open_ticket_scan(scan_label: str, toast_only_new_tickets: bool = False) -> bool:
    """Fetch the authoritative open-ticket list and reconcile local SLA tracking."""
    load_config()
    if _push_subscribe_callback is not None:
        _push_subscribe_callback()
    aids = configured_assignee_ids()
    if not aids:
        logger.info("%s: no assignee ids configured — clearing any local SLA state", scan_label)
        _purge_deselected_user_state()
        return True
    return _scan_open_tickets_for_assignees(
        aids,
        scan_label,
        reconcile_tracked_tickets=True,
        toast_only_new_tickets=toast_only_new_tickets,
    )


def _reconcile_open_ticket_scan_worker(scan_label: str, toast_only_new_tickets: bool) -> None:
    global _reconcile_scan_in_progress, _reconcile_scan_cooldown_until

    attempt_number = 1

    while True:
        success = _run_reconcile_open_ticket_scan(scan_label, toast_only_new_tickets=toast_only_new_tickets)
        if success:
            with _reconcile_scan_lock:
                _reconcile_scan_in_progress = False
                _reconcile_scan_cooldown_until = time.time() + RECONCILE_SCAN_SUCCESS_COOLDOWN_SECONDS
            # Releases the SLA reminder worker's startup gate so legitimate
            # reminders fire from now on; stale tickets have already been
            # cleared from `sla_tracker` by `_scan_open_tickets_for_assignees`.
            if not _first_reconcile_scan_completed.is_set():
                _first_reconcile_scan_completed.set()
                # Wake the SLA scheduler so any deferred tickets are re-evaluated
                # immediately instead of waiting for `SLA_GATE_RECHECK_SECONDS`.
                sla_scheduler.wake()
            logger.info(
                "%s: reconcile scan succeeded — suppressing duplicate re-scans for %ds",
                scan_label,
                RECONCILE_SCAN_SUCCESS_COOLDOWN_SECONDS,
            )
            return

        if attempt_number >= RECONCILE_SCAN_TOTAL_ATTEMPTS:
            logger.error("%s: reconcile scan failed after %d attempts", scan_label, RECONCILE_SCAN_TOTAL_ATTEMPTS)
            show_app_status_toast(
                "Zendesk Sync Failed",
                f"{scan_label} failed after {RECONCILE_SCAN_TOTAL_ATTEMPTS} attempts. Please restart the app.",
                notification_type="new",
            )
            with _reconcile_scan_lock:
                _reconcile_scan_in_progress = False
            return

        retry_delay = RECONCILE_SCAN_RETRY_DELAYS_SECONDS[attempt_number - 1]
        logger.warning(
            "%s: reconcile scan attempt %d/%d failed — retrying in %ds",
            scan_label,
            attempt_number,
            RECONCILE_SCAN_TOTAL_ATTEMPTS,
            retry_delay,
        )
        time.sleep(retry_delay)
        attempt_number += 1


def request_reconcile_open_ticket_scan(scan_label: str, toast_only_new_tickets: bool = False) -> bool:
    global _reconcile_scan_in_progress, _reconcile_scan_cooldown_until

    with _reconcile_scan_lock:
        if _reconcile_scan_in_progress:
            logger.info("%s: reconcile scan already active — coalescing duplicate trigger", scan_label)
            return False
        remaining = _reconcile_scan_cooldown_until - time.time()
        if remaining > 0:
            logger.info("%s: reconcile scan suppressed by %ds cooldown", scan_label, max(1, round(remaining)))
            return False
        _reconcile_scan_in_progress = True

    threading.Thread(
        target=_reconcile_open_ticket_scan_worker,
        args=(scan_label, toast_only_new_tickets),
        daemon=True,
    ).start()
    return True


def run_startup_open_ticket_scan_once() -> None:
    """Queue the startup reconcile scan once; retries are handled by the scan worker."""
    global _startup_open_scan_requested
    with _startup_open_scan_lock:
        if _startup_open_scan_requested:
            _v("Startup scan: already in progress — skip duplicate request")
            return
        _startup_open_scan_requested = True
    request_reconcile_open_ticket_scan("Startup scan", toast_only_new_tickets=False)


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
        r = _get_session().put(url, json=payload, timeout=30)
        r.raise_for_status()
        logger.info("Set ticket %s to %s via Worker (comment=%s)",
                    ticket_id, status, "yes" if "comment" in payload else "no")
        dismiss_toasts_for_ticket(ticket_id)
        # Toast status actions run through short-lived protocol handler processes, so queue
        # the SLA removal for the long-running tray app instead of rewriting ticket_state.json here.
        if not write_pending_sla_clear(ticket_id):
            logger.warning("set_ticket_status(%s, %s): failed to queue pending SLA clear", ticket_id, status)
        return True
    except Exception as e:
        logger.error("set_ticket_status(%s, %s): %s", ticket_id, status, e)
        return False


def add_ticket_public_comment(ticket_id: int, comment: str | None) -> bool:
    """Add a public comment via Worker without changing status."""
    trimmed = (comment or "").strip()
    if not trimmed:
        logger.warning("add_ticket_public_comment(%s): empty comment ignored", ticket_id)
        return False

    load_config()
    base = _worker_base_url()
    url = f"{base}/tickets/{ticket_id}/comment"
    payload: dict[str, Any] = {
        "comment": trimmed,
        "public_comment": True,
    }
    try:
        r = _get_session().post(url, json=payload, timeout=30)
        r.raise_for_status()
        logger.info("Added public comment to ticket %s via Worker", ticket_id)
        return True
    except Exception as e:
        logger.error("add_ticket_public_comment(%s): %s", ticket_id, e)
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


def _elapsed_seconds_since_iso(*candidates: Any) -> int:
    """Best-effort 'how long ago was this?' for a list of ISO 8601 timestamps.

    Returns the **largest** elapsed value across the candidates (i.e. the
    oldest timestamp wins) so a stale requester message takes precedence over
    a freshly-updated `updated_at` that was bumped by a no-op change such as
    a reassignment. Unparseable / empty candidates contribute 0.

    Negative deltas (clock skew) are clamped to 0.
    """
    best = 0
    now = datetime.now(timezone.utc)
    for raw in candidates:
        if not raw:
            continue
        s = str(raw).strip()
        if not s:
            continue
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        delta = int((now - dt).total_seconds())
        if delta > best:
            best = delta
    return max(0, best)


def _resolve_open_toast_state(elapsed_sec: int, subject: str) -> tuple[str, str, int]:
    """Return (toast_type, title, last_reminder_sec) for an OPEN ticket whose
    'waiting since' age is `elapsed_sec`.

    Mirrors the in-scan SLA branch so push-driven toasts (`process_ticket_open_push`)
    and scan-driven toasts (`_scan_open_tickets_for_assignees`) stay consistent
    when a reassigned-OPEN ticket reaches a new assignee long after the
    requester's last message — what used to be a misleading "new" toast now
    surfaces as `SLA REMINDER` / `EXPIRED SLA` so the agent immediately sees
    the breach context.
    """
    if elapsed_sec >= SLA_EXPIRY_SECONDS:
        return "sla", f"EXPIRED SLA: {subject}", elapsed_sec
    if elapsed_sec >= sla_interval_seconds:
        intervals_passed = elapsed_sec // sla_interval_seconds
        display_min = max(1, round((intervals_passed * sla_interval_seconds) / 60))
        return "sla", f"SLA REMINDER - {display_min} MIN: {subject}", elapsed_sec
    return "new", f"New Zendesk Ticket: {subject}", 0


def process_ticket_open_push(data: dict[str, Any]) -> None:
    """Background: enrich + toast + SLA tracking.

    All enrichment (requester_email, requester_name, latest_comment_body) comes from
    the Cloudflare Worker — zero Zendesk API calls from the client on this path.
    """
    _v("process_ticket_open_push: received data keys=%s", list(data.keys()))
    try:
        ticket_id = int(str(data.get("ticket_id")))
    except (TypeError, ValueError):
        logger.error("process_ticket_open_push: bad ticket_id in data: %r", data.get("ticket_id"))
        return

    with _get_ticket_lock(ticket_id):
        _v("process_ticket_open_push: ticket #%s, subject=%r", ticket_id, data.get("subject"))
        TicketTracker.load_ignored_tickets()
        check_and_process_pending_local_actions()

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

        # Worker stamps the selected public comment's `created_at` so we can
        # reconstruct "waiting since when" for tickets reaching the new
        # assignee long after the requester's message arrived (e.g. a
        # mid-flight reassignment of an already-overdue OPEN ticket). When
        # the field is missing (older Worker / no public comments yet) we
        # fall back to "fresh ticket" semantics.
        latest_comment_created_at = data.get("latest_comment_created_at") or ""
        elapsed_sec = _elapsed_seconds_since_iso(latest_comment_created_at)
        toast_type, title, last_reminder_sec = _resolve_open_toast_state(elapsed_sec, subject)
        if elapsed_sec > 0:
            logger.info(
                "process_ticket_open_push: ticket #%s elapsed_sec=%d (latest_comment_created_at=%s) → toast_type=%s",
                ticket_id, elapsed_sec, latest_comment_created_at, toast_type,
            )

        with sla_lock:
            sla_tracker.tickets[ticket_id] = {
                "open_time": time.time() - elapsed_sec,
                "last_reminder_sec": last_reminder_sec,
                "logical_elapsed_sec": elapsed_sec,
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

        if _dismiss_toasts_if_focus_suppressed(ticket_id, subject, "process_ticket_open_push"):
            return

        contact = _format_contact_line(requester_email, requester_id_from_push, requester_name)
        logger.info("process_ticket_open_push: ticket #%s toast — contact=%r, snippet_len=%d",
                    ticket_id, contact, len(snippet))
        lines = [f"Assigned to: {assigned_name}"]
        if contact:
            lines.append(contact)
        if snippet:
            lines.append(f"Latest Message: {snippet}")
        create_toast_notification(ticket_id, title, "\n".join(lines), toast_type, assignee_id=assignee_from_push)
    _release_ticket_lock(ticket_id)


def process_ticket_not_open_push(data: dict[str, Any]) -> None:
    """ticket.not_open from hub (pending/hold/solved/closed): dismiss toasts, clear SLA + ignore."""
    try:
        ticket_id = int(str(data.get("ticket_id")))
    except (TypeError, ValueError):
        logger.error("process_ticket_not_open_push: bad ticket_id in data: %r", data.get("ticket_id"))
        return

    with _get_ticket_lock(ticket_id):
        status = str(data.get("status") or data.get("type", "")).lower()
        logger.info("ticket.not_open for #%s (status=%s) — clearing SLA/toasts", ticket_id, status)

        # Reassignment cleanup targets the *previous* assignee.  If the open
        # for the new assignee already won the per-ticket lock race, the SLA
        # entry now belongs to the new agent — this cleanup is stale, skip it.
        if status == "reassigned":
            cleanup_aid = data.get("assignee_id")
            if cleanup_aid is not None:
                with sla_lock:
                    entry = sla_tracker.tickets.get(ticket_id)
                if entry is not None:
                    tracked_aid = entry.get("assignee_id")
                    if tracked_aid is not None and str(tracked_aid) != str(cleanup_aid):
                        logger.info(
                            "ticket.not_open for #%s — stale reassignment cleanup "
                            "(SLA tracks assignee %s, cleanup for %s) — skip",
                            ticket_id, tracked_aid, cleanup_aid,
                        )
                        return

        dismiss_toasts_for_ticket(ticket_id)

        TicketTracker.load_ignored_tickets()
        check_and_process_pending_local_actions()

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
    _release_ticket_lock(ticket_id)


def _sla_refresh_snippet(ticket_id: int, requester_id: Any, tracker: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """On the first SLA reminder, re-fetch enrichment from the Worker to get an up-to-date comment."""
    try:
        base = _worker_base_url()
        params = f"ticket_id={ticket_id}"
        if requester_id is not None:
            params += f"&requester_id={requester_id}"
        url = f"{base}/enrich?{params}"
        _v("_sla_refresh_snippet: calling %s", url)
        r = _get_session().get(url, timeout=30)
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
    check_and_process_pending_local_actions()

    with sla_lock:
        current = sla_tracker.tickets.get(ticket_id)
        tracker = dict(current) if current is not None else None
    if tracker is None:
        sla_scheduler.cancel_ticket(ticket_id)
        return

    if not enable_sla_reminders:
        sla_scheduler.schedule_ticket(ticket_id, time.time())
        return

    # Startup race guard: the local `ticket_state.json` cache may be stale
    # (e.g. the previous session was hung at exit and missed a `ticket.not_open`
    # for this ticket while it was set to pending/hold/solved in Zendesk).
    # Firing an SLA toast now would notify about a ticket that's no longer OPEN
    # — the reconcile scan running concurrently will clear it within seconds.
    # Defer until the first reconcile scan succeeds. Fall back to local state
    # after `SLA_GATE_MAX_DEFER_SECONDS` so legitimate reminders still fire if
    # reconcile is permanently broken (Worker down / no internet for the full
    # retry budget).
    if not _first_reconcile_scan_completed.is_set():
        gate_started = _sla_worker_started_at or time.time()
        gate_elapsed = time.time() - gate_started
        if gate_elapsed < SLA_GATE_MAX_DEFER_SECONDS:
            _v(
                "sla_reminder_worker: ticket #%s — deferring toast: first reconcile scan not yet completed "
                "(gate_elapsed=%.1fs, max_defer=%ds)",
                ticket_id, gate_elapsed, SLA_GATE_MAX_DEFER_SECONDS,
            )
            sla_scheduler.schedule_ticket(ticket_id, time.time() + SLA_GATE_RECHECK_SECONDS)
            return
        logger.warning(
            "sla_reminder_worker: ticket #%s — first reconcile scan still incomplete after %.0fs; "
            "falling back to local SLA state (toast may be stale until reconcile recovers)",
            ticket_id, gate_elapsed,
        )

    cached_aid = tracker.get("assignee_id")

    # Dev option: skip all SLA reminders for tickets assigned to non-default users.
    # Only the first toast (from the open push or startup scan) is shown.
    # Gated by dev_mode_enabled so the option has no effect for normal users
    # even if `dev_first_toast_only_other_users: true` is left in config.json.
    if dev_mode_enabled and dev_first_toast_only_other_users and cached_aid is not None:
        try:
            if int(cached_aid) != DEV_DEFAULT_USER_ID:
                _v(
                    "sla_reminder_worker: ticket #%s assigned to non-default user %s — "
                    "first-toast-only mode, skipping SLA reminder",
                    ticket_id, cached_aid,
                )
                sla_scheduler.cancel_ticket(ticket_id)
                return
        except (TypeError, ValueError):
            pass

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
        completed_bucket_sec = max(
            _sla_logical_step_seconds(),
            (logical_elapsed_after // _sla_logical_step_seconds()) * _sla_logical_step_seconds(),
        )
        elapsed_minutes = max(1, round(completed_bucket_sec / 60))
        title = f"SLA REMINDER - {elapsed_minutes} MIN: {subject}"
        _v(
            "sla_reminder_worker: ticket #%s SLA reminder at logical=%ds bucket=%ds (%d min)",
            ticket_id,
            logical_elapsed_after,
            completed_bucket_sec,
            elapsed_minutes,
        )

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

    if _dismiss_toasts_if_focus_suppressed(ticket_id, subject, "sla_reminder_worker"):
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
    create_toast_notification(ticket_id, title, "\n".join(sla_lines), "sla", assignee_id=cached_aid)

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
    global _sla_worker_started_at
    _sla_worker_started_at = time.time()
    _v("sla_reminder_worker: started (interval=%ds, expiry=%ds)", sla_interval_seconds, SLA_EXPIRY_SECONDS)
    sla_scheduler.rebuild_from_tracker()
    while not stop.is_set():
        ticket_id = sla_scheduler.wait_for_due_ticket(stop)
        if ticket_id is None:
            break
        try:
            _handle_due_sla_ticket(ticket_id)
        except Exception:
            logger.exception("sla_reminder_worker: unhandled error processing ticket #%s", ticket_id)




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
        TicketTracker.load_ignored_tickets()
        if TicketTracker.ignored_tickets:
            logger.info("Clearing all %d ignore flag(s) — no users selected", len(TicketTracker.ignored_tickets))
            TicketTracker.ignored_tickets.clear()
            TicketTracker.save_ignored_tickets()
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
        TicketTracker.load_ignored_tickets()
        ignores_cleared = 0
        for tid in to_remove:
            if tid in TicketTracker.ignored_tickets:
                TicketTracker.ignored_tickets.discard(tid)
                ignores_cleared += 1
        if ignores_cleared:
            TicketTracker.save_ignored_tickets()
        logger.info("Purged %d ticket(s) from SLA tracker after user selection change (cleared %d ignore flag(s))",
                     len(to_remove), ignores_cleared)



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


def write_pending_sla_clear(ticket_id: str | int) -> bool:
    try:
        pending: list[str] = []
        if os.path.isfile(PENDING_SLA_CLEAR_FILE):
            with open(PENDING_SLA_CLEAR_FILE, encoding="utf-8") as f:
                pending = json.load(f)
            if not isinstance(pending, list):
                pending = []
        s = str(ticket_id)
        if s not in pending:
            pending.append(s)
        with open(PENDING_SLA_CLEAR_FILE, "w", encoding="utf-8") as f:
            json.dump(pending, f)
        return True
    except Exception as e:
        logger.error("write_pending_sla_clear: %s", e)
        return False


def check_and_process_pending_sla_clears() -> None:
    if not os.path.isfile(PENDING_SLA_CLEAR_FILE):
        return
    try:
        with open(PENDING_SLA_CLEAR_FILE, encoding="utf-8") as f:
            pending = json.load(f)
        if not isinstance(pending, list):
            pending = []

        clear_ids: list[int] = []
        for tid in pending:
            try:
                clear_ids.append(int(tid))
            except ValueError:
                pass

        removed_ids: list[int] = []
        if clear_ids:
            for ticket_id in clear_ids:
                dismiss_toasts_for_ticket(ticket_id)
            with sla_lock:
                for ticket_id in clear_ids:
                    if ticket_id in sla_tracker.tickets:
                        removed_ids.append(ticket_id)
                    sla_tracker.tickets.pop(ticket_id, None)
                if removed_ids:
                    sla_tracker.save_state()
            if removed_ids:
                sla_scheduler.rebuild_from_tracker()
            for ticket_id in clear_ids:
                ticket_left_open_cleanup(ticket_id)
            logger.info("Processed %d pending SLA clear ticket(s): %s", len(clear_ids), sorted(clear_ids))

        os.remove(PENDING_SLA_CLEAR_FILE)
    except Exception as e:
        logger.error("pending sla clear: %s", e)
        try:
            os.remove(PENDING_SLA_CLEAR_FILE)
        except OSError:
            pass


def check_and_process_pending_local_actions() -> None:
    check_and_process_pending_ignores()
    check_and_process_pending_sla_clears()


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
    assignee_id: Any = None,
) -> bool:
    ensure_protocol_handler()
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
    action_lines: list[str] = []
    if show_pending_button:
        action_lines.append(
            f'    <action content="Set Pending" arguments="zendeskticket://pending/{tid}" activationType="protocol"/>'
        )
    if show_onhold_button:
        action_lines.append(
            f'    <action content="Set On-hold" arguments="zendeskticket://onhold/{tid}" activationType="protocol"/>'
        )

    # Dev option: shrink toast duration to Windows minimum (`"short"`, ~5 s)
    # for tickets whose assignee is not the configured default user. Honoured
    # only when dev mode is also enabled so a leftover setting in config.json
    # has no effect for normal users. Stacks independently with the
    # `dev_first_toast_only_other_users` option.
    duration = NOTIFICATION_DURATION
    if dev_mode_enabled and dev_short_toast_for_other_users and assignee_id is not None:
        try:
            if int(assignee_id) != DEV_DEFAULT_USER_ID:
                duration = "short"
                logger.info(
                    "create_toast_notification: ticket=%s short duration applied (assignee=%s != default %s)",
                    tid, assignee_id, DEV_DEFAULT_USER_ID,
                )
        except (TypeError, ValueError):
            pass
    toast_open = (
        f'<toast launch="{protocol_url}" activationType="protocol" '
        f'duration="{duration}" tag="{toast_tag}" group="{toast_group_esc}">'
    )
    input_xml = ""
    actions = ""
    if input_xml or action_lines:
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
        notifier = ToastNotificationManager.create_toast_notifier(APP_ID)
        setting = getattr(getattr(notifier, "setting", None), "name", None) or getattr(notifier, "setting", None)
        logger.info(
            "create_toast_notification: notifier ready ticket=%s type=%s setting=%s APP_ID=%s",
            tid, notification_type, setting, APP_ID,
        )
        notifier.show(toast)
        _v("create_toast_notification: shown ticket=%s type=%s group=%s", tid, notification_type, toast_group)
        return True
    except Exception as e:
        logger.error("create_toast_notification FAILED: ticket=%s type=%s error=%s", tid, notification_type, e)
        logger.error("create_toast_notification: APP_ID=%s toast_xml=%s", APP_ID, toast_xml)
        return False


def show_app_status_toast(
    title: str,
    message: str,
    notification_type: str = "new",
) -> bool:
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
    toast_group = APP_STATUS_TOAST_GROUP
    toast_tag = saxutils.escape(notification_type)
    toast_group_esc = saxutils.escape(toast_group)
    toast_xml = f"""<toast duration="{NOTIFICATION_DURATION}" tag="{toast_tag}" group="{toast_group_esc}">
  <visual><binding template="ToastGeneric">
      <text>{title}</text>
      <text>{message}</text>
      {image_xml}
    </binding></visual>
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
        notifier = ToastNotificationManager.create_toast_notifier(APP_ID)
        setting = getattr(getattr(notifier, "setting", None), "name", None) or getattr(notifier, "setting", None)
        logger.info(
            "show_app_status_toast: notifier ready type=%s setting=%s APP_ID=%s",
            notification_type, setting, APP_ID,
        )
        notifier.show(toast)
        logger.info("show_app_status_toast: shown type=%s group=%s", notification_type, toast_group)
        return True
    except Exception as e:
        logger.error("show_app_status_toast FAILED: type=%s error=%s", notification_type, e)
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
        r = _get_session().get(url, timeout=60)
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


class WindowsResumeMonitor:
    """Listen for Windows suspend/resume notifications via PowrProf callbacks."""

    DEVICE_NOTIFY_CALLBACK = 0x00000002
    PBT_APMRESUMESUSPEND = 0x0007
    PBT_APMRESUMEAUTOMATIC = 0x0012

    def __init__(self, on_resume: Callable[[], None]) -> None:
        self._on_resume = on_resume
        self._powrprof: Any = None
        self._callback: Any = None
        self._subscribe_params: Any = None
        self._registration = None

    def start(self) -> None:
        if self._registration is not None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            powrprof = ctypes.WinDLL("PowrProf", use_last_error=True)

            CALLBACK = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID)

            class DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS(ctypes.Structure):
                _fields_ = [
                    ("Callback", CALLBACK),
                    ("Context", wintypes.LPVOID),
                ]

            @CALLBACK
            def power_callback(context: Any, event_type: int, setting: Any) -> int:
                del context, setting
                if event_type in (
                    self.PBT_APMRESUMEAUTOMATIC,
                    self.PBT_APMRESUMESUSPEND,
                ):
                    logger.info("Windows resume event received (type=%s)", int(event_type))
                    try:
                        self._on_resume()
                    except Exception:
                        logger.exception("Windows resume callback failed")
                return 0

            params = DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS()
            params.Callback = power_callback
            params.Context = None

            registration = ctypes.c_void_p()
            powrprof.PowerRegisterSuspendResumeNotification.argtypes = [
                wintypes.DWORD,
                wintypes.LPVOID,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            powrprof.PowerRegisterSuspendResumeNotification.restype = wintypes.DWORD
            result = powrprof.PowerRegisterSuspendResumeNotification(
                self.DEVICE_NOTIFY_CALLBACK,
                ctypes.cast(ctypes.pointer(params), wintypes.LPVOID),
                ctypes.byref(registration),
            )
            if result != 0:
                raise ctypes.WinError(result)

            powrprof.PowerUnregisterSuspendResumeNotification.argtypes = [ctypes.c_void_p]
            powrprof.PowerUnregisterSuspendResumeNotification.restype = wintypes.DWORD

            self._powrprof = powrprof
            self._callback = power_callback
            self._subscribe_params = params
            self._registration = registration
            logger.info("WindowsResumeMonitor: registered PowrProf suspend/resume callback")
        except Exception as e:
            logger.warning("WindowsResumeMonitor unavailable: %s", e)
            self._powrprof = None
            self._callback = None
            self._subscribe_params = None
            self._registration = None

    def stop(self) -> None:
        registration = self._registration
        powrprof = self._powrprof
        if registration is None or powrprof is None:
            return
        try:
            result = powrprof.PowerUnregisterSuspendResumeNotification(registration)
            if result != 0:
                logger.warning("WindowsResumeMonitor.stop: unregister failed rc=%s", result)
        except Exception as e:
            logger.warning("WindowsResumeMonitor.stop: %s", e)
        finally:
            self._registration = None
            self._powrprof = None
            self._callback = None
            self._subscribe_params = None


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
        # Reference to the active `WebSocketApp` so the loop watchdog can reach
        # the underlying raw socket and force-shutdown it when `run_forever()`
        # gets stuck after `on_close` (observed pattern: log shows
        # "WS: disconnected from hub" then nothing — no "Reconnecting in 5s…").
        self._app: Any = None
        # Set by `on_close` to detect a `run_forever()` that fired the close
        # callback but never returned. The watchdog tears down the raw socket
        # to unblock it.
        self._closed_fired_at: Optional[float] = None
        # Best-effort liveness signal: bumped on connect, message, pong, and
        # successful subscribe. The stall watchdog uses it; the heartbeat
        # log surfaces it for offline triage.
        self._last_activity_at: float = 0.0
        # Per-connection-cycle counters reset on each `on_open`. Surfaced in
        # the periodic "WS health" heartbeat so a single log line can answer
        # "is the socket actually receiving anything?".
        self._connect_started_at: Optional[float] = None
        self._msgs_received: int = 0
        self._pongs_received: int = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="HubWebSocket")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            w = self._ws
            app = self._app
            self._ws = None
        # Order matters: shutting down the raw socket FIRST unblocks any pending
        # `socket.send()` or `socket.recv()` inside `WebSocketApp.run_forever()`
        # / `WebSocket.close()`. websocket-client's `close()` performs a sync
        # close handshake that calls `socket.send()` followed by `socket.recv()`
        # with a 3 s timeout — but on a half-broken connection (Cloudflare RST,
        # NAT timeout, sleep/resume) `send()` can block far longer than that.
        # `shutdown(SHUT_RDWR)` makes both calls return EOF immediately so the
        # subsequent `close()` finishes promptly.
        target_app = app if app is not None else w
        self._force_close_raw_socket(target_app)
        if w is not None:
            try:
                w.keep_running = False
            except Exception:
                pass
            try:
                w.close()
            except Exception:
                pass

    @staticmethod
    def _force_close_raw_socket(app: Any) -> None:
        if app is None:
            return
        # WebSocketApp -> WebSocket (`app.sock`) -> raw socket (`app.sock.sock`).
        inner = getattr(app, "sock", None)
        raw = getattr(inner, "sock", None)
        if raw is None:
            return
        try:
            raw.shutdown(2)  # socket.SHUT_RDWR
        except Exception:
            pass
        try:
            raw.close()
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
            self._last_activity_at = time.time()
            logger.info("Sent subscribe for %d assignee(s)", len(ids))
        except Exception as e:
            # A failed subscribe means the socket is broken — the Hub will
            # still see us as connected but with no filter, so every
            # broadcast hits `hub_skipped` and the user goes silent. Don't
            # wait up to a ping cycle (~25s): force-close the raw socket so
            # `run_forever()` unblocks and the outer loop reconnects in 5s.
            logger.error(
                "Subscribe send failed for %d assignee(s) — forcing socket teardown to trigger reconnect: %s",
                len(ids),
                e,
            )
            with self._lock:
                app = self._app
            if app is not None:
                self._force_close_raw_socket(app)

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

            self._closed_fired_at = None
            self._last_activity_at = time.time()

            def on_open(ws: Any) -> None:
                now = time.time()
                with self._lock:
                    self._ws = ws
                self._last_activity_at = now
                self._connect_started_at = now
                self._msgs_received = 0
                self._pongs_received = 0
                logger.info("WS: connected to hub")
                self._on_status(True, False)
                self._send_subscribe(ws)

            def on_message(_ws: Any, message: str) -> None:
                self._last_activity_at = time.time()
                self._msgs_received += 1
                self._handle_push(message)

            def on_error(_ws: Any, err: Any) -> None:
                if err is not None:
                    logger.warning("WS error: %s", err)

            def on_close(_ws: Any, *args: Any) -> None:
                # websocket-client passes (status_code, msg) in *args. Logging
                # them tells future-us whether CF sent a real close frame
                # (status_code present) or the transport died abruptly
                # (1006-style — args usually None/None).
                status_code = args[0] if len(args) > 0 else None
                reason = args[1] if len(args) > 1 else None
                uptime = (time.time() - self._connect_started_at) if self._connect_started_at else 0.0
                logger.info(
                    "WS: disconnected from hub (status=%s reason=%s uptime=%.1fs msgs=%d pongs=%d)",
                    status_code,
                    reason,
                    uptime,
                    self._msgs_received,
                    self._pongs_received,
                )
                with self._lock:
                    self._ws = None
                # Mark the moment `on_close` fired so the watchdog can detect a
                # `run_forever()` that won't return.
                self._closed_fired_at = time.time()
                self._on_status(False, False)

            def on_pong(_ws: Any, _data: Any) -> None:
                # Authoritative liveness signal: the hub answered our ping.
                # Stale `_last_activity_at` (no pongs) is the only reliable way
                # to detect a half-broken socket where `send(ping)` succeeds
                # locally but the remote end is gone (Cloudflare colo restart,
                # NAT timeout, ISP RST swallowed by a middlebox).
                self._last_activity_at = time.time()
                self._pongs_received += 1
                _v("WS: pong received (#%d)", self._pongs_received)

            watchdog_stop = threading.Event()
            try:
                app = websocket.WebSocketApp(
                    url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                    on_pong=on_pong,
                )
                with self._lock:
                    self._ws = None
                    self._app = app
                threading.Thread(
                    target=self._connection_watchdog,
                    args=(watchdog_stop, app),
                    daemon=True,
                    name="HubWatchdog",
                ).start()
                run_forever_started = time.time()
                app.run_forever(ping_interval=25, ping_timeout=20)
                run_forever_elapsed = time.time() - run_forever_started
                if self._closed_fired_at is not None:
                    after_close = time.time() - self._closed_fired_at
                    if after_close > 1.0:
                        logger.warning(
                            "WS: run_forever returned %.1fs after on_close (total %.1fs) — slow teardown",
                            after_close,
                            run_forever_elapsed,
                        )
                    else:
                        _v("WS: run_forever returned %.2fs after on_close (total %.1fs)",
                           after_close, run_forever_elapsed)
                else:
                    _v("WS: run_forever returned after %.1fs (no on_close)", run_forever_elapsed)
            except Exception as e:
                logger.exception("WebSocket loop: %s", e)
            finally:
                watchdog_stop.set()
                with self._lock:
                    self._ws = None
                    self._app = None
                self._on_status(False, False)

            if not self._stop.is_set():
                logger.info("Reconnecting in 5s…")
                time.sleep(5)

    def _connection_watchdog(self, watchdog_stop: threading.Event, app: Any) -> None:
        # Two failure modes are covered here:
        #
        # Case A — `on_close` fired but `run_forever()` is still spinning
        # (observed in logs as a disconnect message followed by silence — no
        # reconnect, no ping, no exit log). The library's close handshake
        # blocks on the dead socket; force-shutdown unblocks it.
        #
        # Case B — silent half-broken socket: `on_close` never fired, the
        # library keeps queueing pings, but no pong / message has arrived for
        # `WS_LOOP_STALL_TIMEOUT_SECONDS`. websocket-client's `ping_timeout`
        # sometimes fails to trip (the underlying `send()` succeeds locally
        # because writes go into the OS buffer even after the remote end is
        # gone). Without this watchdog the client appears connected forever
        # while the hub has long since dropped us — broadcasts then go to
        # `connected=0/skipped=1` and the user silently stops receiving
        # toasts. Force-shutdown the raw socket so the library raises and
        # the outer loop reconnects.
        last_heartbeat_at = time.time()
        while not watchdog_stop.wait(1.0):
            now = time.time()

            # Periodic INFO heartbeat. Runs even mid-disconnect so a single
            # log line can answer "was the socket alive at HH:MM?" without
            # having to grep individual pongs / pings.
            if now - last_heartbeat_at >= WS_HEARTBEAT_INTERVAL_SECONDS:
                last_heartbeat_at = now
                self._log_health_heartbeat()

            closed_at = self._closed_fired_at
            if closed_at is not None:
                elapsed = now - closed_at
                if elapsed >= WS_LOOP_AFTER_CLOSE_TIMEOUT_SECONDS:
                    logger.warning(
                        "WS watchdog: on_close fired %.1fs ago but run_forever still active — forcing raw socket shutdown",
                        elapsed,
                    )
                    self._force_close_raw_socket(app)
                    # Reset so we don't re-fire every second; if shutdown
                    # didn't help, `_exit`'s force-exit watchdog or the
                    # outer reconnect path will.
                    self._closed_fired_at = now
                continue

            last_activity = self._last_activity_at
            if last_activity <= 0:
                continue
            silence = now - last_activity
            if silence < WS_LOOP_STALL_TIMEOUT_SECONDS:
                continue
            uptime = (now - self._connect_started_at) if self._connect_started_at else 0.0
            logger.warning(
                "WS watchdog: no activity (pong/message) for %.1fs (threshold=%ds, uptime=%.1fs, "
                "msgs=%d, pongs=%d) — connection looks dead; forcing raw socket shutdown to trigger reconnect",
                silence,
                WS_LOOP_STALL_TIMEOUT_SECONDS,
                uptime,
                self._msgs_received,
                self._pongs_received,
            )
            self._force_close_raw_socket(app)
            # Push the next eligibility window out so we don't hammer
            # `_force_close_raw_socket` every second while waiting for
            # `run_forever()` to unblock. If the first force-close fails to
            # break us out, we'll try again after another full stall window —
            # which matches Case A's behaviour of re-firing periodically until
            # the loop's `finally` sets `watchdog_stop`.
            self._last_activity_at = now

    def _log_health_heartbeat(self) -> None:
        now = time.time()
        with self._lock:
            connected = self._ws is not None
        connect_started_at = self._connect_started_at
        uptime = (now - connect_started_at) if connect_started_at else 0.0
        last_activity = self._last_activity_at
        last_activity_ago = (now - last_activity) if last_activity > 0 else -1.0
        try:
            filter_size = len(self._get_assignee_ids())
        except Exception:
            filter_size = -1
        logger.info(
            "WS health: connected=%s uptime=%.0fs last_activity_ago=%s msgs=%d pongs=%d filter_size=%d",
            connected,
            uptime,
            ("%.0fs" % last_activity_ago) if last_activity_ago >= 0 else "n/a",
            self._msgs_received,
            self._pongs_received,
            filter_size,
        )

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
        check_and_process_pending_local_actions()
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
        global _push_subscribe_callback
        _push_subscribe_callback = self._hub.push_subscribe

        self._sla_stop = threading.Event()
        self._sla_thread = threading.Thread(target=sla_reminder_worker, args=(self._sla_stop,), daemon=True)
        self._sla_thread.start()
        self._focus_stop = threading.Event()
        self._focus_thread = threading.Thread(target=focus_toast_cleanup_worker, args=(self._focus_stop,), daemon=True)
        self._focus_thread.start()
        self._resume_monitor = WindowsResumeMonitor(on_resume=self._on_system_resume)
        self._resume_monitor.start()
        # Soft-deleted by default: Status, Pause, Toggle SLA, Ignore toast button. Dev mode reveals extra items.
        self.menu = self._build_menu()
        self.tray = pystray.Icon(APP_NAME, self.icon_img, APP_NAME, self.menu)
        self._ws_ok = False
        self._ws_pending = False
        self._ws_reconcile_after_reconnect = False
        # Idempotency for `_exit`: pystray dispatches every menu click on a fresh
        # worker thread, so a user clicking Exit twice would otherwise execute the
        # whole shutdown twice (and race on `save_config`). The lock + flag
        # guarantees the cleanup runs exactly once even under double-click stress.
        self._exit_lock = threading.Lock()
        self._exit_started = False

        if auto_start_enabled:
            setup_auto_start(True)

        if not (config.get("ws_url") or "").strip():
            threading.Thread(target=self._prompt_settings_first_run, daemon=True).start()
        else:
            self._continue_startup_after_ws_ready()

    def _on_ws_status(self, connected: bool, connecting: bool) -> None:
        global ws_connected, ws_connecting
        was_connected = self._ws_ok
        ws_connected = connected
        ws_connecting = connecting
        self._ws_ok = connected
        self._ws_pending = connecting
        if not connected and not connecting and was_connected:
            self._ws_reconcile_after_reconnect = True
            logger.info("WS: connection lost — scheduling reconcile scan after reconnect")
        elif connected and self._ws_reconcile_after_reconnect:
            self._ws_reconcile_after_reconnect = False
            logger.info("WS: reconnected — queueing reconcile open-ticket scan")
            request_reconcile_open_ticket_scan("Reconnect scan", toast_only_new_tickets=True)

    def _on_system_resume(self) -> None:
        logger.info("Windows resumed from sleep/hibernate — queueing reconcile open-ticket scan")
        request_reconcile_open_ticket_scan("Resume scan", toast_only_new_tickets=True)

    def _build_menu(self) -> pystray.Menu:
        items: list[Any] = [
            item("Select users", self._select_users),
            item("Auto-start with Windows", self._toggle_autostart, checked=lambda _: auto_start_enabled),
            item("Enable logging", self._toggle_verbose, checked=lambda _: VERBOSE_LOGGING),
        ]
        if dev_mode_enabled:
            items.append(
                item(
                    "Disable focus toast destruction / pause",
                    self._toggle_focus_toast_pause,
                    checked=lambda _: disable_focus_toast_pause,
                )
            )
            items.append(
                item(
                    "First toast only — non-default users",
                    self._toggle_first_toast_only_other_users,
                    checked=lambda _: dev_first_toast_only_other_users,
                )
            )
            items.append(
                item(
                    "Short toast duration — non-default users",
                    self._toggle_short_toast_for_other_users,
                    checked=lambda _: dev_short_toast_for_other_users,
                )
            )
            items.append(item(f"SLA period ({sla_interval_seconds}s)", self._open_sla_period_dialog))
            items.append(item("Disable dev mode", self._disable_dev_mode))
        items.append(item("Exit", self._exit))
        return pystray.Menu(*items)

    def _refresh_menu(self) -> None:
        self.menu = self._build_menu()
        self.tray.menu = self.menu
        self.tray.update_menu()

    def _disable_dev_mode(self, _=None) -> None:
        global dev_mode_enabled, sla_interval_seconds, disable_focus_toast_pause
        global dev_first_toast_only_other_users, dev_short_toast_for_other_users
        dev_mode_enabled = False
        sla_interval_seconds = DEFAULT_SLA_INTERVAL_SECONDS
        disable_focus_toast_pause = False
        dev_first_toast_only_other_users = False
        dev_short_toast_for_other_users = False
        _restart_all_sla_timers_from_now()
        config["dev_mode"] = False  # explicit write; save_config() no longer does this
        save_config()
        logger.info("Developer mode disabled and reset to defaults")
        self._refresh_menu()

    def _status_label(self, _):
        if self._ws_pending:
            return "WebSocket: connecting…"
        if self._ws_ok:
            n = len(configured_assignee_ids())
            return f"Connected — {n} assignee(s)" if n else "Connected — select users"
        u = (config.get("ws_url") or "").strip()
        return "WebSocket: offline" if u else "Configure WebSocket URL"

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
        _apply_verbose_logging(not VERBOSE_LOGGING)
        save_config()
        self._refresh_menu()

    def _toggle_focus_toast_pause(self, _):
        global disable_focus_toast_pause
        if not dev_mode_enabled:
            return
        disable_focus_toast_pause = not disable_focus_toast_pause
        save_config()
        logger.info(
            "Focus toast destruction / pause %s",
            "disabled" if disable_focus_toast_pause else "enabled",
        )
        if not disable_focus_toast_pause:
            _dismiss_toasts_for_focused_ticket_snippet(
                _focused_ticket_subject(),
                "_toggle_focus_toast_pause",
            )
        self._refresh_menu()

    def _toggle_first_toast_only_other_users(self, _):
        global dev_first_toast_only_other_users
        if not dev_mode_enabled:
            return
        dev_first_toast_only_other_users = not dev_first_toast_only_other_users
        save_config()
        logger.info(
            "First-toast-only for non-default users (DEV_DEFAULT_USER_ID=%s): %s",
            DEV_DEFAULT_USER_ID,
            "enabled" if dev_first_toast_only_other_users else "disabled",
        )
        self._refresh_menu()

    def _toggle_short_toast_for_other_users(self, _):
        global dev_short_toast_for_other_users
        if not dev_mode_enabled:
            return
        dev_short_toast_for_other_users = not dev_short_toast_for_other_users
        save_config()
        logger.info(
            "Short toast duration for non-default users (DEV_DEFAULT_USER_ID=%s): %s",
            DEV_DEFAULT_USER_ID,
            "enabled" if dev_short_toast_for_other_users else "disabled",
        )
        self._refresh_menu()

    def _toggle_ignore_btn(self, _):
        global show_ignore_button
        show_ignore_button = not show_ignore_button
        save_config()
        logger.info("Ignore button %s", "shown" if show_ignore_button else "hidden")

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
        # Pystray dispatches menu clicks on a fresh worker thread per click,
        # which historically meant a double-click on Exit ran the whole cleanup
        # twice (corrupting `config.json` and racing on `_hub.stop`). Guard so
        # only the first click executes the real shutdown.
        if not self._begin_exit():
            return

        # Hard backstop: if any cleanup step blocks (e.g. `WebSocketApp.close()`
        # stuck inside `socket.send()` on a half-broken socket, `save_config`
        # blocked by antivirus, or `tray.stop()` failing to leave the pystray
        # message loop on Windows) the watchdog forces `os._exit(1)` after
        # `EXIT_WATCHDOG_SECONDS` so the user never sees a zombie tray icon.
        threading.Thread(
            target=self._force_exit_watchdog,
            name="ExitWatchdog",
            daemon=True,
        ).start()

        logger.info("Exit clicked — beginning shutdown")

        # Per-step logging makes it possible to pinpoint a future hang from log
        # file alone (otherwise the only signal was the absence of the final
        # "Tray application exited" line). Each step is wrapped so a failure in
        # one cleanup task can't skip the others.
        self._safe_shutdown_step("stop SLA reminder worker", self._sla_stop.set)
        self._safe_shutdown_step("wake SLA scheduler", sla_scheduler.wake)
        self._safe_shutdown_step("stop focus toast worker", self._focus_stop.set)
        self._safe_shutdown_step("stop Windows resume monitor", self._resume_monitor.stop)
        self._safe_shutdown_step("stop Hub websocket", self._hub.stop)
        self._safe_shutdown_step("save config", save_config)
        self._safe_shutdown_step("stop tray icon", self.tray.stop)

        logger.info("Exit complete — terminating process via os._exit(0)")
        # Flush log handlers so the final lines are visible even though
        # `os._exit` skips Python's normal interpreter shutdown.
        for h in list(logger.handlers):
            try:
                h.flush()
            except Exception:
                pass
        # Use `os._exit` instead of `sys.exit` because `sys.exit` only raises
        # `SystemExit` in the calling thread (the pystray menu worker thread),
        # which would leave the main message-loop thread alive if `tray.stop`
        # didn't successfully post WM_QUIT. `os._exit` terminates the process
        # immediately regardless of any stuck threads or message loops.
        os._exit(0)

    def _begin_exit(self) -> bool:
        with self._exit_lock:
            if self._exit_started:
                logger.info("Exit already in progress — ignoring duplicate Exit click")
                return False
            self._exit_started = True
        return True

    def _safe_shutdown_step(self, name: str, fn: Callable[[], Any]) -> None:
        start = time.time()
        try:
            fn()
        except Exception:
            elapsed = time.time() - start
            logger.exception("Exit step '%s' raised after %.2fs", name, elapsed)
            return
        elapsed = time.time() - start
        if elapsed > EXIT_STEP_SLOW_SECONDS:
            logger.warning("Exit step '%s' completed in %.2fs (slow)", name, elapsed)
        else:
            logger.info("Exit step '%s' completed in %.2fs", name, elapsed)

    def _force_exit_watchdog(self) -> None:
        time.sleep(EXIT_WATCHDOG_SECONDS)
        # Reaching this point means `_exit` is still inside a cleanup step (or
        # `tray.stop` never returned). Log loudly, flush handlers, and force
        # process termination so the tray icon disappears even if Python or
        # pystray are wedged.
        logger.error(
            "Exit watchdog: clean shutdown took >%ds — forcing os._exit(1)",
            EXIT_WATCHDOG_SECONDS,
        )
        for h in list(logger.handlers):
            try:
                h.flush()
            except Exception:
                pass
        os._exit(1)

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
        if (
            getattr(sys, "frozen", False)
            or "ignore" in al
            or "comment/" in al
            or "pending/" in al
            or "onhold/" in al
        ):
            return "exit"
    return "normal"


def main() -> None:
    detach_or_hide_win_console()
    preload_startup_runtime_flags()
    setup_logging()
    logger.info("=== start: argv=%s, frozen=%s, pid=%d ===", sys.argv, getattr(sys, "frozen", False), os.getpid())
    logger.info("Enable logging (debug to file)=%s", VERBOSE_LOGGING)
    try:
        v = sys.getwindowsversion()
        win_ver = f"{v.major}.{v.minor} build {v.build}"
    except Exception:
        win_ver = "unknown"
    logger.info("Environment: Windows=%s exe=%s APP_DATA_DIR=%s", win_ver, sys.executable, APP_DATA_DIR)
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

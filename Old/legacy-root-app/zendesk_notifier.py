"""
Zendesk Notifier - Dynamic User Fetching Version

Changes in this edited version:
1. Removed confirmation notification when ignoring tickets
2. Removed "Manage ignored tickets" and "Reload ignored tickets" menu items
3. Removed "Test notification" menu items
4. Protocol handler is checked automatically at startup
5. Enhanced console window hiding for all operations

Key fixes in this version:
1. Log file saves to app directory (not AppData)
2. Fixed notification buttons not showing by using protocol activation
3. All subprocesses run hidden (no CMD windows)
4. Ignore feature uses file-based communication for reliability
5. Protocol handler verification ensures it points to this app, not launcher
6. Dynamic user fetching from Zendesk API

IMPORTANT: When compiling with PyInstaller, use:
    pyinstaller --windowed --onefile --icon=icon.ico your_script.py

The --windowed flag prevents console windows from appearing.
Without it, a CMD window will briefly appear when clicking notification buttons.

Console Window Prevention:
- The app automatically hides console windows at multiple points
- All subprocesses use CREATE_NO_WINDOW flag
- Chrome/browser launches use special handling to avoid windows
- If you still see console windows, ensure you compiled with --windowed

If notification buttons stop working:
    Run: your_app.exe --fix-protocol
"""

import sys
import os

APP_NAME = "Zendesk Notifier"
APP_DATA_DIR = os.path.join(os.getenv('APPDATA'), APP_NAME)
os.makedirs(APP_DATA_DIR, exist_ok=True)
LOG_FILE_PATH = os.path.join(APP_DATA_DIR, "notifier.log")


import time
import json
import logging
import subprocess
import requests
import winreg
import tempfile
import threading
import webbrowser
import re
from pathlib import Path
from PIL import Image
import tkinter as tk
from tkinter import ttk
import pystray
from pystray import MenuItem as item
from winsdk.windows.ui.notifications import ToastNotificationManager, ToastNotification
from winsdk.windows.data.xml.dom import XmlDocument

HAS_WIN32 = False
try:
    import win32gui
    import win32con
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

# Import subprocess constants and hide console if needed
if sys.platform == 'win32':
    subprocess.SW_HIDE = 0
    subprocess.STARTF_USESHOWWINDOW = 0x00000001

    # Add CREATE_NO_WINDOW if not available in older Python versions
    if not hasattr(subprocess, 'CREATE_NO_WINDOW'):
        subprocess.CREATE_NO_WINDOW = 0x08000000

    # Add DETACHED_PROCESS for better console hiding
    if not hasattr(subprocess, 'DETACHED_PROCESS'):
        subprocess.DETACHED_PROCESS = 0x00000008

    # Try to hide console window if running
    if HAS_WIN32:
        try:
            # Get the console window
            console = win32gui.GetConsoleWindow()
            if console:
                # Hide it
                win32gui.ShowWindow(console, win32con.SW_HIDE)
        except:
            pass

# Try to import win32 modules for some Windows operations if available
try:
    import win32gui
    import win32con
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

# Try to import dateutil for better timestamp parsing
try:
    import dateutil.parser

    HAS_DATEUTIL = True
except ImportError:
    HAS_DATEUTIL = False

# ----- Constants and Configuration -----
APP_ID = "com.mycompany.zendesknotifier"  # Changed from zendeskmonitor to zendesknotifier
APP_NAME = "Zendesk Notifier"  # Changed from "Zendesk Monitor" to "Zendesk Notifier"
APP_VERSION = "1.0.0"

# Get user's AppData directory for storing config and logs
APP_DATA_DIR = os.path.join(os.getenv('APPDATA'), APP_NAME)
os.makedirs(APP_DATA_DIR, exist_ok=True)

LOG_FILE_PATH = os.path.join(APP_DATA_DIR, "notifier.log")
CONFIG_FILE_PATH = os.path.join(APP_DATA_DIR, "config.json")
PENDING_IGNORE_FILE = os.path.join(APP_DATA_DIR, "pending_ignore.json")
ZENDESK_SUBDOMAIN = 'teltel'
ZENDESK_TOKEN = 'kZShcfSVeQwmWfwaEJ5CfO5MiiVItXqsNUEG02fL'
POLLING_INTERVAL = 5  # seconds
REMINDER_INTERVAL = 180  # seconds (3 minutes)
ONHOLD_REMINDER_INTERVAL_DEFAULT = 120  # 2 hours in minutes
ONHOLD_REMINDER_CHECK_INTERVAL = 5  # Check every 5 minutes
NOTIFICATION_DURATION = "long"  # "short" (default ~5s) or "long" (~25s)

# ----- Setup launcher script path -----
LAUNCHER_PATH = os.path.join(tempfile.gettempdir(), "zendesk_launcher.py")


def register_app_for_notifications():
    """Complete app registration for Windows notifications including proper top-left icon"""
    try:
        logger.info(f"Registering app for notifications with APP_ID: {APP_ID}")

        # 1. First, find the icon path (prioritize .ico over .png)
        icon_path = None
        for icon_search in [
            "icon.ico",  # Try ICO first (preferred by Windows)
            os.path.join("resources", "icon.ico"),
            "icon.png",
            os.path.join("resources", "icon.png")
        ]:
            test_path = resource_path(icon_search)
            if os.path.exists(test_path):
                icon_path = os.path.abspath(test_path)  # Make sure it's absolute
                logger.info(f"Found app icon at: {icon_path}")
                break

        # Check if icon was found
        if not icon_path:
            if getattr(sys, 'frozen', False):
                # Use executable as fallback if packaged
                icon_path = sys.executable
                logger.info(f"Using executable as icon: {icon_path}")
            else:
                logger.warning("No icon found! Top-left notification icon will be default.")
                return False

        # 2. Register in CURRENT_USER first (works without admin rights)
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                  f"Software\\Classes\\AppUserModelId\\{APP_ID}") as key:
                # Set display name
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)

                # Set icon path - crucial for the top-left icon
                winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
                winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)

                logger.info(f"Registered app with display name '{APP_NAME}' and icon '{icon_path}'")
        except Exception as e:
            logger.error(f"Error registering app identity in HKCU: {e}")
            return False

        # 3. Create proper application shortcut with AppUserModelID
        if getattr(sys, 'frozen', False):
            # Get paths
            exe_path = os.path.abspath(sys.executable)

            # Create shortcuts in multiple locations for better Windows integration
            shortcut_locations = [
                # Start Menu
                os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs"),
                # Desktop (optional)
                os.path.join(os.environ["USERPROFILE"], "Desktop")
            ]

            for location in shortcut_locations:
                shortcut_path = os.path.join(location, f"{APP_NAME}.lnk")

                # Skip if exists
                if os.path.exists(shortcut_path):
                    logger.info(f"Shortcut already exists at {shortcut_path}")
                    continue

                # Create shortcut with more detailed PowerShell script
                ps_script = f"""
                $WshShell = New-Object -ComObject WScript.Shell
                $Shortcut = $WshShell.CreateShortcut("{shortcut_path}")
                $Shortcut.TargetPath = "{exe_path}"
                $Shortcut.IconLocation = "{icon_path},0"
                $Shortcut.Description = "{APP_NAME}"
                $Shortcut.WorkingDirectory = "{os.path.dirname(exe_path)}"

                # The critical part for notifications - set AppUserModelID
                $ShellObject = New-Object -ComObject Shell.Application
                $ShellLink = $ShellObject.NameSpace((Split-Path -Parent $Shortcut.FullName)).ParseName((Split-Path -Leaf $Shortcut.FullName))
                $ShellLink.Verbs() | Where-Object {{$_.Name -eq 'Propert&ies'}} | ForEach-Object {{$_.DoIt()}}
                $ShellLink.Properties.Item("System.AppUserModel.ID").Value = "{APP_ID}"

                $Shortcut.Save()
                """

                # Run PowerShell with script (hidden)
                try:
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = subprocess.SW_HIDE

                    result = subprocess.run(["powershell", "-Command", ps_script],
                                            startupinfo=startupinfo,
                                            capture_output=True, text=True,
                                            creationflags=subprocess.CREATE_NO_WINDOW)

                    if result.returncode == 0:
                        logger.info(f"Successfully created shortcut at {shortcut_path}")
                    else:
                        logger.error(f"Error creating shortcut: {result.stderr}")
                except Exception as e:
                    logger.error(f"Failed to execute PowerShell script: {e}")

            # 4. Register application for notification display
            # This helps with the notification display name and icon
            ps_script = f"""
            # Force Windows to register the application
            $AppID = "{APP_ID}"
            $DisplayName = "{APP_NAME}"
            $IconPath = "{icon_path}"

            # Register the app as a notification source
            [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
            [Windows.UI.Notifications.ToastNotificationManager]::ConfigureNotificationSettings($AppID, $DisplayName, $IconPath)
            """

            try:
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE

                subprocess.run(["powershell", "-Command", ps_script],
                               startupinfo=startupinfo,
                               capture_output=True, text=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
                logger.info("Attempted to register app with Windows notification manager")
            except Exception as e:
                logger.error(f"Failed to register with notification manager: {e}")

        return True
    except Exception as e:
        logger.error(f"Failed to set up app identity: {e}")
        return False


# ----- Logging Configuration -----
def setup_logging():
    # Resolve log directory in user AppData\Roaming
    appdata_dir = os.path.join(os.getenv("APPDATA"), APP_NAME)
    os.makedirs(appdata_dir, exist_ok=True)

    log_file = os.path.join(appdata_dir, "notifier.log")

    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)
    # Remove old handlers (if any), prevents duplicate logs if called twice
    if logger.hasHandlers():
        logger.handlers.clear()

    # File Handler (detailed logs)
    file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # Console Handler (basic info, only if running interactively)
    if hasattr(sys, 'ps1') or (sys.stdout is not None and sys.stdout.isatty()):
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)

    # Startup info
    logger.info(f"=== {APP_NAME} Logging started ===")
    logger.info(f"Log file: {log_file}")

    return logger


logger = setup_logging()
logger.info(f"=== {APP_NAME} v{APP_VERSION} Started ===")
logger.info(f"Arguments: {sys.argv}")

# Check if running as compiled executable
if getattr(sys, 'frozen', False):
    logger.info("Running as compiled executable")
    logger.info("If you see console windows, recompile with: pyinstaller --windowed --onefile your_script.py")
else:
    logger.info("Running as Python script")

logger.info("If notification buttons don't work, run with: --fix-protocol")

# ----- Fallback Users (in case API fails) -----
FALLBACK_USERS = [
    {"id": 15259635129116, "name": "Oleg", "email": "oleg.velikanov@teltel.io"},
    {"id": 15999602628508, "name": "Helvijs", "email": "helvijs.melkis@teltel.io"}
]

# ----- Dynamic User Fetching -----
def get_all_support_users():
    """Fetch all support agents from Zendesk API"""
    users = []
    url = f"https://{ZENDESK_SUBDOMAIN}.zendesk.com/api/v2/users.json?role[]=agent&role[]=admin"

    try:
        # Use the first fallback user's credentials for authentication
        auth_email = FALLBACK_USERS[0]['email']

        while url:
            response = requests.get(url, auth=(f"{auth_email}/token", ZENDESK_TOKEN))
            response.raise_for_status()

            data = response.json()
            users_data = data.get("users", [])

            for user in users_data:
                email = user.get("email")
                # Only include users with email, active, agent/admin
                if (user.get("active", False)
                    and user.get("role") in ["agent", "admin"]
                    and email and email.strip()):
                    users.append({
                        "id": user["id"],
                        "name": user["name"],
                        "email": email.strip()
                    })

            # Check if there's a next page
            url = data.get("next_page")

        logger.info(f"Successfully fetched {len(users)} support users from Zendesk")

        # Cache the users for future use
        cache_users(users)

        return users
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching support users from Zendesk API: {e}")
        logger.info("Attempting to load users from cache...")

        # Try to load from cache
        cached_users = load_cached_users()
        if cached_users:
            logger.info(f"Loaded {len(cached_users)} users from cache")
            return cached_users
        else:
            logger.warning("No cached users found, using fallback users")
            return FALLBACK_USERS

def cache_users(users):
    """Cache the fetched users to a file for offline use"""
    cache_file = os.path.join(APP_DATA_DIR, "users_cache.json")
    try:
        with open(cache_file, 'w') as f:
            json.dump(users, f, indent=2)
        logger.debug(f"Cached {len(users)} users to file")
    except Exception as e:
        logger.error(f"Error caching users: {e}")

def load_cached_users():
    """Load users from cache file"""
    cache_file = os.path.join(APP_DATA_DIR, "users_cache.json")
    try:
        if os.path.exists(cache_file):
            with open(cache_file, 'r') as f:
                users = json.load(f)
                return users
    except Exception as e:
        logger.error(f"Error loading cached users: {e}")
    return None

# ----- Global Variables -----
ALL_USERS = []  # Will be populated dynamically
selected_users = []  # Currently selected users
enable_sla_reminders = True  # SLA reminders toggle
auto_start_enabled = False  # Auto-start with Windows flag
enable_onhold_reminders = True  # On-hold reminders toggle
onhold_reminder_interval = ONHOLD_REMINDER_INTERVAL_DEFAULT  # minutes
notifications_paused = False  # Pause all notifications flag


# ----- Resource Paths -----
def resource_path(relative_path):
    """Get absolute path to resource, works for dev and for PyInstaller"""
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        if hasattr(sys, '_MEIPASS'):
            base_path = sys._MEIPASS
        else:
            try:
                base_path = os.path.dirname(os.path.abspath(__file__))
            except NameError:
                base_path = os.getcwd()

        # Try various paths in order
        paths_to_try = [
            os.path.join(base_path, relative_path),  # Direct path
            os.path.join(base_path, 'resources', relative_path),  # Resources subfolder
            os.path.join(base_path, '..', relative_path),  # Parent directory
            os.path.join(base_path, '..', 'resources', relative_path),  # Parent resources
        ]

        for path in paths_to_try:
            if os.path.exists(path):
                logger.debug(f"Found resource at: {path}")
                return path

        # If no paths found, return the most likely path
        return os.path.join(base_path, relative_path)
    except Exception as e:
        logger.error(f"Error resolving resource path for {relative_path}: {e}")
        return relative_path


# ----- Configuration Management -----
def load_config():
    """Load application configuration from file"""
    global selected_users, enable_sla_reminders, auto_start_enabled, enable_onhold_reminders, onhold_reminder_interval, notifications_paused

    default_config = {
        "selected_user_ids": [],
        "enable_sla_reminders": True,
        "auto_start": False,
        "enable_onhold_reminders": True,
        "onhold_reminder_interval": ONHOLD_REMINDER_INTERVAL_DEFAULT,
        "notifications_paused": False
    }

    try:
        if os.path.exists(CONFIG_FILE_PATH):
            with open(CONFIG_FILE_PATH, 'r') as f:
                config = json.load(f)
                user_ids = config.get("selected_user_ids", [])

                # Convert IDs to user objects
                selected_users = []
                for user_id in user_ids:
                    # Look for the user in our dynamically loaded list
                    for user in ALL_USERS:
                        if user["id"] == user_id:
                            selected_users.append(user)
                            break

                enable_sla_reminders = config.get("enable_sla_reminders", True)
                auto_start_enabled = config.get("auto_start", False)
                enable_onhold_reminders = config.get("enable_onhold_reminders", True)
                onhold_reminder_interval = config.get("onhold_reminder_interval", ONHOLD_REMINDER_INTERVAL_DEFAULT)
                notifications_paused = config.get("notifications_paused", False)
                logger.info(
                    f"Loaded configuration: {len(selected_users)} users, SLA reminders: {enable_sla_reminders}, "
                    f"Auto-start: {auto_start_enabled}, On-hold reminders: {enable_onhold_reminders}, "
                    f"On-hold interval: {onhold_reminder_interval} minutes, "
                    f"Notifications paused: {notifications_paused}")
        else:
            logger.info("No configuration file found, using defaults")
            selected_users = []
            enable_sla_reminders = default_config["enable_sla_reminders"]
            auto_start_enabled = default_config["auto_start"]
            enable_onhold_reminders = default_config["enable_onhold_reminders"]
            onhold_reminder_interval = default_config["onhold_reminder_interval"]
            notifications_paused = default_config["notifications_paused"]
    except Exception as e:
        logger.error(f"Error loading configuration: {e}")
        selected_users = []
        enable_sla_reminders = default_config["enable_sla_reminders"]
        auto_start_enabled = default_config["auto_start"]
        enable_onhold_reminders = default_config["enable_onhold_reminders"]
        onhold_reminder_interval = default_config["onhold_reminder_interval"]
        notifications_paused = default_config["notifications_paused"]


def save_config():
    """Save application configuration to file"""
    try:
        with open(CONFIG_FILE_PATH, 'w') as f:
            # Store user IDs rather than the entire user objects
            user_ids = [user["id"] for user in selected_users]

            config = {
                "selected_user_ids": user_ids,
                "enable_sla_reminders": enable_sla_reminders,
                "auto_start": auto_start_enabled,
                "enable_onhold_reminders": enable_onhold_reminders,
                "onhold_reminder_interval": onhold_reminder_interval,
                "notifications_paused": notifications_paused
            }
            json.dump(config, f, indent=2)
        logger.debug("Saved configuration")
    except Exception as e:
        logger.error(f"Error saving configuration: {e}")


# ----- Auto-start Management -----
def setup_auto_start(enable=True):
    """Set up or remove auto-start for the application"""
    global auto_start_enabled

    try:
        # Get the path to the executable
        if getattr(sys, 'frozen', False):
            # Running as compiled exe
            app_path = f'"{sys.executable}"'
        else:
            # Running as script
            app_path = f'"{sys.executable}" "{os.path.abspath(__file__)}"'

        # Registry key for startup programs
        startup_key = r"Software\Microsoft\Windows\CurrentVersion\Run"

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, startup_key, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            if enable:
                # Add to startup
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, app_path)
                logger.info(f"Added {APP_NAME} to startup programs")
                auto_start_enabled = True
            else:
                # Remove from startup if exists
                try:
                    winreg.DeleteValue(key, APP_NAME)
                    logger.info(f"Removed {APP_NAME} from startup programs")
                    auto_start_enabled = False
                except FileNotFoundError:
                    # Not in startup
                    auto_start_enabled = False

        # Save the configuration
        save_config()
        return True
    except Exception as e:
        logger.error(f"Failed to {'enable' if enable else 'disable'} auto-start: {e}")
        return False


# ----- Launcher Script Creation -----
def create_launcher_script():
    """Create or copy the launcher script"""
    # Path to the source launcher script
    source_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zendesk_launcher.py")

    try:
        if os.path.exists(source_path):
            # Copy the file to temp directory
            import shutil
            shutil.copy2(source_path, LAUNCHER_PATH)
            logger.info(f"Copied launcher script from {source_path} to {LAUNCHER_PATH}")
            return LAUNCHER_PATH
        else:
            # If the launcher script doesn't exist, inform the user
            logger.error(f"Launcher script not found at: {source_path}")
            logger.error("Please ensure zendesk_launcher.py is in the same directory as this script")
            return None
    except Exception as e:
        logger.error(f"Failed to create launcher script: {e}")
        return None


# ----- Direct Browser Launch Function -----
def open_ticket_in_chrome(ticket_id):
    """Directly open the ticket in Chrome, bypassing the launcher script"""
    try:
        # Construct the Zendesk URL
        zendesk_url = f"https://{ZENDESK_SUBDOMAIN}.zendesk.com/agent/tickets/{ticket_id}"
        logger.info(f"Opening ticket URL: {zendesk_url}")

        # Try to find Chrome
        chrome_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            # Add user-specific Chrome path
            os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Google', 'Chrome', 'Application', 'chrome.exe')
        ]

        chrome_found = False
        for chrome_path in chrome_paths:
            if chrome_path and os.path.exists(chrome_path):
                try:
                    # Launch Chrome without showing console window
                    run_hidden_subprocess([chrome_path, zendesk_url])
                    logger.info(f"Launched Chrome with URL: {zendesk_url}")
                    chrome_found = True
                    break
                except Exception as e:
                    logger.error(f"Error launching Chrome: {e}")

        # Fall back to default browser if Chrome not found
        if not chrome_found:
            logger.info("Chrome not found, using default browser")
            # Use os.startfile on Windows to avoid console window
            if sys.platform == 'win32':
                os.startfile(zendesk_url)
            else:
                webbrowser.open(zendesk_url)

        return True
    except Exception as e:
        logger.error(f"Error opening ticket: {e}")
        return False


# ----- Handle Protocol URL Function -----
def handle_protocol_url(url):
    """Handle a protocol URL directly within the application"""
    try:
        logger.info(f"Handling protocol URL: {url}")

        # Extract the action and ID from the URL
        if "://" in url:
            protocol, path = url.split("://", 1)
        elif ":" in url:
            protocol, path = url.split(":", 1)
        else:
            path = url

        # Clean up the path
        path = path.strip("/").strip()

        # Check if this is an ignore action
        if path.startswith("ignore/"):
            ticket_id = path.replace("ignore/", "")
            logger.info(f"Ignore action via protocol for ticket: {ticket_id}")

            # Write to pending file for the main app to process
            write_pending_ignore(ticket_id)

            # No confirmation notification - just exit silently
            return True
        else:
            # Regular ticket viewing
            ticket_id = path
            logger.info(f"Extracted ticket ID: {ticket_id}")
            # Open the ticket in the browser
            return open_ticket_in_chrome(ticket_id)
    except Exception as e:
        logger.error(f"Error handling protocol URL: {e}")
        return False


# ----- Protocol Handler Registration -----
def register_protocol_handler():
    """Register the zendeskticket: protocol handler to use our application directly

    This registration is necessary for:
    1. "View Ticket" button - opens zendeskticket://12345
    2. "Ignore" button - opens zendeskticket://ignore/12345

    When to manually fix the protocol handler:
    - If clicking buttons does nothing
    - If the wrong application opens
    - After moving the app to a new location
    - If zendesk_launcher.py was previously handling the protocol

    To manually fix, run this app with: --fix-protocol
    """
    try:
        # IMPORTANT: Use the main app executable, NOT the launcher script
        if getattr(sys, 'frozen', False):
            app_path = sys.executable
            command = f'"{app_path}" "%1"'
        else:
            # If running as script, use the Python interpreter
            try:
                app_path = os.path.abspath(__file__)
            except NameError:
                # __file__ not available
                app_path = os.path.join(os.getcwd(), "zendesk_notifier.py")
            command = f'"{sys.executable}" "{app_path}" "%1"'

        logger.info(f"Registering protocol handler with command: {command}")
        logger.info(f"App path: {app_path}")

        # Define the protocol name
        protocol_name = "zendeskticket"

        # Try user-level registration first (HKEY_CURRENT_USER)
        try:
            logger.info("Attempting user-level protocol registration")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\{protocol_name}") as key:
                winreg.SetValue(key, "", winreg.REG_SZ, "URL:Zendesk Ticket Protocol")
                winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")

                # Create the DefaultIcon key
                with winreg.CreateKey(key, "DefaultIcon") as icon_key:
                    if getattr(sys, 'frozen', False):
                        winreg.SetValue(icon_key, "", winreg.REG_SZ, f"{sys.executable},0")
                    else:
                        winreg.SetValue(icon_key, "", winreg.REG_SZ, "")

                # Create the command key - THIS IS THE IMPORTANT PART
                with winreg.CreateKey(key, "shell\\open\\command") as cmd_key:
                    winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)
                    logger.info(f"Set command to: {command}")

            logger.info(f"Successfully registered {protocol_name} protocol handler at user level")

            # Verify the registration
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\{protocol_name}\\shell\\open\\command") as key:
                    registered_command = winreg.QueryValue(key, "")
                    logger.info(f"Verified registered command: {registered_command}")
            except Exception as e:
                logger.error(f"Failed to verify registration: {e}")

            return True
        except Exception as e:
            logger.warning(f"Failed to register protocol handler at user level: {e}")

            # Try to register at machine level (requires admin)
            try:
                logger.info("Attempting machine-level protocol registration")
                with winreg.CreateKey(winreg.HKEY_CLASSES_ROOT, protocol_name) as key:
                    winreg.SetValue(key, "", winreg.REG_SZ, "URL:Zendesk Ticket Protocol")
                    winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")

                    # Create the DefaultIcon key
                    with winreg.CreateKey(key, "DefaultIcon") as icon_key:
                        if getattr(sys, 'frozen', False):
                            winreg.SetValue(icon_key, "", winreg.REG_SZ, f"{sys.executable},0")
                        else:
                            winreg.SetValue(icon_key, "", winreg.REG_SZ, "")

                    # Create the command key
                    with winreg.CreateKey(key, "shell\\open\\command") as cmd_key:
                        winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)

                logger.info(f"Successfully registered {protocol_name} protocol handler at machine level")
                return True
            except Exception as e2:
                logger.error(f"Failed to register protocol handler at machine level: {e2}")

        # If we get here, both methods failed
        logger.error("Could not register protocol handler. Notifications may not work correctly.")
        return False

    except Exception as e:
        logger.error(f"Failed to register protocol handler: {e}")
        return False


# ----- Verify and Setup Protocol Handler -----
def ensure_protocol_handler():
    """Check if the protocol handler is registered and register it if needed

    The protocol handler is required for:
    1. Opening tickets when clicking "View Ticket" button
    2. Handling the "Ignore" button functionality

    It needs to be re-registered if:
    - The app was moved to a different location
    - Another app hijacked the zendeskticket:// protocol
    - The launcher script was previously registered instead of this app
    """
    protocol_name = "zendeskticket"

    # Check the current registration
    current_command = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\{protocol_name}\\shell\\open\\command") as key:
            current_command = winreg.QueryValue(key, "")
            logger.debug(f"Current protocol command: {current_command}")
    except WindowsError:
        logger.info("Protocol handler not found in HKEY_CURRENT_USER")

    # Check if the current command uses the launcher script
    if current_command and ("launcher" in current_command.lower() or "zendesk_launcher" in current_command.lower()):
        logger.warning("Protocol handler is using launcher script! Re-registering...")
        # Force re-registration
        return register_protocol_handler()

    # Check if we need to register
    if not current_command:
        logger.info("Protocol handler not found, registering now")
        return register_protocol_handler()

    # Check if the command points to our app
    if getattr(sys, 'frozen', False):
        expected_path = sys.executable.lower()
    else:
        try:
            expected_path = os.path.abspath(__file__).lower()
        except NameError:
            expected_path = "zendesk_notifier.py"

    # Just check if our executable/script is mentioned in the command
    if expected_path not in current_command.lower() and os.path.basename(expected_path) not in current_command.lower():
        logger.warning(f"Protocol handler points to wrong executable. Re-registering...")
        logger.debug(f"Expected: {expected_path}")
        logger.debug(f"Current: {current_command}")
        return register_protocol_handler()

    logger.debug("Protocol handler correctly registered")
    return True


# ----- Application Identity Setup -----
def setup_app_identity():
    """Set up application identity for proper notifications with icons"""
    try:
        # Find the icon path first
        icon_path = None
        for icon_name in ["icon.ico", "icon.png", "resources/icon.ico", "resources/icon.png"]:
            test_path = resource_path(icon_name)
            if os.path.exists(test_path):
                icon_path = test_path
                logger.info(f"Found app icon at: {icon_path}")
                break

        # If no icon found, use the executable
        if not icon_path and getattr(sys, 'frozen', False):
            icon_path = sys.executable
            logger.info(f"Using executable as icon: {icon_path}")

        # Register the app ID for notifications
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\AppUserModelId\\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)

            # Set the icon path if found
            if icon_path:
                winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
                winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)

        logger.info(f"Successfully registered app identity for notifications")

        # Create a shortcut with the proper AppUserModelID if running as executable
        if getattr(sys, 'frozen', False):
            create_app_shortcut(icon_path)

        return True
    except Exception as e:
        logger.error(f"Failed to set up app identity: {e}")
        return False


def create_app_shortcut(icon_path=None):
    """Create a shortcut with the proper AppUserModelID for notifications"""
    try:
        # Only create shortcut if we're running as executable
        if not getattr(sys, 'frozen', False):
            return

        # Get paths
        exe_path = sys.executable
        start_menu_path = os.path.join(os.environ["APPDATA"],
                                       "Microsoft", "Windows",
                                       "Start Menu", "Programs")
        shortcut_path = os.path.join(start_menu_path, f"{APP_NAME}.lnk")

        # Check if shortcut already exists
        if os.path.exists(shortcut_path):
            return

        # Create the shortcut using PowerShell
        icon_location = f"{icon_path},0" if icon_path else f"{exe_path},0"
        ps_script = f"""
        $WshShell = New-Object -ComObject WScript.Shell
        $Shortcut = $WshShell.CreateShortcut("{shortcut_path}")
        $Shortcut.TargetPath = "{exe_path}"
        $Shortcut.IconLocation = "{icon_location}"
        # Set AppUserModelID for proper notification handling
        $Shortcut.Properties.Item("System.AppUserModel.ID") = "{APP_ID}"
        $Shortcut.Save()
        """

        # Run the PowerShell script (hidden)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE

        subprocess.run(["powershell", "-Command", ps_script],
                       startupinfo=startupinfo,
                       capture_output=True, text=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)

        logger.info(f"Created application shortcut at {shortcut_path}")
        return True
    except Exception as e:
        logger.error(f"Failed to create application shortcut: {e}")
        return False


# ----- Helper Functions -----
def run_hidden_subprocess(cmd):
    """Run a subprocess without showing a console window"""
    try:
        # Create startup info to hide the window
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE

        # Combine flags for maximum console hiding
        creation_flags = subprocess.CREATE_NO_WINDOW
        # Don't use DETACHED_PROCESS as it might prevent Chrome from getting focus

        # Run the process with no window
        process = subprocess.Popen(
            cmd,
            startupinfo=startupinfo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creation_flags
        )

        logger.debug(f"Launched hidden subprocess: {' '.join(cmd)}")
        return process
    except Exception as e:
        logger.error(f"Error launching hidden subprocess: {e}")
        # Fallback without CREATE_NO_WINDOW
        try:
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE

            return subprocess.Popen(
                cmd,
                startupinfo=startupinfo,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
        except:
            # Final fallback
            return subprocess.Popen(cmd)


# ----- Ignore Communication Functions -----
def write_pending_ignore(ticket_id):
    """Write a ticket ID to the pending ignore file for the main app to process"""
    try:
        logger.info(f"Writing ticket {ticket_id} to pending ignore file...")

        # Read existing pending ignores if any
        pending = []
        if os.path.exists(PENDING_IGNORE_FILE):
            try:
                with open(PENDING_IGNORE_FILE, 'r') as f:
                    pending = json.load(f)
                    if not isinstance(pending, list):
                        pending = []
            except:
                pending = []

        # Add the new ticket ID if not already there
        ticket_id_str = str(ticket_id)
        if ticket_id_str not in pending:
            pending.append(ticket_id_str)
            logger.info(f"Adding ticket {ticket_id_str} to pending list")
        else:
            logger.info(f"Ticket {ticket_id_str} already in pending list")

        # Write back
        with open(PENDING_IGNORE_FILE, 'w') as f:
            json.dump(pending, f)

        logger.info(f"Successfully written {len(pending)} tickets to pending ignore file: {PENDING_IGNORE_FILE}")

        # Also try to directly add to ignored list if possible
        try:
            if hasattr(TicketTracker, 'ignored_tickets'):
                TicketTracker.ignored_tickets.add(int(ticket_id))
                TicketTracker.save_ignored_tickets()
                logger.info(f"Also directly added ticket {ticket_id} to ignored list")
        except Exception as e:
            logger.debug(f"Could not directly add to ignored list (normal if from notification): {e}")

        return True
    except Exception as e:
        logger.error(f"Error writing pending ignore file: {e}")
        logger.error(f"Pending file path: {PENDING_IGNORE_FILE}")
        return False

def check_and_process_pending_ignores():
    """Check for pending ignore requests and process them"""
    logger.debug(f"Checking for pending ignores at: {PENDING_IGNORE_FILE}")

    if not os.path.exists(PENDING_IGNORE_FILE):
        logger.debug("No pending ignore file found")
        return

    try:
        with open(PENDING_IGNORE_FILE, 'r') as f:
            pending = json.load(f)

        if pending:
            logger.info(f"Found {len(pending)} pending ignore requests: {pending}")

            # Process each pending ignore
            for ticket_id in pending:
                try:
                    ticket_id_int = int(ticket_id)
                    if ticket_id_int not in TicketTracker.ignored_tickets:
                        TicketTracker.ignored_tickets.add(ticket_id_int)
                        logger.info(f"Added ticket {ticket_id_int} to ignored list via pending file")
                    else:
                        logger.info(f"Ticket {ticket_id_int} already in ignored list")
                except ValueError:
                    logger.error(f"Invalid ticket ID in pending file: {ticket_id}")

            # Save the updated ignored tickets
            TicketTracker.save_ignored_tickets()

            # Log the current state
            logger.info(f"Current ignored tickets after processing: {TicketTracker.ignored_tickets}")

            # Remove the pending file
            os.remove(PENDING_IGNORE_FILE)
            logger.info("Processed and removed pending ignore file")
        else:
            logger.debug("Pending file exists but is empty")
            os.remove(PENDING_IGNORE_FILE)
    except Exception as e:
        logger.error(f"Error processing pending ignore file: {e}")
        # Try to remove the file anyway to prevent repeated errors
        try:
            os.remove(PENDING_IGNORE_FILE)
            logger.info("Removed corrupted pending file")
        except:
            pass


# ----- Toast Notification Function with Fallback -----
def create_toast_notification(ticket_id, title, message, notification_type="new"):
    """Build and display a toast notification with custom images and action buttons

    notification_type: "new", "sla", or "onhold"
    """
    # Check if notifications are paused
    global notifications_paused
    if notifications_paused:
        logger.info(f"Notification for ticket {ticket_id} skipped - notifications are paused")
        return False

    # Always ensure the protocol handler is set up since we use it for ignore
    ensure_protocol_handler()

    # Create the protocol URL
    protocol_url = f"zendeskticket://{ticket_id}"

    # Escape XML special characters
    import xml.sax.saxutils as saxutils
    title = saxutils.escape(title)
    message = saxutils.escape(message)

    # Select the appropriate image based on notification type
    if notification_type == "sla":
        image_name = "sla.png"
    elif notification_type == "onhold":
        image_name = "hold.png"
    else:  # default to "new"
        image_name = "new.png"

    image_path = None

    # Find the notification image
    for img_path in [
        image_name,
        f"resources/{image_name}",
        f"../resources/{image_name}"
    ]:
        try:
            test_path = resource_path(img_path)
            if os.path.exists(test_path):
                image_path = test_path
                logger.info(f"Found notification image at: {image_path}")
                break
        except Exception:
            pass

    # If image isn't found, don't include it
    if not image_path or not os.path.exists(image_path):
        logger.warning(f"Could not find image {image_name}, notification will not include an image")
        image_xml = ""
    else:
        # Just use the absolute path for the image
        image_xml = f'<image placement="appLogoOverride" src="{image_path}"/>'
        logger.debug(f"Using image: {image_path}")

    # Define custom actions - use protocol for both actions
    actions_xml = f"""<actions>
    <action content="View Ticket" arguments="{protocol_url}" activationType="protocol"/>
    <action content="Ignore" arguments="zendeskticket://ignore/{ticket_id}" activationType="protocol"/>
  </actions>"""

    # XML for the toast notification - clean format
    if image_xml:
        toast_xml = f"""<toast launch="{protocol_url}" duration="{NOTIFICATION_DURATION}">
  <visual>
    <binding template="ToastGeneric">
      <text>{title}</text>
      <text>{message}</text>
      {image_xml}
    </binding>
  </visual>
  {actions_xml}
</toast>"""
    else:
        toast_xml = f"""<toast launch="{protocol_url}" duration="{NOTIFICATION_DURATION}">
  <visual>
    <binding template="ToastGeneric">
      <text>{title}</text>
      <text>{message}</text>
    </binding>
  </visual>
  {actions_xml}
</toast>"""

    # Log the XML for debugging
    logger.debug(f"Toast XML length: {len(toast_xml)} characters")
    if len(toast_xml) < 2000:  # Only log if not too long
        logger.debug(f"Toast XML:\n{toast_xml}")

    try:
        # Load the XML document
        xml_doc = XmlDocument()
        xml_doc.load_xml(toast_xml)

        # Create the toast notification
        toast = ToastNotification(xml_doc)

        # Show the notification with proper app ID
        notifier = ToastNotificationManager.create_toast_notifier(APP_ID)
        notifier.show(toast)

        logger.info(f"Toast notification sent for ticket {ticket_id} using APP_ID: {APP_ID}")
        return True
    except Exception as e:
        logger.error(f"Notification error for ticket {ticket_id}: {e}")
        logger.exception("Full exception details:")

        # Try a fallback simple notification
        try:
            fallback_xml = f"""<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>{title}</text>
      <text>{message}</text>
    </binding>
  </visual>
</toast>"""
            xml_doc = XmlDocument()
            xml_doc.load_xml(fallback_xml)
            toast = ToastNotification(xml_doc)
            notifier = ToastNotificationManager.create_toast_notifier(APP_ID)
            notifier.show(toast)
            logger.info("Fallback notification sent without buttons")
            return True
        except:
            logger.error("Even fallback notification failed")
            return False


# ----- Zendesk API Functions -----
def get_tickets_for_user(user):
    """Poll Zendesk API for tickets assigned to the given user."""
    url = f"https://{ZENDESK_SUBDOMAIN}.zendesk.com/api/v2/users/{user['id']}/tickets/assigned.json"

    try:
        response = requests.get(url, auth=(f"{user['email']}/token", ZENDESK_TOKEN))
        response.raise_for_status()

        tickets = response.json().get("tickets", [])
        logger.info(f"Fetched {len(tickets)} tickets for user {user['name']} ({user['email']})")

        # Log ticket IDs for debugging
        if tickets:
            ticket_ids = [t['id'] for t in tickets if t.get('status') == 'open']
            if ticket_ids:
                logger.debug(f"Open ticket IDs for {user['name']}: {ticket_ids}")

        # Add the user info to each ticket for later use
        for ticket in tickets:
            ticket["assigned_user"] = user

        return tickets
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching tickets for {user['email']}: {e}")
        return []


def get_requester_id(ticket):
    """Get the requester ID from a ticket."""
    return ticket.get("requester_id")


def extract_requester_email(ticket):
    """Retrieve the requester email via Zendesk API."""
    requester_id = ticket.get("requester_id")
    url = f"https://{ZENDESK_SUBDOMAIN}.zendesk.com/api/v2/users/{requester_id}.json"
    auth_credentials = (f"{ticket['assigned_user']['email']}/token", ZENDESK_TOKEN)

    try:
        response = requests.get(url, auth=auth_credentials)
        response.raise_for_status()

        user_data = response.json().get("user", {})
        return user_data.get("email", "Unknown")
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching requester email for ticket {ticket['id']}: {e}")
        return "Unknown"


def get_latest_client_message(ticket, ticket_description, requester_id):
    """Retrieve the latest client message from the ticket's comments."""
    ticket_id = ticket["id"]
    url = f"https://{ZENDESK_SUBDOMAIN}.zendesk.com/api/v2/tickets/{ticket_id}/comments.json"
    auth_credentials = (f"{ticket['assigned_user']['email']}/token", ZENDESK_TOKEN)

    try:
        response = requests.get(url, auth=auth_credentials)
        response.raise_for_status()

        comments = response.json().get("comments", [])

        # Look for client messages, starting from the most recent
        for comment in reversed(comments):
            # Check for chat transcript messages
            if comment["author_id"] == -1 and comment["via"]["channel"] == "chat_transcript":
                body = comment.get("body", "")
                lines = body.split("\n")
                for line in reversed(lines):
                    if line.strip().startswith(f"({requester_id})"):
                        return line.strip()
                return body
            # Check for messages from the requester
            elif comment["author_id"] == requester_id:
                return comment.get("body", "")

        # If no messages found, return the ticket description
        return ticket_description or "No client message found"
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching comments for ticket {ticket_id}: {e}")
        return "Error retrieving latest message"


# ----- Ticket Tracking and Notification -----
class TicketTracker:
    """Class to track the status of tickets and manage notifications"""

    # Class variable to store ignored ticket IDs
    ignored_tickets = set()
    # Dictionary to store on-hold tickets with their last updated times
    onhold_tickets = {}
    # Path to store ignored tickets
    ignored_tickets_file = os.path.join(APP_DATA_DIR, "ignored_tickets.json")
    # Path to store on-hold tickets
    onhold_tickets_file = os.path.join(APP_DATA_DIR, "onhold_tickets.json")
    # Last time we checked for on-hold reminders
    last_onhold_check = 0

    # Static initialization - load ignored tickets immediately
    @classmethod
    def static_init(cls):
        """Initialize class-level data"""
        cls.load_ignored_tickets()
        cls.load_onhold_tickets()

    def __init__(self):
        self.tickets = {}
        self.state_file = os.path.join(APP_DATA_DIR, "ticket_state.json")
        self.load_state()
        # Ensure class-level data is loaded
        if not self.__class__.ignored_tickets and os.path.exists(self.__class__.ignored_tickets_file):
            self.__class__.load_ignored_tickets()
        if not self.__class__.onhold_tickets and os.path.exists(self.__class__.onhold_tickets_file):
            self.__class__.load_onhold_tickets()

    def load_state(self):
        """Load saved ticket state from file"""
        try:
            if os.path.exists(self.state_file):
                with open(self.state_file, 'r') as f:
                    data = json.load(f)
                    # Convert string keys back to integers
                    self.tickets = {int(k): v for k, v in data.items()}
                    logger.info(f"Loaded state for {len(self.tickets)} tickets")
        except Exception as e:
            logger.error(f"Error loading ticket state: {e}")

    def save_state(self):
        """Save current ticket state to file"""
        try:
            with open(self.state_file, 'w') as f:
                # Convert ticket_id (int) to string for JSON
                data = {str(k): v for k, v in self.tickets.items()}
                json.dump(data, f)
            logger.debug("Saved ticket state")
        except Exception as e:
            logger.error(f"Error saving ticket state: {e}")

    @classmethod
    def load_ignored_tickets(cls):
        """Load ignored tickets from file"""
        try:
            if os.path.exists(cls.ignored_tickets_file):
                with open(cls.ignored_tickets_file, 'r') as f:
                    data = json.load(f)
                    # Convert string IDs to integers
                    cls.ignored_tickets = set(int(ticket_id) for ticket_id in data)
                    logger.info(f"Loaded {len(cls.ignored_tickets)} ignored tickets: {cls.ignored_tickets}")
        except Exception as e:
            logger.error(f"Error loading ignored tickets: {e}")
            cls.ignored_tickets = set()

    @classmethod
    def save_ignored_tickets(cls):
        """Save ignored tickets to file"""
        try:
            with open(cls.ignored_tickets_file, 'w') as f:
                # Convert integers to strings for JSON
                data = [str(ticket_id) for ticket_id in cls.ignored_tickets]
                json.dump(data, f)
            logger.debug(f"Saved {len(cls.ignored_tickets)} ignored tickets to {cls.ignored_tickets_file}")
            logger.debug(f"Ignored tickets: {cls.ignored_tickets}")
        except Exception as e:
            logger.error(f"Error saving ignored tickets: {e}")

    @classmethod
    def load_onhold_tickets(cls):
        """Load on-hold tickets from file"""
        try:
            if os.path.exists(cls.onhold_tickets_file):
                with open(cls.onhold_tickets_file, 'r') as f:
                    data = json.load(f)
                    # Convert string keys to integers
                    cls.onhold_tickets = {int(k): v for k, v in data.items()}
                    logger.info(f"Loaded {len(cls.onhold_tickets)} on-hold tickets")
        except Exception as e:
            logger.error(f"Error loading on-hold tickets: {e}")
            cls.onhold_tickets = {}

    @classmethod
    def save_onhold_tickets(cls):
        """Save on-hold tickets to file"""
        try:
            with open(cls.onhold_tickets_file, 'w') as f:
                # Convert integer keys to strings for JSON
                data = {str(k): v for k, v in cls.onhold_tickets.items()}
                json.dump(data, f)
            logger.debug(f"Saved {len(cls.onhold_tickets)} on-hold tickets")
        except Exception as e:
            logger.error(f"Error saving on-hold tickets: {e}")

    def process_tickets(self, current_tickets):
        """Process each ticket and send notifications as needed"""
        global enable_onhold_reminders, onhold_reminder_interval

        # Check for any pending ignore requests
        check_and_process_pending_ignores()

        # Reload ignored tickets in case they were modified by another instance
        self.__class__.load_ignored_tickets()

        current_time = time.time()
        current_ticket_ids = set()

        # Process regular tickets
        for ticket in current_tickets:
            ticket_id = ticket["id"]
            current_ticket_ids.add(ticket_id)
            current_status = ticket["status"].lower()

            # Check if we need to notify about this ticket
            if current_status == "open":
                self._handle_open_ticket(ticket, current_time)
            elif current_status == "hold":
                self._handle_onhold_ticket(ticket, current_time)
            else:
                # If the ticket was previously tracked but now has a different status, remove it
                if ticket_id in self.tickets:
                    logger.info(f"Ticket {ticket_id} status changed from open to {current_status}")
                    del self.tickets[ticket_id]

                # If it was in on-hold tickets, remove it
                if ticket_id in self.__class__.onhold_tickets:
                    logger.info(f"Ticket {ticket_id} status changed from on-hold to {current_status}")
                    del self.__class__.onhold_tickets[ticket_id]
                    self.__class__.save_onhold_tickets()

                # *** Remove from ignored tickets on ANY status change (if not open) ***
                if ticket_id in self.__class__.ignored_tickets:
                    logger.info(
                        f"Ticket {ticket_id} status changed from open to {current_status}. Removing from ignored list.")
                    self.__class__.ignored_tickets.remove(ticket_id)
                    self.__class__.save_ignored_tickets()

        # Clean up tickets that are no longer in the current list
        for tid in list(self.tickets.keys()):
            if tid not in current_ticket_ids:
                logger.debug(f"Removing tracker for missing ticket {tid}")
                del self.tickets[tid]

        # Check if we need to send reminders for on-hold tickets
        current_time_minutes = current_time // 60
        if enable_onhold_reminders and (
                current_time_minutes - self.__class__.last_onhold_check) >= ONHOLD_REMINDER_CHECK_INTERVAL:
            self.__class__.last_onhold_check = current_time_minutes
            self._check_onhold_reminders(current_time)

        # Save state after processing
        self.save_state()

    def _handle_open_ticket(self, ticket, current_time):
        """Handle logic for open tickets - initial notification and reminders"""
        global enable_sla_reminders

        ticket_id = ticket["id"]

        # Skip if this ticket is in the ignored list
        if ticket_id in self.__class__.ignored_tickets:
            logger.debug(f"Skipping ignored ticket {ticket_id}")
            return

        requester_id = get_requester_id(ticket)
        subject = ticket.get("subject", "(No Subject)")
        assigned_user = ticket.get("assigned_user", {})
        assigned_name = assigned_user.get("name", "Unknown")

        # Check if this is a new ticket or one we've seen before
        if ticket_id not in self.tickets:
            logger.info(f"New open ticket detected: {ticket_id} - {subject}")
            logger.info(f"Ignored tickets at detection time: {self.__class__.ignored_tickets}")

            # Get additional information
            requester_email = extract_requester_email(ticket)
            ticket_desc = ticket.get("description", "")
            latest_msg = get_latest_client_message(ticket, ticket_desc, requester_id)

            # Send initial notification
            title = f"New Zendesk Ticket: {subject}"
            message = f"Assigned to: {assigned_name}\nEmail: {requester_email}\nLatest Message: {latest_msg[:120]}..."
            create_toast_notification(ticket_id, title, message, notification_type="new")

            # Track this ticket
            self.tickets[ticket_id] = {
                "status": "open",
                "open_time": current_time,
                "last_reminder_min": 0,
                "subject": subject
            }
        else:
            # This is a ticket we've seen before, check if we need to send a reminder
            if not enable_sla_reminders:
                return  # Skip reminders if disabled

            tracker = self.tickets[ticket_id]
            elapsed_minutes = int((current_time - tracker["open_time"]) // 60)

            # Send reminder every REMINDER_INTERVAL seconds
            if elapsed_minutes >= tracker["last_reminder_min"] + (REMINDER_INTERVAL // 60):
                logger.info(f"Sending reminder for ticket {ticket_id} after {elapsed_minutes} minutes")

                # Get updated information
                requester_email = extract_requester_email(ticket)
                ticket_desc = ticket.get("description", "")
                latest_msg = get_latest_client_message(ticket, ticket_desc, requester_id)

                # Send reminder notification
                title = f"SLA REMINDER - {elapsed_minutes} MIN: {subject}"
                message = f"Assigned to: {assigned_name}\nEmail: {requester_email}\nLatest Message: {latest_msg[:120]}..."
                create_toast_notification(ticket_id, title, message, notification_type="sla")

                # Update last reminder time
                tracker["last_reminder_min"] = elapsed_minutes

    def _handle_onhold_ticket(self, ticket, current_time):
        """Handle logic for on-hold tickets - tracking last updated time"""
        ticket_id = ticket["id"]

        # Get the last updated timestamp from the ticket
        last_updated = ticket.get("updated_at", "")
        if not last_updated:
            return

        # Log the raw updated_at value for debugging
        logger.debug(f"Ticket {ticket_id} updated_at raw value: {last_updated}")

        # Convert ISO 8601 string to timestamp, handling time zones
        try:
            # Parse ISO 8601 format directly
            from datetime import datetime
            import dateutil.parser

            # Parse with dateutil for better timezone handling
            parsed_date = dateutil.parser.parse(last_updated)
            # Convert to UTC time
            last_updated_time = parsed_date.timestamp()

            logger.debug(
                f"Ticket {ticket_id} parsed timestamp: {last_updated_time}, local time: {time.ctime(last_updated_time)}")
        except (ValueError, ImportError) as e:
            logger.error(f"Could not parse updated_at time for ticket {ticket_id}: {last_updated}, error: {e}")
            # Fallback to simpler parsing method
            try:
                # Try to handle basic ISO format without proper timezone parsing
                if "Z" in last_updated:
                    # UTC time
                    last_updated = last_updated.replace("Z", "")
                    if "." in last_updated:
                        last_updated = last_updated.split(".")[0]
                    last_updated_time = time.mktime(time.strptime(last_updated, "%Y-%m-%dT%H:%M:%S"))
                else:
                    # Local time or time with offset
                    if "+" in last_updated:
                        last_updated = last_updated.split("+")[0]
                    if "." in last_updated:
                        last_updated = last_updated.split(".")[0]
                    last_updated_time = time.mktime(time.strptime(last_updated, "%Y-%m-%dT%H:%M:%S"))

                logger.debug(
                    f"Ticket {ticket_id} fallback timestamp: {last_updated_time}, local time: {time.ctime(last_updated_time)}")
            except ValueError as e2:
                logger.error(f"Fallback parsing also failed for ticket {ticket_id}: {e2}")
                return

        # Store the on-hold ticket info
        subject = ticket.get("subject", "(No Subject)")

        # Check if this is a new on-hold ticket or updated
        if ticket_id not in self.__class__.onhold_tickets or self.__class__.onhold_tickets[ticket_id][
            "updated_at"] < last_updated_time:
            logger.info(f"Tracking on-hold ticket: {ticket_id} - {subject}")
            self.__class__.onhold_tickets[ticket_id] = {
                "updated_at": last_updated_time,
                "subject": subject,
                "last_reminder": 0,  # Initialize with 0 (no reminders sent yet)
                "requester_id": get_requester_id(ticket),
                "assigned_user": ticket.get("assigned_user", {})
            }
            self.__class__.save_onhold_tickets()

    def _check_onhold_reminders(self, current_time):
        """Check if we need to send reminders for on-hold tickets"""
        global onhold_reminder_interval

        if not self.__class__.onhold_tickets:
            return

        logger.debug(f"Checking on-hold reminders for {len(self.__class__.onhold_tickets)} tickets")

        for ticket_id, ticket_info in list(self.__class__.onhold_tickets.items()):
            # The ticket was last updated at this UNIX timestamp
            updated_at = ticket_info["updated_at"]

            # How long has it been on hold? (in minutes)
            elapsed_minutes = int((current_time - updated_at) / 60)
            elapsed_hours = elapsed_minutes / 60  # float; for message

            # Time since last reminder (in minutes)
            last_reminder_ts = ticket_info.get("last_reminder", 0)
            minutes_since_last_reminder = int((current_time - last_reminder_ts) / 60) if last_reminder_ts else None

            logger.debug(
                f"Ticket {ticket_id} updated {elapsed_minutes} min ago, interval set: {onhold_reminder_interval} min, last_reminder_ts: {last_reminder_ts}")

            # Do we need to send a reminder?
            if elapsed_minutes >= onhold_reminder_interval:
                # Only remind if first reminder, or enough time elapsed since last
                if (
                        last_reminder_ts is None or
                        last_reminder_ts == 0 or
                        (current_time - last_reminder_ts) >= (onhold_reminder_interval * 60)
                ):
                    # Format the elapsed time for the notification
                    if elapsed_hours < 1:
                        time_display = f"{elapsed_minutes} MINUTES"
                    elif int(elapsed_hours) == elapsed_hours:
                        time_display = f"{int(elapsed_hours)} HOURS"
                    else:
                        time_display = f"{elapsed_hours:.1f} HOURS"

                    # Build ticket user info
                    subject = ticket_info["subject"]
                    assigned_user = ticket_info.get("assigned_user", {})
                    assigned_name = assigned_user.get("name", "Unknown")
                    requester_id = ticket_info.get("requester_id")
                    mock_ticket = {"id": ticket_id, "assigned_user": assigned_user}
                    requester_email = extract_requester_email(mock_ticket)

                    title = f"ON-HOLD TICKET REMINDER - {time_display}: {subject}"
                    message = f"Assigned to: {assigned_name}\nEmail: {requester_email}\nOn hold for {time_display}"

                    create_toast_notification(ticket_id, title, message, notification_type="onhold")

                    # Update last reminder timestamp to now (UNIX time)
                    ticket_info["last_reminder"] = current_time
                    self.__class__.save_onhold_tickets()


# ----- User Selection Dialog -----
def show_user_selection_dialog():
    """Show a simple dialog to select users to monitor"""
    global selected_users

    # Create and configure the dialog window
    dialog = tk.Tk()
    dialog.title(f"Select Zendesk Users to Monitor - {APP_NAME}")
    dialog.geometry("400x350")
    dialog.resizable(False, False)

    # Center the dialog on screen
    dialog.update_idletasks()
    width = dialog.winfo_width()
    height = dialog.winfo_height()
    x = (dialog.winfo_screenwidth() // 2) - (width // 2)
    y = (dialog.winfo_screenheight() // 2) - (height // 2)
    dialog.geometry(f"{width}x{height}+{x}+{y}")

    # Create a frame for the dialog content
    frame = ttk.Frame(dialog, padding=10)
    frame.pack(fill=tk.BOTH, expand=True)

    # Create a label for instructions
    ttk.Label(frame, text="Select users to monitor for tickets:", font=("Arial", 12)).pack(pady=10)

    # Create a container frame for canvas and scrollbar
    canvas_container = ttk.Frame(frame)
    canvas_container.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

    # Create a scrollable frame for checkbuttons if there are many users
    canvas = tk.Canvas(canvas_container, height=200)
    scrollbar = ttk.Scrollbar(canvas_container, orient="vertical", command=canvas.yview)
    scrollable_frame = ttk.Frame(canvas)

    scrollable_frame.bind(
        "<Configure>",
        lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
    )

    canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)

    # Pack canvas and scrollbar within their container
    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    # Show loading message if no users loaded yet
    if not ALL_USERS:
        loading_label = ttk.Label(scrollable_frame, text="Loading users from Zendesk...", font=("Arial", 10, "italic"))
        loading_label.pack(pady=20)

    # Create variables to store checkbutton states
    user_vars = {}
    for user in ALL_USERS:
        user_vars[user["id"]] = tk.BooleanVar(value=any(u["id"] == user["id"] for u in selected_users))

    # Add checkbuttons for each user
    for user in ALL_USERS:
        ttk.Checkbutton(
            scrollable_frame,
            text=f"{user['name']} ({user['email']})",
            variable=user_vars[user["id"]]
        ).pack(anchor=tk.W, pady=2)

    # Create a button frame at the bottom
    button_frame = ttk.Frame(frame)
    button_frame.pack(fill=tk.X, side=tk.BOTTOM, pady=(0, 5))

    # Create a "Select All" button
    def select_all():
        for var in user_vars.values():
            var.set(True)

    ttk.Button(button_frame, text="Select All", command=select_all).pack(side=tk.LEFT, padx=5)

    # Create a "Clear All" button
    def clear_all():
        for var in user_vars.values():
            var.set(False)

    ttk.Button(button_frame, text="Clear All", command=clear_all).pack(side=tk.LEFT, padx=5)

    # Create an "OK" button
    def on_ok():
        # Update selected users based on checkbutton states
        global selected_users
        selected_users = [user for user in ALL_USERS if user_vars[user["id"]].get()]

        # Save configuration
        save_config()

        # Close the dialog
        dialog.destroy()

    ttk.Button(button_frame, text="OK", command=on_ok).pack(side=tk.RIGHT, padx=5)

    # Run the dialog
    dialog.mainloop()

    # Return the selected users
    return selected_users


# ----- On-Hold Settings Dialog -----
def show_onhold_settings_dialog():
    """Show a dialog to configure on-hold reminder settings"""
    global onhold_reminder_interval, enable_onhold_reminders

    # Create and configure the dialog window
    dialog = tk.Tk()
    dialog.title(f"On-Hold Ticket Reminder Settings - {APP_NAME}")
    dialog.geometry("400x320")
    dialog.resizable(False, False)

    # Center the dialog on screen
    dialog.update_idletasks()
    width = dialog.winfo_width()
    height = dialog.winfo_height()
    x = (dialog.winfo_screenwidth() // 2) - (width // 2)
    y = (dialog.winfo_screenheight() // 2) - (height // 2)
    dialog.geometry(f"{width}x{height}+{x}+{y}")

    # Create a frame for the dialog content
    frame = ttk.Frame(dialog, padding=10)
    frame.pack(fill=tk.BOTH, expand=True)

    # Create a label for instructions
    ttk.Label(frame, text="Set reminder interval for on-hold tickets:", font=("Arial", 12)).pack(pady=10)

    # Create a variable for the current setting
    interval_var = tk.IntVar(value=onhold_reminder_interval)

    # Function to update the label based on slider value
    def update_interval_label(value):
        try:
            # Convert value to float first as Scale widget can return a string with a float
            val = float(value)
            hours = int(val // 60)
            minutes = int(val % 60)
            if hours == 0:
                interval_label.config(text=f"Reminder Interval: {minutes} minutes")
            elif minutes == 0:
                interval_label.config(text=f"Reminder Interval: {hours} hours")
            else:
                interval_label.config(text=f"Reminder Interval: {hours} hours {minutes} minutes")
        except (ValueError, TypeError) as e:
            logger.error(f"Error updating interval label: {e}")
            interval_label.config(text="Error parsing value")

    # Create a label to display the current setting
    interval_label = ttk.Label(frame, text="")
    interval_label.pack(pady=5)

    # Create a scale (slider) for selecting the interval
    scale = ttk.Scale(
        frame,
        from_=30,
        to=480,  # 8 hours maximum
        orient=tk.HORIZONTAL,
        variable=interval_var,
        command=update_interval_label,
        length=300
    )
    scale.pack(pady=10)

    # Create buttons for quick selection (30-minute increments)
    button_frame = ttk.Frame(frame)
    button_frame.pack(pady=10)

    # Define the intervals in minutes (30m, 1h, 1h30m, 2h, 3h, 4h)
    intervals = [30, 60, 90, 120, 180, 240]

    # Create a button for each interval
    for interval in intervals:
        hours = interval // 60
        minutes = interval % 60

        if hours == 0:
            label = f"{minutes}m"
        elif minutes == 0:
            label = f"{hours}h"
        else:
            label = f"{hours}h {minutes}m"

        ttk.Button(
            button_frame,
            text=label,
            command=lambda i=interval: (interval_var.set(i), update_interval_label(i))
        ).pack(side=tk.LEFT, padx=5)

    # Create an "Enable Reminders" checkbox
    enable_var = tk.BooleanVar(value=enable_onhold_reminders)
    ttk.Checkbutton(
        frame,
        text="Enable On-Hold Reminders",
        variable=enable_var
    ).pack(pady=15)

    # Create an "OK" button
    def on_ok():
        # Update settings based on dialog values
        global enable_onhold_reminders, onhold_reminder_interval
        enable_onhold_reminders = enable_var.get()
        onhold_reminder_interval = interval_var.get()

        # Save configuration
        save_config()

        # Close the dialog
        dialog.destroy()

    ttk.Button(frame, text="OK", command=on_ok).pack(side=tk.BOTTOM, pady=10)

    # Initialize the label
    update_interval_label(interval_var.get())

    # Run the dialog
    dialog.mainloop()


# ----- System Tray Application -----
class ZendeskTrayApp:
    def __init__(self):
        """
        Initialize the Zendesk Tray Application

        Protocol Handler Notes:
        The protocol handler is automatically checked and registered at startup.
        If notification buttons stop working, you may need to fix the protocol handler by:
        1. Running the app with command: your_app.exe --fix-protocol
        2. This is needed if:
           - The app was moved to a different location
           - Another app hijacked the zendeskticket:// protocol
           - The old zendesk_launcher.py is still registered
        """
        # First, fetch all users from Zendesk
        global ALL_USERS
        logger.info("Fetching Zendesk users...")
        ALL_USERS = get_all_support_users()

        # Load configuration after users are loaded
        load_config()

        # Check for any pending ignores from previous runs
        logger.info(f"Checking for pending ignores at: {PENDING_IGNORE_FILE}")
        check_and_process_pending_ignores()

        # Register the app for notifications properly
        register_app_for_notifications()

        # Ensure protocol handler is correctly set up
        ensure_protocol_handler()

        # Create icon for the tray - try multiple locations
        self.icon = None
        for icon_name in ["icon.png", "resources/icon.png", "icon.ico", "resources/icon.ico"]:
            try:
                icon_path = resource_path(icon_name)
                logger.debug(f"Trying to load icon from: {icon_path}")
                if os.path.exists(icon_path):
                    self.icon = Image.open(icon_path)
                    logger.info(f"Successfully loaded icon from {icon_path}")
                    break
            except Exception as e:
                logger.warning(f"Failed to load icon from {icon_path}: {e}")

        # If all attempts fail, create a default icon
        if not self.icon:
            logger.warning("Creating a default icon")
            # Create a simple default icon (32x32 green square)
            self.icon = Image.new('RGB', (32, 32), color=(0, 128, 0))

        # Flag to indicate if the app is currently monitoring
        self.monitoring = False

        # Create the ticket tracker
        self.tracker = TicketTracker()

        # Create the tray icon
        self.create_tray_icon()

        # Register protocol handler
        ensure_protocol_handler()

        # If no users are selected, show the user selection dialog
        if not selected_users:
            self.show_initial_dialog()
        else:
            # Start monitoring if there are already selected users
            self.start_monitoring()

        # Apply auto-start setting if needed
        if auto_start_enabled:
            setup_auto_start(True)

    def create_tray_icon(self):
        """Create the system tray icon and its menu"""
        # Define the menu
        self.menu = pystray.Menu(
            item('Status', self.get_status_text, enabled=False),
            item('Pause', self.toggle_pause, checked=lambda _: notifications_paused),
            item('Select Users', self.show_user_selection),
            item('Toggle SLA Reminders', self.toggle_sla_reminders, checked=lambda _: enable_sla_reminders),
            item('On-Hold Reminders', self.show_onhold_settings),
            item('Auto-start with Windows', self.toggle_auto_start, checked=lambda _: auto_start_enabled),
            item('Refresh Users', self.refresh_users),
            item('Exit', self.on_exit)
        )

        # Create the icon
        self.tray_icon = pystray.Icon(APP_NAME, self.icon, APP_NAME, self.menu)

    def refresh_users(self, _=None):
        """Refresh the list of users from Zendesk"""
        global ALL_USERS
        logger.info("Refreshing Zendesk users...")

        # Fetch users in a separate thread to avoid blocking
        def fetch_and_update():
            new_users = get_all_support_users()
            if new_users:
                ALL_USERS = new_users
                logger.info(f"Successfully refreshed users. Total: {len(ALL_USERS)}")
            else:
                logger.error("Failed to refresh users from Zendesk")

        refresh_thread = threading.Thread(target=fetch_and_update)
        refresh_thread.daemon = True
        refresh_thread.start()

    def get_status_text(self, _):
        """Get the current status text for the menu"""
        # Check if notifications are paused
        if notifications_paused:
            return "NOTIFICATIONS PAUSED"

        if not self.monitoring:
            return "Not monitoring"
        if not selected_users:
            return "No users selected"

        user_count = len(selected_users)
        if user_count == 1:
            return f"Monitoring: {selected_users[0]['name']}"
        else:
            return f"Monitoring: {user_count} users"

    def show_initial_dialog(self):
        """Show the initial user selection dialog when the app starts"""
        # Create a thread to show the dialog
        # This keeps the tray icon responsive
        dialog_thread = threading.Thread(target=self.run_initial_dialog)
        dialog_thread.daemon = True
        dialog_thread.start()

    def run_initial_dialog(self):
        """Run the initial dialog in a separate thread"""
        # Give the tray icon a moment to initialize
        time.sleep(1)

        # Show the user selection dialog
        global selected_users
        selected_users = show_user_selection_dialog()

        # Start monitoring if users were selected
        if selected_users:
            self.start_monitoring()
        else:
            # If no users selected, show a notification
            logger.info("No users selected. Monitoring disabled.")

    def show_user_selection(self, _=None):
        """Show the user selection dialog from the tray menu"""
        # Create a thread to show the dialog
        dialog_thread = threading.Thread(target=self.run_dialog_from_menu)
        dialog_thread.daemon = True
        dialog_thread.start()

    def run_dialog_from_menu(self):
        """Run the user selection dialog from the menu"""
        global selected_users

        # Show the user selection dialog
        new_selection = show_user_selection_dialog()

        # If the selection changed
        if new_selection != selected_users:
            selected_users = new_selection

            # Restart monitoring with new selection
            if selected_users:
                if self.monitoring:
                    # Restart monitoring
                    self.monitoring = False
                    time.sleep(0.5)  # Give monitoring thread time to exit
                self.start_monitoring()
            else:
                # Stop monitoring if no users are selected
                self.monitoring = False

    def show_onhold_settings(self, _=None):
        """Show the on-hold reminder settings dialog"""
        # Create a thread to show the dialog
        dialog_thread = threading.Thread(target=self.run_onhold_settings_dialog)
        dialog_thread.daemon = True
        dialog_thread.start()

    def run_onhold_settings_dialog(self):
        """Run the on-hold settings dialog in a separate thread"""
        show_onhold_settings_dialog()

    def toggle_sla_reminders(self, _):
        """Toggle SLA reminders on/off"""
        global enable_sla_reminders
        enable_sla_reminders = not enable_sla_reminders
        logger.info(f"SLA reminders {'enabled' if enable_sla_reminders else 'disabled'}")

        # Save configuration
        save_config()

    def toggle_auto_start(self, _):
        """Toggle auto-start with Windows"""
        global auto_start_enabled
        setup_auto_start(not auto_start_enabled)

    def toggle_pause(self, _):
        """Toggle notification pause state"""
        global notifications_paused
        notifications_paused = not notifications_paused
        logger.info(f"Notifications {'paused' if notifications_paused else 'resumed'}")

        # Save configuration
        save_config()

    def start_monitoring(self):
        """Start the monitoring thread"""
        if self.monitoring:
            logger.info("Already monitoring, ignoring start request")
            return

        if not selected_users:
            logger.info("No users selected, cannot start monitoring")
            return

        self.monitoring = True
        logger.info(f"Starting to monitor tickets for {len(selected_users)} users")

        # Start the monitoring thread
        self.monitor_thread = threading.Thread(target=self.monitor_tickets)
        self.monitor_thread.daemon = True
        self.monitor_thread.start()

    def monitor_tickets(self):
        """Monitor tickets for selected users"""
        try:
            cycle_count = 0
            while self.monitoring and selected_users:
                cycle_count += 1
                all_tickets = []

                # Log monitoring cycle
                if cycle_count % 12 == 1:  # Log every minute (12 * 5 seconds)
                    logger.info(f"Monitoring cycle {cycle_count}: {len(selected_users)} users, {len(TicketTracker.ignored_tickets)} ignored tickets")

                # Collect tickets from all selected users
                for user in selected_users:
                    tickets = get_tickets_for_user(user)
                    if tickets:
                        all_tickets.extend(tickets)

                # Process the tickets
                if all_tickets:
                    logger.debug(f"Processing {len(all_tickets)} tickets...")
                    self.tracker.process_tickets(all_tickets)

                # Sleep before polling again
                time.sleep(POLLING_INTERVAL)
        except Exception as e:
            logger.error(f"Error in monitoring thread: {e}")
            self.monitoring = False

    def on_exit(self, _=None):
        """Handle exit menu item"""
        # Stop monitoring
        self.monitoring = False

        # Save configuration
        save_config()

        # Stop the tray icon
        self.tray_icon.stop()

    def run(self):
        """Run the tray application"""
        # Ensure the protocol handler is registered
        ensure_protocol_handler()

        # Run the icon loop
        self.tray_icon.run()


# ----- Command Line Arguments Handler -----
def handle_command_line():
    """Handle command line arguments including protocol URLs and ignore actions"""
    if len(sys.argv) > 1:
        # Get the argument
        arg = sys.argv[1]
        logger.info(f"Command line argument: {arg}")

        # Check for debug flag
        if arg == "--debug":
            logger.info("Debug mode enabled")
            return "debug"

        # Check for --fix-protocol flag
        if arg == "--fix-protocol":
            logger.info("Fixing protocol handler...")
            if register_protocol_handler():
                logger.info("Protocol handler fixed successfully")
            else:
                logger.error("Failed to fix protocol handler")
            return "exit"

        # Check for --ignore flag
        if arg == "--ignore" and len(sys.argv) > 2:
            ticket_id = sys.argv[2]
            logger.info(f"Ignore flag detected for ticket {ticket_id}")

            # Write to pending file
            if write_pending_ignore(ticket_id):
                logger.info(f"Successfully wrote ticket {ticket_id} to pending ignore file")

            return "ignore"

        # Check for ignore action (legacy format)
        if arg.startswith("ignore:"):
            ticket_id = arg.split(":", 1)[1]
            logger.info(f"Legacy ignore action detected for ticket {ticket_id}")

            # Write to pending file for the main app to process
            write_pending_ignore(ticket_id)
            return "ignore"

        # Check if this looks like a protocol activation and handle directly
        if arg.startswith("zendeskticket:") or "://" in arg:
            logger.info(f"Protocol activation detected: {arg}")

            # Hide console window immediately for protocol activations
            if sys.platform == 'win32':
                try:
                    import ctypes
                    kernel32 = ctypes.WinDLL('kernel32')
                    user32 = ctypes.WinDLL('user32')
                    console_window = kernel32.GetConsoleWindow()
                    if console_window:
                        user32.ShowWindow(console_window, 0)  # SW_HIDE
                except:
                    pass

            # For protocol URLs containing "ignore", we need to handle and exit
            if "ignore" in arg:
                # Handle the ignore action via protocol
                handle_protocol_url(arg)
                return "exit"  # Exit after handling ignore via protocol
            else:
                # Handle regular ticket viewing
                success = handle_protocol_url(arg)
                # If we're running as executable, exit after handling
                if getattr(sys, 'frozen', False) and success:
                    logger.info("Protocol URL handled successfully, exiting")
                    return "exit"

    # Normal application operation
    return "normal"


# ----- Main Entry Point -----
if __name__ == "__main__":
    # Hide console window immediately if running on Windows
    if sys.platform == 'win32':
        try:
            import ctypes
            # Get the console window
            kernel32 = ctypes.WinDLL('kernel32')
            user32 = ctypes.WinDLL('user32')

            # Get console window handle
            console_window = kernel32.GetConsoleWindow()
            if console_window:
                # Hide it
                user32.ShowWindow(console_window, 0)  # SW_HIDE = 0
        except:
            pass

    # Initialize TicketTracker static data early
    TicketTracker.static_init()

    # Handle command line arguments
    mode = handle_command_line()

    if mode in ["exit", "ignore"]:
        # Exit after handling protocol URL or ignore action
        sys.exit(0)
    elif mode == "normal" or mode == "debug":
        # Start the tray application
        try:
            app = ZendeskTrayApp()
            app.run()
        except Exception as e:
            logger.exception(f"Unhandled exception in main application: {e}")

            # If in debug mode, re-raise the exception
            if mode == "debug":
                raise
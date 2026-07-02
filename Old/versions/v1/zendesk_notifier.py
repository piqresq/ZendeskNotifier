import sys
import os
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

# Try to import win32 modules for window manipulation if available
try:
    import win32gui
    import win32con
    import win32process

    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False
    pass

# ----- Constants and Configuration -----
APP_ID = "com.mycompany.zendesknotifier"  # Changed from zendeskmonitor to zendesknotifier
APP_NAME = "Zendesk Notifier"  # Changed from "Zendesk Monitor" to "Zendesk Notifier"
APP_VERSION = "1.0.0"

# Get user's AppData directory for storing config and logs
APP_DATA_DIR = os.path.join(os.getenv('APPDATA'), APP_NAME)
os.makedirs(APP_DATA_DIR, exist_ok=True)

LOG_FILE_PATH = os.path.join(APP_DATA_DIR, "zendesknotifier.log")
CONFIG_FILE_PATH = os.path.join(APP_DATA_DIR, "config.json")
ZENDESK_SUBDOMAIN = 'teltel'
ZENDESK_TOKEN = 'kZShcfSVeQwmWfwaEJ5CfO5MiiVItXqsNUEG02fL'
POLLING_INTERVAL = 5  # seconds
REMINDER_INTERVAL = 180  # seconds (3 minutes)

# ----- Setup launcher script path -----
LAUNCHER_PATH = os.path.join(tempfile.gettempdir(), "zendesk_launcher.py")


def register_app_for_notifications():
    """Complete app registration for Windows notifications including proper top-left icon"""
    try:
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

                # Run PowerShell with script
                try:
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    result = subprocess.run(["powershell", "-Command", ps_script],
                                            startupinfo=startupinfo,
                                            capture_output=True, text=True)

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
                subprocess.run(["powershell", "-Command", ps_script],
                               startupinfo=startupinfo,
                               capture_output=True, text=True)
                logger.info("Attempted to register app with Windows notification manager")
            except Exception as e:
                logger.error(f"Failed to register with notification manager: {e}")

        return True
    except Exception as e:
        logger.error(f"Failed to set up app identity: {e}")
        return False

# ----- Logging Configuration -----
def setup_logging():
    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)
    if logger.hasHandlers():
        logger.handlers.clear()

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG)

    file_handler = logging.FileHandler(LOG_FILE_PATH, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    console_handler.setFormatter(formatter)
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)

    return logger


logger = setup_logging()
logger.debug(f"Starting {APP_NAME} v{APP_VERSION}. Arguments: {sys.argv}")

# ----- Predefined Users -----
USERS = {
    "o": {"id": 15259635129116, "name": "Oleg", "email": "oleg.velikanov@teltel.io"},
    "h": {"id": 15999602628508, "name": "Helvijs", "email": "helvijs.melkis@teltel.io"}
}
ALL_USERS = [USERS["o"], USERS["h"]]

# ----- Global Variables -----
selected_users = []  # Currently selected users
enable_sla_reminders = True  # SLA reminders toggle
auto_start_enabled = False  # Auto-start with Windows flag


# ----- Resource Paths -----
def resource_path(relative_path):
    """Get absolute path to resource, works for dev and for PyInstaller"""
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))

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
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


# ----- Configuration Management -----
def load_config():
    """Load application configuration from file"""
    global selected_users, enable_sla_reminders, auto_start_enabled

    default_config = {
        "selected_user_ids": [],
        "enable_sla_reminders": True,
        "auto_start": False
    }

    try:
        if os.path.exists(CONFIG_FILE_PATH):
            with open(CONFIG_FILE_PATH, 'r') as f:
                config = json.load(f)
                user_ids = config.get("selected_user_ids", [])

                # Convert IDs to user objects
                selected_users = []
                for user_id in user_ids:
                    # Look for the user in our predefined list
                    for user in ALL_USERS:
                        if user["id"] == user_id:
                            selected_users.append(user)
                            break

                enable_sla_reminders = config.get("enable_sla_reminders", True)
                auto_start_enabled = config.get("auto_start", False)
                logger.info(
                    f"Loaded configuration: {len(selected_users)} users, SLA reminders: {enable_sla_reminders}, Auto-start: {auto_start_enabled}")
        else:
            logger.info("No configuration file found, using defaults")
            selected_users = []
            enable_sla_reminders = default_config["enable_sla_reminders"]
            auto_start_enabled = default_config["auto_start"]
    except Exception as e:
        logger.error(f"Error loading configuration: {e}")
        selected_users = []
        enable_sla_reminders = default_config["enable_sla_reminders"]
        auto_start_enabled = default_config["auto_start"]


def save_config():
    """Save application configuration to file"""
    try:
        with open(CONFIG_FILE_PATH, 'w') as f:
            # Store user IDs rather than the entire user objects
            user_ids = [user["id"] for user in selected_users]

            config = {
                "selected_user_ids": user_ids,
                "enable_sla_reminders": enable_sla_reminders,
                "auto_start": auto_start_enabled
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
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
        ]

        chrome_found = False
        for chrome_path in chrome_paths:
            if os.path.exists(chrome_path):
                try:
                    # Launch Chrome with the URL
                    subprocess.Popen([chrome_path, zendesk_url])
                    logger.info(f"Launched Chrome with URL: {zendesk_url}")
                    chrome_found = True
                    break
                except Exception as e:
                    logger.error(f"Error launching Chrome: {e}")

        # Fall back to default browser if Chrome not found
        if not chrome_found:
            logger.info("Chrome not found, using default browser")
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

        # Extract the ticket ID from the URL
        if "://" in url:
            protocol, ticket_id = url.split("://", 1)
        elif ":" in url:
            protocol, ticket_id = url.split(":", 1)
        else:
            ticket_id = url

        # Clean up the ticket ID
        ticket_id = ticket_id.strip("/").strip()
        logger.info(f"Extracted ticket ID: {ticket_id}")

        # Open the ticket in the browser
        return open_ticket_in_chrome(ticket_id)
    except Exception as e:
        logger.error(f"Error handling protocol URL: {e}")
        return False


# ----- Protocol Handler Registration -----
def register_protocol_handler():
    """Register the zendeskticket: protocol handler to use our application directly"""
    try:
        # If running as executable, use the executable itself
        if getattr(sys, 'frozen', False):
            command = f'"{sys.executable}" "%1"'
        else:
            # If running as script, use the Python interpreter
            command = f'"{sys.executable}" "{os.path.abspath(__file__)}" "%1"'

        logger.info(f"Registering protocol handler with command: {command}")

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

                # Create the command key
                with winreg.CreateKey(key, "shell\\open\\command") as cmd_key:
                    winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)

            logger.info(f"Successfully registered {protocol_name} protocol handler at user level")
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
    """Check if the protocol handler is registered and register it if needed"""
    # First check HKEY_CURRENT_USER
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\zendeskticket") as key:
            logger.info("Protocol handler found in HKEY_CURRENT_USER")
            return True
    except WindowsError:
        logger.info("Protocol handler not found in HKEY_CURRENT_USER")

    # Then check HKEY_CLASSES_ROOT
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "zendeskticket") as key:
            logger.info("Protocol handler found in HKEY_CLASSES_ROOT")
            return True
    except WindowsError:
        logger.info("Protocol handler not found in HKEY_CLASSES_ROOT")

    # If we get here, the protocol handler isn't registered, so register it
    logger.info("Protocol handler not found, registering now")
    return register_protocol_handler()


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

        # Run the PowerShell script
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(["powershell", "-Command", ps_script],
                       startupinfo=startupinfo,
                       capture_output=True, text=True)

        logger.info(f"Created application shortcut at {shortcut_path}")
        return True
    except Exception as e:
        logger.error(f"Failed to create application shortcut: {e}")
        return False



# ----- Toast Notification Function with Fallback -----
def create_toast_notification(ticket_id, title, message, is_sla_reminder=False):
    """Build and display a toast notification with custom images and fallback handling"""
    # Ensure the protocol handler is set up
    protocol_registered = ensure_protocol_handler()

    # Create the protocol URL
    protocol_url = f"zendeskticket://{ticket_id}"

    # Select the appropriate image - either sla.png or new.png (NOT the app icon)
    image_name = "sla.png" if is_sla_reminder else "new.png"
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
        # Just use the appLogoOverride placement - this is the correct way for Windows notifications
        image_xml = f'<image placement="appLogoOverride" src="{image_path}"/>'

    # Define custom actions depending on protocol registration status
    if protocol_registered:
        # If protocol is registered, use protocol activation
        actions_xml = f"""
      <actions>
        <action content="View Ticket" arguments="{protocol_url}" activationType="protocol"/>
        <action content="Dismiss" arguments="dismiss" activationType="system"/>
      </actions>
        """
    else:
        # If protocol is not registered, use foreground activation of our app
        actions_xml = f"""
      <actions>
        <action content="View Ticket" arguments="{ticket_id}" activationType="foreground"/>
        <action content="Dismiss" arguments="dismiss" activationType="system"/>
      </actions>
        """

    # XML for the toast notification with image - simpler structure with just one image
    toast_xml = f"""
    <toast launch="{protocol_url}">
      <visual>
        <binding template="ToastGeneric">
          <text>{title}</text>
          <text>{message}</text>
          {image_xml}
        </binding>
      </visual>
      {actions_xml}
    </toast>
    """

    try:
        # Load the XML document
        xml_doc = XmlDocument()
        xml_doc.load_xml(toast_xml)

        # Create the toast notification
        toast = ToastNotification(xml_doc)

        # Add activation handler if protocol isn't registered
        if not protocol_registered:
            def on_activated(sender, args):
                try:
                    argument = args.arguments
                    logger.info(f"Notification activated with arguments: {argument}")
                    handle_protocol_url(argument)
                except Exception as e:
                    logger.error(f"Error in notification activation handler: {e}")

            # Set up the event handler
            toast.add_activated(on_activated)

        # Show the notification
        notifier = ToastNotificationManager.create_toast_notifier(APP_ID)
        notifier.show(toast)

        logger.info(f"Toast notification sent for ticket {ticket_id}")
        return True
    except Exception as e:
        logger.error(f"Notification error for ticket {ticket_id}: {e}")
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

    def __init__(self):
        self.tickets = {}
        self.state_file = os.path.join(APP_DATA_DIR, "ticket_state.json")
        self.load_state()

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

    def process_tickets(self, current_tickets):
        """Process each ticket and send notifications as needed"""
        current_time = time.time()
        current_ticket_ids = set()

        for ticket in current_tickets:
            ticket_id = ticket["id"]
            current_ticket_ids.add(ticket_id)
            current_status = ticket["status"].lower()

            # Check if we need to notify about this ticket
            if current_status == "open":
                self._handle_open_ticket(ticket, current_time)
            else:
                # If the ticket was open but is now something else, remove it from tracking
                if ticket_id in self.tickets:
                    logger.info(f"Ticket {ticket_id} is no longer open. Status: {current_status}")
                    del self.tickets[ticket_id]

        # Clean up tickets that are no longer in the current list
        for tid in list(self.tickets.keys()):
            if tid not in current_ticket_ids:
                logger.debug(f"Removing tracker for missing ticket {tid}")
                del self.tickets[tid]

        # Save state after processing
        self.save_state()

    def _handle_open_ticket(self, ticket, current_time):
        """Handle logic for open tickets - initial notification and reminders"""
        global enable_sla_reminders

        ticket_id = ticket["id"]
        requester_id = get_requester_id(ticket)
        subject = ticket.get("subject", "(No Subject)")
        assigned_user = ticket.get("assigned_user", {})
        assigned_name = assigned_user.get("name", "Unknown")

        # Check if this is a new ticket or one we've seen before
        if ticket_id not in self.tickets:
            logger.info(f"New open ticket detected: {ticket_id} - {subject}")

            # Get additional information
            requester_email = extract_requester_email(ticket)
            ticket_desc = ticket.get("description", "")
            latest_msg = get_latest_client_message(ticket, ticket_desc, requester_id)

            # Send initial notification
            title = f"New Zendesk Ticket: {subject}"
            message = f"Assigned to: {assigned_name}\nEmail: {requester_email}\nLatest Message: {latest_msg[:120]}..."
            create_toast_notification(ticket_id, title, message, is_sla_reminder=False)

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
                create_toast_notification(ticket_id, title, message, is_sla_reminder=True)

                # Update last reminder time
                tracker["last_reminder_min"] = elapsed_minutes


# ----- User Selection Dialog -----
def show_user_selection_dialog():
    """Show a simple dialog to select users to monitor"""
    global selected_users

    # Create and configure the dialog window
    dialog = tk.Tk()
    dialog.title(f"Select Zendesk Users to Monitor - {APP_NAME}")
    dialog.geometry("400x300")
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

    # Create variables to store checkbutton states
    user_vars = {}
    for user in ALL_USERS:
        user_vars[user["id"]] = tk.BooleanVar(value=any(u["id"] == user["id"] for u in selected_users))

    # Create a frame for the checkbuttons
    check_frame = ttk.Frame(frame)
    check_frame.pack(fill=tk.BOTH, expand=True, pady=5)

    # Add checkbuttons for each user
    for user in ALL_USERS:
        ttk.Checkbutton(
            check_frame,
            text=f"{user['name']} ({user['email']})",
            variable=user_vars[user["id"]]
        ).pack(anchor=tk.W, pady=2)

    # Create a "Select All" button
    def select_all():
        for var in user_vars.values():
            var.set(True)

    ttk.Button(frame, text="Select All", command=select_all).pack(side=tk.LEFT, pady=10)

    # Create an "OK" button
    def on_ok():
        # Update selected users based on checkbutton states
        global selected_users
        selected_users = [user for user in ALL_USERS if user_vars[user["id"]].get()]

        # Save configuration
        save_config()

        # Close the dialog
        dialog.destroy()

    ttk.Button(frame, text="OK", command=on_ok).pack(side=tk.RIGHT, pady=10)

    # Run the dialog
    dialog.mainloop()

    # Return the selected users
    return selected_users


# ----- System Tray Application -----
class ZendeskTrayApp:
    def __init__(self):
        # Load configuration
        load_config()

        # Register the app for notifications properly
        register_app_for_notifications()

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
            item('Select Users', self.show_user_selection),
            item('Toggle SLA Reminders', self.toggle_sla_reminders, checked=lambda _: enable_sla_reminders),
            item('Auto-start with Windows', self.toggle_auto_start, checked=lambda _: auto_start_enabled),
            item('Exit', self.on_exit)
        )

        # Create the icon
        self.tray_icon = pystray.Icon(APP_NAME, self.icon, APP_NAME, self.menu)

    def get_status_text(self, _):
        """Get the current status text for the menu"""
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
            while self.monitoring and selected_users:
                all_tickets = []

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
    """Handle command line arguments including protocol URLs"""
    if len(sys.argv) > 1:
        # Get the argument
        arg = sys.argv[1]
        logger.info(f"Command line argument: {arg}")

        # Check for debug flag
        if arg == "--debug":
            logger.info("Debug mode enabled")
            return "debug"

        # Check if this looks like a protocol activation and handle directly
        if arg.startswith("zendeskticket:") or "://" in arg:
            logger.info(f"Protocol activation detected: {arg}")
            # Handle the protocol URL directly
            success = handle_protocol_url(arg)

            # If we're running as executable, exit after handling
            if getattr(sys, 'frozen', False) and success:
                logger.info("Protocol URL handled successfully, exiting")
                return "exit"

    # Normal application operation
    return "normal"


# ----- Main Entry Point -----
if __name__ == "__main__":
    # Handle command line arguments
    mode = handle_command_line()

    if mode == "exit":
        # Exit after handling protocol URL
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
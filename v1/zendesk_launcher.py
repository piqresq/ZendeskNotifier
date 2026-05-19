import sys
import os
import subprocess
import webbrowser
import logging
import time
import re

# Try to import win32 modules for window manipulation if available
try:
    import win32gui
    import win32con
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False
    pass

# Setup basic logging
LOG_FILE = os.path.join(os.getenv('APPDATA'), "Zendesk Notifier", "launcher.log")  # Changed folder name
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
logging.basicConfig(
    filename=LOG_FILE,
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

# Windows API constants
SW_RESTORE = 9
SW_SHOW = 5
SW_SHOWNORMAL = 1

def force_foreground_window(hwnd):
    """Force a window to the foreground using Windows API"""
    if not HAS_WIN32:
        logging.warning("win32gui not available, cannot force window to foreground")
        return False

    try:
        # Check if window is minimized
        if win32gui.IsIconic(hwnd):
            # Restore the window
            win32gui.ShowWindow(hwnd, SW_RESTORE)

        # Get the foreground window
        foreground_hwnd = win32gui.GetForegroundWindow()

        # Get the thread IDs
        current_thread = win32process.GetWindowThreadProcessId(foreground_hwnd)[0]
        target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]

        # Attach the threads
        win32gui.AttachThreadInput(current_thread, target_thread, True)

        # Set the window as foreground
        win32gui.SetForegroundWindow(hwnd)
        win32gui.BringWindowToTop(hwnd)
        win32gui.ShowWindow(hwnd, SW_SHOW)

        # Detach the threads
        win32gui.AttachThreadInput(current_thread, target_thread, False)

        logging.info(f"Successfully brought window {hwnd} to foreground")
        return True
    except Exception as e:
        logging.error(f"Error bringing window to foreground: {e}")
        return False

def find_chrome_window(process_id=None, url_pattern=None):
    """Find Chrome window by process ID or with URL containing the pattern"""
    if not HAS_WIN32:
        logging.warning("win32gui not available, cannot find Chrome window")
        return None

    chrome_windows = []

    def enum_windows_callback(hwnd, results):
        if not win32gui.IsWindowVisible(hwnd):
            return True

        # Get window text (title)
        window_text = win32gui.GetWindowText(hwnd)

        # Check if this looks like a Chrome window
        if "Chrome" in window_text or "Google Chrome" in window_text:
            # If we're looking for a specific PID
            if process_id:
                try:
                    # Get the window's process ID
                    window_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
                    if window_pid == process_id:
                        results.append(hwnd)
                except Exception:
                    pass
            # If we're looking for a URL pattern
            elif url_pattern and url_pattern in window_text:
                results.append(hwnd)
            # Otherwise collect all Chrome windows
            elif not process_id and not url_pattern:
                results.append(hwnd)
        return True

    try:
        win32gui.EnumWindows(enum_windows_callback, chrome_windows)
    except Exception as e:
        logging.error(f"Error enumerating windows: {e}")

    # Return the first match if any
    return chrome_windows[0] if chrome_windows else None

def open_in_chrome(url):
    """Open URL in Chrome and bring it to the foreground"""
    # Try to find Chrome
    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    ]

    chrome_path = None
    for path in chrome_paths:
        if os.path.exists(path):
            chrome_path = path
            break

    if chrome_path:
        try:
            # Extract ticket ID from URL to use in window title search
            ticket_id = None
            if 'tickets/' in url:
                match = re.search(r'tickets/(\d+)', url)
                if match:
                    ticket_id = match.group(1)
                    logging.info(f"Extracted ticket ID: {ticket_id}")

            # Launch Chrome
            process = subprocess.Popen([chrome_path, url])
            logging.info(f"Launched Chrome with URL: {url}, PID: {process.pid}")

            # Give Chrome a moment to open
            time.sleep(1.5)

            # Try to find the Chrome window
            window_hwnd = None

            # First try by process ID
            window_hwnd = find_chrome_window(process_id=process.pid)

            # Then try by ticket ID in title
            if not window_hwnd and ticket_id:
                window_hwnd = find_chrome_window(url_pattern=ticket_id)

            # Finally try to get any Chrome window
            if not window_hwnd:
                window_hwnd = find_chrome_window()

            # Force the window to the foreground
            if window_hwnd:
                force_foreground_window(window_hwnd)
                logging.info(f"Found and focused Chrome window: {window_hwnd}")
            else:
                logging.warning("Could not find Chrome window to focus")

            return True
        except Exception as e:
            logging.error(f"Error launching Chrome: {e}")

    # Fall back to default browser
    logging.info(f"Chrome not found, using default browser for URL: {url}")
    webbrowser.open(url)
    return True

def main():
    """Main entry point for the launcher script"""
    logging.info(f"Launcher called with args: {sys.argv}")

    if len(sys.argv) < 2:
        logging.error("No URL provided")
        return

    # Parse the protocol URL (zendeskticket:12345)
    protocol_arg = sys.argv[1]

    if "://" in protocol_arg:
        protocol, ticket_id = protocol_arg.split("://", 1)
    elif ":" in protocol_arg:
        protocol, ticket_id = protocol_arg.split(":", 1)
    else:
        ticket_id = protocol_arg

    # Clean up any extra parts
    ticket_id = ticket_id.strip("/").strip()

    # Construct the Zendesk URL
    zendesk_url = f"https://teltel.zendesk.com/agent/tickets/{ticket_id}"
    logging.info(f"Opening Zendesk URL: {zendesk_url}")

    # Open in Chrome
    open_in_chrome(zendesk_url)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logging.exception(f"Unhandled exception: {e}")
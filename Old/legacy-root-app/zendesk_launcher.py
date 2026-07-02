import sys
import os
import subprocess

def main():
    if len(sys.argv) < 2:
        return

    # Extract ticket ID from protocol handler (zendeskticket://12345 or zendeskticket:12345)
    ticket_arg = sys.argv[1]
    if "://" in ticket_arg:
        _, ticket_id = ticket_arg.split("://", 1)
    elif ":" in ticket_arg:
        _, ticket_id = ticket_arg.split(":", 1)
    else:
        ticket_id = ticket_arg
    ticket_id = ticket_id.strip("/").strip()

    # Construct the Zendesk ticket URL
    url = f"https://teltel.zendesk.com/agent/tickets/{ticket_id}"

    # Try to launch Chrome directly
    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    ]
    for chrome_path in chrome_paths:
        if os.path.exists(chrome_path):
            # Launch Chrome, hide any console window
            subprocess.Popen(
                [chrome_path, url],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                close_fds=True
            )
            return

    # Fallback: default browser (os.startfile has no import overhead)
    try:
        os.startfile(url)
    except Exception:
        pass  # Ignore error if all else fails

if __name__ == "__main__":
    main()
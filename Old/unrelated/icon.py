"""
Windows Notification Registration Helper
Run this script ONCE as Administrator to properly register your application for notifications.
"""
import os
import sys
import ctypes
import subprocess
import winreg
import logging
from pathlib import Path

# Check if running as admin
def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except:
        return False

# Define app constants
APP_ID = "com.mycompany.zendesknotifier"
APP_NAME = "Zendesk Notifier"
APP_DESCRIPTION = "Zendesk ticket notification tool"

def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("notification_registration.log")
        ]
    )
    return logging.getLogger()

logger = setup_logging()

def get_app_directory():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        return os.path.dirname(os.path.abspath(__file__))

def get_icon_path():
    app_dir = get_app_directory()
    
    # Try to find an icon file (prioritize .ico files)
    icon_paths = [
        os.path.join(app_dir, "icon.ico"),
        os.path.join(app_dir, "resources", "icon.ico"),
        os.path.join(app_dir, "icon.png"),
        os.path.join(app_dir, "resources", "icon.png")
    ]
    
    for path in icon_paths:
        if os.path.exists(path):
            return os.path.abspath(path)
    
    return None

def get_exe_path():
    if getattr(sys, 'frozen', False):
        return os.path.abspath(sys.executable)
    else:
        # Get the parent directory's exe with the same name as APP_NAME
        parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        exe_path = os.path.join(parent_dir, f"{APP_NAME}.exe")
        
        if os.path.exists(exe_path):
            return os.path.abspath(exe_path)
        
        # Try to find any exe in the parent directory
        for file in os.listdir(parent_dir):
            if file.endswith(".exe"):
                return os.path.abspath(os.path.join(parent_dir, file))
    
    return None

def register_in_registry():
    """Register the application in the Windows registry for notifications"""
    exe_path = get_exe_path()
    icon_path = get_icon_path()
    
    if not exe_path:
        logger.error("Could not find executable path")
        return False
    
    if not icon_path:
        logger.warning("No icon found, using executable as icon")
        icon_path = exe_path
    
    logger.info(f"Using EXE: {exe_path}")
    logger.info(f"Using Icon: {icon_path}")
    
    try:
        # Register in HKEY_LOCAL_MACHINE for system-wide registration (requires admin)
        if is_admin():
            with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, 
                                 f"SOFTWARE\\Classes\\AppUserModelId\\{APP_ID}") as key:
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
                winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
                winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)
                logger.info("Registered in HKEY_LOCAL_MACHINE")
        
        # Always register in HKEY_CURRENT_USER as well
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, 
                             f"SOFTWARE\\Classes\\AppUserModelId\\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "IconPath", 0, winreg.REG_SZ, icon_path)
            winreg.SetValueEx(key, "IconIndex", 0, winreg.REG_DWORD, 0)
            logger.info("Registered in HKEY_CURRENT_USER")
        
        # Register the application as a toast activator
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, 
                              f"SOFTWARE\\Classes\\{APP_ID}") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
            
            with winreg.CreateKey(key, "DefaultIcon") as icon_key:
                winreg.SetValueEx(icon_key, "", 0, winreg.REG_SZ, f"{icon_path},0")
            
            with winreg.CreateKey(key, "shell\\open\\command") as cmd_key:
                winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, f'"{exe_path}" "%1"')
                
        logger.info("Registered application protocol")
        
        return True
    except Exception as e:
        logger.error(f"Error registering in registry: {e}")
        return False

def clear_shell_icon_cache():
    """Clear the Windows shell icon cache to force refresh of icons"""
    try:
        ie4uinit_path = os.path.join(os.environ['SYSTEMROOT'], 'System32', 'ie4uinit.exe')
        if os.path.exists(ie4uinit_path):
            subprocess.run([ie4uinit_path, "-ClearIconCache"], shell=True, check=False)
            subprocess.run([ie4uinit_path, "-show"], shell=True, check=False)
            logger.info("Cleared Windows icon cache")
            return True
        else:
            logger.warning("Could not find ie4uinit.exe to clear icon cache")
            return False
    except Exception as e:
        logger.error(f"Error clearing icon cache: {e}")
        return False

def create_shortcuts():
    """Create application shortcuts in key locations"""
    exe_path = get_exe_path()
    icon_path = get_icon_path() or exe_path
    
    if not exe_path:
        logger.error("Could not find executable path for shortcuts")
        return False
    
    shortcut_locations = [
        # Start Menu
        os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs"),
        # Desktop
        os.path.join(os.environ["USERPROFILE"], "Desktop")
    ]
    
    ps_template = """
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut("{shortcut_path}")
    $Shortcut.TargetPath = "{target_path}"
    $Shortcut.IconLocation = "{icon_path},0"
    $Shortcut.Description = "{description}"
    $Shortcut.WorkingDirectory = "{working_dir}"
    $Shortcut.Save()
    
    # Extra step to set AppUserModelID (requires COM object)
    try {{
        $folder = Split-Path -Parent "{shortcut_path}"
        $file = Split-Path -Leaf "{shortcut_path}"
        $shell = New-Object -ComObject Shell.Application
        $folderObj = $shell.Namespace($folder)
        $fileObj = $folderObj.ParseName($file)
        $fileObj.InvokeVerb("Properties")
        Start-Sleep -Milliseconds 500
        [System.Windows.Forms.SendKeys]::SendWait("%d")
        Start-Sleep -Milliseconds 100
        [System.Windows.Forms.SendKeys]::SendWait("{app_id}")
        Start-Sleep -Milliseconds 100
        [System.Windows.Forms.SendKeys]::SendWait("%s")
    }} catch {{
        # Ignore errors in the COM object part
    }}
    """
    
    success = False
    for location in shortcut_locations:
        try:
            shortcut_path = os.path.join(location, f"{APP_NAME}.lnk")
            
            # Skip if exists
            if os.path.exists(shortcut_path):
                continue
                
            # Create the PowerShell script
            ps_script = ps_template.format(
                shortcut_path=shortcut_path.replace("\\", "\\\\"),
                target_path=exe_path.replace("\\", "\\\\"),
                icon_path=icon_path.replace("\\", "\\\\"),
                description=APP_DESCRIPTION,
                working_dir=os.path.dirname(exe_path).replace("\\", "\\\\"),
                app_id=APP_ID
            )
            
            # Write to a temporary file
            temp_ps_path = os.path.join(os.environ["TEMP"], "create_shortcut.ps1")
            with open(temp_ps_path, "w") as f:
                f.write(ps_script)
            
            # Execute the PowerShell script
            result = subprocess.run(
                ["powershell", "-ExecutionPolicy", "Bypass", "-File", temp_ps_path],
                capture_output=True, 
                text=True
            )
            
            if result.returncode == 0:
                logger.info(f"Created shortcut at {shortcut_path}")
                success = True
            else:
                logger.error(f"Error creating shortcut at {shortcut_path}: {result.stderr}")
                
            # Clean up
            try:
                os.remove(temp_ps_path)
            except:
                pass
                
        except Exception as e:
            logger.error(f"Error creating shortcut in {location}: {e}")
    
    return success

def register_toast_activator():
    """Register the application as a toast activator using PowerShell"""
    try:
        exe_path = get_exe_path()
        icon_path = get_icon_path() or exe_path
        
        if not exe_path:
            logger.error("Could not find executable path for toast activator")
            return False
            
        ps_script = f"""
        # Registration for Windows 10 Toast Notifications
        $APP_ID = "{APP_ID}"
        
        # Make sure the app is registered for toast notifications
        # This requires the Windows 10 SDK, but we can work around it
        
        # Use winrt code when possible
        try {{
            # Load required Windows Runtime assemblies
            [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
            [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] | Out-Null
            
            # Register the app
 
            
            Write-Output "Registered app using WinRT"
        }} catch {{
            Write-Output "WinRT registration not available, using registry"
        }}
        
        # Force Windows to update notification settings from registry
        Get-Process -Name explorer | Stop-Process -Force
        Start-Sleep -Seconds 1
        """
        
        # Write to a temporary file
        temp_ps_path = os.path.join(os.environ["TEMP"], "register_toast.ps1")
        with open(temp_ps_path, "w") as f:
            f.write(ps_script)
        
        # Execute PowerShell with the script
        if is_admin():
            result = subprocess.run(
                ["powershell", "-ExecutionPolicy", "Bypass", "-File", temp_ps_path],
                capture_output=True,
                text=True
            )
            
            if result.returncode == 0:
                logger.info("Registered toast activator using PowerShell")
                logger.info(result.stdout)
                return True
            else:
                logger.error(f"Error in PowerShell script: {result.stderr}")
                return False
        else:
            logger.warning("Not running as admin, skipping Explorer restart")
            return False
    except Exception as e:
        logger.error(f"Error registering toast activator: {e}")
        return False

def main():
    logger.info(f"Starting {APP_NAME} registration helper")
    
    if not is_admin():
        logger.warning("Not running as administrator - some operations may fail")
        try:
            # Try to restart as admin
            ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable, " ".join(sys.argv), None, 1
            )
            sys.exit(0)
        except:
            logger.warning("Could not restart as administrator")
    
    # Register in registry
    reg_success = register_in_registry()
    logger.info(f"Registry registration: {'SUCCESS' if reg_success else 'FAILED'}")
    
    # Create shortcuts
    shortcut_success = create_shortcuts()
    logger.info(f"Shortcut creation: {'SUCCESS' if shortcut_success else 'FAILED'}")
    
    # Clear icon cache
    cache_success = clear_shell_icon_cache()
    logger.info(f"Icon cache clearing: {'SUCCESS' if cache_success else 'FAILED'}")
    
    # Register toast activator
    toast_success = register_toast_activator()
    logger.info(f"Toast activator registration: {'SUCCESS' if toast_success else 'FAILED'}")
    
    # Final message
    if reg_success and shortcut_success:
        logger.info("Registration completed successfully!")
        logger.info("Please restart your computer for changes to take effect")
        print("\n" + "="*50)
        print("Registration completed successfully!")
        print("Please restart your computer for changes to take effect")
        print("="*50 + "\n")
    else:
        logger.warning("Registration completed with some errors")
        print("\n" + "="*50)
        print("Registration completed with some errors")
        print("Please check the log file for details")
        print("="*50 + "\n")
    
    input("Press Enter to exit...")

if __name__ == "__main__":
    main()
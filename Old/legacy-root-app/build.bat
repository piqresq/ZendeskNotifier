@echo off
setlocal EnableExtensions
echo Building Zendesk Notifier standalone executable...

REM PyInstaller cannot remove build\...\*.pkg if the built exe still holds a lock.
taskkill /F /IM ZendeskNotifier.exe >nul 2>&1
timeout /t 2 /nobreak >nul

call :wipe_dir "build"
call :wipe_dir "dist"

REM Build main notifier (--clean removed: same WinError 5 risk as WS build; folders are wiped above)
pyinstaller --noconfirm ^
    --onefile ^
    --windowed ^
    --name "ZendeskNotifier" ^
    --icon "resources\icon.ico" ^
    --add-data "resources\icon.png;resources" ^
    --add-data "resources\new.png;resources" ^
    --add-data "resources\sla.png;resources" ^
    --add-data "resources\hold.png;resources" ^
    --add-data "resources\icon.ico;resources" ^
    --add-data "zendesk_launcher.py;." ^
    --hidden-import win32com.client ^
    --hidden-import pystray._win32 ^
    --hidden-import PIL._tkinter_finder ^
    --hidden-import dateutil.parser ^
    zendesk_notifier.py

if errorlevel 1 (
    echo *** PyInstaller FAILED - see errors above ***
    pause
    exit /b 1
)

REM Copy the PREBUILT NATIVE LAUNCHER into dist
copy /Y ZendeskLauncher.exe dist\ZendeskLauncher.exe

echo Build complete. Executables are in the "dist" folder.

REM Create Inno Setup Script
echo Creating Inno Setup script...
(
echo [Setup]
echo AppName=Zendesk Notifier
echo AppVersion=1.0
echo AppPublisher=Your Company Name
echo DefaultDirName={pf}\Zendesk Notifier
echo DefaultGroupName=Zendesk Notifier
echo UninstallDisplayIcon={app}\ZendeskNotifier.exe
echo Compression=lzma2
echo SolidCompression=yes
echo OutputDir=.
echo OutputBaseFilename=ZendeskNotifier_Setup
echo PrivilegesRequired=admin
echo.
echo [Files]
echo Source: "dist\ZendeskNotifier.exe"; DestDir: "{app}"; Flags: ignoreversion
echo Source: "dist\ZendeskLauncher.exe"; DestDir: "{app}"; Flags: ignoreversion
echo.
echo [Icons]
echo Name: "{group}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"
echo Name: "{commondesktop}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"; Tasks: desktopicon
echo Name: "{commonstartup}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"; Tasks: startupicon
echo.
echo [Tasks]
echo Name: "desktopicon"; Description: "Create a desktop icon"; GroupDescription: "Additional icons:"
echo Name: "startupicon"; Description: "Start automatically with Windows"; GroupDescription: "Additional icons:"
echo.
echo [Registry]
echo ; Register protocol handler (system-wide) - USE LAUNCHER EXE to avoid cmd window!
echo Root: HKCR; Subkey: "zendeskticket"; ValueType: string; ValueName: ""; ValueData: "URL:Zendesk Ticket Protocol"; Flags: uninsdeletekey
echo Root: HKCR; Subkey: "zendeskticket"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
echo Root: HKCR; Subkey: "zendeskticket\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ZendeskNotifier.exe,0"
echo Root: HKCR; Subkey: "zendeskticket\shell\open\command"; ValueType: string; ValueName: ""; ValueData: "\"{app}\ZendeskLauncher.exe\" \"%%1\""
echo.
echo ; Register application for proper toast notifications
echo Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "DisplayName"; ValueData: "Zendesk Notifier"; Flags: uninsdeletekey
echo Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "IconPath"; ValueData: "{app}\ZendeskNotifier.exe,0"
echo Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: dword; ValueName: "IconIndex"; ValueData: "0"
echo.
echo [Run]
echo Filename: "{app}\ZendeskNotifier.exe"; Description: "Launch Zendesk Notifier"; Flags: nowait postinstall skipifsilent
) > zendesk_notifier.iss

echo Inno Setup script created. If you have Inno Setup installed, run:
echo   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" zendesk_notifier.iss
echo to create the installer.
echo.
echo ===============================
echo Build process complete!
echo ===============================
exit /b 0

:wipe_dir
if not exist "%~1" exit /b 0
attrib -r "%~1\*" /s /d >nul 2>&1
rmdir /s /q "%~1" 2>nul
if exist "%~1" (
    echo WARNING: Could not fully delete "%~1" - close ZendeskNotifier.exe / Explorer on this folder, or retry.
    powershell -NoProfile -Command "Remove-Item -LiteralPath '%~1' -Recurse -Force -ErrorAction SilentlyContinue"
)
exit /b 0

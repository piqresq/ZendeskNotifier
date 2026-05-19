@echo off
echo ===============================
echo  Zendesk Notifier WS — Build
echo ===============================
echo.

REM Clean previous build artifacts
if exist build rmdir /s /q build
if exist dist  rmdir /s /q dist
if exist "toast_activator\publish" rmdir /s /q "toast_activator\publish"

echo [1/3] Building ZendeskToastActivator.exe with dotnet publish ...
dotnet publish "toast_activator\ZendeskToastActivator.csproj" ^
    -c Release ^
    -r win-x64 ^
    --self-contained true ^
    -p:PublishSingleFile=true ^
    -p:EnableCompressionInSingleFile=true ^
    -o "toast_activator\publish"

if errorlevel 1 (
    echo.
    echo *** dotnet publish FAILED — see errors above ***
    pause
    exit /b 1
)

echo.
echo [2/3] Building ZendeskNotifierWS.exe with PyInstaller ...
pyinstaller --noconfirm ^
    --onefile ^
    --windowed ^
    --name "ZendeskNotifierWS" ^
    --icon "resources\icon.ico" ^
    --add-data "resources\icon.png;resources" ^
    --add-data "resources\icon.ico;resources" ^
    --add-data "resources\new.png;resources" ^
    --add-data "resources\sla.png;resources" ^
    --add-data "resources\hold.png;resources" ^
    --hidden-import pystray._win32 ^
    --hidden-import PIL._tkinter_finder ^
    --hidden-import websocket ^
    --hidden-import winsdk ^
    --clean ^
    zendesk_notifier_ws.py

if errorlevel 1 (
    echo.
    echo *** PyInstaller FAILED — see errors above ***
    pause
    exit /b 1
)

echo.
echo [3/3] Verifying output ...
if not exist "dist\ZendeskNotifierWS.exe" (
    echo *** dist\ZendeskNotifierWS.exe not found ***
    pause
    exit /b 1
)
echo   dist\ZendeskNotifierWS.exe  OK

if not exist "toast_activator\publish\ZendeskToastActivator.exe" (
    echo *** toast_activator\publish\ZendeskToastActivator.exe not found ***
    pause
    exit /b 1
)

copy /y "toast_activator\publish\ZendeskToastActivator.exe" "dist\ZendeskToastActivator.exe" >nul
if not exist "dist\ZendeskToastActivator.exe" (
    echo *** dist\ZendeskToastActivator.exe not found after copy ***
    pause
    exit /b 1
)
echo   dist\ZendeskToastActivator.exe  OK

echo.
echo ===============================
echo  Build complete!
echo ===============================
echo.
echo   EXE:       dist\ZendeskNotifierWS.exe
echo   HELPER:    dist\ZendeskToastActivator.exe
echo   ISS:       zendesk_notifier_ws.iss  (maintained separately)
echo.
echo To create the installer, run:
echo   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" zendesk_notifier_ws.iss
echo.
pause

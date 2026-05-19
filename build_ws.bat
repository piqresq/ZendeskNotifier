@echo off
setlocal EnableExtensions
echo ===============================
echo  Zendesk Notifier WS — Build
echo ===============================
echo.

REM PyInstaller cannot delete build\...\*.pkg if this exe (or a crashed build) still holds a lock.
echo Stopping any running ZendeskNotifierWS.exe ...
taskkill /F /IM ZendeskNotifierWS.exe >nul 2>&1
timeout /t 2 /nobreak >nul

REM Put workpath + distpath under %%TEMP%% so Nextcloud/OneDrive sync does not lock project\build or project\dist.
set "PYROOT=%TEMP%\ZendeskNotifierWS_pyinst"
set "PYWORK=%PYROOT%\build"
set "PYOUT=%PYROOT%\out"
echo Build scratch (work + bundle output^): %PYROOT%
call :wipe_dir_quiet "%PYROOT%"

REM Best-effort cleanup of old in-project folders from earlier builds (no error if sync holds files).
call :wipe_dir_quiet "build"
call :wipe_dir_quiet "dist"

echo [1/2] Building ZendeskNotifierWS.exe with PyInstaller ...
pyinstaller --noconfirm ^
    --workpath "%PYWORK%" ^
    --distpath "%PYOUT%" ^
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
    zendesk_notifier_ws.py

if errorlevel 1 (
    echo.
    echo *** PyInstaller FAILED - see errors above ***
    pause
    exit /b 1
)

if not exist "%PYOUT%\ZendeskNotifierWS.exe" (
    echo *** Expected exe missing: %PYOUT%\ZendeskNotifierWS.exe ***
    pause
    exit /b 1
)

REM Final artifact in repo (installer / Inno expect dist\).
if not exist "dist" mkdir "dist"
copy /y "%PYOUT%\ZendeskNotifierWS.exe" "dist\ZendeskNotifierWS.exe"
if errorlevel 1 (
    echo *** Copy to dist\ failed - pause Nextcloud sync or close apps using dist\ZendeskNotifierWS.exe ***
    pause
    exit /b 1
)

echo.
echo [2/2] Verifying output ...
if not exist "dist\ZendeskNotifierWS.exe" (
    echo *** dist\ZendeskNotifierWS.exe not found ***
    pause
    exit /b 1
)
echo   dist\ZendeskNotifierWS.exe  OK

echo.
echo ===============================
echo  Build complete!
echo ===============================
echo.
echo   EXE:       dist\ZendeskNotifierWS.exe
echo   ISS:       zendesk_notifier_ws.iss  (maintained separately)
echo.
echo To create the installer, run:
echo   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" zendesk_notifier_ws.iss
echo.
pause
exit /b 0

:wipe_dir_quiet
REM Retry delete - cloud sync briefly locks directories under Documents.
set "_T=%~1"
if not defined _T exit /b 0
if not exist "%_T%" exit /b 0
for /L %%i in (1,1,5) do (
    attrib -r "%_T%\*" /s /d >nul 2>&1
    rmdir /s /q "%_T%" 2>nul
    if not exist "%_T%" exit /b 0
    powershell -NoProfile -Command "Remove-Item -LiteralPath '%_T%' -Recurse -Force -ErrorAction SilentlyContinue" 2>nul
    if not exist "%_T%" exit /b 0
    timeout /t 2 /nobreak >nul
)
exit /b 0

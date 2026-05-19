; Inno Setup script — Zendesk Notifier WS

[Setup]
AppName=Zendesk Notifier WS
AppVersion=2.1.0
AppPublisher=TelTel
AppId={{B7E3F2A1-4D5C-4E6F-8A9B-1C2D3E4F5A6B}
DefaultDirName={autopf}\Zendesk Notifier WS
DefaultGroupName=Zendesk Notifier WS
UninstallDisplayIcon={app}\ZendeskNotifierWS.exe
Compression=lzma2
SolidCompression=yes
OutputDir=.
OutputBaseFilename=ZendeskNotifierWS_Setup
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
CloseApplicationsFilter=ZendeskNotifierWS.exe

[InstallDelete]
Type: files; Name: "{app}\ZendeskNotifierWS.exe"
Type: files; Name: "{app}\*.pyd"
Type: files; Name: "{app}\*.dll"

[Files]
Source: "dist\ZendeskNotifierWS.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist\ZendeskToastActivator.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; AppUserModelID: "com.mycompany.zendesknotifier"
Name: "{autodesktop}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; Tasks: desktopicon; AppUserModelID: "com.mycompany.zendesknotifier"
Name: "{userstartup}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; Tasks: startupicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"
Name: "startupicon"; Description: "Start automatically with Windows"; GroupDescription: "Additional shortcuts:"

[Registry]
; Protocol handler (per-user) — the exe itself handles zendeskticket:// URLs
Root: HKCU; Subkey: "Software\Classes\zendeskticket"; ValueType: string; ValueName: ""; ValueData: "URL:Zendesk Ticket Protocol"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\zendeskticket"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\zendeskticket\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ZendeskNotifierWS.exe,0"
Root: HKCU; Subkey: "Software\Classes\zendeskticket\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\ZendeskNotifierWS.exe"" ""%1"""

; Toast AppUserModelId registration
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "DisplayName"; ValueData: "Zendesk Notifier"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "IconPath"; ValueData: "{app}\ZendeskNotifierWS.exe"
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: dword; ValueName: "IconIndex"; ValueData: "0"
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "CustomActivator"; ValueData: "{{aeae5e3a-93c1-48e1-8ab7-845fcbef104c}"

; Toast activator COM local server (per-user)
Root: HKCU; Subkey: "Software\Classes\CLSID\{{aeae5e3a-93c1-48e1-8ab7-845fcbef104c}"; ValueType: string; ValueName: ""; ValueData: "Zendesk Toast Activator"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\CLSID\{{aeae5e3a-93c1-48e1-8ab7-845fcbef104c}\LocalServer32"; ValueType: string; ValueName: ""; ValueData: """{app}\ZendeskToastActivator.exe"" -ToastActivated"

[Run]
Filename: "{app}\ZendeskNotifierWS.exe"; Description: "Launch Zendesk Notifier WS"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\Zendesk Notifier WebSocket"
Type: files; Name: "{userprograms}\Zendesk Notifier WS.lnk"

[Code]
function InitializeSetup(): Boolean;
var
  ResultCode: Integer;
begin
  { Kill any running instances before installing }
  Exec('taskkill.exe', '/F /IM ZendeskNotifierWS.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := True;
end;

function InitializeUninstall(): Boolean;
var
  ResultCode: Integer;
begin
  Exec('taskkill.exe', '/F /IM ZendeskNotifierWS.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := True;
end;

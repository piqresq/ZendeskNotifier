; Inno Setup script — Zendesk Notifier WS

[Setup]
AppName=Zendesk Notifier WS
AppVersion=2.6.3
AppPublisher=TelTel
AppId={{B7E3F2A1-4D5C-4E6F-8A9B-1C2D3E4F5A6B}
DefaultDirName={autopf}\Zendesk Notifier WS
DefaultGroupName=Zendesk Notifier WS
UninstallDisplayIcon={app}\ZendeskNotifierWS.exe
Compression=lzma2
SolidCompression=yes
OutputDir=.
OutputBaseFilename=ZendeskNotifierWS_Setup
PrivilegesRequired=admin
DisableDirPage=yes
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
CloseApplicationsFilter=ZendeskNotifierWS.exe

[InstallDelete]
; Remove old per-user installs and stale elevated installs before copying the new exe.
Type: filesandordirs; Name: "{localappdata}\Programs\Zendesk Notifier WS"
Type: filesandordirs; Name: "{autopf}\Zendesk Notifier WS"

; Clear stale shortcuts before Inno creates the canonical AUMID-bearing shortcut.
Type: files; Name: "{userprograms}\Zendesk Notifier WS.lnk"
Type: files; Name: "{userprograms}\Zendesk Notifier WS\Zendesk Notifier WS.lnk"
Type: filesandordirs; Name: "{userprograms}\Zendesk Notifier WS"
Type: files; Name: "{commonprograms}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commonprograms}\Zendesk Notifier WS\Zendesk Notifier WS.lnk"
Type: filesandordirs; Name: "{commonprograms}\Zendesk Notifier WS"
Type: files; Name: "{userdesktop}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commondesktop}\Zendesk Notifier WS.lnk"
Type: files; Name: "{userstartup}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commonstartup}\Zendesk Notifier WS.lnk"

[Files]
Source: "dist\ZendeskNotifierWS.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; AppUserModelID: "com.mycompany.zendesknotifier"
Name: "{userdesktop}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; Tasks: desktopicon; AppUserModelID: "com.mycompany.zendesknotifier"
Name: "{userstartup}\Zendesk Notifier WS"; Filename: "{app}\ZendeskNotifierWS.exe"; Tasks: startupicon; AppUserModelID: "com.mycompany.zendesknotifier"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"
Name: "startupicon"; Description: "Start automatically with Windows"; GroupDescription: "Additional shortcuts:"

; HKCU protocol and toast identity registration is done by the tray app at
; normal-user runtime. With an elevated installer, HKCU may refer to the admin
; token/user on some machines, so keeping it in-app avoids cross-user writes.

[Run]
Filename: "{app}\ZendeskNotifierWS.exe"; Description: "Launch Zendesk Notifier WS"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallDelete]
; App data lives in %APPDATA% (Roaming), not %LOCALAPPDATA% — use {userappdata}.
Type: filesandordirs; Name: "{userappdata}\Zendesk Notifier WebSocket"
Type: files; Name: "{userprograms}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commonprograms}\Zendesk Notifier WS.lnk"
Type: files; Name: "{userdesktop}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commondesktop}\Zendesk Notifier WS.lnk"
Type: files; Name: "{userstartup}\Zendesk Notifier WS.lnk"
Type: files; Name: "{commonstartup}\Zendesk Notifier WS.lnk"

[Code]
procedure DeleteIfExists(const Path: string);
begin
  if FileExists(Path) then begin
    DeleteFile(Path);
  end;
end;

procedure RemoveDirIfExists(const Path: string);
begin
  if DirExists(Path) then begin
    DelTree(Path, True, True, True);
  end;
end;

procedure ClearStaleOriginalUserShortcuts();
var
  UserPrograms: string;
begin
  UserPrograms := ExpandConstant('{userappdata}\Microsoft\Windows\Start Menu\Programs');
  DeleteIfExists(UserPrograms + '\Zendesk Notifier WS.lnk');
  DeleteIfExists(UserPrograms + '\Zendesk Notifier WS\Zendesk Notifier WS.lnk');
  RemoveDirIfExists(UserPrograms + '\Zendesk Notifier WS');
  DeleteIfExists(ExpandConstant('{userdesktop}\Zendesk Notifier WS.lnk'));
  DeleteIfExists(ExpandConstant('{userstartup}\Zendesk Notifier WS.lnk'));
end;

function InitializeSetup(): Boolean;
var
  ResultCode: Integer;
begin
  { Kill any running instances before installing }
  Exec('taskkill.exe', '/F /IM ZendeskNotifierWS.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  ClearStaleOriginalUserShortcuts();
  Result := True;
end;

function InitializeUninstall(): Boolean;
var
  ResultCode: Integer;
begin
  Exec('taskkill.exe', '/F /IM ZendeskNotifierWS.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := True;
end;

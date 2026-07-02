[Setup]
AppName=Zendesk Notifier
AppVersion=1.0
AppPublisher=Your Company Name
DefaultDirName={pf}\Zendesk Notifier
DefaultGroupName=Zendesk Notifier
UninstallDisplayIcon={app}\ZendeskNotifier.exe
Compression=lzma2
SolidCompression=yes
OutputDir=.
OutputBaseFilename=ZendeskNotifier_Setup

[Files]
Source: "dist\ZendeskLauncher.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist\ZendeskNotifier.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"
Name: "{commondesktop}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"; Tasks: desktopicon
Name: "{commonstartup}\Zendesk Notifier"; Filename: "{app}\ZendeskNotifier.exe"; Tasks: startupicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop icon"; GroupDescription: "Additional icons:"
Name: "startupicon"; Description: "Start automatically with Windows"; GroupDescription: "Additional icons:"

[Registry]
Root: HKCR; Subkey: "zendeskticket"; ValueType: string; ValueName: ""; ValueData: "URL:Zendesk Ticket Protocol"; Flags: uninsdeletekey
Root: HKCR; Subkey: "zendeskticket"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCR; Subkey: "zendeskticket\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ZendeskNotifier.exe,0"
Root: HKCR; Subkey: "zendeskticket\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\ZendeskLauncher.exe"" ""%1"""

; (Optional) Application User Model ID & toast configuration for better notifications
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "DisplayName"; ValueData: "Zendesk Notifier"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: string; ValueName: "IconPath"; ValueData: "{app}\ZendeskNotifier.exe,0"
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\com.mycompany.zendesknotifier"; ValueType: dword; ValueName: "IconIndex"; ValueData: "0"

[Run]
Filename: "{app}\ZendeskNotifier.exe"; Description: "Launch Zendesk Notifier"; Flags: nowait postinstall skipifsilent
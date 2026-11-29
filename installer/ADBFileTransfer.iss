#define AppName "ADB File Transfer"
#define AppVersion "1.0.0"
#define AppExe "ADBFileTransfer.exe"

[Setup]
AppId={{6E1B7C52-3A0D-4F0B-9C1E-ADBF11E70001}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=nicolous
AppPublisherURL=https://github.com/nicolous260/adb
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=ADBFileTransfer-Setup
SetupIconFile=..\assets\icon-dark.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "sendto"; Description: "Add ""Send to phone"" to the right-click menu"; GroupDescription: "Explorer:"

[Files]
Source: "..\dist\ADBFileTransfer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{sendto}\Phone (ADB File Transfer)"; Filename: "{app}\{#AppExe}"; Tasks: sendto

[Registry]
Root: HKCU; Subkey: "Software\Classes\*\shell\ADBFileTransfer"; ValueType: string; ValueName: ""; ValueData: "Send to phone"; Flags: uninsdeletekey; Tasks: sendto
Root: HKCU; Subkey: "Software\Classes\*\shell\ADBFileTransfer"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#AppExe}"; Tasks: sendto
Root: HKCU; Subkey: "Software\Classes\*\shell\ADBFileTransfer\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""; Tasks: sendto
Root: HKCU; Subkey: "Software\Classes\Directory\shell\ADBFileTransfer"; ValueType: string; ValueName: ""; ValueData: "Send to phone"; Flags: uninsdeletekey; Tasks: sendto
Root: HKCU; Subkey: "Software\Classes\Directory\shell\ADBFileTransfer"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#AppExe}"; Tasks: sendto
Root: HKCU; Subkey: "Software\Classes\Directory\shell\ADBFileTransfer\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""; Tasks: sendto

[Run]
Filename: "{app}\{#AppExe}"; Description: "Open {#AppName}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: WizardSilent

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\ADBFileTransfer"

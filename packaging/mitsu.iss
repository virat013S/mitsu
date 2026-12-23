; Inno Setup installer for Mitsu (Windows x64).
; Built by packaging/build.py when ISCC is available (CI installs Inno Setup
; via Chocolatey). Per-user install (no admin), Start Menu + optional
; desktop shortcuts, standard uninstaller via "Apps & features".

#define MyAppName "Mitsu"
#define MyAppExeName "mitsu.exe"
#ifndef AppVersion
  #define AppVersion "dev"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\mitsu"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef OutputName
  #define OutputName "mitsu-windows-x64-setup"
#endif

[Setup]
AppId={{B8E2F1A4-3C6D-4A5E-9F0B-1C2D3E4F5A6B}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppPublisher=Mitsu
AppPublisherURL=https://github.com/virat013S/mitsu
DefaultDirName={autopf}\Mitsu
DefaultGroupName=Mitsu
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=Mitsu
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Mitsu"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\Mitsu"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Mitsu"; Flags: nowait postinstall skipifsilent

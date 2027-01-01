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
Filename: "{app}\WebView2Setup.exe"; Description: "Install Microsoft Edge WebView2 (required by Mitsu)"; Flags: waituntilterminated; Check: IsWebView2Missing; StatusMsg: "Installing Microsoft Edge WebView2..."
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Mitsu"; Flags: nowait postinstall skipifsilent

[Code]
function IsWebView2Missing: Boolean;
var pv: String;
begin
  Result := not RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', pv) or (pv = '');
  { Also check the ClientState location detection uses at runtime (per-machine installs can register under ClientState). }
  if not Result then
    Result := not RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\ClientState\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', pv) or (pv = '');
end;

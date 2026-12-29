; SequoiaGuard - script Inno Setup
; 1) lancer construire_exe.bat   2) ouvrir ce fichier dans Inno Setup, puis Compiler
[Setup]
AppId={{6F1B2C4E-9A57-4D3B-8E21-5C7A0D9F4B12}
AppName=SequoiaGuard
AppVersion=1.0
AppVerName=SequoiaGuard 1.0
AppPublisher=Philippe LEVEQUE
; installation dans Program Files ; réglages et listes vont dans %APPDATA%\SequoiaGuard
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
DefaultDirName={autopf}\SequoiaGuard
UsePreviousAppDir=no
DisableProgramGroupPage=yes
LicenseFile=LICENSE
SetupIconFile=installateur.ico
UninstallDisplayIcon={app}\SequoiaGuard.exe
OutputDir=installateur
OutputBaseFilename=SequoiaGuard_Setup_1.0
VersionInfoVersion=1.0.0.0
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "fr"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "bureau"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; vos réglages et vos listes ne sont jamais mis dans l'installateur
Source: "dist\SequoiaGuard\*"; DestDir: "{app}"; Excludes: "\config,\Listes de tâches"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\SequoiaGuard"; Filename: "{app}\SequoiaGuard.exe"
Name: "{autodesktop}\SequoiaGuard"; Filename: "{app}\SequoiaGuard.exe"; Tasks: bureau

[Registry]
; retire le lancement au démarrage à la désinstallation
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "SequoiaGuard"; Flags: dontcreatekey uninsdeletevalue

[Run]
Filename: "{app}\SequoiaGuard.exe"; Description: "{cm:LaunchProgram,SequoiaGuard}"; Flags: nowait postinstall skipifsilent

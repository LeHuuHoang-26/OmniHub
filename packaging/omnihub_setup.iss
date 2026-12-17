; OmniHub Desktop (Native Rust Edition) — Inno Setup 6 Installer Script
; Compiled via ISCC.exe with:
;   /DEdition="Full" (or "Core")
;   /DAppVersion="2.0.0"
;   /DSourceDir="..\build\stage\OmniHub-Rust-Full"
;   /DOutputDir="..\release"
;   /DOutputName="OmniHub-Rust-Full-Setup-win64"

#ifndef Edition
  #define Edition "Full"
#endif
#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\build\stage\OmniHub-Rust-Full"
#endif
#ifndef OutputDir
  #define OutputDir "..\release"
#endif
#ifndef OutputName
  #define OutputName "OmniHub-Rust-Full-Setup-win64"
#endif

#define AppName "OmniHub"
#define AppDisplayName "OmniHub (" + Edition + ")"
#define AppPublisher "OmniHub"
#define AppExeName "OmniHub.exe"

[Setup]
AppId={{8D62A1F4-7E91-4B3C-9C8A-5F02E4A8D101}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppDisplayName} v{#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\OmniHub
DefaultGroupName={#AppName}
AllowNoIcons=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
SetupIconFile=..\assets\omnihub.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppDisplayName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes
AppMutex=Local\OmniHubRustSingleInstanceMutex
CloseApplications=force
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName={#AppDisplayName}
VersionInfoDescription={#AppDisplayName} Installer

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Tạo biểu tượng trên Desktop"; GroupDescription: "Tùy chọn bổ sung:"
Name: "autostart"; Description: "Khởi chạy ngầm cùng Windows (chế độ khay hệ thống)"; GroupDescription: "Tùy chọn bổ sung:"; Flags: unchecked

[Files]
; Exclude user-specific runtime data/ so upgrades never overwrite schedules, Telegram sessions, or login profiles
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "data\*,data,Tao_Shortcut_OmniHub.bat,install_shortcut.ps1,Uninstall_OmniHub.bat,uninstall.ps1"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{app}\data"; Flags: uninsneveruninstall

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; AppUserModelID: "OmniHub.Desktop.Rust"; Comment: "OmniHub Desktop Suite (LumiScan, Telegram, LnkScan, Bot)"
Name: "{group}\Gỡ cài đặt {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; AppUserModelID: "OmniHub.Desktop.Rust"; Tasks: desktopicon; Comment: "OmniHub Desktop Suite"

[Registry]
; Register Windows Toast Notification AppUserModelId with OmniHub icon
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\OmniHub.Desktop.Rust"; ValueType: string; ValueName: "DisplayName"; ValueData: "OmniHub"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\OmniHub.Desktop.Rust"; ValueType: string; ValueName: "IconUri"; ValueData: "{app}\assets\omnihub.png"; Flags: uninsdeletekey
; Optional auto-start minimized with Windows
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "OmniHubRust"; ValueData: """{app}\{#AppExeName}"" --minimized"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Mở {#AppName} ngay bây giờ"; Flags: nowait postinstall skipifsilent

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  // Gracefully terminate any running OmniHub.exe so files can be updated cleanly
  Exec('taskkill.exe', '/IM OmniHub.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
  AppDataDir: String;
  ResultCode: Integer;
begin
  if CurUninstallStep = usUninstall then
  begin
    Exec('taskkill.exe', '/IM OmniHub.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    Sleep(300);
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{app}\data');
    AppDataDir := ExpandConstant('{localappdata}\OmniHub-Rust');
    if (DirExists(DataDir) or DirExists(AppDataDir)) and not UninstallSilent then
    begin
      if MsgBox('Bạn có muốn xóa luôn dữ liệu cá nhân (thời khóa biểu, phiên Telegram, hồ sơ đăng nhập LnkScan) không?' + #13#10 +
                'Chọn No để giữ lại dữ liệu nếu bạn định cài lại.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        if DirExists(DataDir) then DelTree(DataDir, True, True, True);
        if DirExists(AppDataDir) then DelTree(AppDataDir, True, True, True);
        RemoveDir(ExpandConstant('{app}'));
      end;
    end;
  end;
end;

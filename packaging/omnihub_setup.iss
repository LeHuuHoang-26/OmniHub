; OmniHub Desktop (Native Rust Edition) — Unified Inno Setup 6 Installer
; Supports Core, Full (bundled offline OCR), and on-demand online downloads for
; Local AI (llama.cpp Vulkan/CPU + Qwen2.5 1.5B/3B GGUF) and Media Tools (yt-dlp + FFmpeg).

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
  #define OutputName "OmniHub-Setup-win64"
#endif

#define AppName "OmniHub"
#define AppPublisher "OmniHub"
#define AppExeName "OmniHub.exe"

; Verified official download URLs for optional online components
#define UrlLlamaZip   "https://github.com/ggml-org/llama.cpp/releases/download/b13415/llama-b13415-bin-win-vulkan-x64.zip"
#define UrlQwen3B     "https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf"
#define UrlQwen15B    "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"
#define UrlYtdlp      "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
#define UrlFfmpegZip  "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

[Setup]
AppId={{8D62A1F4-7E91-4B3C-9C8A-5F02E4A8D101}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} v{#AppVersion}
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
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes
AppMutex=Local\OmniHubRustSingleInstanceMutex
CloseApplications=force
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName={#AppName} Desktop Suite
VersionInfoDescription={#AppName} Unified Setup (Core / Full / Local AI)

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Types]
Name: "full"; Description: "Full — Khuyên dùng (Core + OCR tiếng Việt offline)"
Name: "core"; Description: "Core — Siêu nhẹ (Chỉ ứng dụng chính, không OCR)"
Name: "full_ai"; Description: "Full + Trợ lý AI cục bộ (Core + OCR + llama.cpp + Qwen2.5-3B ~2 GB)"
Name: "custom"; Description: "Tùy chỉnh thành phần..."; Flags: iscustom

[Components]
Name: "core"; Description: "OmniHub Core (LumiScan, Telegram, LnkScan, Extension, Bot)"; Types: full core full_ai custom; Flags: fixed
Name: "ocr"; Description: "Gói OCR tiếng Việt offline (ONNX + VieSVTR — quét lịch từ ảnh)"; Types: full full_ai
Name: "ai"; Description: "Tài nguyên AI cục bộ (tải online trong lúc cài)"; Types: full_ai
Name: "ai\llama"; Description: "Engine AI llama.cpp (Hỗ trợ GPU Vulkan + CPU, ~30 MB)"; Types: full_ai
Name: "ai\qwen3b"; Description: "Model Qwen2.5-3B-Instruct Q4_K_M (Khuyên dùng, RAM >= 12 GB, ~2.0 GB)"; Types: full_ai; Flags: exclusive
Name: "ai\qwen15b"; Description: "Model Qwen2.5-1.5B-Instruct Q4_K_M (Nhẹ cho máy RAM 8 GB, ~1.0 GB)"; Flags: exclusive
Name: "media"; Description: "Công cụ Video nâng cao (tải online trong lúc cài)"
Name: "media\ytdlp"; Description: "yt-dlp (Quét & tải video YouTube, Facebook, TikTok, ~23 MB)"
Name: "media\ffmpeg"; Description: "FFmpeg + FFprobe (Tăng tốc phát H.264 Telegram & ghép video HD, ~114 MB)"

[Tasks]
Name: "desktopicon"; Description: "Tạo biểu tượng trên Desktop"; GroupDescription: "Tùy chọn bổ sung:"
Name: "autostart"; Description: "Khởi chạy ngầm cùng Windows (chế độ khay hệ thống)"; GroupDescription: "Tùy chọn bổ sung:"; Flags: unchecked

[InstallDelete]
; Remove legacy bundled extension directory and portable-only files when upgrading
Type: filesandordirs; Name: "{app}\extension"
Type: files; Name: "{app}\HUONG_DAN.txt"
Type: files; Name: "{app}\modules_static\telegram\icon.ico"

[Files]
; Core files (excluding OCR offline assets, user data/, and portable-only scripts/readme)
Source: "{#SourceDir}\*"; DestDir: "{app}"; Components: core; Excludes: "data\*,data,bin\onnxruntime.dll,models\viesvtr_v7.onnx,HUONG_DAN.txt,Tao_Shortcut_OmniHub.bat,install_shortcut.ps1,Uninstall_OmniHub.bat,uninstall.ps1"; Flags: ignoreversion recursesubdirs createallsubdirs
; Bundled Offline Vietnamese OCR pack (installed when 'ocr' component is checked)
Source: "{#SourceDir}\bin\onnxruntime.dll"; DestDir: "{app}\bin"; Components: ocr; Flags: ignoreversion
Source: "{#SourceDir}\models\viesvtr_v7.onnx"; DestDir: "{app}\models"; Components: ocr; Flags: ignoreversion

[Dirs]
Name: "{app}\data"; Flags: uninsneveruninstall
Name: "{app}\bin"
Name: "{app}\models"

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; AppUserModelID: "OmniHub.Desktop.Rust"; Comment: "OmniHub Desktop Suite (LumiScan, Telegram, LnkScan, Bot)"
Name: "{group}\Gỡ cài đặt {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; AppUserModelID: "OmniHub.Desktop.Rust"; Tasks: desktopicon; Comment: "OmniHub Desktop Suite"

[Registry]
; Register Windows Toast Notification AppUserModelId with OmniHub logo
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\OmniHub.Desktop.Rust"; ValueType: string; ValueName: "DisplayName"; ValueData: "OmniHub"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\OmniHub.Desktop.Rust"; ValueType: string; ValueName: "IconUri"; ValueData: "{app}\assets\omnihub.png"; Flags: uninsdeletekey
; Optional auto-start minimized with Windows
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "OmniHubRust"; ValueData: """{app}\{#AppExeName}"" --minimized"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Mở {#AppName} ngay bây giờ"; Flags: nowait postinstall skipifsilent

[Code]
var
  DownloadPage: TDownloadWizardPage;
  NeedLlama, NeedQwen3B, NeedQwen15B, NeedYtdlp, NeedFfmpeg: Boolean;

function OnDownloadProgress(const Url, FileName: String; const Progress, ProgressMax: Int64): Boolean;
begin
  if Progress = ProgressMax then
    Log(Format('Downloaded %s -> %s', [Url, FileName]));
  Result := True;
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(
    'Đang tải tài nguyên tùy chọn...',
    'Vui lòng giữ kết nối Internet trong khi trình cài đặt tải các gói AI / Video bạn đã chọn.',
    @OnDownloadProgress
  );
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  TargetDir: String;
  HasAnyDownload: Boolean;
begin
  Result := True;
  if CurPageID = wpReady then
  begin
    TargetDir := ExpandConstant('{app}');
    NeedLlama := (WizardIsComponentSelected('ai\llama') or WizardIsComponentSelected('ai\qwen3b') or WizardIsComponentSelected('ai\qwen15b'))
                 and not FileExists(TargetDir + '\bin\llama\llama-server.exe');
    NeedQwen3B := WizardIsComponentSelected('ai\qwen3b')
                  and not FileExists(TargetDir + '\models\qwen2.5-3b-instruct-q4_k_m.gguf');
    NeedQwen15B := WizardIsComponentSelected('ai\qwen15b')
                   and not FileExists(TargetDir + '\models\qwen2.5-1.5b-instruct-q4_k_m.gguf');
    NeedYtdlp := WizardIsComponentSelected('media\ytdlp')
                 and not FileExists(TargetDir + '\bin\yt-dlp.exe');
    NeedFfmpeg := WizardIsComponentSelected('media\ffmpeg')
                  and not FileExists(TargetDir + '\bin\ffmpeg.exe');

    DownloadPage.Clear;
    HasAnyDownload := False;

    if NeedLlama then
    begin
      DownloadPage.Add('{#UrlLlamaZip}', 'llama-vulkan-x64.zip', '');
      HasAnyDownload := True;
    end;
    if NeedQwen3B then
    begin
      DownloadPage.Add('{#UrlQwen3B}', 'qwen2.5-3b-instruct-q4_k_m.gguf', '');
      HasAnyDownload := True;
    end;
    if NeedQwen15B then
    begin
      DownloadPage.Add('{#UrlQwen15B}', 'qwen2.5-1.5b-instruct-q4_k_m.gguf', '');
      HasAnyDownload := True;
    end;
    if NeedYtdlp then
    begin
      DownloadPage.Add('{#UrlYtdlp}', 'yt-dlp.exe', '');
      HasAnyDownload := True;
    end;
    if NeedFfmpeg then
    begin
      DownloadPage.Add('{#UrlFfmpegZip}', 'ffmpeg-essentials.zip', '');
      HasAnyDownload := True;
    end;

    if HasAnyDownload then
    begin
      DownloadPage.Show;
      try
        try
          DownloadPage.Download;
          Result := True;
        except
          if DownloadPage.AbortedByUser then
            Log('Download aborted by user.')
          else
            SuppressibleMsgBox(
              'Không thể tải một số gói tùy chọn: ' + GetExceptionMessage + #13#10 +
              'Bạn có thể bỏ tích gói online để cài phần mềm chính trước, rồi tải bổ sung sau.',
              mbError, MB_OK, IDOK
            );
          Result := False;
        end;
      finally
        DownloadPage.Hide;
      end;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  // Gracefully terminate any running OmniHub.exe so binaries can be replaced cleanly
  Exec('taskkill.exe', '/IM OmniHub.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

procedure MoveOrCopy(const Src, Dst: String);
begin
  if FileExists(Dst) then DeleteFile(Dst);
  if not RenameFile(Src, Dst) then
  begin
    FileCopy(Src, Dst, False);
    DeleteFile(Src);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  TmpDir, AppDir, PsCmd: String;
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    TmpDir := ExpandConstant('{tmp}');
    AppDir := ExpandConstant('{app}');
    ForceDirectories(AppDir + '\bin');
    ForceDirectories(AppDir + '\models');

    // Extract ONLY llama-server.exe and its required runtime DLLs into {app}\bin\llama
    if NeedLlama and FileExists(TmpDir + '\llama-vulkan-x64.zip') then
    begin
      ForceDirectories(AppDir + '\bin\llama');
      PsCmd := '-NoProfile -ExecutionPolicy Bypass -Command "' +
               '$ex = ''' + TmpDir + '\llama_extract''; ' +
               'Expand-Archive -LiteralPath ''' + TmpDir + '\llama-vulkan-x64.zip'' -DestinationPath $ex -Force; ' +
               '$keep = @(''llama-server.exe'',''llama-server-impl.dll'',''llama-common.dll'',''llama.dll'',''mtmd.dll'',''libomp.dll''); ' +
               'Get-ChildItem -Path $ex -Recurse -File | Where-Object { ($keep -contains $_.Name) -or ($_.Name -like ''ggml*.dll'') } | ForEach-Object { Copy-Item $_.FullName ''' + AppDir + '\bin\llama\'' -Force }; ' +
               'Remove-Item -Recurse -Force $ex -ErrorAction SilentlyContinue"';
      Exec('powershell.exe', PsCmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;

    // Move downloaded GGUF models directly into {app}\models (instant rename on same drive!)
    if NeedQwen3B and FileExists(TmpDir + '\qwen2.5-3b-instruct-q4_k_m.gguf') then
      MoveOrCopy(TmpDir + '\qwen2.5-3b-instruct-q4_k_m.gguf', AppDir + '\models\qwen2.5-3b-instruct-q4_k_m.gguf');

    if NeedQwen15B and FileExists(TmpDir + '\qwen2.5-1.5b-instruct-q4_k_m.gguf') then
      MoveOrCopy(TmpDir + '\qwen2.5-1.5b-instruct-q4_k_m.gguf', AppDir + '\models\qwen2.5-1.5b-instruct-q4_k_m.gguf');

    // Move yt-dlp.exe into {app}\bin
    if NeedYtdlp and FileExists(TmpDir + '\yt-dlp.exe') then
      MoveOrCopy(TmpDir + '\yt-dlp.exe', AppDir + '\bin\yt-dlp.exe');

    // Extract ONLY ffmpeg.exe & ffprobe.exe from ffmpeg-essentials.zip into {app}\bin
    if NeedFfmpeg and FileExists(TmpDir + '\ffmpeg-essentials.zip') then
    begin
      PsCmd := '-NoProfile -ExecutionPolicy Bypass -Command "' +
               '$ex = ''' + TmpDir + '\ff_extract''; ' +
               'Expand-Archive -LiteralPath ''' + TmpDir + '\ffmpeg-essentials.zip'' -DestinationPath $ex -Force; ' +
               'Get-ChildItem -Path $ex -Recurse -Include ffmpeg.exe,ffprobe.exe | ForEach-Object { Copy-Item $_.FullName ''' + AppDir + '\bin\'' -Force }; ' +
               'Remove-Item -Recurse -Force $ex -ErrorAction SilentlyContinue"';
      Exec('powershell.exe', PsCmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end;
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

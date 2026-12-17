<#
.SYNOPSIS
    Build optimized release binary (omnihub.exe) and package Windows Unified Setup EXE + Portable ZIPs:
      - release\OmniHub-Setup-win64.exe        (Unified Inno Setup: Core / Full + online AI & Video packs)
      - release\OmniHub-Rust-Core-win64.zip    (Portable ZIP, Core)
      - release\OmniHub-Rust-Full-win64.zip    (Portable ZIP, Full + offline OCR)
#>
param(
    [switch]$SkipZip,
    [switch]$SkipSetup,
    [switch]$SkipCargo
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
$env:PATH = "$env:USERPROFILE\.cargo\bin;D:\Anothers\msys2\ucrt64\bin;$env:PATH"

function Find-Iscc {
    $cands = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    )
    foreach ($c in $cands) {
        if (Test-Path $c) { return $c }
    }
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$AppVersion = "2.0.0"
$CargoToml = Join-Path $Root "Cargo.toml"
if (Test-Path $CargoToml) {
    $verMatch = Select-String -Path $CargoToml -Pattern '^\s*version\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($verMatch) { $AppVersion = $verMatch.Matches[0].Groups[1].Value }
}

if (-not $SkipCargo) {
    Write-Host "[1/5] Dang bien dich cargo build --release (LTO + strip)..." -ForegroundColor Cyan
    cargo build --release
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Write-Host "[1/5] Bo qua cargo build (--SkipCargo), dung binary release san co..." -ForegroundColor Yellow
}

$ExeSrc = Join-Path $Root "target\release\omnihub.exe"
if (-not (Test-Path $ExeSrc)) {
    throw "Khong tim thay $ExeSrc sau khi build."
}
$ExeMb = [math]::Round((Get-Item $ExeSrc).Length / 1MB, 2)
Write-Host "      omnihub.exe: $ExeMb MB" -ForegroundColor Green

$StageBase = Join-Path $Root "build\stage"
if (Test-Path $StageBase) { Remove-Item -Recurse -Force $StageBase }
$StageCore = Join-Path $StageBase "OmniHub-Rust"
New-Item -ItemType Directory -Force -Path $StageCore, "$StageCore\data", "$StageCore\bin", "$StageCore\models", "$StageCore\modules_static" | Out-Null

Write-Host "[2/5] Dang chuan bi goi Core sach..." -ForegroundColor Cyan
Copy-Item -Force $ExeSrc (Join-Path $StageCore "OmniHub.exe")

# Bundle WebView2Loader.dll alongside OmniHub.exe (required when compiled with x86_64-pc-windows-gnu)
$WebView2Dll = Get-ChildItem -Path (Join-Path $Root "target\release\build") -Recurse -File -Filter "WebView2Loader.dll" -ErrorAction SilentlyContinue |
    Where-Object { $_.Directory.Name -eq "x64" -and $_.FullName -like "*webview2-com-sys*" } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
if (-not $WebView2Dll) {
    $WebView2Dll = Get-ChildItem -Path (Join-Path $env:USERPROFILE ".cargo\registry\src") -Recurse -File -Filter "WebView2Loader.dll" -ErrorAction SilentlyContinue |
        Where-Object { $_.Directory.Name -eq "x64" -and $_.FullName -like "*webview2-com-sys*" } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
}
if (-not $WebView2Dll) {
    throw "Khong tim thay WebView2Loader.dll (x64) de dong goi kem OmniHub.exe."
}
Copy-Item -Force $WebView2Dll.FullName (Join-Path $StageCore "WebView2Loader.dll")
Write-Host "      WebView2Loader.dll: $([math]::Round($WebView2Dll.Length / 1KB, 1)) KB" -ForegroundColor Green
Copy-Item -Recurse -Force (Join-Path $Root "web") (Join-Path $StageCore "web")
Copy-Item -Recurse -Force (Join-Path $Root "assets") (Join-Path $StageCore "assets")
Copy-Item -Recurse -Force (Join-Path $Root "modules_static\*") (Join-Path $StageCore "modules_static\")
Copy-Item -Force (Join-Path $PSScriptRoot "Tao_Shortcut_OmniHub.bat") (Join-Path $StageCore "Tao_Shortcut_OmniHub.bat")
Copy-Item -Force (Join-Path $PSScriptRoot "install_shortcut.ps1") (Join-Path $StageCore "install_shortcut.ps1")
Copy-Item -Force (Join-Path $PSScriptRoot "Uninstall_OmniHub.bat") (Join-Path $StageCore "Uninstall_OmniHub.bat")
Copy-Item -Force (Join-Path $PSScriptRoot "uninstall.ps1") (Join-Path $StageCore "uninstall.ps1")

@"
OmniHub Desktop - Native Rust Edition (Windows Portable)
========================================================
1. Giai nen vao thu muc bat ky (ho tro ca Program Files, tu chuyen du lieu sang %LOCALAPPDATA%\OmniHub-Rust\data).
2. Chay truc tiep OmniHub.exe (khong can Python, khong can .NET, khong can quyen Admin).
3. Tao Shortcut Desktop + Start Menu + Dang ky Windows Apps: bam dup Tao_Shortcut_OmniHub.bat.
4. Che do chay ngam: OmniHub.exe --minimized | Che do server khong cua so: OmniHub.exe --no-ui
5. De go cai dat sach (tu don shortcut, Registry va du lieu): bam dup Uninstall_OmniHub.bat.
"@ | Set-Content -Encoding UTF8 (Join-Path $StageCore "HUONG_DAN.txt")

$DistCore = Join-Path $Root "dist\OmniHub-Rust"
try {
    if (Test-Path $DistCore) { Remove-Item -Recurse -Force $DistCore -ErrorAction Stop }
    Copy-Item -Recurse -Force $StageCore $DistCore
} catch {
    Write-Host "      [Canh bao] dist\OmniHub-Rust dang duoc mo, bo qua ghi de dist nhung van dong goi ZIP sach." -ForegroundColor Yellow
}

$ReleaseDir = Join-Path $Root "release"
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

if (-not $SkipZip) {
    Write-Host "[3/5] Dang nen release\OmniHub-Rust-Core-win64.zip..." -ForegroundColor Cyan
    $CoreZip = Join-Path $ReleaseDir "OmniHub-Rust-Core-win64.zip"
    if (Test-Path $CoreZip) { Remove-Item -Force $CoreZip }
    Compress-Archive -Path $StageCore -DestinationPath $CoreZip -CompressionLevel Optimal
    $CoreMb = [math]::Round((Get-Item $CoreZip).Length / 1MB, 1)
    Write-Host "      Core ZIP: $CoreZip ($CoreMb MB)" -ForegroundColor Green
}

# Build Full edition if onnxruntime.dll + viesvtr_v7.onnx are present in repo bin/ & models/
$OrtDll = Join-Path $Root "bin\onnxruntime.dll"
$VietOnnx = Join-Path $Root "models\viesvtr_v7.onnx"
$HasFull = (Test-Path $OrtDll) -and (Test-Path $VietOnnx)
$StageFull = Join-Path $StageBase "OmniHub-Rust-Full"
if ($HasFull) {
    Write-Host "[4/5] Dang tao goi Full kem OCR tieng Viet offline (ONNX + VieSVTR)..." -ForegroundColor Cyan
    Copy-Item -Recurse -Force $StageCore $StageFull
    Copy-Item -Force $OrtDll (Join-Path $StageFull "bin\onnxruntime.dll")
    Copy-Item -Force $VietOnnx (Join-Path $StageFull "models\viesvtr_v7.onnx")
    $DistFull = Join-Path $Root "dist\OmniHub-Rust-Full"
    try {
        if (Test-Path $DistFull) { Remove-Item -Recurse -Force $DistFull -ErrorAction Stop }
        Copy-Item -Recurse -Force $StageFull $DistFull
    } catch {
        Write-Host "      [Canh bao] dist\OmniHub-Rust-Full dang duoc mo, bo qua ghi de dist nhung van dong goi ZIP/Setup sach." -ForegroundColor Yellow
    }
    if (-not $SkipZip) {
        $FullZip = Join-Path $ReleaseDir "OmniHub-Rust-Full-win64.zip"
        if (Test-Path $FullZip) { Remove-Item -Force $FullZip }
        Compress-Archive -Path $StageFull -DestinationPath $FullZip -CompressionLevel Optimal
        $FullMb = [math]::Round((Get-Item $FullZip).Length / 1MB, 1)
        Write-Host "      Full ZIP: $FullZip ($FullMb MB)" -ForegroundColor Green
    }
}

if (-not $SkipSetup) {
    $Iscc = Find-Iscc
    $IssScript = Join-Path $PSScriptRoot "omnihub_setup.iss"
    if ($Iscc -and (Test-Path $IssScript) -and $HasFull) {
        Write-Host "[5/5] Dang dong goi bo cai dat gop OmniHub-Setup-win64.exe (Core / Full / AI online)..." -ForegroundColor Cyan
        # Clean up legacy split setup files if present
        Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $ReleaseDir "OmniHub-Rust-Core-Setup-win64.exe"), (Join-Path $ReleaseDir "OmniHub-Rust-Full-Setup-win64.exe")
        & $Iscc "/Q" "/DAppVersion=$AppVersion" "/DSourceDir=$StageFull" "/DOutputDir=$ReleaseDir" "/DOutputName=OmniHub-Setup-win64" $IssScript
        if ($LASTEXITCODE -ne 0) { throw "ISCC Unified Setup build that bai ($LASTEXITCODE)" }
        $UniSetup = Join-Path $ReleaseDir "OmniHub-Setup-win64.exe"
        $UniMb = [math]::Round((Get-Item $UniSetup).Length / 1MB, 1)
        Write-Host "      Unified Setup: $UniSetup ($UniMb MB)" -ForegroundColor Green
    } else {
        Write-Host "[5/5] Khong tim thay Inno Setup 6 (ISCC.exe) hoac thieu goi Full, bo qua build Setup .exe." -ForegroundColor Yellow
    }
}

# Clean temporary staging directory after packaging to avoid duplicate disk usage
if (Test-Path $StageBase) {
    Remove-Item -Recurse -Force $StageBase -ErrorAction SilentlyContinue
}

Write-Host "HOAN TAT BUILD OMNIHUB-RUST!" -ForegroundColor Green

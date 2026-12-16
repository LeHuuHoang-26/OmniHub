<#
.SYNOPSIS
    Build OmniHub Desktop into a standalone Windows .exe (dist\OmniHub\OmniHub.exe)
    and package a clean distributable archive (release\OmniHub-Portable-win64.zip).
#>
param(
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    throw "Khong tim thay .venv\Scripts\python.exe tai $Root"
}

Write-Host "[1/4] Kiem tra PyInstaller..." -ForegroundColor Cyan
& $Py -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "      Dang cai PyInstaller vao .venv..." -ForegroundColor Yellow
    & $Py -m pip install --upgrade pyinstaller
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host "[2/4] Dang dong goi dist\OmniHub\OmniHub.exe..." -ForegroundColor Cyan
& $Py -m PyInstaller --clean --noconfirm --distpath (Join-Path $Root "dist") --workpath (Join-Path $Root "build\pyinstaller") (Join-Path $Root "packaging\omnihub.spec")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$DistDir = Join-Path $Root "dist\OmniHub"
$ExePath = Join-Path $DistDir "OmniHub.exe"
if (-not (Test-Path $ExePath)) {
    throw "Khong tim thay $ExePath sau khi build."
}

Write-Host "[3/4] Chuan bi thu muc portable sach (khong copy data ca nhan/models)..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path (Join-Path $DistDir "data") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $DistDir "bin") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $DistDir "models") | Out-Null

# Optional lightweight portable deno.exe for yt-dlp JS challenges if present
$DenoSrc = Join-Path $Root "bin\deno.exe"
if (Test-Path $DenoSrc) {
    Copy-Item -Force $DenoSrc (Join-Path $DistDir "bin\deno.exe")
}

# Bundle clean Windows Uninstaller directly inside the portable folder
Copy-Item -Force (Join-Path $PSScriptRoot "Uninstall_OmniHub.bat") (Join-Path $DistDir "Uninstall_OmniHub.bat")
Copy-Item -Force (Join-Path $PSScriptRoot "uninstall.ps1") (Join-Path $DistDir "uninstall.ps1")

@"
OmniHub Desktop (Windows Portable)
==================================
1. Giai nen toan bo thu muc nay vao mot noi bat ky (khuyen nghi: D:\Apps\OmniHub hoac C:\Program Files\OmniHub).
2. Chay truc tiep file OmniHub.exe (khong can cai Python, khong can quyen Admin).
3. Du lieu nguoi dung (lich hoc, cau hinh, log xoay vong 2MB) duoc luu tai:
   - Thu muc data\ ngay canh OmniHub.exe (neu thu muc co quyen ghi - che do Portable), HOAC
   - %LOCALAPPDATA%\OmniHub\data (tu dong chuyen sang khi dat trong Program Files).
4. Neu can AI Local (GGUF), chep file .gguf vao models\ (hoac %LOCALAPPDATA%\OmniHub\data\models) va llama-server.exe vao bin\.
5. De go cai dat sach (dung app ngam, xoa Registry tu chay, xoa file tam & tuy chon giu/xoa du lieu):
   Chay file Uninstall_OmniHub.bat ngay trong thu muc nay.
"@ | Set-Content -Encoding UTF8 (Join-Path $DistDir "HUONG_DAN.txt")

if (-not $SkipZip) {
    Write-Host "[4/4] Dang nen goi phan phoi release\OmniHub-Portable-win64.zip..." -ForegroundColor Cyan
    $ReleaseDir = Join-Path $Root "release"
    New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null
    $ZipPath = Join-Path $ReleaseDir "OmniHub-Portable-win64.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Compress-Archive -Path $DistDir -DestinationPath $ZipPath -CompressionLevel Optimal
    $ZipMb = [math]::Round((Get-Item $ZipPath).Length / 1MB, 1)
    Write-Host "HOAN TAT! EXE: $ExePath | ZIP: $ZipPath ($ZipMb MB)" -ForegroundColor Green
} else {
    Write-Host "HOAN TAT! EXE: $ExePath" -ForegroundColor Green
}

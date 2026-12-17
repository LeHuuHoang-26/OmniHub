<#
.SYNOPSIS
    Build optimized release binary (omnihub.exe) and package clean Windows Portable archives:
      - release\OmniHub-Rust-Core-win64.zip   (ultra-lightweight core, ~10-15 MB)
      - release\OmniHub-Rust-Full-win64.zip   (with bundled offline Vietnamese ONNX OCR pack)
#>
param(
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
$env:PATH = "$env:USERPROFILE\.cargo\bin;D:\Anothers\msys2\ucrt64\bin;$env:PATH"

Write-Host "[1/4] Dang bien dich cargo build --release (LTO + strip)..." -ForegroundColor Cyan
cargo build --release
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$ExeSrc = Join-Path $Root "target\release\omnihub.exe"
if (-not (Test-Path $ExeSrc)) {
    throw "Khong tim thay $ExeSrc sau khi build."
}
$ExeMb = [math]::Round((Get-Item $ExeSrc).Length / 1MB, 2)
Write-Host "      omnihub.exe: $ExeMb MB" -ForegroundColor Green

$DistCore = Join-Path $Root "dist\OmniHub-Rust"
if (Test-Path $DistCore) { Remove-Item -Recurse -Force $DistCore }
New-Item -ItemType Directory -Force -Path $DistCore, "$DistCore\data", "$DistCore\bin", "$DistCore\models", "$DistCore\modules_static" | Out-Null

Write-Host "[2/4] Dang chuan bi goi Core sach..." -ForegroundColor Cyan
Copy-Item -Force $ExeSrc (Join-Path $DistCore "OmniHub.exe")
Copy-Item -Recurse -Force (Join-Path $Root "web") (Join-Path $DistCore "web")
Copy-Item -Recurse -Force (Join-Path $Root "assets") (Join-Path $DistCore "assets")
Copy-Item -Recurse -Force (Join-Path $Root "modules_static\*") (Join-Path $DistCore "modules_static\")
Copy-Item -Force (Join-Path $PSScriptRoot "Uninstall_OmniHub.bat") (Join-Path $DistCore "Uninstall_OmniHub.bat")
Copy-Item -Force (Join-Path $PSScriptRoot "uninstall.ps1") (Join-Path $DistCore "uninstall.ps1")

@"
OmniHub Desktop - Native Rust Edition (Windows Portable)
========================================================
1. Giai nen vao thu muc bat ky (ho tro ca Program Files, tu chuyen du lieu sang %LOCALAPPDATA%\OmniHub-Rust\data).
2. Chay truc tiep OmniHub.exe (khong can Python, khong can .NET, khong can quyen Admin).
3. Che do chay ngam: OmniHub.exe --minimized | Che do server khong cua so: OmniHub.exe --no-ui
4. De go cai dat sach: bam dup Uninstall_OmniHub.bat.
"@ | Set-Content -Encoding UTF8 (Join-Path $DistCore "HUONG_DAN.txt")

$ReleaseDir = Join-Path $Root "release"
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

if (-not $SkipZip) {
    Write-Host "[3/4] Dang nen release\OmniHub-Rust-Core-win64.zip..." -ForegroundColor Cyan
    $CoreZip = Join-Path $ReleaseDir "OmniHub-Rust-Core-win64.zip"
    if (Test-Path $CoreZip) { Remove-Item -Force $CoreZip }
    Compress-Archive -Path $DistCore -DestinationPath $CoreZip -CompressionLevel Optimal
    $CoreMb = [math]::Round((Get-Item $CoreZip).Length / 1MB, 1)
    Write-Host "      Core ZIP: $CoreZip ($CoreMb MB)" -ForegroundColor Green
}

# Build Full edition if onnxruntime.dll + viesvtr_v7.onnx are present on machine
$OrtDll = "C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\dist\OmniHub\_internal\onnxruntime\capi\onnxruntime.dll"
$VietOnnx = "C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\models\viesvtr_v7.onnx"
if ((Test-Path $OrtDll) -and (Test-Path $VietOnnx)) {
    Write-Host "[4/4] Dang tao goi Full kem OCR tieng Viet offline (ONNX + VieSVTR)..." -ForegroundColor Cyan
    $DistFull = Join-Path $Root "dist\OmniHub-Rust-Full"
    if (Test-Path $DistFull) { Remove-Item -Recurse -Force $DistFull }
    Copy-Item -Recurse -Force $DistCore $DistFull
    Copy-Item -Force $OrtDll (Join-Path $DistFull "bin\onnxruntime.dll")
    Copy-Item -Force $VietOnnx (Join-Path $DistFull "models\viesvtr_v7.onnx")
    if (-not $SkipZip) {
        $FullZip = Join-Path $ReleaseDir "OmniHub-Rust-Full-win64.zip"
        if (Test-Path $FullZip) { Remove-Item -Force $FullZip }
        Compress-Archive -Path $DistFull -DestinationPath $FullZip -CompressionLevel Optimal
        $FullMb = [math]::Round((Get-Item $FullZip).Length / 1MB, 1)
        Write-Host "      Full ZIP: $FullZip ($FullMb MB)" -ForegroundColor Green
    }
}

Write-Host "HOAN TAT BUILD OMNIHUB-RUST!" -ForegroundColor Green

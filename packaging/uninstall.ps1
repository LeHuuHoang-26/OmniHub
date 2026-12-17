<#
.SYNOPSIS
    Trinh go cai dat sach cho OmniHub Desktop (Windows Portable).
    Dung tien trinh ngam, xoa Registry khoi dong cung Windows, don file tam,
    tuy chon giu hoac xoa du lieu trong %LOCALAPPDATA%\OmniHub, va tu xoa thu muc cai dat.
#>
param(
    [ValidateSet("Ask", "KeepData", "Full")]
    [string]$Mode = "Ask",
    [string]$InstallDir = "",
    [string]$LocalAppDataDir = "",
    [switch]$SkipProcessKill,
    [switch]$SkipRegistry,
    [switch]$NoSelfDelete,
    [switch]$NoPause
)

$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = $PSScriptRoot
}
$InstallDir = (Resolve-Path -LiteralPath $InstallDir -ErrorAction SilentlyContinue).Path
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    Write-Host "[LOI] Khong xac dinh duoc thu muc cai dat OmniHub." -ForegroundColor Red
    exit 1
}

if ([string]::IsNullOrWhiteSpace($LocalAppDataDir)) {
    $LocalAppDataDir = Join-Path $env:LOCALAPPDATA "OmniHub-Rust"
}

# Safety guard: chi cho phep go thu muc thuc su chua OmniHub.exe
$ExeMarker = Join-Path $InstallDir "OmniHub.exe"
$RootPath = [System.IO.Path]::GetPathRoot($InstallDir)
if (($InstallDir.TrimEnd('\') -ieq $RootPath.TrimEnd('\')) -or (-not (Test-Path -LiteralPath $ExeMarker))) {
    Write-Host "[AN TOAN] Tu choi xoa thu muc khong chua OmniHub.exe: $InstallDir" -ForegroundColor Red
    exit 2
}

if ($Mode -eq "Ask") {
    Write-Host ""
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "         GO CAI DAT OMNIHUB DESKTOP               " -ForegroundColor Cyan
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "Thu muc ung dung : $InstallDir"
    Write-Host "Du lieu AppData  : $LocalAppDataDir"
    Write-Host ""
    Write-Host "Chon che do go cai dat:" -ForegroundColor Yellow
    Write-Host "  [1] Go ung dung - GIU LAI du lieu ca nhan (lich hoc, cau hinh)"
    Write-Host "  [2] Go SACH HOAN TOAN (xoa ca du lieu, log, profile trinh duyet)"
    Write-Host "  [0] Huy bo"
    Write-Host ""
    $choice = Read-Host "Nhap lua chon (0/1/2)"
    switch ($choice.Trim()) {
        "1" { $Mode = "KeepData" }
        "2" { $Mode = "Full" }
        default {
            Write-Host "Da huy go cai dat." -ForegroundColor Gray
            exit 0
        }
    }
}

# Kiem tra quyen ghi tren thu muc cai dat (neu nam trong Program Files thi tu dong xin quyen Admin)
function Test-CanWriteDir([string]$DirPath) {
    $probe = Join-Path $DirPath (".omni_uninst_probe_" + $PID)
    try {
        [System.IO.File]::WriteAllText($probe, "1")
        Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue
        return $true
    } catch {
        return $false
    }
}

if (-not $NoSelfDelete -and -not (Test-CanWriteDir $InstallDir)) {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
    if (-not $isAdmin) {
        Write-Host "Thu muc nam trong vung bao ve (vd: Program Files). Dang yeu cau quyen Administrator..." -ForegroundColor Yellow
        $argList = @(
            "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", "`"$PSCommandPath`"",
            "-Mode", $Mode,
            "-InstallDir", "`"$InstallDir`"",
            "-LocalAppDataDir", "`"$LocalAppDataDir`""
        )
        Start-Process -FilePath "powershell.exe" -ArgumentList $argList -Verb RunAs
        exit 0
    }
}

Write-Host ""
Write-Host "[1/5] Dang dung cac tien trinh OmniHub dang chay ngam..." -ForegroundColor Cyan
if (-not $SkipProcessKill) {
    $procs = Get-Process -Name "OmniHub" -ErrorAction SilentlyContinue
    if ($procs) {
        $procs | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 1200
    }
}

Write-Host "[2/5] Dang xoa khoa khoi dong cung Windows (Registry)..." -ForegroundColor Cyan
if (-not $SkipRegistry) {
    $runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    if (Test-Path $runKey) {
        foreach ($rkName in @("OmniHubRust", "OmniHub")) {
            $val = Get-ItemProperty -Path $runKey -Name $rkName -ErrorAction SilentlyContinue
            if ($null -ne $val) {
                Remove-ItemProperty -Path $runKey -Name $rkName -Force -ErrorAction SilentlyContinue
                Write-Host "      Da xoa HKCU\...\Run\$rkName" -ForegroundColor Green
            }
        }
    }
}

Write-Host "[3/5] Dang don dep file tam, shortcut va dang ky Windows Apps..." -ForegroundColor Cyan
$tempDir = [System.IO.Path]::GetTempPath()
Get-ChildItem -Path $tempDir -Filter "omnihub_snip_*.png" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

# Chi xoa shortcut tren Desktop / Start Menu tro dung ve $InstallDir nay (an toan khi cai song song Py/Core/Full)
$ws = New-Object -ComObject WScript.Shell
$normInstall = $InstallDir.TrimEnd('\').ToLowerInvariant()
foreach ($dir in @(([Environment]::GetFolderPath("Desktop")), ([Environment]::GetFolderPath("Programs")))) {
    if (-not (Test-Path -LiteralPath $dir)) { continue }
    Get-ChildItem -LiteralPath $dir -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            $sc = $ws.CreateShortcut($_.FullName)
            $tgt = [string]$sc.TargetPath
            if ($tgt -and $tgt.ToLowerInvariant().StartsWith($normInstall)) {
                Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
                Write-Host "      Da xoa shortcut: $($_.FullName)" -ForegroundColor Green
            }
        } catch {}
    }
}
# Xoa thu muc rong OmniHub* trong Start Menu\Programs
Get-ChildItem -LiteralPath ([Environment]::GetFolderPath("Programs")) -Directory -Filter "OmniHub*" -ErrorAction SilentlyContinue | ForEach-Object {
    $left = Get-ChildItem -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $left) {
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "      Da xoa thu muc Start Menu rong: $($_.FullName)" -ForegroundColor Green
    }
}
# Xoa dang ky Windows Installed Apps (HKCU\...\Uninstall\OmniHub*) trung InstallLocation
if (-not $SkipRegistry) {
    $uninstRoot = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall"
    Get-ChildItem -Path $uninstRoot -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -like "OmniHub*" } | ForEach-Object {
        $loc = (Get-ItemProperty -Path $_.PSPath -Name "InstallLocation" -ErrorAction SilentlyContinue).InstallLocation
        if ($loc -and ($loc.TrimEnd('\').ToLowerInvariant() -eq $normInstall)) {
            Remove-Item -Path $_.PSPath -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host "      Da xoa dang ky Windows Apps: $($_.PSChildName)" -ForegroundColor Green
        }
    }
}

Write-Host "[4/5] Dang xu ly du lieu nguoi dung..." -ForegroundColor Cyan
$portableData = Join-Path $InstallDir "data"
if ($Mode -eq "Full") {
    if (Test-Path -LiteralPath $LocalAppDataDir) {
        Remove-Item -LiteralPath $LocalAppDataDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "      Da xoa $LocalAppDataDir" -ForegroundColor Green
    }
    if (Test-Path -LiteralPath $portableData) {
        Remove-Item -LiteralPath $portableData -Recurse -Force -ErrorAction SilentlyContinue
    }
} else {
    # KeepData: neu co data portable ben trong thu muc cai dat, sao luu sang %LOCALAPPDATA%\OmniHub\data
    if (Test-Path -LiteralPath $portableData) {
        $hasFiles = Get-ChildItem -LiteralPath $portableData -Force -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($hasFiles) {
            $backupTarget = Join-Path $LocalAppDataDir "data"
            New-Item -ItemType Directory -Force -Path $backupTarget | Out-Null
            Copy-Item -Path (Join-Path $portableData "*") -Destination $backupTarget -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host "      Da sao luu du lieu ca nhan sang: $backupTarget" -ForegroundColor Green
        }
    }
    Write-Host "      Du lieu ca nhan duoc giu nguyen tai: $LocalAppDataDir" -ForegroundColor Green
}

Write-Host "[5/5] Dang xoa thu muc ung dung: $InstallDir" -ForegroundColor Cyan
if ($NoSelfDelete) {
    # Che do kiem thu: xoa cac file ben trong (tru script dang chay neu nam chung)
    Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.FullName -ine $PSCommandPath) {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Write-Host "HOAN TAT GO CAI DAT (che do NoSelfDelete)." -ForegroundColor Green
    exit 0
}

# Chuyen thu muc lam viec ra ngoai InstallDir va hen xoa sach thu muc sau khi cua so thoat
Set-Location $tempDir
$safeDir = $InstallDir.Replace('"', '')
$cleanupCmd = "timeout /t 2 /nobreak >nul & rmdir /s /q `"$safeDir`" >nul 2>&1 & if exist `"$safeDir`" (timeout /t 2 /nobreak >nul & rmdir /s /q `"$safeDir`" >nul 2>&1)"
Start-Process -FilePath "cmd.exe" -ArgumentList "/c", $cleanupCmd -WindowStyle Hidden

Write-Host ""
Write-Host "HOAN TAT! OmniHub da duoc go cai dat sach se." -ForegroundColor Green
Write-Host "Thu muc '$InstallDir' se tu dong bien mat sau vai giay." -ForegroundColor Gray
if (-not $NoPause) {
    Start-Sleep -Milliseconds 600
}
exit 0

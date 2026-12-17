<#
.SYNOPSIS
    Tao Shortcut (Desktop + Start Menu) va dang ky Windows Installed Apps cho OmniHub Desktop.
    Tu dong nhan dien 3 phien ban: Python (Py), Rust Core (Core), va Rust Full (Full).
#>
param(
    [ValidateSet("Auto", "Py", "Core", "Full")]
    [string]$Edition = "Auto",
    [string]$InstallDir = "",
    [switch]$CreateDesktop,
    [switch]$CreateStartMenu,
    [switch]$RegisterApp,
    [switch]$AutoStart,
    [switch]$ShortName,
    [switch]$RemoveOnly,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = $PSScriptRoot
}
$InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path
$ExePath = Join-Path $InstallDir "OmniHub.exe"
if (-not (Test-Path -LiteralPath $ExePath)) {
    Write-Host "[LOI] Khong tim thay OmniHub.exe trong: $InstallDir" -ForegroundColor Red
    if (-not $Quiet) { Read-Host "Bam Enter de dong" }
    exit 1
}

# Tu dong nhan dien phien ban neu -Edition Auto
if ($Edition -eq "Auto") {
    if (Test-Path -LiteralPath (Join-Path $InstallDir "_internal")) {
        $Edition = "Py"
    } elseif (Test-Path -LiteralPath (Join-Path $InstallDir "models\viesvtr_v7.onnx")) {
        $Edition = "Full"
    } else {
        $Edition = "Core"
    }
}

switch ($Edition) {
    "Py" {
        $DisplayName = if ($ShortName) { "OmniHub" } else { "OmniHub (Python)" }
        $RegKeyName  = "OmniHub-Python"
        $RunValName  = "OmniHub"
        $Version     = "1.0.0"
        $Desc        = "OmniHub Desktop (Python Edition) - LumiScan, Telegram, LnkScan, Extension & Bot"
    }
    "Full" {
        $DisplayName = if ($ShortName) { "OmniHub" } else { "OmniHub (Rust Full)" }
        $RegKeyName  = "OmniHub-Rust-Full"
        $RunValName  = "OmniHubRust"
        $Version     = "2.0.1"
        $Desc        = "OmniHub Desktop (Rust Full + OCR Offline) - LumiScan, Telegram, LnkScan, Extension & Bot"
    }
    default {
        $DisplayName = if ($ShortName) { "OmniHub" } else { "OmniHub (Rust Core)" }
        $RegKeyName  = "OmniHub-Rust-Core"
        $RunValName  = "OmniHubRust"
        $Version     = "2.0.1"
        $Desc        = "OmniHub Desktop (Rust Core) - LumiScan, Telegram, LnkScan, Extension & Bot"
    }
}

# Tim bieu tuong .ico sac net nhat
$IconCandidates = @(
    (Join-Path $InstallDir "assets\omnihub.ico"),
    (Join-Path $InstallDir "_internal\assets\omnihub.ico")
)
$IconPath = "$ExePath,0"
foreach ($ic in $IconCandidates) {
    if (Test-Path -LiteralPath $ic) {
        $IconPath = "$ic,0"
        break
    }
}

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$ProgramsDir = [Environment]::GetFolderPath("Programs")
$StartFolder = Join-Path $ProgramsDir $DisplayName
$DesktopLnk = Join-Path $DesktopDir "$DisplayName.lnk"
$UninstallRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$RegKeyName"
$RunRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"

function New-AppShortcut([string]$LnkPath, [string]$Target, [string]$Arguments, [string]$WorkDir, [string]$IconLoc, [string]$Description) {
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($LnkPath)
    $sc.TargetPath = $Target
    if (-not [string]::IsNullOrEmpty($Arguments)) { $sc.Arguments = $Arguments }
    $sc.WorkingDirectory = $WorkDir
    $sc.IconLocation = $IconLoc
    $sc.Description = $Description
    $sc.Save()
}

function Remove-ThisEditionIntegration {
    Write-Host "[Go bo] Dang xoa shortcut va dang ky cua $DisplayName..." -ForegroundColor Yellow
    if (Test-Path -LiteralPath $DesktopLnk) {
        Remove-Item -LiteralPath $DesktopLnk -Force -ErrorAction SilentlyContinue
        Write-Host "  - Da xoa: $DesktopLnk" -ForegroundColor Green
    }
    if (Test-Path -LiteralPath $StartFolder) {
        Remove-Item -LiteralPath $StartFolder -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  - Da xoa thu muc Start Menu: $StartFolder" -ForegroundColor Green
    }
    if (Test-Path -LiteralPath $UninstallRegPath) {
        Remove-Item -LiteralPath $UninstallRegPath -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  - Da xoa muc trong Windows Installed Apps ($RegKeyName)" -ForegroundColor Green
    }
    $curRun = (Get-ItemProperty -Path $RunRegPath -Name $RunValName -ErrorAction SilentlyContinue).$RunValName
    if ($curRun -and $curRun.ToLower().Contains($InstallDir.ToLower())) {
        Remove-ItemProperty -Path $RunRegPath -Name $RunValName -Force -ErrorAction SilentlyContinue
        Write-Host "  - Da tat khoi dong cung Windows ($RunValName)" -ForegroundColor Green
    }
}

# Neu goi tu dong (khong interactive) ma chua chon flag cu the -> bat mac dinh Desktop + StartMenu + RegisterApp
$hasExplicitFlag = $CreateDesktop -or $CreateStartMenu -or $RegisterApp -or $AutoStart -or $RemoveOnly

if (-not $Quiet -and -not $hasExplicitFlag) {
    Write-Host ""
    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host "   CAI DAT SHORTCUT & TICH HOP WINDOWS - $DisplayName" -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host "Thu muc ung dung : $InstallDir"
    Write-Host "Phien ban        : $Edition (v$Version)"
    Write-Host ""
    Write-Host "Chon tac vu:" -ForegroundColor Yellow
    Write-Host "  [1] Tao Shortcut Desktop + Start Menu + Dang ky Windows Apps (Khuyen nghi)"
    Write-Host "  [2] Nhu [1] + Bat khoi dong ngam cung Windows (--minimized)"
    Write-Host "  [3] Chi tao Shortcut Desktop + Start Menu"
    Write-Host "  [4] Xoa Shortcut & huy dang ky Windows cua phien ban nay"
    Write-Host "  [0] Thoat"
    Write-Host ""
    $choice = (Read-Host "Nhap lua chon (0-4)").Trim()
    switch ($choice) {
        "1" { $CreateDesktop = $true; $CreateStartMenu = $true; $RegisterApp = $true }
        "2" { $CreateDesktop = $true; $CreateStartMenu = $true; $RegisterApp = $true; $AutoStart = $true }
        "3" { $CreateDesktop = $true; $CreateStartMenu = $true }
        "4" { $RemoveOnly = $true }
        default {
            Write-Host "Da huy." -ForegroundColor Gray
            exit 0
        }
    }
} elseif ($Quiet -and -not $hasExplicitFlag) {
    $CreateDesktop = $true
    $CreateStartMenu = $true
    $RegisterApp = $true
}

if ($RemoveOnly) {
    Remove-ThisEditionIntegration
    Write-Host "Hoan tat." -ForegroundColor Green
    if (-not $Quiet) { Read-Host "Bam Enter de dong" }
    exit 0
}

Write-Host ""
Write-Host "Dang cai dat shortcut cho $DisplayName..." -ForegroundColor Cyan

if ($CreateDesktop) {
    New-AppShortcut -LnkPath $DesktopLnk -Target $ExePath -Arguments "" -WorkDir $InstallDir -IconLoc $IconPath -Description $Desc
    Write-Host "  [OK] Desktop    : $DesktopLnk" -ForegroundColor Green
}

if ($CreateStartMenu) {
    New-Item -ItemType Directory -Force -Path $StartFolder | Out-Null
    $smMain = Join-Path $StartFolder "$DisplayName.lnk"
    $smMini = Join-Path $StartFolder "$DisplayName (Chay ngam).lnk"
    New-AppShortcut -LnkPath $smMain -Target $ExePath -Arguments "" -WorkDir $InstallDir -IconLoc $IconPath -Description $Desc
    New-AppShortcut -LnkPath $smMini -Target $ExePath -Arguments "--minimized" -WorkDir $InstallDir -IconLoc $IconPath -Description "$Desc (Chay ngam o khay he thong)"

    $uninstBat = Join-Path $InstallDir "Uninstall_OmniHub.bat"
    if (Test-Path -LiteralPath $uninstBat) {
        $smUninst = Join-Path $StartFolder "Go cai dat $DisplayName.lnk"
        New-AppShortcut -LnkPath $smUninst -Target $uninstBat -Arguments "" -WorkDir $InstallDir -IconLoc "shell32.dll,31" -Description "Go cai dat sach $DisplayName"
    }
    Write-Host "  [OK] Start Menu : $StartFolder" -ForegroundColor Green
}

if ($RegisterApp) {
    $sizeBytes = (Get-ChildItem -LiteralPath $InstallDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
    if ($null -eq $sizeBytes) { $sizeBytes = 0 }
    $sizeKb = [int][math]::Max(1, [math]::Round($sizeBytes / 1024))
    $uninstPs1 = Join-Path $InstallDir "uninstall.ps1"
    $uninstCmd = if (Test-Path -LiteralPath $uninstPs1) {
        "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$uninstPs1`""
    } else {
        "`"$(Join-Path $InstallDir 'Uninstall_OmniHub.bat')`""
    }

    New-Item -Path $UninstallRegPath -Force | Out-Null
    Set-ItemProperty -Path $UninstallRegPath -Name "DisplayName" -Value $DisplayName
    Set-ItemProperty -Path $UninstallRegPath -Name "DisplayVersion" -Value $Version
    Set-ItemProperty -Path $UninstallRegPath -Name "Publisher" -Value "OmniHub"
    Set-ItemProperty -Path $UninstallRegPath -Name "DisplayIcon" -Value $IconPath
    Set-ItemProperty -Path $UninstallRegPath -Name "InstallLocation" -Value $InstallDir
    Set-ItemProperty -Path $UninstallRegPath -Name "UninstallString" -Value $uninstCmd
    Set-ItemProperty -Path $UninstallRegPath -Name "EstimatedSize" -Type DWord -Value $sizeKb
    Set-ItemProperty -Path $UninstallRegPath -Name "NoModify" -Type DWord -Value 1
    Set-ItemProperty -Path $UninstallRegPath -Name "NoRepair" -Type DWord -Value 1
    Write-Host "  [OK] Windows Apps Registry: HKCU\...\Uninstall\$RegKeyName ($sizeKb KB)" -ForegroundColor Green
}

if ($AutoStart) {
    if (-not (Test-Path $RunRegPath)) { New-Item -Path $RunRegPath -Force | Out-Null }
    Set-ItemProperty -Path $RunRegPath -Name $RunValName -Value "`"$ExePath`" --minimized"
    Write-Host "  [OK] AutoStart  : HKCU\...\Run\$RunValName" -ForegroundColor Green
}

# Cap nhat icon cho shortcut da ghim tren Taskbar (neu co) & lam moi icon cache Windows
$TaskbarPinDir = Join-Path $env:APPDATA "Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar"
if (Test-Path -LiteralPath $TaskbarPinDir) {
    $wsPin = New-Object -ComObject WScript.Shell
    Get-ChildItem -LiteralPath $TaskbarPinDir -Filter "*.lnk" -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            $sc = $wsPin.CreateShortcut($_.FullName)
            if ($sc.TargetPath -and ($sc.TargetPath.ToLowerInvariant() -eq $ExePath.ToLowerInvariant())) {
                $sc.IconLocation = $IconPath
                $sc.WorkingDirectory = $InstallDir
                $sc.Save()
                Write-Host "  [OK] Cap nhat logo Taskbar pin: $($_.Name)" -ForegroundColor Green
            }
        } catch {}
    }
}
$ie4u = Join-Path $env:SystemRoot "System32\ie4uinit.exe"
if (Test-Path -LiteralPath $ie4u) {
    Start-Process -FilePath $ie4u -ArgumentList "-show" -WindowStyle Hidden -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "HOAN TAT TICH HOP WINDOWS CHO $DisplayName!" -ForegroundColor Green
if (-not $Quiet) {
    Read-Host "Bam Enter de dong"
}
exit 0

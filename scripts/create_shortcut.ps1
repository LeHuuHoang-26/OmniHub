$root = Split-Path -Parent $PSScriptRoot
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "OmniHub.lnk"
$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = Join-Path $root ".venv\Scripts\pythonw.exe"
$sc.Arguments = "`"$(Join-Path $root 'omnihub.py')`""
$sc.WorkingDirectory = $root
$sc.IconLocation = Join-Path $root "assets\omnihub.ico"
$sc.Description = "OmniHub — Telegram, Facebook, LumiScan & Video Extension"
$sc.Save()
Write-Output "Created shortcut: $lnkPath"

# DriveSift installer for Windows. Run this in PowerShell:
#
#   irm https://raw.githubusercontent.com/unknownleaves/drivesift/main/install.ps1 | iex
#
# Installs the latest DriveSift.exe to %LOCALAPPDATA%\Programs\DriveSift (no admin needed),
# adds Start menu + Desktop shortcuts and an entry in Settings > Apps for uninstalling.
# The download is only installed if its SHA-256 checksum matches the one published with the release.
# Running it again updates or repairs an existing install.

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # much faster downloads in Windows PowerShell 5.1
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $repo    = 'unknownleaves/drivesift'
    $dir     = Join-Path $env:LOCALAPPDATA 'Programs\DriveSift'
    $exe     = Join-Path $dir 'DriveSift.exe'
    $regKey  = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\DriveSift'
    $headers = @{ 'User-Agent' = 'DriveSift-Installer' }
    $tmp     = $null

    try {
        Write-Host ''
        Write-Host '  DriveSift installer' -ForegroundColor Cyan
        Write-Host '  -------------------'

        # --- find the latest release -------------------------------------------
        $rel   = Invoke-RestMethod "https://api.github.com/repos/$repo/releases/latest" -Headers $headers -UseBasicParsing
        $asset = $rel.assets | Where-Object { $_.name -eq 'DriveSift.exe' }
        $sums  = $rel.assets | Where-Object { $_.name -eq 'SHA256SUMS.txt' }
        if (-not $asset) { throw 'The latest release has no DriveSift.exe.' }
        if (-not $sums)  { throw 'The latest release has no SHA256SUMS.txt, so the download cannot be checked.' }
        $version = $rel.tag_name.TrimStart('v', 'V')

        # --- download + verify (required) -----------------------------------------
        Write-Host "  Downloading DriveSift $version..."
        $tmp = Join-Path $env:TEMP "DriveSift-$version-$([guid]::NewGuid().ToString('N')).exe"
        Invoke-WebRequest $asset.browser_download_url -OutFile $tmp -Headers $headers -UseBasicParsing

        Write-Host '  Checking the download...'
        $sumsText = (Invoke-WebRequest $sums.browser_download_url -Headers $headers -UseBasicParsing).Content
        if ($sumsText -is [byte[]]) { $sumsText = [Text.Encoding]::UTF8.GetString($sumsText) }
        $line = ($sumsText -split "`r?`n") | Where-Object { $_ -match '^\s*([0-9a-fA-F]{64})\s+\*?DriveSift\.exe\s*$' } | Select-Object -First 1
        $actual = (Get-FileHash $tmp -Algorithm SHA256).Hash
        if (-not $line -or ($line.Trim() -split '\s+')[0] -ne $actual) {
            throw 'The download failed its checksum check, so it was not installed. Please try again.'
        }

        # --- install ---------------------------------------------------------------
        New-Item -ItemType Directory -Force $dir | Out-Null
        Get-Process DriveSift -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -eq $exe } | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 800
        Move-Item $tmp $exe -Force
        $tmp = $null
        Unblock-File $exe -ErrorAction SilentlyContinue

        # --- shortcuts ---------------------------------------------------------------
        $ws = New-Object -ComObject WScript.Shell
        foreach ($folder in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
            $lnk = $ws.CreateShortcut((Join-Path $folder 'DriveSift.lnk'))
            $lnk.TargetPath = $exe
            $lnk.WorkingDirectory = $dir
            $lnk.IconLocation = "$exe,0"
            $lnk.Description = 'DriveSift - find and clean up large files'
            $lnk.Save()
        }

        # --- uninstaller + Settings > Apps entry ----------------------------------------
        # Removes DriveSift, its shortcuts and its settings/logs. Leaves FFmpeg alone,
        # because VidShrink shares that copy (%LOCALAPPDATA%\VidShrink\bin).
        $uninstall = Join-Path $dir 'uninstall.ps1'
        @'
$ErrorActionPreference = 'SilentlyContinue'
$dir = Join-Path $env:LOCALAPPDATA 'Programs\DriveSift'
Get-Process DriveSift | Where-Object { $_.Path -like "$dir\*" } | Stop-Process -Force
Start-Sleep -Milliseconds 800
Remove-Item (Join-Path ([Environment]::GetFolderPath('Programs')) 'DriveSift.lnk') -Force
Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) 'DriveSift.lnk') -Force
Remove-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\DriveSift' -Recurse -Force
Remove-Item (Join-Path $env:LOCALAPPDATA 'DriveSift') -Recurse -Force   # settings, last scan, logs
Remove-Item $dir -Recurse -Force
'@ | Set-Content -Path $uninstall -Encoding UTF8

        New-Item -Path $regKey -Force | Out-Null
        $props = @{
            DisplayName     = 'DriveSift'
            DisplayVersion  = $version
            DisplayIcon     = "$exe,0"
            Publisher       = 'unknownleaves'
            InstallLocation = $dir
            URLInfoAbout    = "https://github.com/$repo"
            UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$uninstall`""
        }
        foreach ($k in $props.Keys) { Set-ItemProperty -Path $regKey -Name $k -Value $props[$k] }
        Set-ItemProperty -Path $regKey -Name NoModify -Value 1 -Type DWord
        Set-ItemProperty -Path $regKey -Name NoRepair -Value 1 -Type DWord

        Write-Host "  Installed DriveSift $version to $dir" -ForegroundColor Green
        Write-Host '  Shortcuts added to the Start menu and Desktop.'
        Write-Host '  To uninstall: Settings > Apps > Installed apps > DriveSift > Uninstall.'
        Write-Host ''
        if (-not $env:DRIVESIFT_NO_LAUNCH) {
            Write-Host '  Launching...'
            Start-Process $exe
        }
    }
    catch {
        Write-Host ''
        Write-Host "  Installation failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "  You can also download DriveSift.exe from https://github.com/$repo/releases/latest"
        Write-Host ''
    }
    finally {
        if ($tmp -and (Test-Path $tmp)) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
    }
}

param(
    [Parameter(Mandatory=$true)][string]$InstallDirectory,
    [ValidateSet('Validate','Recover','Stage','Commit','Rollback','Remove')][string]$Action = 'Remove',
    [string]$NewManifest,
    [switch]$IncludeUninstaller
)
$ErrorActionPreference = 'Stop'
$script:uninstallerNames = @('Uninstall.exe', 'UninstallSpeakingAudioMaker.exe')
$script:currentUninstaller = 'UninstallSpeakingAudioMaker.exe'

function Assert-InstallRoot {
    # Custom locations must still be a specific local folder. Never treat a
    # drive, system directory, profile root or the app's data tree as a payload.
    if ($InstallDirectory -notmatch '^[A-Za-z]:[\\/]' -or $InstallDirectory.Contains('"')) { throw 'Choose a local absolute installation folder' }
    $script:resolved = [IO.Path]::GetFullPath($InstallDirectory).TrimEnd('\')
    if ($script:resolved -match '^[A-Za-z]:$') { throw 'The drive root is not an installation folder' }
    $data = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'SpeakingAudioMaker')).TrimEnd('\')
    if ($script:resolved.Equals($data,[StringComparison]::OrdinalIgnoreCase) -or
        $script:resolved.StartsWith($data + '\',[StringComparison]::OrdinalIgnoreCase) -or
        $data.StartsWith($script:resolved + '\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Installation must be separate from user data' }
    $system = @($env:WINDIR, $env:ProgramData, $env:ProgramFiles, ${env:ProgramFiles(x86)})
    foreach ($path in $system) {
        if (-not $path) { continue }
        $protected = [IO.Path]::GetFullPath($path).TrimEnd('\')
        if ($script:resolved.Equals($protected,[StringComparison]::OrdinalIgnoreCase) -or
            $script:resolved.StartsWith($protected + '\',[StringComparison]::OrdinalIgnoreCase)) { throw 'System or administrator-only folders cannot be an installation target' }
    }
    $roots = @($env:USERPROFILE, $env:APPDATA, $env:LOCALAPPDATA, (Join-Path $env:LOCALAPPDATA 'Programs'))
    foreach ($name in @('Desktop','MyDocuments','MyPictures','MyMusic','MyVideos')) {
        $roots += [Environment]::GetFolderPath($name)
    }
    if ($env:USERPROFILE) { $roots += Join-Path $env:USERPROFILE 'Downloads' }
    foreach ($path in $roots) {
        if ($path -and $script:resolved.Equals([IO.Path]::GetFullPath($path).TrimEnd('\'),[StringComparison]::OrdinalIgnoreCase)) { throw 'Choose a separate application subfolder' }
    }
    $ancestor = $script:resolved
    while ($ancestor) {
        if ((Test-Path -LiteralPath $ancestor) -and ((Get-Item -LiteralPath $ancestor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Installation path contains an external link' }
        $ancestor = [IO.Path]::GetDirectoryName($ancestor)
    }
}

function Assert-OwnedPath([string]$relative) {
    if (-not $relative -or [IO.Path]::IsPathRooted($relative) -or @($relative -split '[\\/]') -contains '..') { throw 'Unsafe installation manifest' }
    $target = [IO.Path]::GetFullPath((Join-Path $script:resolved $relative))
    if (-not $target.StartsWith($script:resolved + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Path escapes installation directory' }
    if ($target -eq $script:backup -or $target.StartsWith($script:backup + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Manifest overlaps recovery directory' }
    $ancestor = $target
    while ($ancestor -and $ancestor.Length -ge $script:resolved.Length) {
        if ((Test-Path -LiteralPath $ancestor) -and ((Get-Item -LiteralPath $ancestor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Installation contains an external link' }
        $ancestor = [IO.Path]::GetDirectoryName($ancestor)
    }
    return $target
}
function Read-Manifest([string]$path) {
    $value = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($value.product -ne 'SpeakingAudioMaker' -or $value.schema -ne 1 -or $null -eq $value.files) { throw 'Invalid installation manifest' }
    foreach ($relative in @($value.files)) { [void](Assert-OwnedPath ([string]$relative)) }
    return $value
}
function Assert-Unlocked([string[]]$relativePaths) {
    # Finish the entire pass before moving the first file.
    foreach ($relative in $relativePaths) {
        $target = Assert-OwnedPath $relative
        if (Test-Path -LiteralPath $target -PathType Leaf) {
            $handle = [IO.File]::Open($target,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
            $handle.Dispose()
        }
    }
}
function Write-State($state) {
    $state | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $script:backup 'state.json') -Encoding UTF8
}
function Get-ContentHash([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)) }
    finally { $stream.Dispose(); $sha.Dispose() }
}
function Assert-BackupTree {
    if ((Get-Item -LiteralPath $script:backup -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Recovery directory is an external link' }
    foreach ($entry in Get-ChildItem -LiteralPath $script:backup -Recurse -Force) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Recovery contains an external link' }
    }
}
function Assert-BackupUnlocked {
    Assert-BackupTree
    foreach ($entry in Get-ChildItem -LiteralPath $script:backup -Recurse -File -Force) {
        $handle = [IO.File]::Open($entry.FullName,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::None)
        $handle.Dispose()
    }
}
function Clear-Backup {
    Assert-BackupUnlocked
    # Keep state until the last file, so an interrupted cleanup remains readable.
    $statePath = Join-Path $script:backup 'state.json'
    foreach ($entry in Get-ChildItem -LiteralPath $script:backup -Recurse -File -Force) {
        if ($entry.FullName -ne $statePath) { Remove-Item -LiteralPath $entry.FullName -Force }
    }
    foreach ($entry in Get-ChildItem -LiteralPath $script:backup -Recurse -Directory -Force | Sort-Object { $_.FullName.Length } -Descending) {
        Remove-Item -LiteralPath $entry.FullName
    }
    Remove-Item -LiteralPath $statePath -Force
    Remove-Item -LiteralPath $script:backup
}
function Restore-Backup {
    if (-not (Test-Path -LiteralPath $script:backup)) { return }
    Assert-BackupTree
    $state = Get-Content -LiteralPath (Join-Path $script:backup 'state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.schema -ne 1 -or $state.product -ne 'SpeakingAudioMaker') { throw 'Invalid recovery state' }
    if ($state.phase -eq 'restored') { Clear-Backup; return }
    if ($state.phase -notin @('staging','staged')) { throw 'Installation already committed; current files retained' }
    foreach ($relative in @($state.old) + @($state.new)) { [void](Assert-OwnedPath ([string]$relative)) }
    Assert-BackupUnlocked
    if ($state.phase -eq 'staged') {
        Assert-Unlocked @($state.new)
        foreach ($relative in @($state.new)) {
            $target = Assert-OwnedPath ([string]$relative)
            if (Test-Path -LiteralPath $target -PathType Leaf) { Remove-Item -LiteralPath $target -Force }
        }
    }
    foreach ($relative in @($state.old)) {
        $target = Assert-OwnedPath ([string]$relative)
        $saved = Join-Path (Join-Path $script:backup 'files') $relative
        if (Test-Path -LiteralPath $saved -PathType Leaf) {
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
            Copy-Item -LiteralPath $saved -Destination $target -Force
            if ((Get-ContentHash $saved) -ne (Get-ContentHash $target)) { throw 'Restored file verification failed; backup retained' }
        }
    }
    $state.phase = 'restored'
    Write-State $state
    Clear-Backup
}
function Recover-PreviousUpdate {
    if (Test-Path -LiteralPath $script:backup) {
        Assert-BackupTree
        if ((Get-ChildItem -LiteralPath $script:backup -Force | Measure-Object).Count -eq 0) {
            Remove-Item -LiteralPath $script:backup
        } else {
            $previous = Get-Content -LiteralPath (Join-Path $script:backup 'state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($previous.schema -ne 1 -or $previous.product -ne 'SpeakingAudioMaker') { throw 'Invalid previous recovery state' }
            if ($previous.phase -in @('staging','staged')) { Restore-Backup }
            elseif ($previous.phase -in @('committed','restored')) { Clear-Backup }
            else { throw 'Unrecognized previous recovery phase; files retained' }
        }
    }
}
function Stage-Backup {
    Recover-PreviousUpdate
    Validate-Destination
    $old = @()
    if (Test-Path -LiteralPath $script:manifestPath) {
        $manifest = Read-Manifest $script:manifestPath
        $old = @($manifest.files) + @('install-files.json')
        # Both fixed names are application-owned. Preserve either during a
        # legacy upgrade/rollback; a new payload creates only the current name.
        foreach ($name in $script:uninstallerNames) {
            if (Test-Path -LiteralPath (Assert-OwnedPath $name) -PathType Leaf) { $old += $name }
        }
    } elseif ((Test-Path -LiteralPath $script:resolved) -and -not $NewManifest -and (Get-ChildItem -LiteralPath $script:resolved -Force | Measure-Object).Count -gt 0) {
        throw 'Unknown existing files; refusing to remove them'
    }
    $new = @()
    if ($NewManifest) {
        $next = Read-Manifest $NewManifest
        $new = @($next.files) + @('install-files.json')
        if ($IncludeUninstaller) { $new += $script:currentUninstaller }
        foreach ($relative in $new) {
            $target = Assert-OwnedPath ([string]$relative)
            if ((Test-Path -LiteralPath $target) -and $old -notcontains $relative) { throw 'New payload conflicts with an unowned existing file' }
        }
    }
    $old = @($old | Select-Object -Unique); $new = @($new | Select-Object -Unique)
    Assert-Unlocked $old
    [void][IO.Directory]::CreateDirectory((Join-Path $script:backup 'files'))
    $state = @{schema=1;product='SpeakingAudioMaker';phase='staging';old=$old;new=$new;new_manifest_required=[bool]$NewManifest}
    Write-State $state
    try {
        foreach ($relative in $old) {
            $target = Assert-OwnedPath ([string]$relative)
            if (Test-Path -LiteralPath $target -PathType Leaf) {
                $saved = Join-Path (Join-Path $script:backup 'files') $relative
                [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($saved))
                Move-Item -LiteralPath $target -Destination $saved
            }
        }
        $state.phase = 'staged'
        Write-State $state
    } catch {
        Restore-Backup
        throw
    }
}
function Validate-Destination {
    # A previous interrupted update may have moved the install manifest into
    # recovery. Validate that marker without restoring or deleting anything;
    # Stage will recover it before performing the normal ownership checks.
    if (Test-Path -LiteralPath $script:backup) {
        Assert-BackupTree
        $statePath = Join-Path $script:backup 'state.json'
        if (Test-Path -LiteralPath $statePath -PathType Leaf) {
            $pending = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($pending.schema -ne 1 -or $pending.product -ne 'SpeakingAudioMaker' -or
                $pending.phase -notin @('staging','staged','committed','restored')) { throw 'Invalid recovery state' }
            foreach ($relative in @($pending.old) + @($pending.new)) { [void](Assert-OwnedPath ([string]$relative)) }
            if ($NewManifest) { [void](Read-Manifest $NewManifest) }
            return
        }
    }
    $owned = @()
    if (Test-Path -LiteralPath $script:manifestPath) {
        $manifest = Read-Manifest $script:manifestPath
        $owned = @($manifest.files) + @('install-files.json') + $script:uninstallerNames
    } elseif ((Test-Path -LiteralPath $script:resolved) -and
              (Get-ChildItem -LiteralPath $script:resolved -Force | Measure-Object).Count -gt 0) {
        throw 'Choose an empty folder; existing unrelated files must not be an installation target'
    }
    if ($NewManifest) {
        $next = Read-Manifest $NewManifest
        foreach ($relative in (@($next.files) + @('install-files.json', $script:currentUninstaller))) {
            $target = Assert-OwnedPath ([string]$relative)
            if ((Test-Path -LiteralPath $target) -and $owned -notcontains $relative) { throw 'New payload conflicts with an unowned existing file' }
        }
    }
}
function Commit-Backup {
    if (-not (Test-Path -LiteralPath $script:backup)) { return }
    Assert-BackupTree
    $state = Get-Content -LiteralPath (Join-Path $script:backup 'state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.schema -ne 1 -or $state.product -ne 'SpeakingAudioMaker' -or $state.phase -ne 'staged') { throw 'Incomplete recovery state' }
    if ($state.new_manifest_required) {
        [void](Read-Manifest $script:manifestPath)
        foreach ($relative in @($state.new)) {
            if (-not (Test-Path -LiteralPath (Assert-OwnedPath ([string]$relative)) -PathType Leaf)) { throw 'New installation is incomplete; old files remain recoverable' }
        }
    }
    $state.phase = 'committed'
    Write-State $state
    try { Clear-Backup } catch {
        Write-Output 'New installation committed; temporary recovery files remain for later cleanup'
        return
    }
    # Remove only empty directories formerly containing owned files.
    foreach ($relative in @($state.old)) {
        $directory = [IO.Path]::GetDirectoryName((Assert-OwnedPath ([string]$relative)))
        while ($directory -and $directory.Length -gt $script:resolved.Length) {
            if ((Test-Path -LiteralPath $directory -PathType Container) -and (Get-ChildItem -LiteralPath $directory -Force | Measure-Object).Count -eq 0) { Remove-Item -LiteralPath $directory -ErrorAction SilentlyContinue }
            $directory = [IO.Path]::GetDirectoryName($directory)
        }
    }
}
try {
    Assert-InstallRoot
    $script:backup = Join-Path $script:resolved '.sam-update-backup'
    $script:manifestPath = Join-Path $script:resolved 'install-files.json'
    [void](Assert-OwnedPath 'install-files.json')
    if ($Action -eq 'Validate') { Validate-Destination }
    elseif ($Action -eq 'Recover') { Recover-PreviousUpdate }
    elseif ($Action -eq 'Rollback') { Restore-Backup }
    elseif ($Action -eq 'Commit') { Commit-Backup }
    elseif ($Action -eq 'Stage') { Stage-Backup }
    elseif (Test-Path -LiteralPath $script:resolved) { Stage-Backup; Commit-Backup }
    exit 0
} catch {
    Write-Output ('Owned-file update stopped: ' + $_.Exception.Message)
    exit 23
}


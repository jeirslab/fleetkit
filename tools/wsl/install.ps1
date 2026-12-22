<#
.SYNOPSIS
  Install NixOS-WSL (latest release) on a small sparse disk, enabling WSL 2
  first if needed, and optionally point it at a NixOS configuration from any
  git repository's flake (tools/wsl/bootstrap.sh).

.DESCRIPTION
  Windows side only: WSL itself, the distribution's disk (size, sparse) and its
  install location. Everything inside the instance (default user, /etc/wsl.conf,
  nix settings, garbage collection) is NixOS configuration, applied by
  wsl-bootstrap from fleetkit's flake. See tools/wsl/README.md.

.EXAMPLE
  .\install.ps1 -Repo https://github.com/me/infra.git

.EXAMPLE
  $env:FLEETKIT_GIT_TOKEN = '...'; .\install.ps1 -Repo https://codeberg.org/me/infra -User me -Config wsl

.EXAMPLE
  .\install.ps1 -Repo https://github.com/me/infra.git -DebugLog
  Everything printed, wsl-bootstrap's command trace and nix's build logs into
  %USERPROFILE%\fleetkit-wsl-install-<time>.log (tokens redacted), to read or
  share afterwards. -LogFile <path> picks the file.
#>
[CmdletBinding()]
param(
  # Name of the WSL distribution.
  [string]$Distro = 'NixOS',
  # Where its disk lives (default: %LOCALAPPDATA%\WSL\<Distro>).
  [string]$Location,
  # Maximum size of its disk. Sparse, so it only takes what is used.
  [string]$VhdSize = '40GB',
  # NixOS-WSL release tag, or 'latest'.
  [string]$Release = 'latest',
  # Git URL of the flake to configure the instance from (any forge). Omit to only install.
  [string]$Repo,
  # The instance's default user (default: wsl.defaultUser of the -Repo host).
  [string]$User,
  # Branch or tag of -Repo (default: its HEAD).
  [string]$Ref,
  # nixosConfigurations.<Config> of -Repo (default: its only NixOS-WSL host).
  [string]$Config,
  # nixosModules.<Module> of -Repo, built on NixOS-WSL instead of a host.
  [string]$Module,
  # Flake ref of fleetkit, where wsl-bootstrap and nixosModules.wsl come from.
  [string]$Fleetkit = 'github:jeirslab/fleetkit/unstable',
  # Never offer to reboot.
  [switch]$NoReboot,
  # Debug log: system details, every command and its output, wsl-bootstrap --debug (bash trace,
  # nix -L --show-trace), into -LogFile. Tokens are redacted.
  [switch]$DebugLog,
  # The debug log's file (default: %USERPROFILE%\fleetkit-wsl-install-<time>.log). Implies -DebugLog.
  [string]$LogFile
)

$script:Bound = $PSBoundParameters
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:WSL_UTF8 = '1'   # wsl.exe prints UTF-8 instead of UTF-16

# --- debug log (-DebugLog, -LogFile) ----------------------------------------------
# A file of its own rather than Start-Transcript: Windows PowerShell leaves native programs'
# output (wsl.exe, and so everything inside the instance) out of a transcript.
$script:LogPath = $null
$script:LogWriter = $null

function Protect-Secret([string]$s) {
  if ($env:FLEETKIT_GIT_TOKEN) { $s = $s.Replace($env:FLEETKIT_GIT_TOKEN, '<redacted>') }
  $s = $s -replace '(gh[pousr]_|github_pat_)[A-Za-z0-9_]+', '$1<redacted>'
  $s -replace '(://)[^/@\s:]+:[^/@\s]+@', '$1<redacted>@'
}

function Open-Log {
  if (-not $script:LogPath -or $script:LogWriter) { return }
  $fs = New-Object IO.FileStream($script:LogPath, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
  $script:LogWriter = New-Object IO.StreamWriter($fs, (New-Object Text.UTF8Encoding $false))
  $script:LogWriter.AutoFlush = $true
}

function Close-Log {
  if ($script:LogWriter) { $script:LogWriter.Dispose(); $script:LogWriter = $null }
}

function Write-Log([string]$m) {
  if ($script:LogWriter) { $script:LogWriter.WriteLine(('[{0:HH:mm:ss}] {1}' -f (Get-Date), (Protect-Secret $m))) }
}

# A native program; with the log open, its output (stdout and stderr) is shown and logged
# line by line, with its exit code. $LASTEXITCODE is the program's either way.
function Invoke-Native([string]$Exe, [string[]]$ArgList) {
  if (-not $script:LogWriter) { & $Exe @ArgList; return }
  Write-Log ('exec: ' + $Exe + ' ' + ($ArgList -join ' '))
  $eap = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'   # stderr lines are output here, not errors
  try {
    & $Exe @ArgList 2>&1 | ForEach-Object {
      $line = if ($_ -is [Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
      $line = Protect-Secret $line
      Write-Host $line
      $script:LogWriter.WriteLine($line)
    }
  } finally { $ErrorActionPreference = $eap }
  $code = $LASTEXITCODE
  Write-Log "exit code $code"
  $global:LASTEXITCODE = $code
}

function Exit-Script([int]$Code) {
  Write-Log "install.ps1 exits with $Code"
  if ($script:LogPath) { Write-Host "log: $($script:LogPath)" -ForegroundColor Yellow }
  Close-Log
  exit $Code
}

function Write-Step([string]$m) {
  Write-Host "==> $m" -ForegroundColor Cyan
  Write-Log "==> $m"
}

function Test-Admin {
  $id = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
  $id.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# This script again, with the same arguments (for elevation and RunOnce).
function Get-SelfCommand {
  $args_ = foreach ($k in $script:Bound.Keys) {
    $v = $script:Bound[$k]
    if ($v -is [switch]) { if ($v) { "-$k" } } else { "-$k '" + ($v -replace "'", "''") + "'" }
  }
  "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" " + ($args_ -join ' ')
}

function Get-WslVersion {
  try {
    $out = & wsl.exe --version 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $line = $out | Where-Object { $_ -match 'WSL[^:]*:\s*([0-9.]+)' } | Select-Object -First 1
    if ($line -match ':\s*([0-9]+(\.[0-9]+){1,3})') { return [version]$Matches[1] }
  } catch { }
  $null
}

# git credential <action>, fed from a file: piping from Windows PowerShell prepends a BOM
# (when $OutputEncoding is UTF-8) and git then reads no "protocol" line.
function Invoke-GitCredential([string]$Git, [string]$Action, [string]$Text) {
  $f = New-TemporaryFile
  try {
    [IO.File]::WriteAllText($f, ($Text -replace "`r", ''), (New-Object Text.UTF8Encoding $false))
    & cmd.exe /d /c "`"$Git`" -c credential.helper=manager credential $Action < `"$f`""
  } finally { Remove-Item $f -Force }
}

# sh single-quoting, so no double quote reaches wsl.exe's command line.
function ConvertTo-ShArg([string]$s) { "'" + ($s -replace "'", "'\''") + "'" }

function Invoke-Root([string]$Script) {
  Invoke-Native wsl.exe @('-d', $Distro, '-u', 'root', '--exec', '/bin/sh', '-lc', $Script)
  if ($LASTEXITCODE -ne 0) { throw "failed in $Distro (exit $LASTEXITCODE): $Script" }
}

if (-not $Location) { $Location = Join-Path $env:LOCALAPPDATA "WSL\$Distro" }
if ($Config -and $Module) { throw '-Config and -Module are exclusive' }

if ($DebugLog -or $LogFile) {
  if (-not $LogFile) { $LogFile = Join-Path $env:USERPROFILE ('fleetkit-wsl-install-{0:yyyyMMdd-HHmmss}.log' -f (Get-Date)) }
  $script:LogPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogFile)
  # An elevated or resumed run of this script writes to the same file.
  $script:Bound['LogFile'] = $script:LogPath
  Open-Log
  # wsl.exe prints UTF-8 (WSL_UTF8); read it as such.
  try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch { }
  Write-Step "debug log: $($script:LogPath)"
  Write-Log "install.ps1 $PSCommandPath"
  Write-Log ('parameters: ' + (($script:Bound.GetEnumerator() | ForEach-Object { "-$($_.Key) $($_.Value)" }) -join ' '))
  try {
    $os = Get-CimInstance Win32_OperatingSystem
    Write-Log "Windows: $($os.Caption) $($os.Version) build $($os.BuildNumber), $($env:PROCESSOR_ARCHITECTURE), RAM $([math]::Round($os.TotalVisibleMemorySize / 1MB)) GB"
  } catch { Write-Log "Windows: $([Environment]::OSVersion.VersionString) (no CIM: $_)" }
  Write-Log "PowerShell $($PSVersionTable.PSVersion) $($PSVersionTable.PSEdition), admin: $(Test-Admin)"
  try {
    $drive = Get-PSDrive -Name $Location.Substring(0, 1) -ErrorAction Stop
    Write-Log "disk location $Location; $([math]::Round($drive.Free / 1GB)) GB free on $($drive.Name):"
  } catch { Write-Log "disk location $Location" }
  $wslconfig = Join-Path $env:USERPROFILE '.wslconfig'
  if (Test-Path $wslconfig) { Write-Log (".wslconfig:`n" + (Get-Content -Raw $wslconfig)) } else { Write-Log 'no .wslconfig' }
  if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
    foreach ($a in '--version', '--status', '--list --verbose') {
      Invoke-Native wsl.exe ($a -split ' ')
    }
  } else { Write-Log 'no wsl.exe' }
}

# An error that stops the script: into the log with where it happened, then stop.
trap {
  Write-Log "ERROR: $_"
  Write-Log $_.ScriptStackTrace
  if ($script:LogPath) { Write-Host "log: $($script:LogPath)" -ForegroundColor Yellow }
  Close-Log
  break
}

# --- WSL 2 ------------------------------------------------------------------

$ver = Get-WslVersion
if (-not $ver) {
  Write-Step 'WSL is not installed (or is the old inbox version); installing it'
  if (-not (Test-Admin)) {
    Write-Step 'elevating'
    Close-Log   # the elevated run appends to the same file
    $p = Start-Process powershell.exe -Verb RunAs -ArgumentList (Get-SelfCommand) -Wait -PassThru
    Open-Log
    Exit-Script $p.ExitCode
  }
  Invoke-Native wsl.exe @('--install', '--no-distribution')
  if ($LASTEXITCODE -ne 0) { throw "wsl --install --no-distribution failed ($LASTEXITCODE)" }

  $pending = @('Microsoft-Windows-Subsystem-Linux', 'VirtualMachinePlatform') | ForEach-Object {
    Get-WindowsOptionalFeature -Online -FeatureName $_ -ErrorAction SilentlyContinue
  } | Where-Object { $_.RestartNeeded -or $_.State -eq 'EnablePending' }
  $ver = Get-WslVersion
  if ($pending -or -not $ver) {
    Write-Host 'Windows must restart to finish enabling WSL 2.' -ForegroundColor Yellow
    if (-not $NoReboot) {
      $answer = Read-Host 'Reboot now and continue afterwards? [y/N]'
      if ($answer -match '^(y|yes)$') {
        # Resume once, at the next sign-in.
        Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'fleetkit-wsl-install' `
          -Value ("powershell.exe " + (Get-SelfCommand))
        Write-Log 'rebooting; the run resumes at the next sign-in'
        Close-Log
        Restart-Computer
        exit 0
      }
    }
    Write-Host 'Restart Windows, then run this script again.'
    Exit-Script 3010
  }
}

if ($ver -lt [version]'2.4.4') {
  Write-Step "WSL $ver is older than 2.4.4 (needed for .wsl files); updating"
  Invoke-Native wsl.exe @('--update')
  if ($LASTEXITCODE -ne 0) { throw 'wsl --update failed' }
  $ver = Get-WslVersion
}
Write-Step "WSL $ver"
Invoke-Native wsl.exe @('--set-default-version', '2') | Out-Null

# --- NixOS-WSL --------------------------------------------------------------

$installed = (& wsl.exe --list --quiet 2>$null) | ForEach-Object { $_.Trim() } | Where-Object { $_ -eq $Distro }
if ($installed) {
  Write-Step "$Distro is already installed; leaving its disk as it is"
} else {
  $api = if ($Release -eq 'latest') { 'latest' } else { "tags/$Release" }
  Write-Log "NixOS-WSL release: $api"
  $rel = Invoke-RestMethod "https://api.github.com/repos/nix-community/NixOS-WSL/releases/$api" -Headers @{ 'User-Agent' = 'fleetkit-wsl' }
  $assetName = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'nixos.aarch64.wsl' } else { 'nixos.wsl' }
  $asset = $rel.assets | Where-Object name -eq $assetName
  $sum = $rel.assets | Where-Object name -eq "$assetName.sha256"
  if (-not $asset) { throw "release $($rel.tag_name) has no $assetName" }
  Write-Log "release $($rel.tag_name): $($asset.browser_download_url)"

  $dl = Join-Path ([IO.Path]::GetTempPath()) "fleetkit-nixos-wsl-$($rel.tag_name)"
  New-Item -ItemType Directory -Force $dl | Out-Null
  $file = Join-Path $dl $assetName
  Write-Step "downloading NixOS-WSL $($rel.tag_name) ($([math]::Round($asset.size / 1MB)) MB)"
  Invoke-WebRequest $asset.browser_download_url -OutFile $file -UseBasicParsing
  if ($sum) {
    # Served as application/octet-stream: read it as a file, not .Content (bytes).
    Invoke-WebRequest $sum.browser_download_url -OutFile "$file.sha256" -UseBasicParsing
    $want = ((Get-Content -Raw "$file.sha256").Trim() -split '\s+')[0].ToLower()
    $got = (Get-FileHash $file -Algorithm SHA256).Hash.ToLower()
    Write-Log "sha256 $got, expected $want"
    if ($want -ne $got) { Remove-Item $file; throw "checksum mismatch for $assetName ($got, expected $want)" }
    Write-Step 'checksum ok'
  }

  New-Item -ItemType Directory -Force $Location | Out-Null
  Write-Step "installing $Distro to $Location (disk at most $VhdSize, sparse)"
  Invoke-Native wsl.exe @('--install', '--from-file', $file, '--name', $Distro, '--location', $Location, '--vhd-size', $VhdSize, '--no-launch')
  if ($LASTEXITCODE -ne 0) {
    Write-Step '--vhd-size refused; installing, then resizing'
    Invoke-Native wsl.exe @('--install', '--from-file', $file, '--name', $Distro, '--location', $Location, '--no-launch')
    if ($LASTEXITCODE -ne 0) { throw "wsl --install --from-file failed ($LASTEXITCODE)" }
    Invoke-Native wsl.exe @('--manage', $Distro, '--resize', $VhdSize)
  }
  # Current WSL refuses sparse VHDs unless forced with --allow-unsafe (a
  # corruption risk); the disk then only grows, up to -VhdSize. Not forced here.
  Invoke-Native wsl.exe @('--manage', $Distro, '--set-sparse', 'true') 2>&1 | Out-Null
  if ($LASTEXITCODE -ne 0) { Write-Step "this WSL keeps the disk non-sparse: it grows up to $VhdSize and is compacted by hand (tools/wsl/README.md)" }
  Remove-Item -Recurse -Force $dl
}

Write-Step 'first start'
Invoke-Root 'nixos-version'

if (-not $Repo) {
  Write-Step "done: wsl -d $Distro"
  Exit-Script 0
}

# --- configuration from the repository ----------------------------------------

$isHttps = $Repo -match '^https?://'
$gcmWsl = $null
if ($isHttps) {
  # Git for Windows brings Git Credential Manager: one sign-in, on any forge
  # (GitHub and GitLab natively, Gitea/Forgejo and others by user name + token).
  $git = Get-Command git.exe -ErrorAction SilentlyContinue
  if (-not $git) {
    Write-Step 'installing Git for Windows (for Git Credential Manager)'
    Invoke-Native winget.exe @('install', '--id', 'Git.Git', '-e', '--source', 'winget', '--silent', '--accept-package-agreements', '--accept-source-agreements')
    if ($LASTEXITCODE -ne 0) { throw 'could not install Git for Windows; install it and run again' }
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    $git = Get-Command git.exe -ErrorAction Stop
  }
  $gitRoot = Split-Path (Split-Path $git.Source)
  $gcm = @((Join-Path $gitRoot 'mingw64\bin\git-credential-manager.exe'),
    (Join-Path $gitRoot 'mingw64\libexec\git-core\git-credential-manager.exe')) | Where-Object { Test-Path $_ } | Select-Object -First 1
  if ($gcm) {
    # The instance's git asks the same manager (credentials shared both ways).
    $gcmWsl = '/mnt/' + $gcm.Substring(0, 1).ToLower() + ($gcm.Substring(2) -replace '\\', '/')
  } else {
    Write-Warning 'Git Credential Manager not found; the instance gets the token for this run only'
    Write-Log 'Git Credential Manager not found'
  }

  if (-not $env:FLEETKIT_GIT_TOKEN) {
    $u = [Uri]$Repo
    Write-Step "asking Git Credential Manager for $($u.Host) (it signs you in if it has nothing yet)"
    $req = "protocol=$($u.Scheme)`nhost=$($u.Host)`npath=$($u.AbsolutePath.TrimStart('/'))`n`n"
    $env:GIT_TERMINAL_PROMPT = '1'
    $cred = Invoke-GitCredential $git.Source fill $req
    $pw = $cred | Where-Object { $_ -like 'password=*' } | Select-Object -First 1
    if (-not $pw) { throw "no credential for $($u.Host)" }
    Write-Log "Git Credential Manager gave a credential for $($u.Host) ($($pw.Length - 9) characters)"
    $env:FLEETKIT_GIT_TOKEN = $pw.Substring(9)
    $un = $cred | Where-Object { $_ -like 'username=*' } | Select-Object -First 1
    if ($un -and -not $env:FLEETKIT_GIT_USER) { $env:FLEETKIT_GIT_USER = $un.Substring(9) }
    # Remember it (GCM stores it once it is used successfully).
    Invoke-GitCredential $git.Source approve (($cred -join "`n") + "`n`n") | Out-Null
  }
}

# The token travels by environment (WSLENV), never on a command line.
$share = @('FLEETKIT_GIT_TOKEN', 'FLEETKIT_GIT_USER') | Where-Object { Test-Path "env:$_" }
if ($share) { $env:WSLENV = (@($env:WSLENV) + ($share | ForEach-Object { "$_/u" }) | Where-Object { $_ }) -join ':' }

$bootArgs = @('--repo', $Repo, '--fleetkit', $Fleetkit)
if ($User) { $bootArgs += '--user', $User }
if ($Ref) { $bootArgs += '--ref', $Ref }
if ($Config) { $bootArgs += '--host', $Config }
if ($Module) { $bootArgs += '--module', $Module }
if ($gcmWsl) { $bootArgs += '--credential-helper', $gcmWsl }
# An https repository's ssh flake inputs on the same forge go over https too, with the same
# credential (no SSH key needed in the instance).
if ($isHttps) { $bootArgs += '--https' }
# The debug log: wsl-bootstrap traces every command and nix prints its build logs.
if ($script:LogPath) { $bootArgs += '--debug' }
$nixRun = if ($script:LogPath) { 'run --print-build-logs ' } else { 'run ' }
$cmd = "nix --extra-experimental-features 'nix-command flakes' " + $nixRun + (ConvertTo-ShArg "$Fleetkit#wsl-bootstrap") + ' -- ' +
  (($bootArgs | ForEach-Object { ConvertTo-ShArg $_ }) -join ' ')

Write-Step "configuring $Distro from $Repo"
Invoke-Root $cmd

# NixOS-WSL's way to change the default user: stop, start once as root, stop.
# (No double quotes: Windows PowerShell mangles them on a native command line;
# wsl-bootstrap checks the user name is [a-z0-9_-].)
Write-Step "restarting $Distro with its new default user"
Invoke-Native wsl.exe @('--terminate', $Distro) | Out-Null
Invoke-Root '. /etc/nixos/wsl-bootstrap.env; id $user >/dev/null && chown -R $user:$(id -gn $user) /home/$user; echo default user: $user'
Invoke-Native wsl.exe @('--terminate', $Distro) | Out-Null

Write-Step "done: wsl -d $Distro   (rebuild inside with: wsl-rebuild)"
Exit-Script 0

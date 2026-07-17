<#
    Virtual Cloud Printer - setup / manager
    =======================================
    Creates Windows virtual printers that convert every print job to a PDF and
    POST it (multipart/form-data: docname + file) to a per-printer HTTPS URL.

    It wires together:
      * mfilemon (or clawmon) print-port monitor   -> captures the job
      * MS Publisher (v3 pscript5) PostScript driver -> emits PostScript
      * Ghostscript                                -> PostScript -> PDF
      * uv-managed Python + upload.py              -> converts & uploads

    Usage (normally launched by the .bat wrappers, which handle elevation):
      powershell -ExecutionPolicy Bypass -File setup.ps1 -Action install
      powershell -ExecutionPolicy Bypass -File setup.ps1 -Action add     -PrinterName "Invoices" -Url "https://.../invoices"
      powershell -ExecutionPolicy Bypass -File setup.ps1 -Action uninstall
      powershell -ExecutionPolicy Bypass -File setup.ps1 -Action status
#>

[CmdletBinding()]
param(
    [ValidateSet('install', 'add', 'uninstall', 'status', 'fixqueue', 'setpassword')]
    [string]$Action = 'install',
    [string]$PrinterName = '',
    [string]$Url = '',
    [string]$DeviceName = '',   # unique name for THIS machine (claimed on the hub)
    [string]$PdfPassword = '',  # AES-256 passphrase (mandatory at install)
    [switch]$RemoveTools    # uninstall: also remove the shared port monitor
)

$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 may default to TLS 1.0, which SourceForge/GitHub reject
# (yielding failed or HTML-interstitial downloads). Force TLS 1.2.
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
$Base          = Join-Path $env:ProgramData 'VirtualCloudPrinter'
$SpoolDir      = Join-Path $Base 'spool'
$FailedDir     = Join-Path $Base 'failed'
$IdsDir        = Join-Path $Base 'ids'
$VenvDir       = Join-Path $Base 'venv'
$PythonDir     = Join-Path $Base 'python'
$QpdfDir       = Join-Path $Base 'qpdf'    # private qpdf (AES-256 PDF encryption)
$ConfigPath    = Join-Path $Base 'config.json'
$UploadScript  = Join-Path $Base 'upload.py'
$PythonwPath   = Join-Path $VenvDir 'Scripts\pythonw.exe'

$PortName      = 'VirtualCloudPrinter:'
# v3 PostScript driver. The inbox "Microsoft PS Class Driver" is a v4 *class*
# driver, and v4 drivers CANNOT be attached to a port owned by a third-party port
# monitor (mfilemon/clawmon): the spooler rejects Add-/Set-Printer with
# ERROR_NOT_SUPPORTED (0x80070032). The inbox "MS Publisher" models are v3
# pscript5 (PS5UI.DLL) PostScript drivers that bind cleanly and still emit
# PostScript for Ghostscript to convert. Tried in order; first available wins.
$DriverCandidates = @('MS Publisher Color Printer', 'MS Publisher Imagesetter')
$MonitorsKey   = 'SYSTEM\CurrentControlSet\Control\Print\Monitors'
$ClawmonName   = 'clawmon printer port monitor'
$MfilemonName  = 'Multi File Port Monitor'
# mfilemon's author publishes signed installers as GitHub release assets, which
# are far more reliable to fetch than SourceForge (whose /download endpoint
# serves an HTML interstitial / 403s to non-browser clients). GitHub is primary;
# SourceForge is kept only as a manual-download hint.
$MfilemonAssets = @(
    'https://github.com/lomo74/mfilemon/releases/download/v1.6.1/mfilemon-setup.exe',
    'https://github.com/lomo74/mfilemon/releases/download/v1.6.0/mfilemon-setup.exe'
)
$MfilemonUrl   = 'https://github.com/lomo74/mfilemon/releases'

$ScriptDir     = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$VendorDir     = Join-Path $ScriptDir 'vendor'

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
function Write-Step { param($m) Write-Host "`n==> $m" -ForegroundColor Cyan }
function Write-Ok   { param($m) Write-Host "    [ok] $m" -ForegroundColor Green }
function Write-Info { param($m) Write-Host "    $m" -ForegroundColor Gray }
function Write-Warn2{ param($m) Write-Host "    [!] $m" -ForegroundColor Yellow }

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'This script must run as Administrator. Right-click install.bat -> Run as administrator.'
    }
}

function Refresh-Path {
    $m = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $u = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = ($m, $u | Where-Object { $_ }) -join ';'
}

function Test-Monitor { param($name) Test-Path "Registry::HKEY_LOCAL_MACHINE\$MonitorsKey\$name" }

function Grant-JobDirAccess {
    # The spooler runs mfilemon's port I/O (stat spool\, create the .ps) while
    # IMPERSONATING the print-submitting user (print-to-file semantics, per the
    # Windows DDK / CVE-2020-1048 write-up). With $Base locked to SYSTEM+Admins that
    # user is denied -> GetFileAttributes(spool) fails -> mfilemon logs "can't create
    # output directory (183)" and the job dies before upload.py runs. Grant that user
    # JUST enough on spool\, with per-file ownership so users can't read each other's
    # in-flight documents (important for the ~100-user target):
    #   *S-1-5-11 (Authenticated Users): (CI)(RX,W) on the folder + subfolders ONLY -
    #     stat/list/traverse + create a file; NOT (OI), so no ACE lands on the .ps
    #     files themselves. (RX includes read-attributes, so DirectoryExists() ->
    #     TRUE and RecursiveCreateFolder returns SUCCESS without calling CreateDir;
    #     bypass-traverse-checking, on for Everyone by default, covers the locked
    #     $Base parent.)
    #   *S-1-3-0 (CREATOR OWNER): (OI)(CI)F - each creator gets full control of the
    #     file IT creates (needed to write the .ps), and nothing on others' files.
    # SYSTEM/Admins keep Full (inherited from $Base) so upload.py (SYSTEM) reads and
    # deletes every job file. failed\ is written by upload.py AS SYSTEM (never by the
    # impersonated user), so it stays SYSTEM+Admins-only - opening it would leak other
    # users' failed-job PDFs. This preserves the sibling-module hardening: spool\ is
    # not on upload.py's sys.path and holds no importable code.
    if (Test-Path $SpoolDir) {
        & icacls "$SpoolDir" /grant "*S-1-5-11:(CI)(RX,W)" "*S-1-3-0:(OI)(CI)F" | Out-Null
    }

    # The spooler ALSO launches the UserCommand while impersonating that same user,
    # and CreateProcess must OPEN venv\Scripts\pythonw.exe to start it. That
    # interpreter lives under the locked $Base, so the impersonated user is denied
    # and the launch silently fails: the .ps gets written but upload.py never runs
    # (no log.txt entry, .ps left in spool, no print-queue error). Restart-
    # reprocessed jobs run as SYSTEM and DO launch, which is why prints only landed
    # after a spooler restart. Grant the print context READ+EXECUTE (never write) on
    # the interpreter so the launch works. RX cannot plant an importable module, so
    # the sibling-module escalation stays closed; config.json, upload.py and log.txt
    # remain locked (they are at the $Base root, not granted here), so auth headers
    # stay unreadable. The launched upload.py still runs as SYSTEM (CreateProcess
    # uses the spooler's primary token), so it reads config.json / writes log.txt.
    foreach ($d in @($VenvDir, $PythonDir)) {
        if (Test-Path $d) { & icacls "$d" /grant "*S-1-5-11:(OI)(CI)(RX)" | Out-Null }
    }

    # prompt-id.ps1 (the per-print registration dialog) is opened by the user-session
    # PowerShell that upload.py launches, so the print user needs READ on it - but it
    # lives at the locked $Base root. Grant RX on just that one file (read+execute,
    # never write, so it cannot be tampered with). config.json / upload.py / log.txt
    # at the root stay locked.
    $promptScript = Join-Path $Base 'prompt-id.ps1'
    if (Test-Path $promptScript) { & icacls "$promptScript" /grant "*S-1-5-11:(RX)" | Out-Null }

    # Undo any earlier over-broad grant on failed\ (confidentiality).
    if (Test-Path $FailedDir) { & icacls "$FailedDir" /remove "*S-1-5-11" | Out-Null }
}

function New-DesktopShortcut {
    # Create a public-desktop .lnk pointing at one of our .bat helpers.
    param([string]$Name, [string]$BatFile, [string]$Description)
    $target = Join-Path $ScriptDir $BatFile
    if (-not (Test-Path $target)) { return }
    try {
        $lnk = Join-Path $env:PUBLIC "Desktop\$Name.lnk"
        $ws = New-Object -ComObject WScript.Shell
        $sc = $ws.CreateShortcut($lnk)
        $sc.TargetPath = $target
        $sc.WorkingDirectory = $ScriptDir
        $sc.Description = $Description
        $sc.Save()
        Write-Ok "Desktop shortcut created: '$Name'"
    } catch { Write-Warn2 "Could not create desktop shortcut '$Name': $($_.Exception.Message)" }
}

function Resolve-Exe {
    # Return a full path to an executable if reachable via PATH or the given candidates.
    param([string]$Name, [string[]]$Candidates = @())
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($c in $Candidates) { if ($c -and (Test-Path $c)) { return $c } }
    return $null
}

function Test-IsExe {
    # True if the file exists, is non-trivial, and starts with the PE 'MZ' magic.
    # SourceForge/CDNs sometimes serve an HTML interstitial page instead of the
    # binary; running that yields "the file is corrupted and unreadable".
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $false }
    try {
        if ((Get-Item $Path).Length -lt 10KB) { return $false }
        $fs = [System.IO.File]::OpenRead($Path)
        try {
            $b = New-Object byte[] 2
            [void]$fs.Read($b, 0, 2)
            return ($b[0] -eq 0x4D -and $b[1] -eq 0x5A)   # 'M','Z'
        } finally { $fs.Close() }
    } catch { return $false }
}

function Get-InstallerExe {
    # Download an installer to $Dest, following redirects, and verify it is a real
    # PE. Tries each URL in turn; returns $true on the first valid download.
    param([string]$Dest, [string[]]$Urls)
    $ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) VirtualCloudPrinter'
    foreach ($u in $Urls) {
        try {
            if (Test-Path $Dest) { Remove-Item $Dest -Force -ErrorAction SilentlyContinue }
            Write-Info "Downloading from $u"
            Invoke-WebRequest -UseBasicParsing -Uri $u -OutFile $Dest `
                -Headers @{ 'User-Agent' = $ua } -MaximumRedirection 10
            if (Test-IsExe $Dest) { return $true }
            Write-Warn2 'Downloaded file is not a valid executable (got an HTML page or truncated file); trying next source.'
        } catch { Write-Warn2 "Download failed: $($_.Exception.Message)" }
    }
    return $false
}

# --------------------------------------------------------------------------- #
# Dependency installers
# --------------------------------------------------------------------------- #
function Get-Uv {
    $candidates = @(
        (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\uv.exe')
    )
    Refresh-Path
    $uv = Resolve-Exe 'uv' $candidates
    if ($uv) { return $uv }

    Write-Info 'uv not found - installing...'
    # winget is a native exe: a failed install returns non-zero but does NOT throw,
    # so never assume success - always re-check and fall through if still missing.
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        try {
            winget install --id astral-sh.uv -e --silent `
                --accept-source-agreements --accept-package-agreements | Out-Null
        } catch { Write-Warn2 "winget install of uv failed: $($_.Exception.Message)" }
        Refresh-Path
        $uv = Resolve-Exe 'uv' $candidates
        if ($uv) { return $uv }
    }

    Write-Info 'Falling back to the standalone uv installer (astral.sh)...'
    powershell -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" | Out-Null
    Refresh-Path
    $uv = Resolve-Exe 'uv' $candidates
    if (-not $uv) { throw 'uv could not be installed. Install it manually from https://docs.astral.sh/uv/ and re-run.' }
    return $uv
}

function Find-GsExe {
    # Return the newest Ghostscript console exe, choosing by NUMERIC version
    # (so gs10.x beats gs9.x, which a plain string sort gets wrong).
    foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $root) { continue }
        $gsDir = Join-Path $root 'gs'
        if (-not (Test-Path $gsDir)) { continue }
        $found = Get-ChildItem -Path $gsDir -Recurse -Filter 'gswin*c.exe' -ErrorAction SilentlyContinue |
            Sort-Object { try { [version](($_.Directory.Parent.Name) -replace '[^0-9.]', '') } catch { [version]'0.0' } } -Descending |
            Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

function Get-Ghostscript {
    $gs = Find-GsExe
    if ($gs) { return $gs }

    Write-Info 'Ghostscript not found - installing...'
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        try {
            winget install --id ArtifexSoftware.GhostScript -e --silent `
                --accept-source-agreements --accept-package-agreements | Out-Null
        } catch { Write-Warn2 "winget install of Ghostscript failed: $($_.Exception.Message)" }
        $gs = Find-GsExe
        if ($gs) { return $gs }
    }

    # Fallback: download the official Ghostscript installer from GitHub.
    Write-Info 'Downloading Ghostscript installer from GitHub...'
    try {
        $rel = Invoke-RestMethod -UseBasicParsing `
            -Uri 'https://api.github.com/repos/ArtifexSoftware/ghostpdl-downloads/releases/latest' `
            -Headers @{ 'User-Agent' = 'VirtualCloudPrinter' }
        $asset = $rel.assets | Where-Object { $_.name -match 'gs\d+w64\.exe$' } | Select-Object -First 1
        if ($asset) {
            $tmp = Join-Path $env:TEMP $asset.name
            Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $tmp
            Write-Info "Running $($asset.name) /S ..."
            Start-Process -FilePath $tmp -ArgumentList '/S' -Wait
        }
    } catch { Write-Warn2 "Ghostscript download failed: $($_.Exception.Message)" }

    $gs = Find-GsExe
    if (-not $gs) { throw 'Ghostscript could not be installed. Install it from https://ghostscript.com/releases/ and re-run.' }
    return $gs
}

function Find-QpdfExe {
    # Prefer the private copy under $Base\qpdf, then PATH.
    if (Test-Path $QpdfDir) {
        $exe = Get-ChildItem $QpdfDir -Recurse -Filter 'qpdf.exe' -ErrorAction SilentlyContinue |
               Select-Object -First 1
        if ($exe) { return $exe.FullName }
    }
    $cmd = Get-Command qpdf.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-Qpdf {
    # Provide qpdf for AES-256 PDF encryption. Best-effort: encryption is opt-in, so
    # a failure here is a warning (not fatal) - upload.py fails closed later if a
    # job needs encryption and qpdf is absent. Order: existing -> vendor zip ->
    # GitHub release zip -> winget. Extracted to a PRIVATE $Base\qpdf so it works
    # regardless of PATH and for the SYSTEM print process.
    $q = Find-QpdfExe
    if ($q) { return $q }

    New-Item -ItemType Directory -Force -Path $QpdfDir | Out-Null
    $zip = Join-Path $env:TEMP 'qpdf.zip'
    $vendorZip = Get-ChildItem $VendorDir -Filter 'qpdf-*.zip' -ErrorAction SilentlyContinue | Select-Object -First 1

    $extracted = $false
    if ($vendorZip) {
        try {
            Write-Info "Using vendored qpdf: $($vendorZip.Name)"
            Expand-Archive -Path $vendorZip.FullName -DestinationPath $QpdfDir -Force
            $extracted = $true
        } catch { Write-Warn2 "Vendored qpdf extract failed: $($_.Exception.Message)" }
    }
    if (-not $extracted) {
        try {
            Write-Info 'Downloading qpdf (AES-256) from GitHub releases...'
            $rel = Invoke-RestMethod -UseBasicParsing `
                -Uri 'https://api.github.com/repos/qpdf/qpdf/releases/latest' `
                -Headers @{ 'User-Agent' = 'VirtualCloudPrinter' }
            # Prefer the self-contained mingw64 build (bundles its runtime DLLs);
            # the msvc64 build needs the VC++ redistributable, not guaranteed present.
            $asset = $rel.assets | Where-Object { $_.name -match 'mingw64\.zip$' } |
                     Select-Object -First 1
            if (-not $asset) { $asset = $rel.assets | Where-Object { $_.name -match 'msvc64\.zip$' } | Select-Object -First 1 }
            if ($asset) {
                Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $zip `
                    -Headers @{ 'User-Agent' = 'VirtualCloudPrinter' } -MaximumRedirection 10
                Expand-Archive -Path $zip -DestinationPath $QpdfDir -Force
                $extracted = $true
            }
        } catch { Write-Warn2 "qpdf download failed: $($_.Exception.Message)" }
        finally { if (Test-Path $zip) { Remove-Item $zip -Force -ErrorAction SilentlyContinue } }
    }

    $q = Find-QpdfExe
    if ($q) { return $q }

    # Last resort: winget (installs system-wide / on PATH).
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        try {
            winget install --id qpdf.qpdf -e --silent `
                --accept-source-agreements --accept-package-agreements | Out-Null
        } catch { Write-Warn2 "winget install of qpdf failed: $($_.Exception.Message)" }
        Refresh-Path
        $q = Find-QpdfExe
    }
    return $q   # may be $null - caller treats qpdf as optional
}

function Ensure-Monitor {
    if (Test-Monitor $ClawmonName)  { Write-Ok "Port monitor present: $ClawmonName";  return $ClawmonName }
    if (Test-Monitor $MfilemonName) { Write-Ok "Port monitor present: $MfilemonName"; return $MfilemonName }

    # Prefer clawmon binaries if the user dropped them in .\vendor\.
    $clawDll   = Join-Path $VendorDir 'clawmon.dll'
    $clawUiDll = Join-Path $VendorDir 'clawmonui.dll'
    $regmon    = Join-Path $VendorDir 'regmon.exe'
    if ((Test-Path $clawDll) -and (Test-Path $clawUiDll) -and (Test-Path $regmon)) {
        Write-Info 'Installing clawmon from .\vendor\ ...'
        Stop-Service -Name Spooler -Force
        Copy-Item $clawDll   (Join-Path $env:WINDIR 'system32\clawmon.dll')   -Force
        Copy-Item $clawUiDll (Join-Path $env:WINDIR 'system32\clawmonui.dll') -Force
        Start-Service -Name Spooler
        & $regmon -r | Out-Null
        if (Test-Monitor $ClawmonName) { Write-Ok "Installed $ClawmonName"; return $ClawmonName }
        Write-Warn2 'clawmon registration did not take; falling back to mfilemon.'
    }

    # Otherwise install mfilemon (identical interface). Prefer an offline copy in
    # .\vendor\; fall back to downloading (validating it's a real PE, not an
    # HTML interstitial page that would fail with "corrupted and unreadable").
    $setup = Join-Path $env:TEMP 'mfilemon-setup.exe'
    $vendorSetup = Join-Path $VendorDir 'mfilemon-setup.exe'

    if (Test-IsExe $vendorSetup) {
        Write-Info "Using vendored installer: $vendorSetup"
        Copy-Item $vendorSetup $setup -Force
    } else {
        Write-Info 'Downloading mfilemon-setup.exe (GitHub release) ...'
        $ok = Get-InstallerExe -Dest $setup -Urls $MfilemonAssets
        if (-not $ok) {
            throw ("Could not download a valid mfilemon installer (the download servers were unreachable or returned an HTML page). " +
                   "Download 'mfilemon-setup.exe' manually from $MfilemonUrl, save it as '$vendorSetup', then re-run install.bat. " +
                   "Alternatively drop clawmon binaries into $VendorDir.")
        }
    }

    # Pick the right silent-install flags for the installer's toolkit. The
    # SourceForge 1.5.2 build is NSIS (/S); the current GitHub v1.6.x build is
    # Inno Setup (/VERYSILENT). Passing the wrong flag pops the GUI wizard and
    # hangs here (Start-Process -Wait), so detect it from the binary.
    $silentArgs = @('/S')
    try {
        $head = [System.IO.File]::ReadAllBytes($setup)
        if ([System.Text.Encoding]::ASCII.GetString($head) -match 'Inno Setup') {
            $silentArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
        }
    } catch {}
    Write-Info "Installing mfilemon silently ($($silentArgs -join ' ')) ..."
    Start-Process -FilePath $setup -ArgumentList $silentArgs -Wait
    Start-Sleep -Seconds 2
    if (Test-Monitor $MfilemonName) { Write-Ok "Installed $MfilemonName"; return $MfilemonName }
    throw "Could not install a print-port monitor. Install mfilemon manually ($MfilemonUrl) or drop clawmon binaries into $VendorDir, then re-run."
}

# --------------------------------------------------------------------------- #
# Port (registry) + printer + config
# --------------------------------------------------------------------------- #
function Set-Port {
    param([string]$Monitor)

    # -P keeps the script's own directory off sys.path[0] so a planted sibling
    # module can never be imported ahead of the stdlib (defense in depth with the
    # $Base ACL). It is an interpreter flag, so upload.py's argv is unchanged.
    # Args: %f=spool file, %j=job id, %r=printer, %u=user (for the set-id lookup),
    # %t=document title (tail, so spaces survive). Keep in sync with upload.py.
    $userCommand = ('"{0}" -P "{1}" "%f" "%j" "%r" "%u" "%t"' -f $PythonwPath, $UploadScript)

    Write-Info "Creating port '$PortName' under monitor '$Monitor' (spooler will restart)..."
    Stop-Service -Name Spooler -Force

    $hklm = [Microsoft.Win32.Registry]::LocalMachine
    $monKey = $hklm.OpenSubKey("$MonitorsKey\$Monitor", $true)
    if (-not $monKey) { Start-Service -Name Spooler; throw "Monitor key not found for '$Monitor'." }
    try {
        $p = $monKey.CreateSubKey($PortName)
        try {
            $S = [Microsoft.Win32.RegistryValueKind]::String
            $D = [Microsoft.Win32.RegistryValueKind]::DWord
            $p.SetValue('OutputPath',      $SpoolDir,                       $S)
            $p.SetValue('FilePattern',     '%Y-%m-%d_%H-%n-%s_%i.ps',       $S)
            $p.SetValue('Overwrite',       0,                                $D)
            $p.SetValue('UserCommand',     $userCommand,                     $S)
            $p.SetValue('ExecPath',        $Base,                            $S)
            $p.SetValue('WaitTermination', 0,                                $D)
            $p.SetValue('WaitTimeout',     0,                                $D)
            $p.SetValue('PipeData',        0,                                $D)
            $p.SetValue('HideProcess',     1,                                $D)
            $p.SetValue('User',            '',                               $S)
            $p.SetValue('Domain',          '',                               $S)
            $p.SetValue('Password',        '',                               $S)
        } finally { $p.Close() }
    } finally { $monKey.Close() }

    Start-Service -Name Spooler
    Start-Sleep -Seconds 2
    Write-Ok "Port '$PortName' configured."
}

function Remove-Port {
    param([string]$Monitor)
    Stop-Service -Name Spooler -Force
    $hklm = [Microsoft.Win32.Registry]::LocalMachine
    $monKey = $hklm.OpenSubKey("$MonitorsKey\$Monitor", $true)
    if ($monKey) {
        try { $monKey.DeleteSubKeyTree($PortName, $false) } catch {}
        $monKey.Close()
    }
    Start-Service -Name Spooler
}

function Get-ActiveMonitor {
    if (Test-Monitor $ClawmonName)  { return $ClawmonName }
    if (Test-Monitor $MfilemonName) { return $MfilemonName }
    return $null
}

function Update-Config {
    param([string]$Name, [string]$TargetUrl, [string]$GsPath, [string]$QpdfPath,
          [string]$Device, [string]$HubBase, [string]$PdfPw)

    if (Test-Path $ConfigPath) {
        $cfg = Get-Content -Raw -Path $ConfigPath | ConvertFrom-Json
    } else {
        $cfg = Get-Content -Raw -Path (Join-Path $ScriptDir 'config.template.json') | ConvertFrom-Json
    }

    if ($GsPath) { $cfg | Add-Member -NotePropertyName ghostscript_path -NotePropertyValue $GsPath -Force }
    if ($QpdfPath) { $cfg | Add-Member -NotePropertyName qpdf_path -NotePropertyValue $QpdfPath -Force }
    if ($Device) { $cfg | Add-Member -NotePropertyName device_name -NotePropertyValue $Device -Force }
    if ($HubBase) { $cfg | Add-Member -NotePropertyName hub_base_url -NotePropertyValue $HubBase -Force }
    if ($PdfPw) {
        $enc = [PSCustomObject]@{ enabled = $true; password = $PdfPw }
        $cfg | Add-Member -NotePropertyName pdf_encryption -NotePropertyValue $enc -Force
    }

    if (-not $cfg.printers) {
        $cfg | Add-Member -NotePropertyName printers -NotePropertyValue (New-Object PSObject) -Force
    }

    if ($Name) {
        $entry = [PSCustomObject]@{
            url           = $TargetUrl
            docname_field = 'docname'
            file_field    = 'file'
            extra_fields  = (New-Object PSObject)
            headers       = (New-Object PSObject)
            verify_tls    = $true
        }
        # Overwrite / add this printer's entry.
        if ($cfg.printers.PSObject.Properties[$Name]) {
            $cfg.printers.$Name = $entry
        } else {
            $cfg.printers | Add-Member -NotePropertyName $Name -NotePropertyValue $entry -Force
        }
        # Drop the placeholder sample if it is still present and unused.
        if ($Name -ne 'Virtual Cloud Printer' -and $cfg.printers.PSObject.Properties['Virtual Cloud Printer']) {
            $sample = $cfg.printers.'Virtual Cloud Printer'
            if ($sample.url -eq 'https://example.com/print-upload') {
                $cfg.printers.PSObject.Properties.Remove('Virtual Cloud Printer')
            }
        }
    }

    # Write UTF-8 WITHOUT a BOM. Windows PowerShell 5.1's `Set-Content -Encoding
    # UTF8` prepends a BOM, which makes Python's json.load in upload.py fail, so
    # use .NET to control the encoding explicitly.
    [System.IO.File]::WriteAllText(
        $ConfigPath,
        ($cfg | ConvertTo-Json -Depth 12),
        (New-Object System.Text.UTF8Encoding($false))
    )
    Write-Ok "config.json updated ($ConfigPath)."
}

function Resolve-PsDriver {
    # Ensure a v3 PostScript driver is present; return its name. These ship inbox
    # (prnge001.inf) so Add-PrinterDriver -Name resolves them from the driver store.
    foreach ($d in $DriverCandidates) {
        if (Get-PrinterDriver -Name $d -ErrorAction SilentlyContinue) { return $d }
    }
    foreach ($d in $DriverCandidates) {
        try {
            Write-Info "Adding printer driver '$d'..."
            Add-PrinterDriver -Name $d -ErrorAction Stop
            return $d
        } catch { Write-Warn2 "Could not add driver '$d': $($_.Exception.Message)" }
    }
    throw "No suitable v3 PostScript driver could be installed (tried: $($DriverCandidates -join ', '))."
}

function Add-VirtualPrinter {
    param([string]$Name, [string]$TargetUrl)

    $driver = Resolve-PsDriver

    $existing = Get-Printer -Name $Name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Info "Printer '$Name' already exists - pointing it at our port."
        # Set the driver too: a pre-existing printer may carry a v4 driver that
        # cannot bind to our port (ERROR_NOT_SUPPORTED).
        Set-Printer -Name $Name -DriverName $driver -PortName $PortName -ErrorAction SilentlyContinue
    } else {
        Write-Info "Creating printer '$Name' (driver: $driver)..."
        Add-Printer -Name $Name -DriverName $driver -PortName $PortName
    }
    Write-Ok "Printer '$Name' -> $TargetUrl"
}

function Read-PrinterAndUrl {
    if (-not $PrinterName) {
        $script:PrinterName = Read-Host 'Printer name (as it will appear in the print dialog)'
    }
    if (-not $Url) {
        $script:Url = Read-Host 'Hub ingest URL for this printer (printed by hub\run.bat, e.g. http://192.168.1.172:8000/ingest/<token>)'
    }
    if (-not $PrinterName) { throw 'A printer name is required.' }
    if (-not $Url)         { throw 'A URL is required.' }
    if ($Url -notmatch '^(?i)https?://') {
        Write-Warn2 "URL '$Url' does not start with http:// or https:// - continuing anyway."
    }
}

function Get-HubBase {
    param([string]$IngestUrl)
    # scheme://host:port of the hub, derived from the ingest URL.
    if ($IngestUrl -match '^(?i)(https?://[^/]+)') { return $Matches[1] }
    return ''
}

function Read-DeviceAndPassword {
    # Install-time identity for THIS machine: a unique device name (the folder
    # every document from here is archived under on the hub) and a MANDATORY
    # AES-256 PDF passphrase (registered with the hub so it can be looked up on
    # the Devices page if forgotten).
    while (-not $script:DeviceName) {
        $script:DeviceName = (Read-Host 'Device name for THIS machine (unique, e.g. LAB-PC-07)').Trim()
    }
    while (-not $script:PdfPassword) {
        $sec = Read-Host -AsSecureString 'PDF encryption password for this device (mandatory)'
        $script:PdfPassword = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
            [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
        if (-not $script:PdfPassword) { Write-Warn2 'A password is required on every device.' }
    }
}

function Register-Device {
    param([string]$HubBase, [string]$Name, [string]$Password)
    # Claim the device name on the hub. Duplicate names are rejected there, so
    # no two of the 60 devices can collide. The hub must be reachable - if it
    # is not, printing would not work either, so the install aborts.
    $body = @{ device_name = $Name; password = $Password } | ConvertTo-Json -Compress
    try {
        $null = Invoke-RestMethod -Method Post -Uri "$HubBase/devices/claim" `
            -ContentType 'application/json' -Body $body -TimeoutSec 10
        Write-Ok "Device name '$Name' registered with the hub."
    } catch {
        $resp = $_.Exception.Response
        if ($resp -and [int]$resp.StatusCode -eq 409) {
            throw ("Device name '$Name' is already taken by another machine. " +
                   'Re-run the install and choose a different device name.')
        }
        throw ("The central hub at $HubBase is not reachable (" +
               $_.Exception.Message + '). Start it on the central desktop ' +
               '(hub\run.bat) and check the firewall, then re-run the install.')
    }
}

function Write-HubPointer {
    param([string]$HubBase)
    # ids\hub.json is the ONE user-readable place user-session dialogs
    # (prompt-id / set-id / print-register / test-manager) learn the hub URL
    # from ($Base\config.json is locked to SYSTEM+Admins).
    $hubPtr = Join-Path $IdsDir 'hub.json'
    $ptr = @{ hub_base_url = $HubBase } | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText(
        $hubPtr, $ptr, (New-Object System.Text.UTF8Encoding($false)))
    # SECURITY: hub.json is a TRUSTED pointer - test-manager.ps1 POSTs the typed
    # super-admin password to whatever base URL it names. The ids\ folder grants
    # Authenticated Users Modify (needed for <user>.id / .prompt files), which
    # would otherwise let any standard user repoint hub.json at an attacker and
    # harvest the super-admin password. Break inheritance on this one file and
    # make it READ-ONLY to users (SYSTEM+Admins keep full control to rewrite it).
    & icacls "$hubPtr" /inheritance:r /grant:r `
        "SYSTEM:F" "Administrators:F" "*S-1-5-11:(R)" | Out-Null
}

# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #
function Do-Install {
    Assert-Admin
    Write-Host 'Virtual Cloud Printer - installer' -ForegroundColor White
    Read-PrinterAndUrl
    Read-DeviceAndPassword

    # Claim the device name FIRST: if the hub is down or the name is taken we
    # abort before touching the machine.
    Write-Step 'Registering this device with the central hub'
    $hubBase = Get-HubBase $Url
    if (-not $hubBase) { throw "Could not derive the hub address from '$Url'." }
    Register-Device -HubBase $hubBase -Name $DeviceName -Password $PdfPassword

    Write-Step 'Preparing folders'
    foreach ($d in @($Base, $SpoolDir, $FailedDir)) { New-Item -ItemType Directory -Force -Path $d | Out-Null }

    # SECURITY: lock $Base down to SYSTEM + Administrators only.
    # upload.py runs as SYSTEM from here; the default C:\ProgramData ACL lets any
    # user create files in child folders, so without this a standard user could
    # plant a sibling module (ssl.py/json.py/...) that Python imports ahead of the
    # stdlib and runs as SYSTEM (local privilege escalation). It also stops other
    # users reading config.json (which may hold auth headers) and log.txt.
    & icacls "$Base" /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" | Out-Null

    # The 'ids' subfolder is the ONE place standard users may write: set-id.bat
    # (running as the user) drops <user>.id here and upload.py (SYSTEM) reads it.
    # Safe because upload.py only reads it as opaque text - it is never on sys.path
    # and no code is imported from it. *S-1-5-11 = Authenticated Users.
    New-Item -ItemType Directory -Force -Path $IdsDir | Out-Null
    & icacls "$IdsDir" /grant "*S-1-5-11:(OI)(CI)M" | Out-Null

    # NOTE: Grant-JobDirAccess (which opens spool\ + the interpreter to the
    # impersonated print user) is called LATER, after the venv/python and
    # prompt-id.ps1 exist - see below.

    Copy-Item (Join-Path $ScriptDir 'upload.py') $UploadScript -Force
    # prompt-id.ps1 is launched by upload.py into the user session for the per-print
    # registration prompt, so it must live next to upload.py under $Base.
    $promptPs1 = Join-Path $ScriptDir 'prompt-id.ps1'
    if (Test-Path $promptPs1) { Copy-Item $promptPs1 (Join-Path $Base 'prompt-id.ps1') -Force }
    if (-not (Test-Path $ConfigPath)) {
        Copy-Item (Join-Path $ScriptDir 'config.template.json') $ConfigPath -Force
    }
    Write-Ok "Installed to $Base"

    Write-Step 'Ensuring uv + Python virtual environment'
    $uv = Get-Uv
    Write-Ok "uv: $uv"

    # The uploader runs as SYSTEM from $Base. uv's DEFAULT managed-Python dir lives
    # in the installing user's profile (%AppData%\uv\python) and can be broken or
    # unreadable for SYSTEM - if so the port's launch of pythonw.exe fails and every
    # print job errors with nothing uploaded. So install a PRIVATE CPython under
    # $Base (SYSTEM-accessible, tamper-proof via the ACL) and build the venv from it.
    $env:UV_PYTHON_INSTALL_DIR = $PythonDir
    New-Item -ItemType Directory -Force -Path $PythonDir | Out-Null
    Write-Info 'Installing a private CPython 3.12 under the install dir...'
    & $uv python install --install-dir $PythonDir --reinstall 3.12
    # Resolve the interpreter path via uv (respects UV_PYTHON_INSTALL_DIR); fall
    # back to the known layout - the interpreter is the python.exe directly inside
    # a cpython-3.12* folder (NOT the venv-template stub under Lib\venv\...).
    $basePy = (& $uv python find 3.12 2>$null | Select-Object -First 1)
    if ($basePy) { $basePy = "$basePy".Trim() }
    if (-not $basePy -or -not (Test-Path $basePy)) {
        $basePy = Get-ChildItem -Path $PythonDir -Directory -Filter 'cpython-3.12*' -ErrorAction SilentlyContinue |
                  ForEach-Object { Join-Path $_.FullName 'python.exe' } |
                  Where-Object { Test-Path $_ } | Select-Object -First 1
    }
    if (-not $basePy) { throw "uv did not install CPython 3.12 under $PythonDir." }
    # --relocatable so the venv works when launched by SYSTEM from any directory.
    & $uv venv --python $basePy --relocatable $VenvDir

    if (-not (Test-Path $PythonwPath)) {
        $pyExe = Join-Path $VenvDir 'Scripts\python.exe'
        if (Test-Path $pyExe) {
            $script:PythonwPath = $pyExe
            Write-Warn2 'pythonw.exe not found in venv; using python.exe instead.'
        } else {
            throw "Virtual environment python not found in $VenvDir\Scripts"
        }
    }

    # Smoke-test the interpreter now (same -P flag the port uses) so a corrupt or
    # unreachable base is caught here with a clear message, not as silent per-print
    # job errors. upload.py is stdlib-only, so these imports must all succeed.
    $venvPy = Join-Path $VenvDir 'Scripts\python.exe'
    & $venvPy -P -c "import ssl, json, io, re, mimetypes, subprocess, urllib.request" 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw ("The provisioned Python failed a smoke test (exit $LASTEXITCODE) - the interpreter is corrupt. " +
               "Run '`$env:UV_PYTHON_INSTALL_DIR='$PythonDir'; uv python install --reinstall 3.12' and re-run install.")
    }
    Write-Ok "venv: $VenvDir ($PythonwPath)"

    # NOW that spool\, the interpreter (venv\/python\) and prompt-id.ps1 all exist,
    # open exactly what the spooler's impersonated print-user needs: create the .ps
    # in spool\, and read+execute the interpreter + prompt script to launch them.
    # (Without this the spooler - which impersonates the submitting user for port
    # I/O and for launching the UserCommand - is denied by the locked $Base, so the
    # job writes but upload.py never runs; jobs only upload after a spooler restart
    # reprocesses them as SYSTEM.) See Grant-JobDirAccess for the exact, minimal ACEs.
    Grant-JobDirAccess

    Write-Step 'Ensuring Ghostscript'
    $gs = Get-Ghostscript
    Write-Ok "Ghostscript: $gs"

    Write-Step 'Ensuring qpdf (AES-256 PDF encryption)'
    $qpdf = Get-Qpdf
    # PDF encryption is mandatory, so a missing qpdf is a hard failure - and we
    # check BEFORE writing config.json / creating the port, so a failed reinstall
    # never leaves encryption enabled with no qpdf (which would fail-close every
    # print into failed\). Mirrors the "abort before any changes" device-claim
    # ordering. An existing working install's config is left untouched.
    if (-not $qpdf) {
        throw ('PDF encryption is mandatory but qpdf could not be installed. ' +
               'Add vendor\qpdf-*.zip (see vendor\README.txt) and re-run install. ' +
               'No configuration was changed.')
    }
    Write-Ok "qpdf: $qpdf"

    Write-Step 'Ensuring print-port monitor'
    $monitor = Ensure-Monitor

    Write-Step 'Creating the redirection port'
    Set-Port -Monitor $monitor

    Write-Step 'Writing configuration'
    Update-Config -Name $PrinterName -TargetUrl $Url -GsPath $gs -QpdfPath $qpdf `
        -Device $DeviceName -HubBase $hubBase -PdfPw $PdfPassword
    # User-session dialogs learn the hub URL from ids\hub.json (config.json is
    # locked to SYSTEM+Admins).
    Write-HubPointer -HubBase $hubBase

    Write-Step 'Creating the printer'
    Add-VirtualPrinter -Name $PrinterName -TargetUrl $Url

    # Convenience desktop shortcuts (run by the normal user, no elevation):
    #   Set Print ID     - tag the NEXT single print with a registration number
    #   Print & Register - pick files and give each its OWN number (batch)
    New-DesktopShortcut 'Set Print ID'     'set-id.bat'         'Set a registration number / UUID for your next single print'
    New-DesktopShortcut 'Print & Register' 'print-register.bat' 'Pick files and give each its own registration number (batch)'
    New-DesktopShortcut 'Manage Tests'     'test.bat'           'Add/remove entries in the shared Test dropdown (all devices)'

    Write-Host "`nDONE." -ForegroundColor Green
    Write-Host "Printer '$PrinterName' is ready and will POST PDFs to:`n    $Url" -ForegroundColor Green
    Write-Host "Add more printers later with add-printer.bat. Logs: $Base\log.txt" -ForegroundColor Gray
}

function Do-Add {
    Assert-Admin
    if (-not (Test-Path $UploadScript)) {
        throw 'Virtual Cloud Printer is not installed yet. Run install.bat first.'
    }
    $monitor = Get-ActiveMonitor
    if (-not $monitor) { throw 'Port monitor missing. Run install.bat first.' }
    Read-PrinterAndUrl

    # Make sure the shared port still exists (it is reused by every printer).
    $hklm = [Microsoft.Win32.Registry]::LocalMachine
    $exists = $hklm.OpenSubKey("$MonitorsKey\$monitor\$PortName")
    if ($exists) { $exists.Close() } else { Set-Port -Monitor $monitor }

    $gs = ''
    if (Test-Path $ConfigPath) {
        try { $gs = (Get-Content -Raw $ConfigPath | ConvertFrom-Json).ghostscript_path } catch {}
    }
    Update-Config -Name $PrinterName -TargetUrl $Url -GsPath $gs
    Add-VirtualPrinter -Name $PrinterName -TargetUrl $Url
    Write-Host "`nAdded printer '$PrinterName' -> $Url" -ForegroundColor Green
}

function Do-Uninstall {
    Assert-Admin
    Write-Step 'Removing virtual printers'
    Get-Printer -ErrorAction SilentlyContinue |
        Where-Object { $_.PortName -eq $PortName } |
        ForEach-Object {
            Write-Info "Removing printer '$($_.Name)'"
            Remove-Printer -Name $_.Name -ErrorAction SilentlyContinue
        }

    Write-Step 'Removing the redirection port'
    $monitor = Get-ActiveMonitor
    if ($monitor) {
        # Turn off the mfilemon debug logging that fix-queue may have enabled, so we
        # leave a clean slate (the value lives on the monitor key, which persists).
        try {
            $mk = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey("$MonitorsKey\$monitor", $true)
            if ($mk) { $mk.DeleteValue('LogLevel', $false); $mk.Close() }
        } catch { }
        Remove-Port -Monitor $monitor
    }

    Write-Step 'Removing files'
    if (Test-Path $Base) { Remove-Item -Recurse -Force $Base -ErrorAction SilentlyContinue }

    Write-Step 'Removing desktop shortcuts + diagnostics'
    foreach ($n in @('Set Print ID', 'Print & Register', 'Manage Tests')) {
        $lnk = Join-Path $env:PUBLIC "Desktop\$n.lnk"
        if (Test-Path $lnk) { Remove-Item $lnk -Force -ErrorAction SilentlyContinue; Write-Info "Removed shortcut '$n'" }
    }
    $diag = Join-Path $ScriptDir 'vcp-diagnostics.txt'
    if (Test-Path $diag) { Remove-Item $diag -Force -ErrorAction SilentlyContinue }
    $mlog = Join-Path $env:SystemRoot 'System32\mfilemon.log'
    if (Test-Path $mlog) { Remove-Item $mlog -Force -ErrorAction SilentlyContinue }

    if ($RemoveTools -and $monitor -eq $MfilemonName) {
        Write-Warn2 'Leaving the mfilemon monitor installed (uninstall it from Add/Remove Programs if desired).'
    }
    Write-Host "`nUninstalled. (Ghostscript, uv and the port monitor were left installed for reuse.)" -ForegroundColor Green
    Write-Host "To also wipe the simulator's received data, delete simulator\data\ (recreated on next run.bat)." -ForegroundColor Gray
}

function Do-Status {
    Write-Host 'Virtual Cloud Printer - status' -ForegroundColor White
    $monitor = Get-ActiveMonitor
    Write-Host "Port monitor : $(if($monitor){$monitor}else{'NOT INSTALLED'})"
    Write-Host "Install dir  : $Base $(if(Test-Path $Base){'(present)'}else{'(missing)'})"
    Write-Host "Config       : $ConfigPath"
    Write-Host "`nPrinters on our port:" -ForegroundColor Cyan
    Get-Printer -ErrorAction SilentlyContinue |
        Where-Object { $_.PortName -eq $PortName } |
        ForEach-Object { Write-Host ("  - {0}" -f $_.Name) }
    if (Test-Path $ConfigPath) {
        Write-Host "`nConfigured URLs:" -ForegroundColor Cyan
        $cfg = Get-Content -Raw $ConfigPath | ConvertFrom-Json
        $cfg.printers.PSObject.Properties | ForEach-Object {
            Write-Host ("  - {0,-30} {1}" -f $_.Name, $_.Value.url)
        }
    }
    $log = Join-Path $Base 'log.txt'
    if (Test-Path $log) {
        Write-Host "`nLast log lines:" -ForegroundColor Cyan
        Get-Content $log -Tail 12 | ForEach-Object { Write-Host "  $_" }
    }
}

function Do-FixQueue {
    # Unjam a stuck print queue (poison jobs can only be cleared by restarting the
    # spooler) and dump the SYSTEM-side diagnostics that live under the ACL-locked
    # $Base into a repo-local report file. Meant to be run elevated via fix-queue.bat.
    Assert-Admin

    $report = Join-Path $ScriptDir 'vcp-diagnostics.txt'
    "Virtual Cloud Printer diagnostics - $(Get-Date)" | Out-File -FilePath $report -Encoding utf8
    function Rpt { param($m) Write-Host $m; Add-Content -Path $report -Value $m }
    function RptCmd { param($label, [scriptblock]$sb)
        Rpt "`n=== $label ==="
        try { $out = & $sb 2>&1 | Out-String; Rpt $out.TrimEnd() } catch { Rpt "  <error: $($_.Exception.Message)>" }
    }

    $monitor = Get-ActiveMonitor

    # Turn ON mfilemon DEBUG logging (LogLevel=3) so the NEXT print records exactly
    # where it fails to C:\Windows\System32\mfilemon.log. It is read at spooler
    # start, so set it BEFORE the restart below.
    if ($monitor) {
        try {
            $mk = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey("$MonitorsKey\$monitor", $true)
            if ($mk) { $mk.SetValue('LogLevel', 3, [Microsoft.Win32.RegistryValueKind]::DWord); $mk.Close() }
        } catch { }
    }

    # REPAIR: refresh the SYSTEM-side scripts so an existing install picks up code
    # changes (e.g. the per-print registration prompt), then re-apply the ACLs the
    # impersonated print user needs (create the .ps in spool\ + launch the
    # interpreter). Fixes the "job runs but nothing uploads" and "183" cases.
    foreach ($f in @('upload.py', 'prompt-id.ps1')) {
        $src = Join-Path $ScriptDir $f
        if (Test-Path $src) { Copy-Item $src (Join-Path $Base $f) -Force }
    }
    Grant-JobDirAccess
    # Re-write the user-readable hub pointer (dialogs need it for the shared
    # Test dropdown) in case ids\ was wiped or the file predates this feature.
    try {
        $cfgNow = Get-Content -Raw -Path $ConfigPath | ConvertFrom-Json
        if ($cfgNow.hub_base_url) { Write-HubPointer -HubBase $cfgNow.hub_base_url }
    } catch { }
    Rpt "`nRefreshed upload.py + prompt-id.ps1 and re-applied job ACLs (spool write + interpreter RX)."

    Write-Step 'Clearing the print queue (restarting spooler) + enabling mfilemon debug log'
    Stop-Service -Name Spooler -Force
    Get-ChildItem (Join-Path $env:SystemRoot 'System32\spool\PRINTERS') -File -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    Start-Service -Name Spooler
    Start-Sleep -Seconds 2
    Rpt 'Spooler restarted; stuck jobs cleared; mfilemon debug logging enabled.'

    # Remove orphaned spool files (e.g. large .ps from jobs whose launch failed).
    # Safe: the spooler was just restarted so nothing is mid-write here.
    $orphans = @(Get-ChildItem -Path (Join-Path $SpoolDir '*') -Include *.ps, *.pdf -File -ErrorAction SilentlyContinue)
    if ($orphans.Count) {
        $orphans | Remove-Item -Force -ErrorAction SilentlyContinue
        Rpt ("Cleared {0} orphaned spool file(s)." -f $orphans.Count)
    }

    Rpt "`nMonitor: $monitor"

    RptCmd '$Base ACL (does SYSTEM have access?)' { cmd /c "icacls `"$Base`"" }
    RptCmd 'spool ACL' { cmd /c "icacls `"$SpoolDir`"" }

    RptCmd 'Printers on our port' {
        Get-Printer -ErrorAction SilentlyContinue | Where-Object { $_.PortName -eq $PortName } |
            Select-Object Name, DriverName, PortName, PrinterStatus | Format-List
    }
    RptCmd 'Port registry values (UserCommand etc.)' {
        Get-ItemProperty "Registry::HKEY_LOCAL_MACHINE\$MonitorsKey\$monitor\$PortName" -ErrorAction Stop |
            Select-Object * -ExcludeProperty PS* | Format-List
    }
    RptCmd 'config.json' { Get-Content -Raw $ConfigPath }
    RptCmd 'prompt-id.ps1 presence + ACL (can print user read it?)' {
        $p = Join-Path $Base 'prompt-id.ps1'
        if (Test-Path $p) { "present"; cmd /c "icacls `"$p`"" } else { "MISSING - re-run install/fixqueue" }
    }
    RptCmd 'ids\ contents (.prompt / .err files reveal dialog outcome)' {
        Get-ChildItem $IdsDir -ErrorAction SilentlyContinue | Select-Object Name, Length, LastWriteTime | Format-Table -Auto
    }

    $py = Join-Path $VenvDir 'Scripts\python.exe'
    $pyw = Join-Path $VenvDir 'Scripts\pythonw.exe'
    $basePyw = Get-ChildItem -Path $PythonDir -Directory -Filter 'cpython-3.12*' -ErrorAction SilentlyContinue |
               ForEach-Object { Join-Path $_.FullName 'pythonw.exe' } | Where-Object { Test-Path $_ } | Select-Object -First 1
    Rpt "`n=== venv interpreters ==="
    Rpt ("  venv python.exe : {0}" -f (Test-Path $py))
    Rpt ("  venv pythonw.exe: {0}" -f (Test-Path $pyw))
    Rpt ("  base pythonw.exe: {0}" -f $basePyw)
    RptCmd 'pyvenv.cfg' { Get-Content (Join-Path $VenvDir 'pyvenv.cfg') }
    RptCmd 'interpreter smoke test (python -P -c import ...)' {
        & $py -P -c "import ssl, json, io, re, mimetypes, subprocess, urllib.request; print('PYTHON_OK', __import__('sys').version)"
        "exit=$LASTEXITCODE"
    }

    RptCmd 'spool\ contents (did any .ps get written?)' {
        Get-ChildItem $SpoolDir -ErrorAction SilentlyContinue | Select-Object Name, Length, LastWriteTime | Format-Table -Auto
    }

    # DECISIVE: launch upload.py EXACTLY like the port does (pythonw + -P + the 5
    # argv, cwd = ExecPath) and see whether it actually runs, by watching log.txt.
    # Result tells us whether the fault is the interpreter/command or mfilemon.
    $log = Join-Path $Base 'log.txt'
    foreach ($pair in @(@{n = 'venv pythonw'; exe = $pyw}, @{n = 'base pythonw'; exe = $basePyw})) {
        $exe = $pair.exe
        Rpt "`n=== direct launch test via $($pair.n) ==="
        if (-not $exe -or -not (Test-Path $exe)) { Rpt "  (skipped - not found)"; continue }
        $before = if (Test-Path $log) { (Get-Item $log).Length } else { -1 }
        try {
            Start-Process -FilePath $exe -WorkingDirectory $Base -Wait -ArgumentList @(
                '-P', "`"$UploadScript`"", 'C:\__vcp_nonexistent__.ps', '0', 'limsTry', $env:USERNAME, 'diagnostic test'
            )
            Start-Sleep -Seconds 2
            $after = if (Test-Path $log) { (Get-Item $log).Length } else { -1 }
            if ($after -gt $before) { Rpt "  RESULT: upload.py RAN (log.txt $before -> $after bytes). Interpreter + command are GOOD." }
            elseif ($after -ge 0) { Rpt "  RESULT: log.txt present but did NOT grow - upload.py did not execute." }
            else { Rpt "  RESULT: no log.txt produced - this interpreter cannot execute upload.py." }
        } catch { Rpt "  <launch error: $($_.Exception.Message)>" }
    }

    RptCmd 'log.txt (last 60 lines)' {
        if (Test-Path (Join-Path $Base 'log.txt')) { Get-Content (Join-Path $Base 'log.txt') -Tail 60 }
        else { 'no log.txt yet - upload.py has never run (port could not launch it)' }
    }
    RptCmd 'failed/ contents' {
        if (Test-Path $FailedDir) { Get-ChildItem $FailedDir -ErrorAction SilentlyContinue | Select-Object Name, Length, LastWriteTime | Format-Table -Auto }
    }
    RptCmd 'Ghostscript resolves?' {
        $g = ''
        try { $g = (Get-Content -Raw $ConfigPath | ConvertFrom-Json).ghostscript_path } catch {}
        "config ghostscript_path = '$g'  exists=$([bool]($g -and (Test-Path $g)))"
    }
    RptCmd 'mfilemon.log tail (System32)' {
        $ml = Join-Path $env:SystemRoot 'System32\mfilemon.log'
        if (Test-Path $ml) { Get-Content $ml -Tail 40 } else { 'none' }
    }

    Write-Host "`nDone. Report written to:" -ForegroundColor Green
    Write-Host "    $report" -ForegroundColor Green
    Write-Host "`nmfilemon DEBUG logging is now ON. Next step:" -ForegroundColor Cyan
    Write-Host "  1) Print ONE page to the virtual printer." -ForegroundColor Gray
    Write-Host "  2) The failure detail is written to C:\Windows\System32\mfilemon.log" -ForegroundColor Gray
    Write-Host "     (share that file, or re-run fix-queue.bat to capture it)." -ForegroundColor Gray
}

function Do-SetPassword {
    # Set (or clear) the AES-256 PDF encryption passphrase reliably, without the
    # machine-env-var / spooler-restart dance. Writes it into the SYSTEM+Admins
    # locked config.json (BOM-less), which upload.py reads on the next print.
    Assert-Admin
    if (-not (Test-Path $ConfigPath)) { throw 'Not installed yet. Run install.bat first.' }

    Write-Host 'Set PDF encryption passphrase' -ForegroundColor White
    Write-Host 'Enter a long, random passphrase. Leave BLANK to turn encryption OFF.' -ForegroundColor Gray
    $sec = Read-Host -AsSecureString 'Passphrase'
    $pw = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))

    $cfg = Get-Content -Raw -Path $ConfigPath | ConvertFrom-Json
    $oldPw = ''
    if ($cfg.pdf_encryption -and $cfg.pdf_encryption.password) {
        $oldPw = [string]$cfg.pdf_encryption.password
    }

    if ([string]::IsNullOrWhiteSpace($pw)) {
        $enc = [PSCustomObject]@{ enabled = $false; password = '' }
        $cfg | Add-Member -NotePropertyName pdf_encryption -NotePropertyValue $enc -Force
        Write-Ok 'PDF encryption DISABLED.'
    } else {
        $enc = [PSCustomObject]@{ enabled = $true; password = $pw }
        $cfg | Add-Member -NotePropertyName pdf_encryption -NotePropertyValue $enc -Force
        # Make sure qpdf is available and its path is recorded.
        $q = Find-QpdfExe
        if (-not $q) { $q = Get-Qpdf }
        if ($q) {
            $cfg | Add-Member -NotePropertyName qpdf_path -NotePropertyValue $q -Force
            Write-Ok "qpdf: $q"
        } else {
            Write-Warn2 'qpdf not found - encryption will FAIL CLOSED (jobs kept in failed\) until it is installed. Re-run install.bat.'
        }
        Write-Ok 'PDF encryption ENABLED (AES-256).'
    }

    # BOM-less UTF-8 so upload.py's json.load is happy.
    [System.IO.File]::WriteAllText(
        $ConfigPath, ($cfg | ConvertTo-Json -Depth 12),
        (New-Object System.Text.UTF8Encoding($false)))

    # Keep the hub's device registry (the "forgot password" page) in sync.
    if ($pw -and $cfg.device_name -and $cfg.hub_base_url) {
        try {
            $body = @{ device_name = $cfg.device_name; old_password = $oldPw;
                       new_password = $pw } | ConvertTo-Json -Compress
            $null = Invoke-RestMethod -Method Post -ContentType 'application/json' `
                -Uri ($cfg.hub_base_url.TrimEnd('/') + '/devices/password') `
                -Body $body -TimeoutSec 10
            Write-Ok 'Hub password registry updated.'
        } catch {
            Write-Warn2 ('Could not update the hub registry (' + $_.Exception.Message +
                         '). The local password IS changed; fix the hub entry from its Devices page.')
        }
    }
    Write-Host "`nDone. It applies to the NEXT print - no spooler restart needed." -ForegroundColor Green
    Write-Host "Decode received PDFs with decode-pdf.bat (or any reader + the passphrase)." -ForegroundColor Gray
}

# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #
try {
    switch ($Action) {
        'install'   { Do-Install }
        'add'       { Do-Add }
        'uninstall' { Do-Uninstall }
        'status'    { Do-Status }
        'fixqueue'  { Do-FixQueue }
        'setpassword' { Do-SetPassword }
    }
    exit 0
} catch {
    Write-Host "`nERROR: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace -ForegroundColor DarkGray
    exit 1
}

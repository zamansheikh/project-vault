<#
.SYNOPSIS
  Unpack a Project Vault backup on Windows, and put its files into your projects,
  wherever they live on this PC.

.DESCRIPTION
  Project Vault saves each encrypted backup twice: a .dmg for Macs, and a
  ProjectVault-<date>.tar.gz.enc archive that this script opens on Windows.

  It asks for the backup password (it is not shown or saved), decrypts the
  archive with OpenSSL from Git for Windows, and unpacks it with the tar.exe
  built into Windows 10 and 11. Inside is a _ProjectVault folder: every file is
  in _ProjectVault\current, at the same path it had in the Mac's projects folder.

  Putting files back (-ProjectsFolder and/or -Map):
  - each file goes to the same path under -ProjectsFolder, unless a -Map line
    says where that project lives on this PC;
  - only into folders that already exist (projects you cloned here); add -All
    to create missing folders too;
  - files that already exist are left alone unless you add -Overwrite;
  - -Preview shows where every file would go and copies nothing.

  After the first run the backup stays unpacked in -Destination, so later runs
  can leave out the archive (and the password).

  Needs: Windows 10 (1803 or later) or Windows 11, and Git for Windows
  (https://git-scm.com/download/win), which includes OpenSSL.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File restore-windows.ps1 "D:\ProjectVault Backups\ProjectVault-2026-11-23_140400.tar.gz.enc"

  Unpacks into %USERPROFILE%\ProjectVault-restore.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File restore-windows.ps1 -MakeMap projects-map.txt

  Writes a starter map listing every project in the backup. Fill in where each
  one lives on this PC (lines you leave commented out use -ProjectsFolder).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File restore-windows.ps1 -ProjectsFolder C:\code -Map projects-map.txt -Preview

  Shows where every file would go; copies nothing. Run it again without -Preview to do it.

.LINK
  https://github.com/zamansheikh/project-vault
#>
[CmdletBinding()]
param(
  # The ProjectVault-<date>.tar.gz.enc file. Leave it out to reuse the backup
  # already unpacked in -Destination.
  [Parameter(Position = 0)]
  [string] $Archive,

  # Where to unpack the backup.
  [string] $Destination = (Join-Path $env:USERPROFILE "ProjectVault-restore"),

  # Your projects folder on this PC: files go to the same path under it.
  [string] $ProjectsFolder,

  # A map file: "mac/project/path = C:\where\it\is\here" per line.
  [string] $Map,

  # Write a starter map file listing every project in the backup, then stop.
  [string] $MakeMap,

  # Show what would be copied where; copy nothing.
  [switch] $Preview,

  # Also create folders that do not exist on this PC (by default they are skipped).
  [switch] $All,

  # Replace files that already exist.
  [switch] $Overwrite
)

$ErrorActionPreference = "Stop"

function Find-OpenSSL {
  $candidates = @(
    (Join-Path $env:ProgramFiles "Git\mingw64\bin\openssl.exe"),
    (Join-Path $env:ProgramFiles "Git\usr\bin\openssl.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Git\mingw64\bin\openssl.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Git\usr\bin\openssl.exe")
  )
  if (${env:ProgramFiles(x86)}) {
    $candidates += (Join-Path ${env:ProgramFiles(x86)} "Git\mingw64\bin\openssl.exe")
  }
  foreach ($c in $candidates) {
    if ($c -and (Test-Path -LiteralPath $c)) { return $c }
  }
  $cmd = Get-Command openssl.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

$current = Join-Path $Destination "_ProjectVault\current"
if (-not $Archive) {
  if (-not (Test-Path -LiteralPath $current)) {
    throw "Give the ProjectVault-<date>.tar.gz.enc file (nothing is unpacked in $Destination yet)."
  }
  Write-Host "Using the backup already unpacked in $Destination"
} else {

# ---------- checks ----------
if (-not (Test-Path -LiteralPath $Archive)) { throw "File not found: $Archive" }
$Archive = (Resolve-Path -LiteralPath $Archive).Path
if ($Archive -like "*.dmg") {
  throw "That is the Mac version of the backup. Use the ProjectVault-<date>.tar.gz.enc file next to it."
}
if ($Archive -notlike "*.tar.gz.enc") {
  Write-Warning "Expected a ProjectVault-<date>.tar.gz.enc file; trying anyway."
}

$openssl = Find-OpenSSL
if (-not $openssl) {
  throw "OpenSSL was not found. Install Git for Windows (https://git-scm.com/download/win), then run this again."
}
$tar = Join-Path $env:SystemRoot "System32\tar.exe"
if (-not (Test-Path -LiteralPath $tar)) {
  throw "tar.exe was not found. It comes with Windows 10 (version 1803 or later) and Windows 11."
}

# ---------- decrypt ----------
$secure = Read-Host "Backup password" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("projectvault-" + [Guid]::NewGuid().ToString("N") + ".tar.gz")

# The password reaches OpenSSL through an environment variable that only the
# OpenSSL process gets; it is never on a command line or in a file.
$psi = New-Object Diagnostics.ProcessStartInfo
$psi.FileName = $openssl
$psi.Arguments = "enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -pass env:PV_BACKUP_PASSWORD -in `"$Archive`" -out `"$tmp`""
$psi.UseShellExecute = $false
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true
$psi.EnvironmentVariables["PV_BACKUP_PASSWORD"] = $plain
$plain = $null

Write-Host "Decrypting..."
$proc = [Diagnostics.Process]::Start($psi)
$err = $proc.StandardError.ReadToEnd()
$proc.WaitForExit()
$psi.EnvironmentVariables.Remove("PV_BACKUP_PASSWORD")
if ($proc.ExitCode -ne 0) {
  Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue
  throw "Could not decrypt the file: wrong password, or the file is damaged. (OpenSSL said: $($err.Trim()))"
}

# ---------- unpack ----------
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
& $tar -xzf $tmp -C $Destination
$code = $LASTEXITCODE
Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue
if ($code -ne 0) { throw "Could not unpack the archive (tar exit code $code)." }

if (-not (Test-Path -LiteralPath $current)) { throw "Unpacked, but $current is missing. Is this a Project Vault backup?" }

Write-Host ""
Write-Host "Unpacked into $Destination" -ForegroundColor Green
Write-Host "Every file is in $current, at the same path it had in your projects folder."
Write-Host "Older versions are in $(Join-Path $Destination '_ProjectVault\history')."
}

# ---------- starter map ----------
if ($MakeMap) {
  $index = Join-Path $Destination "_ProjectVault\.state\index.tsv"
  $projects = @()
  if (Test-Path -LiteralPath $index) {
    $projects = Get-Content -LiteralPath $index | ForEach-Object { ($_ -split "`t")[1] } |
      Where-Object { $_ -and $_ -notlike "(*" -and $_ -notlike "_Secrets*" } | Sort-Object -Unique
  }
  $lines = @(
    "# Where each project from the Mac lives on this PC.",
    "# One line per project:  <path on the Mac, inside the projects folder> = <folder on this PC>",
    "# A relative folder is taken inside -ProjectsFolder. Lines that stay commented",
    "# out use the same path under -ProjectsFolder.",
    "#",
    "#   addalive/addalive-backend = D:\work\adda-backend",
    ""
  ) + ($projects | ForEach-Object { "# $_ = " })
  Set-Content -LiteralPath $MakeMap -Value $lines -Encoding UTF8
  Write-Host "Wrote $MakeMap with $($projects.Count) projects. Fill in the ones that live somewhere else on this PC," -ForegroundColor Green
  Write-Host "then run with -Map $MakeMap -Preview."
  return
}

# ---------- put files back ----------
if ($ProjectsFolder -or $Map) {
  if ($ProjectsFolder) {
    if (-not (Test-Path -LiteralPath $ProjectsFolder)) {
      if ($Preview -or -not $All) { throw "Projects folder not found: $ProjectsFolder" }
      New-Item -ItemType Directory -Force -Path $ProjectsFolder | Out-Null
    }
    $ProjectsFolder = (Resolve-Path -LiteralPath $ProjectsFolder).Path
  }

  # The map: longest Mac path first, so acme/shop/api wins over acme/shop.
  $routes = @()
  if ($Map) {
    if (-not (Test-Path -LiteralPath $Map)) { throw "Map file not found: $Map" }
    $n = 0
    foreach ($line in Get-Content -LiteralPath $Map) {
      $n++
      $t = $line.Trim()
      if (-not $t -or $t.StartsWith("#")) { continue }
      $eq = $t.IndexOf("=")
      if ($eq -lt 1) { Write-Warning "map line $n is not 'mac/path = folder': $t"; continue }
      $mac = $t.Substring(0, $eq).Trim().Replace("\", "/").Trim("/")
      $win = $t.Substring($eq + 1).Trim().Trim('"')
      if (-not $mac -or -not $win) { Write-Warning "map line $n is incomplete: $t"; continue }
      if (-not [IO.Path]::IsPathRooted($win)) {
        if (-not $ProjectsFolder) { Write-Warning "map line ${n}: '$win' is relative, so -ProjectsFolder is needed"; continue }
        $win = Join-Path $ProjectsFolder $win
      }
      $routes += [pscustomobject]@{ Mac = $mac; Win = $win }
    }
    $routes = @($routes | Sort-Object { $_.Mac.Length } -Descending)
  }

  $copied = 0; $kept = 0; $failed = 0; $nofolder = 0; $unmapped = 0
  if ($Preview) { Write-Host ""; Write-Host "Preview: nothing is copied." -ForegroundColor Yellow }
  Get-ChildItem -LiteralPath $current -Recurse -File -Force | ForEach-Object {
    $rel = $_.FullName.Substring($current.Length).TrimStart('\', '/').Replace("\", "/")
    $target = $null
    foreach ($r in $routes) {
      if ($rel -eq $r.Mac -or $rel.StartsWith($r.Mac + "/")) {
        $rest = $rel.Substring($r.Mac.Length).TrimStart("/")
        $target = if ($rest) { Join-Path $r.Win ($rest.Replace("/", "\")) } else { $r.Win }
        break
      }
    }
    if (-not $target) {
      if (-not $ProjectsFolder) { $unmapped++; return }
      $target = Join-Path $ProjectsFolder ($rel.Replace("/", "\"))
    }
    $folder = Split-Path -Parent $target
    if (-not (Test-Path -LiteralPath $folder) -and -not $All) {
      $nofolder++
      Write-Verbose "no folder here, skipped: $rel"
      return
    }
    if ((Test-Path -LiteralPath $target) -and -not $Overwrite) {
      $kept++
      Write-Host "  already there: $target"
      return
    }
    if ($Preview) {
      $copied++
      Write-Host "  would copy:    $rel  ->  $target"
      return
    }
    try {
      New-Item -ItemType Directory -Force -Path $folder | Out-Null
      Copy-Item -LiteralPath $_.FullName -Destination $target -Force
      $copied++
      Write-Host "  restored:      $rel  ->  $target"
    } catch {
      $failed++
      Write-Warning "could not restore ${rel}: $($_.Exception.Message)"
    }
  }
  Write-Host ""
  $verb = if ($Preview) { "would be copied" } else { "restored" }
  Write-Host "$copied $verb, $kept already there (add -Overwrite to replace them), $failed failed." -ForegroundColor Green
  if ($nofolder) { Write-Host "$nofolder skipped: their folder does not exist on this PC (clone the project, map it with -Map, or add -All). -Verbose lists them." }
  if ($unmapped) { Write-Host "$unmapped skipped: not in the map (add -ProjectsFolder for the rest)." }
}

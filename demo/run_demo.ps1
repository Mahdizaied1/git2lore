param(
    [Parameter(Mandatory = $true)][string]$WheelPath,
    [string]$WorkDir = (Join-Path $env:TEMP ("git2lore-demo-" + (Get-Date -Format "yyyyMMdd-HHmmss"))),
    [string]$TranscriptPath = "",
    [string]$VerifyReportPath = ""
)

$ErrorActionPreference = "Stop"
$DemoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Creator = Join-Path $DemoDir "create_starfield_demo.py"
$Wheel = (Resolve-Path $WheelPath).Path

if (Test-Path $WorkDir) {
    throw "WorkDir already exists: $WorkDir"
}
New-Item -ItemType Directory -Path $WorkDir | Out-Null
$WorkDir = (Resolve-Path $WorkDir).Path
$Venv = Join-Path $WorkDir "venv"
$BinDir = Join-Path $WorkDir "bin"
$SourceRepo = Join-Path $WorkDir "starfield-git"
$OutDir = Join-Path $WorkDir "starfield-lore-out"
$LoreWork = Join-Path $WorkDir "starfield-lore-work"
$LoreCli = Join-Path $BinDir "lore.exe"
New-Item -ItemType Directory -Path $BinDir | Out-Null

function Sanitize-Line([string]$Line) {
    $Line = $Line.Replace($WorkDir, "<DEMO_WORKDIR>")
    $Line = $Line.Replace($Wheel, "<WHEEL>")
    $Line = $Line.Replace($env:USERPROFILE, "<USER_HOME>")
    $Line = $Line -replace [regex]::Escape($env:USERNAME), "<USER>"
    return $Line
}

$Transcript = New-Object System.Collections.Generic.List[string]
function Log([string]$Msg) {
    $clean = Sanitize-Line $Msg
    $Transcript.Add($clean)
    Write-Host $clean
}
function Log-Command([string]$Label, [scriptblock]$Action) {
    Log ""
    Log "=== $Label ==="
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $Action 2>&1 | ForEach-Object { "$_" } | Where-Object { $_ -ne "System.Management.Automation.RemoteException" }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    foreach ($line in $out) { Log $line }
    return [pscustomobject]@{ Code = $code; Lines = $out }
}

Log "git2lore Starfield Dodger Demo (Windows PowerShell)"
Log "Platform: $([System.Runtime.InteropServices.RuntimeInformation]::OSDescription)"

$r = Log-Command "1. Create clean Python 3.12 venv and install git2lore[lore]" {
    py -3.12 -m venv $Venv
}
if ($r.Code -ne 0) { throw "Failed to create venv" }
$Py = Join-Path $Venv "Scripts\python.exe"
$G2L = Join-Path $Venv "Scripts\git2lore.exe"

$r = Log-Command "2. Install release wheel with lore extra" {
    & $Py -m pip install --quiet "${Wheel}[lore]"
    & $G2L --version
}
if ($r.Code -ne 0) { throw "Failed to install wheel" }

$r = Log-Command "3. Download pinned Lore CLI via git2lore fetch-lore (SHA-256 verified)" {
    & $G2L fetch-lore --output $LoreCli
    & $LoreCli --version
}
if ($r.Code -ne 0) { throw "Failed to fetch Lore CLI" }

$r = Log-Command "4. Create Starfield Dodger Git repository and run pre-migration self-test" {
    & $Py -B $Creator --output $SourceRepo
    & $Py -B (Join-Path $SourceRepo "src\game.py") --self-test
}
if ($r.Code -ne 0) { throw "Failed to create demo repo" }

$FpScript = @"
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob('*')):
    rel = p.relative_to(root).as_posix().encode('utf-8')
    h.update(len(rel).to_bytes(8, 'big') + rel)
    if p.is_dir():
        h.update(b'd')
    else:
        h.update(b'f' + hashlib.sha256(p.read_bytes()).digest())
print(h.hexdigest())
"@
$FpBefore = (& $Py -c $FpScript $SourceRepo).Trim()
Log "Source Git SHA-256 fingerprint (before): $FpBefore"

$null = Log-Command "5. Inspect original Git history" {
    git -C $SourceRepo log --graph --decorate --oneline --all
}

$null = Log-Command "6a. Preflight without exclusions (expected refusal for tag v0.2.0 and ORIG_HEAD)" {
    & $G2L preflight --source $SourceRepo --tip main --all-branches
}

$r = Log-Command "6b. Preflight with --all-branches --exclude-tags --exclude-other-refs" {
    & $G2L preflight --source $SourceRepo --tip main --all-branches --exclude-tags --exclude-other-refs
}
if ($r.Code -ne 0) { throw "Preflight with exclusions failed" }

$r = Log-Command "7. Migrate to offline Lore repository with lossless excluded-archive sidecar" {
    & $G2L migrate --source $SourceRepo --tip main --output $OutDir --all-branches --exclude-tags --exclude-other-refs --archive-excluded --progress
}
if ($r.Code -ne 0) { throw "Migration failed" }

$r = Log-Command "8. Independent verification via git2lore verify" {
    & $G2L verify --source $SourceRepo --tip main --output $OutDir --lore $LoreCli --all-branches --exclude-tags --exclude-other-refs --archive-excluded --progress
}
if ($r.Code -ne 0) { throw "Verification failed" }
if ($VerifyReportPath) {
    $jsonLines = $r.Lines | Where-Object { $_ -notmatch '^\[git2lore\]' }
    Set-Content -Path $VerifyReportPath -Value ($jsonLines -join "`n") -Encoding UTF8
}

$null = Log-Command "9. Inspect native Lore branches, history, and metadata" {
    & $LoreCli --offline --no-pager --repository (Join-Path $OutDir "lore") branch list
    & $LoreCli --offline --no-pager --repository (Join-Path $OutDir "lore") revision history 10 --branch main
}

$FpAfter = (& $Py -c $FpScript $SourceRepo).Trim()
Log ""
Log "=== 10. Source immutability check ==="
Log "Source Git SHA-256 fingerprint (after):  $FpAfter"
if ($FpBefore -ne $FpAfter) { throw "Source Git repository was modified!" }
Log "UNCHANGED: source Git repository is byte-identical before and after migration."

$r = Log-Command "11. Continue native development in a disposable copy of the Lore repository" {
    Copy-Item -Recurse -Path (Join-Path $OutDir "lore") -Destination $LoreWork
    & $LoreCli --offline --no-pager --repository $LoreWork sync --reset
    & $Py -B (Join-Path $LoreWork "src\game.py") --self-test
    & $Py -B $Creator --apply-lore-feature $LoreWork
    & $Py -B (Join-Path $LoreWork "src\game.py") --self-test
    Push-Location $LoreWork
    try {
        & $LoreCli --offline --no-pager stage src/game.py CHANGELOG_LORE.md
        & $LoreCli --offline --no-pager commit "Enable energy shields for v0.3.0"
        & $LoreCli --offline --no-pager revision history 5 --branch main
    } finally {
        Pop-Location
    }
}
if ($r.Code -ne 0) { throw "Post-migration native Lore development step failed" }

Log ""
Log "DEMO RESULT: PASS"
if ($TranscriptPath) {
    Set-Content -Path $TranscriptPath -Value ($Transcript -join "`n") -Encoding UTF8
}

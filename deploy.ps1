[CmdletBinding()]
param(
    [string]$SshTarget = $(if ($env:VHF_SSH_TARGET) { $env:VHF_SSH_TARGET } else { "ralph@rpi-server4" })
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$remoteDirectory = "/home/ralph/vhf-history"
$ssh = (Get-Command ssh -ErrorAction Stop).Source
$scp = (Get-Command scp -ErrorAction Stop).Source

$requiredPaths = @(
    "pyproject.toml",
    "README.md",
    "keywords.ini",
    "vhf_history",
    "web",
    "deploy\vhf-history.service"
)
foreach ($relativePath in $requiredPaths) {
    if (-not (Test-Path -LiteralPath (Join-Path $projectRoot $relativePath))) {
        throw "Required deployment file not found: $relativePath"
    }
}

$remoteDestination = "{0}:{1}/" -f $SshTarget, $remoteDirectory
$sources = @(
    (Join-Path $projectRoot "pyproject.toml"),
    (Join-Path $projectRoot "README.md"),
    (Join-Path $projectRoot "keywords.ini"),
    (Join-Path $projectRoot "vhf_history"),
    (Join-Path $projectRoot "web"),
    (Join-Path $projectRoot "deploy\vhf-history.service")
)

Write-Host "Preparing $SshTarget`:$remoteDirectory"
& $ssh -o BatchMode=yes $SshTarget "mkdir -p '$remoteDirectory'"
if ($LASTEXITCODE -ne 0) {
    throw "Could not prepare the remote project directory (ssh exit $LASTEXITCODE)."
}

Write-Host "Copying application files..."
& $scp -r @sources $remoteDestination
if ($LASTEXITCODE -ne 0) {
    throw "Could not copy project files (scp exit $LASTEXITCODE)."
}

$remoteSetup = @"
set -eu
cd '$remoteDirectory'
sudo apt-get update
sudo apt-get install -y libportaudio2 python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install '.[transcription]'
sudo install -o root -g root -m 0644 '$remoteDirectory/vhf-history.service' /etc/systemd/system/vhf-history.service
sudo systemctl daemon-reload
sudo systemctl enable vhf-history.service
sudo systemctl restart vhf-history.service
sudo systemctl is-active --quiet vhf-history.service
echo 'VHF History service is active.'
"@
$remoteSetup = $remoteSetup.Replace("`r`n", "`n")

Write-Host "Installing dependencies and starting the service (sudo may request your Pi password)..."
& $ssh -t -o BatchMode=yes $SshTarget $remoteSetup
if ($LASTEXITCODE -ne 0) {
    throw "Remote setup failed (ssh exit $LASTEXITCODE). Check the command output above."
}

$healthHost = $SshTarget.Substring($SshTarget.LastIndexOf("@") + 1)
$healthUrl = "http://${healthHost}:8000/api/status"
$status = $null
for ($attempt = 0; $attempt -lt 10 -and $null -eq $status; $attempt++) {
    try {
        $status = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 5
    }
    catch {
        if ($attempt -lt 9) {
            Start-Sleep -Seconds 2
        }
    }
}

if ($null -eq $status) {
    Write-Warning "Service is active, but its web status endpoint did not respond at $healthUrl."
    exit 1
}

if ($status.running) {
    Write-Host "Audio capture is running on channel $($status.channel)."
}
else {
    $reason = $status.error
    if (-not $reason) {
        $reason = $status.startup_error
    }
    Write-Warning "The web app is running, but audio capture is not. Check the selected input in the web interface. $reason"
}

Write-Host "Open http://${healthHost}:8000/ on your LAN."

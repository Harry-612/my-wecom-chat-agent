[CmdletBinding()]
param([string]$StateDirectory = $env:DS_LOCAL_STATE)

$ErrorActionPreference = "Stop"
$repository = Split-Path -Parent $PSScriptRoot
if (-not $StateDirectory) {
    $StateDirectory = Join-Path (Split-Path -Parent $repository) "my-wecom-chat-agent-local"
}
$StateDirectory = (Resolve-Path -LiteralPath $StateDirectory).Path
foreach ($requiredFile in @("config/credentials.local.json", "config/participants.json", "data/archive.db", "data/team.db")) {
    if (-not (Test-Path -LiteralPath (Join-Path $StateDirectory $requiredFile) -PathType Leaf)) {
        throw "Missing snapshot file: $requiredFile. See docs/local-run.md."
    }
}
$env:DS_LOCAL_STATE = $StateDirectory.Replace('\', '/')
$composeArgs = @("compose", "--project-directory", $repository, "-f", (Join-Path $repository "compose.yaml"))
docker info --format '{{.ServerVersion}}' | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Start Docker Desktop and wait for the Linux engine." }
docker image inspect wecom-agent:local-20261116 --format '{{.Id}}' 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    $composeArgs += @("-f", (Join-Path $repository "compose.cached-local.yaml"), "up", "-d", "--no-build", "--pull", "never", "team", "gateway")
} else {
    $composeArgs += @("up", "-d", "--build", "team", "gateway")
}
& docker @composeArgs
if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed." }
Write-Host "http://127.0.0.1:18790/app"

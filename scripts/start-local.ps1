[CmdletBinding()]
param(
    [string]$StateDirectory = $env:DS_LOCAL_STATE,
    [string]$BackupArchive,
    [ValidateRange(1024,65535)][int]$Port = 18790,
    [switch]$Rebuild
)

$ErrorActionPreference = "Stop"
$repository = Split-Path -Parent $PSScriptRoot
if (-not $StateDirectory) {
    $StateDirectory = Join-Path (Split-Path -Parent $repository) "my-wecom-chat-agent-local"
}
$StateDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($StateDirectory)
docker info --format '{{.ServerVersion}}' | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Start Docker Desktop and wait for the Linux engine." }

$hasState = (Test-Path -LiteralPath $StateDirectory) -and
    @(Get-ChildItem -LiteralPath $StateDirectory -Force).Count -gt 0
if ($BackupArchive -and $hasState) {
    throw "Restore requires a new or empty state directory. Specify -StateDirectory with a new path."
}
if (-not $hasState) {
    $parent = Split-Path -Parent $StateDirectory
    $leaf = Split-Path -Leaf $StateDirectory
    if (-not $parent -or -not $leaf) { throw "Choose a named folder for local state." }
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    $runArgs = @("run", "--rm", "--network", "none", "--mount", "type=bind,source=$parent,target=/state-parent")
    $setupArgs = @("init", "--state", "/state-parent/$leaf")
    if ($BackupArchive) {
        $archive = (Resolve-Path -LiteralPath $BackupArchive).Path
        if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) { throw "Backup archive must be a file." }
        $archiveParent = Split-Path -Parent $archive
        $archiveName = Split-Path -Leaf $archive
        $runArgs += @("--mount", "type=bind,source=$archiveParent,target=/backup,readonly")
        $setupArgs = @("restore", "--archive", "/backup/$archiveName", "--state", "/state-parent/$leaf")
    }
    docker build --target setup --tag my-wecom-chat-agent-setup:local $repository
    if ($LASTEXITCODE -ne 0) { throw "Could not build the state setup image." }
    & docker @runArgs my-wecom-chat-agent-setup:local @setupArgs
    if ($LASTEXITCODE -ne 0) { throw "Local state initialization failed." }
}

foreach ($requiredFile in @("config/credentials.local.json", "config/participants.json", "data/archive.db", "data/team.db")) {
    if (-not (Test-Path -LiteralPath (Join-Path $StateDirectory $requiredFile) -PathType Leaf)) {
        throw "Missing snapshot file: $requiredFile. See docs/local-run.md."
    }
}
$env:DS_LOCAL_STATE = $StateDirectory.Replace('\', '/')
$env:TEAM_PORT = [string]$Port
$composeArgs = @("compose", "--project-directory", $repository, "-f", (Join-Path $repository "compose.yaml"))
docker image inspect wecom-agent:local-20261116 --format '{{.Id}}' 2>$null | Out-Null
if ($LASTEXITCODE -eq 0 -and -not $Rebuild) {
    $composeArgs += @("-f", (Join-Path $repository "compose.cached-local.yaml"), "up", "-d", "--no-build", "--pull", "never", "team", "gateway")
} else {
    $composeArgs += @("up", "-d", "--build", "team", "gateway")
}
& docker @composeArgs
if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed." }
Write-Host "http://127.0.0.1:$Port/app"
Write-Host "Local login files: $StateDirectory/local-login.json and $StateDirectory/role-logins.json"

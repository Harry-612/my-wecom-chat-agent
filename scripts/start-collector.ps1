[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$CredentialFile,
    [string]$StateDirectory = $env:DS_LOCAL_STATE,
    [string]$WindowsEgressInterface,
    [string]$WindowsEgressPython,
    [ValidateRange(1024,65535)][int]$WindowsEgressPort,
    [switch]$DisableWindowsEgress
)
$ErrorActionPreference = "Stop"
$repository = Split-Path -Parent $PSScriptRoot
if (-not $StateDirectory) {
    $StateDirectory = Join-Path (Split-Path -Parent $repository) "my-wecom-chat-agent-local"
}
$StateDirectory = (Resolve-Path -LiteralPath $StateDirectory).Path
if (-not (Test-Path -LiteralPath (Join-Path $StateDirectory "data/archive.db") -PathType Leaf)) {
    throw "Provide the local workbench state directory."
}
$source = (Resolve-Path -LiteralPath $CredentialFile).Path
$cfg = (Get-Content -Raw -Encoding UTF8 -LiteralPath $source | ConvertFrom-Json).wecom_archive
if (-not $cfg.corpid -or -not $cfg.secret -or -not $cfg.private_key_path) { throw "Incomplete archive configuration." }
$keyFile = [string]$cfg.private_key_path
if (-not [IO.Path]::IsPathRooted($keyFile)) {
    $keyFile = Join-Path (Split-Path -Parent $source) $keyFile
}
$keyFile = (Resolve-Path -LiteralPath $keyFile).Path
$privateDir = Join-Path $StateDirectory "collector"
[void][IO.Directory]::CreateDirectory($privateDir)
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetAccessRuleProtection($true, $false)
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().User
foreach ($sid in @($identity, [Security.Principal.SecurityIdentifier]::new("S-1-5-18"))) {
    $rule = [Security.AccessControl.FileSystemAccessRule]::new($sid,"FullControl","ContainerInherit,ObjectInherit","None","Allow")
    $acl.SetAccessRule($rule)
}
$currentAcl = Get-Acl -LiteralPath $privateDir
function Get-DirectoryRules($security) {
    $security.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) |
        ForEach-Object { '{0}|{1}|{2}|{3}|{4}' -f $_.IdentityReference, $_.AccessControlType, [int]$_.FileSystemRights, $_.InheritanceFlags, $_.PropagationFlags } |
        Sort-Object
}
if (-not $currentAcl.AreAccessRulesProtected -or
    (Compare-Object @(Get-DirectoryRules $currentAcl) @(Get-DirectoryRules $acl))) {
    $directory = [IO.DirectoryInfo]::new($privateDir)
    if ($PSVersionTable.PSEdition -eq "Core") {
        [IO.FileSystemAclExtensions]::SetAccessControl($directory,$acl)
    } else {
        $directory.SetAccessControl($acl)
    }
}
$archiveCredentials = @{corpid=$cfg.corpid; secret=$cfg.secret; private_key_path="private.pem"}
$egressFile = Join-Path $privateDir "egress.json"
if ($DisableWindowsEgress -and $WindowsEgressInterface) { throw "Choose either enabling or disabling the Windows egress." }
if ($DisableWindowsEgress -or $WindowsEgressInterface -or (Test-Path -LiteralPath $egressFile)) {
    $options = @{PrivateDirectory=$privateDir; InterfaceName=$WindowsEgressInterface; PythonwPath=$WindowsEgressPython; Disable=$DisableWindowsEgress}
    if ($PSBoundParameters.ContainsKey("WindowsEgressPort")) { $options["Port"] = $WindowsEgressPort }
    & (Join-Path $PSScriptRoot "manage-collector-egress.ps1") @options
    if (-not $DisableWindowsEgress) {
        $relay = Get-Content -LiteralPath $egressFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $archiveCredentials["egress_proxy"] = "http://host.docker.internal:" + [int]$relay.listen_port
        $archiveCredentials["egress_auth"] = $relay.proxy_user + ":" + $relay.proxy_password
    }
}
$configJson = @{wecom_archive=$archiveCredentials} | ConvertTo-Json
[IO.File]::WriteAllText((Join-Path $privateDir "credentials.json"), $configJson)
[IO.File]::WriteAllBytes((Join-Path $privateDir "private.pem"),[IO.File]::ReadAllBytes($keyFile))
$env:DS_LOCAL_STATE = $StateDirectory.Replace('\','/')
$composeArgs = @("compose","--project-directory",$repository,"-f",(Join-Path $repository "compose.yaml"),"-f",(Join-Path $repository "compose.collector.yaml"))
docker image inspect wecom-agent:local-20261116 --format '{{.Id}}' 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    $env:WECOM_COLLECTOR_IMAGE = "wecom-agent:local-20261116"
    $composeArgs += @("up","-d","--no-deps","--no-build","--pull","never","collector")
} else {
    $composeArgs += @("up","-d","--no-deps","--build","collector")
}
& docker @composeArgs
if ($LASTEXITCODE -ne 0) { throw "Collector startup failed." }
Write-Host "Collector started. See reports/collector-status.json for the last WeCom response."

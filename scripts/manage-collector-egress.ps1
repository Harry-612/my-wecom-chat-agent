# Manage the current user's optional loopback relay for one collector directory.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PrivateDirectory,
    [string]$InterfaceName,
    [ValidateRange(1024,65535)][int]$Port = 18791,
    [string]$PythonwPath,
    [switch]$Disable
)

$ErrorActionPreference = "Stop"
$privatePath = (Resolve-Path -LiteralPath $PrivateDirectory).Path
$relayConfig = Join-Path $privatePath "egress.json"
$relayScript = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "wecom_egress.py")).Path
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $installation = [Text.Encoding]::UTF8.GetBytes($identity.User.Value + "|" + $privatePath.ToLowerInvariant())
    $suffix = [BitConverter]::ToString($hash.ComputeHash($installation)).Replace("-", "").Substring(0,16)
} finally { $hash.Dispose() }
$arguments = '-I -B "' + $relayScript + '" --config-file "' + $relayConfig + '"'
$startupDirectory = [Environment]::GetFolderPath("Startup")
if (-not $startupDirectory) { throw "Cannot locate this user's Startup directory." }
$link = Join-Path $startupDirectory ("WeComArchive-Egress-" + $suffix + ".lnk")
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$hasShortcut = Test-Path -LiteralPath $link -PathType Leaf
if ($hasShortcut -and ($shortcut.Arguments -cne $arguments -or (Split-Path -Leaf $shortcut.TargetPath) -ine "pythonw.exe")) {
    throw "The Startup entry belongs to a different application."
}
$running = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object {
    $_.CommandLine -and $_.CommandLine.EndsWith($arguments) -and
    (-not $hasShortcut -or $_.ExecutablePath -ieq $shortcut.TargetPath)
})
if ($Disable) {
    if ($hasShortcut) { Remove-Item -LiteralPath $link }
    foreach ($worker in $running) { Stop-Process -Id $worker.ProcessId -ErrorAction Stop }
    if (Test-Path -LiteralPath $relayConfig) { Remove-Item -LiteralPath $relayConfig }
    return
}
$existing = $null
if (Test-Path -LiteralPath $relayConfig -PathType Leaf) {
    $existing = Get-Content -Raw -Encoding UTF8 -LiteralPath $relayConfig | ConvertFrom-Json
}
if (-not $InterfaceName -and -not $existing) { return }
if (-not $PythonwPath) {
    if ($hasShortcut) { $PythonwPath = $shortcut.TargetPath }
    else { $PythonwPath = (Get-Command pythonw.exe -CommandType Application -ErrorAction Stop).Source }
}
$PythonwPath = (Resolve-Path -LiteralPath $PythonwPath).Path
if ((Split-Path -Leaf $PythonwPath) -ine "pythonw.exe") { throw "Specify pythonw.exe for the background relay." }
if ($InterfaceName) {
    $adapter = @(Get-NetAdapter -Physical | Where-Object { $_.Name -eq $InterfaceName })
} else {
    $adapter = @(Get-NetAdapter -Physical | Where-Object { $_.InterfaceGuid -eq $existing.interface_guid })
}
if ($adapter.Count -ne 1 -or $adapter[0].Status -ne "Up") {
    throw "The selected physical network adapter is unavailable."
}
if ($existing -and -not $PSBoundParameters.ContainsKey("Port")) { $Port = [int]$existing.listen_port }
if ($Port -lt 1024 -or $Port -gt 65535) { throw "Invalid relay port." }

if ($existing -and $existing.proxy_user -ceq "archive" -and $existing.proxy_password -cmatch "^[0-9A-F]{64}$") {
    $password = $existing.proxy_password
} else {
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] 32
        $rng.GetBytes($bytes)
        $password = [BitConverter]::ToString($bytes).Replace("-", "")
    } finally { $rng.Dispose() }
}
$config = [ordered]@{
    listen_port = $Port
    interface_index = [int]$adapter[0].ifIndex
    interface_guid = [string]$adapter[0].InterfaceGuid
    proxy_user = "archive"
    proxy_password = $password
}
$needed = -not $existing -or $existing.listen_port -ne $Port -or
          $existing.interface_index -ne $config.interface_index -or
          $existing.interface_guid -ne $config.interface_guid -or
          $existing.proxy_password -cne $password -or $existing.proxy_user -cne "archive"
$listener = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($listener.Count -and ($listener.Count -ne 1 -or $listener[0].LocalAddress -ne "127.0.0.1" -or
    $listener[0].OwningProcess -notin @($running | ForEach-Object ProcessId))) {
    throw "The requested relay port is occupied."
}
if ($needed) {
    $pending = Join-Path $privatePath ("egress-" + [guid]::NewGuid().ToString("N") + ".tmp")
    try {
        [IO.File]::WriteAllText($pending, ($config | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
        if ($existing) { [IO.File]::Replace($pending, $relayConfig, [Management.Automation.Language.NullString]::Value) }
        else { [IO.File]::Move($pending, $relayConfig) }
    } finally {
        if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending }
    }
}
if ($needed -or ($hasShortcut -and $shortcut.TargetPath -ine $PythonwPath)) {
    foreach ($worker in $running) {
        $process = Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue
        if ($process) {
            Stop-Process -InputObject $process -ErrorAction Stop
            if (-not $process.WaitForExit(10000)) { throw "The previous collector relay is still stopping." }
        }
    }
    $running = @()
}
if (-not $hasShortcut -or $shortcut.TargetPath -ine $PythonwPath) {
    $shortcut.TargetPath = $PythonwPath
    $shortcut.Arguments = $arguments
    $shortcut.WorkingDirectory = $privatePath
    $shortcut.Description = "Dedicated loopback connection to the WeCom archive API"
    $shortcut.Save()
}
if (-not $running.Count) {
    Start-Process -FilePath $PythonwPath -ArgumentList $arguments -WorkingDirectory $privatePath -WindowStyle Hidden
}

# A listening socket alone could belong to another process. Verify our relay's
# challenge on loopback, without transmitting credentials or opening an uplink.
$deadline = (Get-Date).AddSeconds(15)
do {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $client.ReceiveTimeout = 1000
        $client.Connect("127.0.0.1", $Port)
        $stream = $client.GetStream()
        $head = [Text.Encoding]::ASCII.GetBytes("CONNECT qyapi.weixin.qq.com:443 HTTP/1.1`r`nHost: qyapi.weixin.qq.com:443`r`n`r`n")
        $stream.Write($head, 0, $head.Length)
        $reader = [IO.StreamReader]::new($stream)
        try {
            if ($reader.ReadLine() -match "^HTTP/1\.[01] 407\b") { return }
        } finally { $reader.Dispose() }
    } catch [Net.Sockets.SocketException] {
    } catch [IO.IOException] {
    } finally { $client.Dispose() }
    Start-Sleep -Milliseconds 350
} while ((Get-Date) -lt $deadline)
throw "The collector relay did not start. Check the user Startup entry and the selected adapter."

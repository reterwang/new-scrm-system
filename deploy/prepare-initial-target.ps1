param([string]$Root = 'C:\xiake-agent')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$archive = Join-Path $Root 'incoming\xiake-release.tar.gz'
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLower() -ne 'f4f1ec08c040ce44b91ef668da74912471d89c84f501339a151de544c7347433') { throw 'Release archive hash mismatch' }
$source = Join-Path $Root 'incoming\release-20261221-203158'
if (Test-Path $source) { throw 'Release target exists' }
New-Item -ItemType Directory -Path $source | Out-Null
& tar.exe -xzf $archive -C $source
if ($LASTEXITCODE -ne 0) { throw 'Release extraction failed' }
$expected = 'fc09fb0cedc3b9a717e14c238f9a7973c1f6f0d1b141cc754c3e21969850f5b1'
if ((Get-FileHash (Join-Path $source 'XiakeAgent.exe')).Hash.ToLower() -ne $expected) { throw 'EXE hash mismatch' }
foreach ($directory in @('gateway', 'deploy\slots\blue', 'deploy\slots\green')) {
    $target = Join-Path $Root $directory
    if (Test-Path $target) { throw "Target must be new: $target" }
    Copy-Item -LiteralPath $source -Destination $target -Recurse
}
$version = '20261221-203158'
foreach ($slot in @('blue', 'green')) {
    $marker = @{slot = $slot; version = $version; stagedAt = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()}
    [IO.File]::WriteAllText((Join-Path $Root "deploy\slots\$slot\slot.json"), ($marker | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
}
foreach ($component in @('manager', 'workbench')) {
    Copy-Item (Join-Path $source 'static') (Join-Path $Root "deploy\frontend\$component\$version") -Recurse
}
$common = @{data_dir = (Join-Path $Root 'data'); deploy_dir = (Join-Path $Root 'deploy'); public_url = 'http://10.238.123.62:18300'}
[IO.File]::WriteAllText((Join-Path $Root 'config\shared.json'), ($common | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
foreach ($mode in @('gateway', 'blue', 'green')) {
    $value = $common.Clone()
    if ($mode -eq 'gateway') {
        $value.gateway = @{host = '0.0.0.0'; port = 18300; log_file = (Join-Path $Root 'logs\gateway.log')}
    }
    else {
        $port = if ($mode -eq 'blue') { 18301 } else { 18302 }
        $value.backend = @{host = '127.0.0.1'; port = $port; instance_id = "$mode-$version"; trust_gateway = $true; log_file = (Join-Path $Root "logs\$mode.log")}
    }
    [IO.File]::WriteAllText((Join-Path $Root "config\$mode.json"), ($value | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
}
$active = @{public = @{host = '10.238.123.62'; port = 18300}; backend = @{slot = 'blue'; version = $version; port = 18301; instanceId = "blue-$version"; activationId = [Guid]::NewGuid().ToString('N')}; businessEnabled = $false; manager = $version; workbench = $version}
[IO.File]::WriteAllText((Join-Path $Root 'deploy\active.json'), ($active | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
Copy-Item (Join-Path $Root 'data\app.db') (Join-Path $Root 'backups\app-before-initialize.db')
& (Join-Path $Root 'gateway\XiakeAgent.exe') initialize-data --config (Join-Path $Root 'config\shared.json')
if ($LASTEXITCODE -ne 0) { throw 'Offline initialization failed' }
[pscustomobject]@{root = $Root; version = $version; exeHash = (Get-FileHash (Join-Path $Root 'gateway\XiakeAgent.exe')).Hash.ToLower(); businessEnabled = $false; backendPorts = @(18301, 18302)} | ConvertTo-Json -Compress

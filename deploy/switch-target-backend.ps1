param(
    [ValidateSet('blue', 'green')][string]$Slot,
    [switch]$Rollback,
    [string]$Root = 'C:\xiake-agent'
)
$ErrorActionPreference = 'Stop'
$executable = Join-Path $Root 'gateway\XiakeAgent.exe'
$config = Join-Path $Root 'config\shared.json'
if ($Rollback) {
    & $executable deploy --config $config rollback backend
}
elseif ($Slot) {
    & $executable deploy --config $config activate-backend $Slot
}
else { throw 'Specify -Slot blue, -Slot green or -Rollback' }
if ($LASTEXITCODE -ne 0) { throw "Backend switch failed with exit code $LASTEXITCODE" }

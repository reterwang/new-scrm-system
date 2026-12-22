param(
    [ValidateSet('Enable', 'Pause')][string]$Action,
    [string]$Root = 'C:\xiake-agent'
)
$ErrorActionPreference = 'Stop'
if (!$Action) { throw 'Specify -Action Enable or -Action Pause' }
function Lock-File([string]$Path) {
    $stream = [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
    if ($stream.Length -eq 0) { $stream.WriteByte(0); $stream.Flush() }
    while ($true) {
        try { $stream.Lock(0, 1); return $stream }
        catch [IO.IOException] { Start-Sleep -Milliseconds 100 }
    }
}
$configurationLock = $null
$activityLock = $null
try {
    $configurationLock = Lock-File (Join-Path $Root 'deploy\backend.lock')
    $activityLock = Lock-File (Join-Path $Root 'data\activity.lock')
    $path = Join-Path $Root 'deploy\active.json'
    $value = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
    $enabled = $Action -eq 'Enable'
    $value | Add-Member -NotePropertyName businessEnabled -NotePropertyValue $enabled -Force
    $value.backend | Add-Member -NotePropertyName activationId -NotePropertyValue ([Guid]::NewGuid().ToString('N')) -Force
    $temporary = $path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    [IO.File]::WriteAllText($temporary, ($value | ConvertTo-Json -Depth 20), [Text.UTF8Encoding]::new($false))
    $backup = Join-Path $Root ('backups\active-before-' + [Guid]::NewGuid().ToString('N') + '.json')
    [IO.File]::Replace($temporary, $path, $backup)
    [pscustomobject]@{ BusinessEnabled = $enabled; Slot = $value.backend.slot; Instance = $value.backend.instanceId }
}
finally {
    if ($activityLock) { $activityLock.Unlock(0, 1); $activityLock.Dispose() }
    if ($configurationLock) { $configurationLock.Unlock(0, 1); $configurationLock.Dispose() }
}

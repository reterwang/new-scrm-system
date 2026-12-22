param([string]$Root = 'C:\xiake-agent')
$ErrorActionPreference = 'Stop'
$definitions = @(
    @{ Name = 'xiake-agent-gateway'; Directory = 'gateway'; Mode = 'gateway'; Config = 'gateway.json' },
    @{ Name = 'xiake-agent-blue'; Directory = 'deploy\slots\blue'; Mode = 'backend'; Config = 'blue.json' },
    @{ Name = 'xiake-agent-green'; Directory = 'deploy\slots\green'; Mode = 'backend'; Config = 'green.json' }
)
foreach ($definition in $definitions) {
    $directory = Join-Path $Root $definition.Directory
    $executable = Join-Path $directory 'XiakeAgent.exe'
    $configuration = Join-Path $Root ('config\' + $definition.Config)
    if (!(Test-Path -LiteralPath $executable) -or !(Test-Path -LiteralPath $configuration)) {
        throw "Missing executable or configuration for $($definition.Name)"
    }
    if (Get-ScheduledTask -TaskName $definition.Name -ErrorAction SilentlyContinue) {
        throw "Task already exists. Inspect it before changing: $($definition.Name)"
    }
}
foreach ($definition in $definitions) {
    $directory = Join-Path $Root $definition.Directory
    $action = New-ScheduledTaskAction -Execute (Join-Path $directory 'XiakeAgent.exe') -Argument ($definition.Mode + ' --config "' + (Join-Path $Root ('config\' + $definition.Config)) + '"') -WorkingDirectory $directory
    $settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $definition.Name -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $settings -User 'SYSTEM' -RunLevel Highest -Description 'Xiake Agent isolated gateway and red-green backend' | Out-Null
    Start-ScheduledTask -TaskName $definition.Name
}
Get-ScheduledTask -TaskName 'xiake-agent-*' | Select-Object TaskName,State

#Requires -Version 7.2
# Windows standalone skill. The installation, never PATH or a caller, selects Python.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $IsWindows -or $args.Count -lt 1) { throw 'loki_windows_command_required' }
$root = (Get-Location).ProviderPath
$runtime = Join-Path $root '.agents/skills/loki/runtime'
if ($PSScriptRoot -ine $runtime) { throw 'loki_installation_workspace_required' }

function Get-LokiInstalledFile([string] $Name) {
    $path = [IO.Path]::GetFullPath((Join-Path $root $Name))
    $part = [IO.Path]::GetPathRoot($path)
    foreach ($child in [IO.Path]::GetRelativePath($part, $path).Split([IO.Path]::DirectorySeparatorChar)) {
        $part = Join-Path $part $child
        if ([IO.File]::GetAttributes($part) -band [IO.FileAttributes]::ReparsePoint) { throw 'loki_installation_link' }
    }
    if (-not [IO.File]::Exists($path)) { throw 'loki_installation_file_required' }
    return $path
}

$record = Get-Content -Raw -LiteralPath (Get-LokiInstalledFile 'installation-result.json') | ConvertFrom-Json
$owner = Get-Content -Raw -LiteralPath (Get-LokiInstalledFile '.loki-install-owner.json') | ConvertFrom-Json
$python = Get-LokiInstalledFile '.venv/Scripts/python.exe'
$config = Get-LokiInstalledFile 'loki.json'
if ($record.status -cne 'PASS' -or $record.mode -cne 'skill' -or
    $record.schema_version -cne 'loki.installation-result.v1' -or $owner.schema_version -cne 'loki.install-owner.v1' -or
    $record.source_identity -cnotmatch '^[0-9a-f]{64}$' -or $record.source_identity -cne $owner.source_identity -or
    $record.workspace -ine $root -or $owner.workspace -ine $root -or $record.config -ine $config -or
    $record.installed_runtime -ine $runtime -or $owner.environment -ine (Join-Path $root '.venv') -or
    $record.python -ine $python) { throw 'loki_installation_mismatch' }

$fixed = @('.venv/Scripts/python.exe', '.venv/pyvenv.cfg', '.agents/skills/loki/runtime/source-manifest.json',
           '.agents/skills/loki/SKILL.md')
foreach ($name in $fixed) {
    $file = Get-LokiInstalledFile $name
    if ($record.launcher_files.$name -ine (Get-FileHash -LiteralPath $file).Hash) { throw 'loki_installation_changed' }
}

$verb = $args[0]
$rest = @($args | Select-Object -Skip 1)
foreach ($item in $rest) {
    if ($item -match '^--([a-z-]+)(=|$)' -and
        ('workspace'.StartsWith($Matches[1]) -or 'config'.StartsWith($Matches[1]))) { throw 'loki_workspace_fixed' }
}
if ($verb -ceq 'first') {
    $entry = 'first_run.py'
    $options = @('--workspace', $root)
} elseif ($verb -cin 'doctor','prepare','read','submit','remember','memory','status','continuation','draft') {
    $entry = 'loki.py'
    $options = @('--config', $config, $verb)
} else { throw 'loki_unknown_command' }
$manifest = Get-Content -Raw -LiteralPath (Get-LokiInstalledFile '.agents/skills/loki/runtime/source-manifest.json') | ConvertFrom-Json
$scriptPath = Get-LokiInstalledFile ".agents/skills/loki/runtime/$entry"
if ($record.version -cne $manifest.version) { throw 'loki_version_mismatch' }
foreach ($module in 'loki.py','first_run.py','install.py','pipeline/source_platforms.py') {
    $file = Get-LokiInstalledFile ".agents/skills/loki/runtime/$module"
    $row = @($manifest.files | Where-Object source_path -CEQ $module)
    if ($row.Count -ne 1 -or $row[0].export_sha256 -ine (Get-FileHash -LiteralPath $file).Hash) {
        throw 'loki_program_mismatch'
    }
}
$start = [Diagnostics.ProcessStartInfo]::new($python)
$start.WorkingDirectory = $root
$start.UseShellExecute = $false
$start.RedirectStandardOutput = $true
$start.StandardOutputEncoding = [Text.Encoding]::UTF8
foreach ($name in 'PYTHONHOME','PYTHONPATH','PYTHONSTARTUP','PYTHONUSERBASE') {
    $null = $start.Environment.Remove($name)
}
$start.Environment['PYTHONNOUSERSITE'] = '1'
foreach ($item in (@('-B','-s','-E','-X','utf8',$scriptPath) + $options + $rest)) {
    $start.ArgumentList.Add($item)
}
$process = [Diagnostics.Process]::Start($start)
try {
    while ($null -ne ($line = $process.StandardOutput.ReadLine())) { Write-Output $line }
    $process.WaitForExit()
    exit $process.ExitCode
} finally {
    $process.Dispose()
}

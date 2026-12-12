# Keep both Windows distributions on the same explicit, data-free file list.
param(
    [Parameter(Mandatory = $true)][string]$Destination,
    [switch]$Installed
)
$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$modelRelative = 'vendor\uvr-headless-master\models\MDX_Net_Models\Kim_Vocal_2.onnx'
$model = Join-Path $workspace $modelRelative
if (-not (Test-Path -LiteralPath $model -PathType Leaf) -or
    (Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash -ne 'CE74EF3B6A6024CE44211A07BE9CF8BC6D87728CC852A68AB34EB8E58CDE9C8B') {
    throw 'Kim Vocal 2 is missing or damaged. Use Settings > Get model in the source workspace.'
}
$desktop = Join-Path $Destination 'desktop'
$modelDestination = Join-Path $Destination $modelRelative
New-Item -ItemType Directory -Force -Path $desktop,(Split-Path -Parent $modelDestination) | Out-Null
foreach ($name in @('app.py', 'audio_jobs.py', 'kim_engine.py', 'model_store.py', 'updater.py', 'VERSION', 'LICENSE', 'NOTICE')) {
    Copy-Item -LiteralPath (Join-Path $workspace $name) -Destination $Destination
}
Copy-Item -LiteralPath (Join-Path $workspace 'static') -Destination $Destination -Recurse
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'backend.py') -Destination $desktop
Copy-Item -LiteralPath $model -Destination $modelDestination
Set-Content -LiteralPath (Join-Path $desktop 'shared-runtime.txt') -Value 'Use DirectML with CPU fallback.' -Encoding ascii
if ($Installed) {
    Set-Content -LiteralPath (Join-Path $desktop 'installed-runtime.txt') -Value 'Installed by Sonder Setup.' -Encoding ascii
}

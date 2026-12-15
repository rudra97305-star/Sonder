param(
    [Parameter(Mandatory = $true)][string]$PythonInstaller,
    [Parameter(Mandatory = $true)][string]$EmbeddedPython,
    [Parameter(Mandatory = $true)][string]$PipWheel,
    [Parameter(Mandatory = $true)][string]$VCRedistributable,
    [string]$WebViewSdkRoot
)

$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$installer = (Resolve-Path -LiteralPath $PythonInstaller).Path
if ((Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash -ne 'D8DEDE5005564B408BA50317108B765ED9C3C510342A598F9FD42681CBE0648B') {
    throw 'Expected the official 64-bit Python 3.10.11 installer.'
}
$embedded = (Resolve-Path -LiteralPath $EmbeddedPython).Path
$pip = (Resolve-Path -LiteralPath $PipWheel).Path
$vc = (Resolve-Path -LiteralPath $VCRedistributable).Path
if ((Get-FileHash -LiteralPath $embedded -Algorithm SHA256).Hash -ne '608619F8619075629C9C69F361352A0DA6ED7E62F83A0E19C63E0EA32EB7629D' -or
    (Get-FileHash -LiteralPath $pip -Algorithm SHA256).Hash -ne '9655943313A94722B7774661C21049070F6BBB0A1516BF02F7C8D5D9201514CD') {
    throw 'Expected the official embedded Python 3.10.11 archive and pip 25.3 wheel.'
}
if ((Get-FileHash -LiteralPath $vc -Algorithm SHA256).Hash -ne '9C02C9ED120F671B900E6B9471D890E3B2414117A7E53F4AE2E855466FA2B7C9') {
    throw 'Expected the official Microsoft x64 Visual C++ Redistributable shipped with this setup.'
}

$staging = Join-Path $workspace ('work\share-' + [guid]::NewGuid().ToString('N').Substring(0,8))
$package = Join-Path $staging 'Sonder'
$desktop = Join-Path $package 'desktop'
$installers = Join-Path $package 'installers'
New-Item -ItemType Directory -Path $installers -Force | Out-Null
& (Join-Path $PSScriptRoot 'stage-app.ps1') -Destination $package
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'share\setup-share.ps1'),(Join-Path $PSScriptRoot 'share\check-runtime.py') -Destination $desktop
foreach ($name in @('Setup Sonder.cmd', 'READ ME.txt', 'requirements.txt')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "share\$name") -Destination $package
}

Copy-Item -LiteralPath $installer -Destination (Join-Path $installers 'python-3.10.11-amd64.exe')
Copy-Item -LiteralPath $embedded -Destination (Join-Path $installers 'python-3.10.11-embed-amd64.zip')
Copy-Item -LiteralPath $pip -Destination (Join-Path $installers 'pip-25.3-py3-none-any.whl')
Copy-Item -LiteralPath $vc -Destination (Join-Path $installers 'vc_redist.x64.exe')
$shareBuild = @{
    RelativeOnly = $true
    ExecutablePath = Join-Path $package 'Sonder.exe'
}
if ($WebViewSdkRoot) { $shareBuild['WebViewSdkRoot'] = $WebViewSdkRoot }
& (Join-Path $PSScriptRoot 'build.ps1') @shareBuild | Out-Null

$zip = Join-Path $workspace 'outputs\Sonder-for-Windows.zip'
Compress-Archive -LiteralPath $package -DestinationPath $zip -Force
Get-Item -LiteralPath $zip | Select-Object -Property @('FullName', 'Length')

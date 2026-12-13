param(
    [string]$WebViewSdkRoot = $env:SONDER_WEBVIEW_SDK,
    [string]$ExecutablePath,
    [string]$IconPath,
    [switch]$RelativeOnly
)

$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $compiler)) {
    throw 'The Windows .NET Framework C# compiler was not found.'
}

$build = Join-Path $workspace 'work\desktop-build'
$output = Join-Path $workspace 'outputs'
New-Item -ItemType Directory -Force -Path $build, $output | Out-Null

# The SDK (compile time) is distinct from the installed WebView2 Runtime.
if (-not $WebViewSdkRoot) {
    $sdkVersion = '1.0.3240.44'
    $WebViewSdkRoot = Join-Path $workspace "vendor\Microsoft.Web.WebView2.$sdkVersion"
    if (-not (Test-Path -LiteralPath (Join-Path $WebViewSdkRoot 'lib\net462\Microsoft.Web.WebView2.Core.dll'))) {
        $archive = Join-Path $build 'WebView2.zip'
        $uri = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$sdkVersion/microsoft.web.webview2.$sdkVersion.nupkg"
        Write-Host "Restoring Microsoft.Web.WebView2 $sdkVersion from NuGet..."
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $archive
            Expand-Archive -LiteralPath $archive -DestinationPath $WebViewSdkRoot -Force
        } catch {
            throw "Could not restore WebView2 from NuGet. Supply -WebViewSdkRoot for an offline build. $_"
        } finally {
            Remove-Item -LiteralPath $archive -Force -ErrorAction SilentlyContinue
        }
    }
}
$sdk = (Resolve-Path -LiteralPath $WebViewSdkRoot).Path
$coreName = 'Microsoft.Web.WebView2.Core.dll'
$formsName = 'Microsoft.Web.WebView2.WinForms.dll'
$managed = $sdk
if (Test-Path -LiteralPath (Join-Path $sdk 'lib\net462\Microsoft.Web.WebView2.Core.dll')) {
    $managed = Join-Path $sdk 'lib\net462'
}
$core = Join-Path $managed $coreName
$forms = Join-Path $managed $formsName
$loader = Join-Path $sdk 'runtimes\win-x64\native\WebView2Loader.dll'
foreach ($dependency in @($core, $forms, $loader)) {
    if (-not (Test-Path -LiteralPath $dependency -PathType Leaf)) {
        throw "Missing WebView2 dependency: $dependency"
    }
}

$version = (Get-Content -LiteralPath (Join-Path $workspace 'VERSION') -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'VERSION must contain major.minor.patch.' }
$versionSource = Join-Path $build 'Version.cs'
@(
    "[assembly: System.Reflection.AssemblyFileVersion(`"$version.0`")]",
    "[assembly: System.Reflection.AssemblyVersion(`"$version.0`")]"
) | Set-Content -LiteralPath $versionSource -Encoding ascii
$anchor = Join-Path $build 'workspace.txt'
$anchorValue = if ($RelativeOnly) { '' } else { $workspace }
[IO.File]::WriteAllText($anchor, $anchorValue, [Text.UTF8Encoding]::new($false))
$exe = if ($ExecutablePath) { $ExecutablePath } else { Join-Path $output 'Sonder.exe' }
$arguments = @(
    '/nologo', '/codepage:65001', '/target:winexe', '/platform:x64', '/optimize+', "/out:$exe",
    '/reference:System.Windows.Forms.dll', '/reference:System.Drawing.dll',
    "/reference:$core", "/reference:$forms",
    "/resource:$core,Sonder.Desktop.$coreName",
    "/resource:$forms,Sonder.Desktop.$formsName",
    "/resource:$loader,Sonder.Desktop.WebView2Loader.dll",
    "/resource:$anchor,Sonder.Desktop.workspace.txt",
    $versionSource, (Join-Path $PSScriptRoot 'SonderDesktop.cs')
)
if ($IconPath) {
    $arguments += "/win32icon:$((Resolve-Path -LiteralPath $IconPath).Path)"
}
& $compiler @arguments
if ($LASTEXITCODE -ne 0) {
    throw "Desktop compilation failed with exit code $LASTEXITCODE."
}
Get-Item -LiteralPath $exe | Select-Object -Property @('FullName', 'Length')

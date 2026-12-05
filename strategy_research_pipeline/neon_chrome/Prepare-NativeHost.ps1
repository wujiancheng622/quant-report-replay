[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PilotRoot,
    [Parameter(Mandatory)][ValidatePattern('^[a-p]{32}$')][string]$ExtensionId,
    [Parameter(Mandatory)][string]$Python
)

$ErrorActionPreference = 'Stop'
$checkout = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$root = (Resolve-Path -LiteralPath $PilotRoot).Path
$interpreter = (Resolve-Path -LiteralPath $Python).Path
$isolation = Get-Content -LiteralPath (Join-Path $root 'isolation.json') -Raw | ConvertFrom-Json
$rotation = Get-Content -LiteralPath (Join-Path $root 'gemini-web-rotation.json') -Raw | ConvertFrom-Json
if ($isolation.purpose -cne 'dual-model-test' -or $isolation.checkout -cne $checkout -or
    $rotation.browser_fresh -isnot [bool] -or !$rotation.browser_fresh -or
    $rotation.browser_account -notmatch '^[^\s@]+@[^\s@]+\.[^\s@]+$') {
    throw 'Expected this checkout, a fresh-browser pilot and a pinned account.'
}
& $interpreter -B -c 'import pandas'
if ($LASTEXITCODE -ne 0) { throw 'The pilot Python interpreter needs pandas.' }
$out = Join-Path $root ("chrome-native-" + $ExtensionId)
if (Test-Path -LiteralPath $out) { throw 'This extension already has a prepared native host.' }
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (!(Test-Path -LiteralPath $compiler -PathType Leaf)) { throw 'The Windows C# compiler was not found.' }
[IO.Directory]::CreateDirectory($out) | Out-Null
$launcher = Join-Path $out 'NeonPilotHost.exe'
& $compiler /nologo /target:winexe "/out:$launcher" (Join-Path $PSScriptRoot 'NativeLauncher.cs')
if ($LASTEXITCODE -ne 0) { throw 'Native launcher compilation failed.' }
$origin = "chrome-extension://$ExtensionId/"
$utf8 = [Text.UTF8Encoding]::new($false)
[IO.File]::WriteAllLines((Join-Path $out 'launcher.conf'),
    @($interpreter, (Join-Path $checkout 'browser_bridge.py'), $root, $origin), $utf8)
$manifest = Join-Path $out 'host.json'
$body = [ordered]@{
    name = 'com.quant_research.neon_pilot'
    description = 'Isolated Neon research pilot'
    path = $launcher
    type = 'stdio'
    allowed_origins = @($origin)
}
[IO.File]::WriteAllText($manifest, ($body | ConvertTo-Json), $utf8)
Get-Item -LiteralPath $manifest

$ErrorActionPreference = "Stop"

$exampleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = (Resolve-Path (Join-Path $exampleDir "..\..")).Path
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
$pyinstaller = Join-Path $projectRoot ".venv\Scripts\pyinstaller.exe"
$releaseDir = Join-Path $projectRoot "release"
$buildDir = Join-Path $projectRoot "build\pyinstaller"
$payloadDir = Join-Path $projectRoot "build\app-payload"
$legacyStandaloneDir = Join-Path $projectRoot "build\legacy-standalone"
$installerScript = Join-Path $projectRoot "installer\MusicDL.iss"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Virtual environment not found: $python"
}
if (-not (Test-Path -LiteralPath $pyinstaller)) {
    throw "PyInstaller not found: $pyinstaller"
}
if (-not (Test-Path -LiteralPath $installerScript)) {
    throw "Installer script not found: $installerScript"
}

$isccCandidates = @(
    $env:ISCC_PATH,
    "C:\Users\$env:USERNAME\AppData\Local\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
$iscc = $isccCandidates | Select-Object -First 1
if (-not $iscc) {
    throw "Inno Setup compiler (ISCC.exe) was not found."
}

New-Item -ItemType Directory -Force -Path $releaseDir, $buildDir, $payloadDir | Out-Null

$oldStandalone = Join-Path $releaseDir "MusicDL.exe"
if (Test-Path -LiteralPath $oldStandalone) {
    New-Item -ItemType Directory -Force -Path $legacyStandaloneDir | Out-Null
    Move-Item -LiteralPath $oldStandalone -Destination (Join-Path $legacyStandaloneDir "MusicDL.exe") -Force
}

Push-Location $exampleDir
try {
    & $pyinstaller `
        --noconfirm `
        --clean `
        --distpath $payloadDir `
        --workpath $buildDir `
        MusicDL.spec
}
finally {
    Pop-Location
}

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$payload = Join-Path $payloadDir "MusicDL.exe"
if (-not (Test-Path -LiteralPath $payload)) {
    throw "Expected application payload was not created: $payload"
}

& $iscc $installerScript
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup build failed with exit code $LASTEXITCODE"
}

$installer = Join-Path $releaseDir "MusicDL-Setup.exe"
if (-not (Test-Path -LiteralPath $installer)) {
    throw "Expected installer was not created: $installer"
}

Get-Item -LiteralPath $installer |
    Select-Object FullName, Length, LastWriteTime

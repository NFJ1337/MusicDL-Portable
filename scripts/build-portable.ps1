<#
.SYNOPSIS
构建 MusicDL-Portable 单文件 Windows x64 便携版。

.EXAMPLE
.\scripts\build-portable.ps1
.\scripts\build-portable.ps1 -Version 0.0.1 -Python .\.venv\Scripts\python.exe
#>
param(
    [string]$Version = '',
    [string]$Python = '',
    [string]$OutputDirectory = '',
    [switch]$KeepWork
)

$ErrorActionPreference = 'Stop'

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = (Get-Content -LiteralPath (Join-Path $projectRoot 'VERSION') -Raw).Trim()
}
$Version = $Version.Trim().TrimStart('v', 'V')
if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw "版本号必须为 X.Y.Z，当前为：$Version"
}

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $projectRoot 'artifacts'
}
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
$buildRoot = Join-Path $OutputDirectory 'build'
$distDir = Join-Path $buildRoot 'portable'
$workDir = Join-Path $buildRoot 'pyinstaller-portable'
$versionInfoPath = Join-Path $buildRoot "version-info-$Version.txt"

if ([string]::IsNullOrWhiteSpace($Python)) {
    $venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPython) {
        $Python = $venvPython
    }
    else {
        $command = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $command) {
            throw '找不到 Python。请使用 -Python 指定 Python 3.12+ 可执行文件。'
        }
        $Python = $command.Source
    }
}
elseif (Test-Path -LiteralPath $Python) {
    $Python = (Resolve-Path -LiteralPath $Python).Path
}
else {
    $command = Get-Command $Python -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) {
        throw "找不到 Python：$Python"
    }
    $Python = $command.Source
}

Write-Host "Python: $Python"
& $Python -c "import flask, musicdl, platformdirs, PyInstaller, requests, webview; print('Build dependencies are ready.')"
if ($LASTEXITCODE -ne 0) {
    throw '构建依赖不完整，请先执行：python -m pip install -r requirements-build.txt'
}

New-Item -ItemType Directory -Force -Path $distDir, $workDir | Out-Null
$normalizedBuildRoot = [System.IO.Path]::GetFullPath($buildRoot).TrimEnd('\') + '\'
foreach ($path in @($distDir, $workDir)) {
    $resolved = [System.IO.Path]::GetFullPath($path)
    if (-not $resolved.StartsWith($normalizedBuildRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "拒绝清理构建目录之外的路径：$resolved"
    }
    if (Test-Path -LiteralPath $resolved) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $resolved | Out-Null
}

$parts = @($Version.Split('.') | ForEach-Object { [int]$_ }) + @(0)
$versionTuple = "($($parts[0]),$($parts[1]),$($parts[2]),$($parts[3]))"
$versionInfo = @"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=$versionTuple,
    prodvers=$versionTuple,
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        u'080404b0',
        [
          StringStruct(u'CompanyName', u'MusicDL'),
          StringStruct(u'FileDescription', u'MusicDL-Portable'),
          StringStruct(u'FileVersion', u'$Version'),
          StringStruct(u'InternalName', u'MusicDL-Portable'),
          StringStruct(u'LegalCopyright', u'PolyForm Noncommercial License 1.0.0'),
          StringStruct(u'OriginalFilename', u'MusicDL-Portable.exe'),
          StringStruct(u'ProductName', u'MusicDL-Portable'),
          StringStruct(u'ProductVersion', u'$Version')
        ]
      )
    ]),
    VarFileInfo([VarStruct(u'Translation', [2052, 1200])])
  ]
)
"@
Set-Content -LiteralPath $versionInfoPath -Value $versionInfo -Encoding utf8NoBOM

$exampleDir = Join-Path $projectRoot 'examples\claudeai-modern-web-music-player'
$specPath = Join-Path $exampleDir 'MusicDL.spec'
$previousVersionFile = $env:MUSICDL_VERSION_FILE
$env:MUSICDL_VERSION_FILE = $versionInfoPath
try {
    Push-Location $exampleDir
    try {
        & $Python -m PyInstaller `
            --noconfirm `
            --clean `
            --distpath $distDir `
            --workpath $workDir `
            $specPath
        if ($LASTEXITCODE -ne 0) {
            throw "PyInstaller 构建失败（退出码 $LASTEXITCODE）。"
        }
    }
    finally {
        Pop-Location
    }
}
finally {
    if ($null -eq $previousVersionFile) {
        Remove-Item Env:MUSICDL_VERSION_FILE -ErrorAction SilentlyContinue
    }
    else {
        $env:MUSICDL_VERSION_FILE = $previousVersionFile
    }
}

$builtExe = Join-Path $distDir 'MusicDL.exe'
if (-not (Test-Path -LiteralPath $builtExe)) {
    throw "未找到构建产物：$builtExe"
}

$artifactName = "MusicDL-Portable-$Version-win-x64.exe"
$artifactPath = Join-Path $OutputDirectory $artifactName
Copy-Item -LiteralPath $builtExe -Destination $artifactPath -Force

$file = Get-Item -LiteralPath $artifactPath
$hash = (Get-FileHash -LiteralPath $artifactPath -Algorithm SHA256).Hash.ToLowerInvariant()
$checksumPath = Join-Path $OutputDirectory "MusicDL-Portable-$Version-win-x64.exe.sha256"
Set-Content -LiteralPath $checksumPath -Value "$hash  $artifactName" -Encoding utf8NoBOM

if (-not $KeepWork) {
    if (Test-Path -LiteralPath $workDir) {
        Remove-Item -LiteralPath $workDir -Recurse -Force
    }
}

Write-Host "已完成：$artifactPath"
Write-Host "大小：$($file.Length) 字节"
Write-Host "SHA-256：$hash"

<#
.SYNOPSIS
提交源码、创建版本标签并发布不可变的 GitHub Release。

.EXAMPLE
.\scripts\publish-release.ps1 -Version 0.0.1 -Commit -NotesFile .\release-notes-0.0.1.txt
#>
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$ProjectRoot = '',
    [string]$Repository = 'NFJ1337/MusicDL-Portable',
    [string]$Branch = 'main',
    [string]$Tag = '',
    [string]$NotesFile = '',
    [switch]$Commit,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
}
$ProjectRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path

$Version = $Version.Trim().TrimStart('v', 'V')
if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw "版本号必须为 X.Y.Z，当前为：$Version"
}
if ([string]::IsNullOrWhiteSpace($Tag)) {
    $Tag = "v$Version"
}
if ([string]::IsNullOrWhiteSpace($NotesFile)) {
    $NotesFile = Join-Path $ProjectRoot "release-notes-$Version.txt"
}
if (-not (Test-Path -LiteralPath $NotesFile)) {
    throw "找不到更新日志：$NotesFile"
}

$declaredVersion = (Get-Content -LiteralPath (Join-Path $ProjectRoot 'VERSION') -Raw).Trim()
if ($declaredVersion -ne $Version) {
    throw "VERSION 为 $declaredVersion，与发布版本 $Version 不一致。"
}

$artifactPath = Join-Path $ProjectRoot "artifacts\MusicDL-Portable-$Version-win-x64.exe"
if (-not (Test-Path -LiteralPath $artifactPath)) {
    throw "找不到便携版：$artifactPath。请先执行 scripts\build-portable.ps1。"
}

$notesLines = @(
    Get-Content -LiteralPath $NotesFile |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ -and $_ -notmatch "^MusicDL-Portable\s+v?$([regex]::Escape($Version))$" } |
        ForEach-Object {
            if ($_ -match '^[-*]\s+') { $_ } else { "- $_" }
        }
)
if ($notesLines.Count -lt 3 -or $notesLines.Count -gt 6) {
    throw "更新日志需要 3～6 条，当前为 $($notesLines.Count) 条。"
}

. (Join-Path $PSScriptRoot 'github-auth.ps1')
Connect-GitHub

function Test-LocalProxyPort([int]$port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect('127.0.0.1', $port, $null, $null)
        return ($iar.AsyncWaitHandle.WaitOne(300) -and $client.Connected)
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

function Invoke-GitPush([string[]]$pushArguments) {
    git push @pushArguments
    if ($LASTEXITCODE -eq 0) {
        return $true
    }

    Write-Host '直连推送失败，尝试本机代理…'
    $ports = [System.Collections.Generic.List[int]]::new()
    try {
        $systemProxy = (Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue).ProxyServer
        if ($systemProxy -match '^127\.0\.0\.1:(\d+)$') {
            $ports.Add([int]$Matches[1])
        }
    }
    catch {
    }
    foreach ($extra in 7897, 7892, 7890, 7899, 10809, 10808, 1080, 8889, 2080) {
        $ports.Add($extra)
    }

    foreach ($port in ($ports | Select-Object -Unique)) {
        if (-not (Test-LocalProxyPort $port)) {
            continue
        }
        Write-Host "  改用 127.0.0.1:$port 重试"
        git -c "http.proxy=http://127.0.0.1:$port" -c "https.proxy=http://127.0.0.1:$port" push @pushArguments
        if ($LASTEXITCODE -eq 0) {
            return $true
        }
    }

    return $false
}

$remoteRepo = & gh repo view $Repository --json nameWithOwner --jq '.nameWithOwner'
if ($LASTEXITCODE -ne 0 -or $remoteRepo.Trim() -ne $Repository) {
    throw "无法访问目标仓库：$Repository"
}

Push-Location $ProjectRoot
try {
    $existingLocalTag = @(git rev-parse -q --verify "refs/tags/$Tag^{}" 2>$null)
    $existingRemoteRelease = & gh release view $Tag --repo $Repository --json tagName --jq '.tagName' 2>$null
    if ($LASTEXITCODE -eq 0 -and $existingRemoteRelease.Trim() -eq $Tag) {
        throw "Release $Tag 已存在。按发布规则，新版本必须使用新的版本号与标签。"
    }
    if ($existingLocalTag.Count -gt 0) {
        throw "本地标签 $Tag 已存在。新版本必须使用新的版本号与标签。"
    }

    if ($DryRun) {
        Write-Host '[DryRun] 将提交源码、创建标签并发布：'
        Write-Host "  仓库：$Repository"
        Write-Host "  分支：$Branch；标签：$Tag"
        Write-Host "  便携版：$artifactPath"
        Write-Host "  更新日志条数：$($notesLines.Count)"
        return
    }

    if (-not $Commit) {
        throw '首次发布请使用 -Commit，以便提交源码并创建版本标签。'
    }

    $pending = @(git status --porcelain)
    if ($pending.Count -gt 0) {
        git add -A | Out-Host
        git commit -m "MusicDL-Portable $Version：发布新版本" | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw 'git commit 失败。'
        }
    }

    $commitHash = "$(git rev-parse HEAD)".Trim()
    git tag -a $Tag -m "MusicDL-Portable v$Version" HEAD | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "创建标签 $Tag 失败。"
    }

    if (-not (Invoke-GitPush @('origin', $Branch))) {
        throw "推送 $Branch 失败。"
    }
    if (-not (Invoke-GitPush @('origin', "refs/tags/$Tag"))) {
        throw "推送标签 $Tag 失败。"
    }
}
finally {
    Pop-Location
}

$artifactsDir = Join-Path $ProjectRoot 'artifacts'
$bodyPath = Join-Path $artifactsDir "release-notes-v$Version.md"
$metadataPath = Join-Path $artifactsDir 'latest.json'
$sourceZipPath = Join-Path $artifactsDir "MusicDL-Portable-$Version-source.zip"
$screenshotSource = Join-Path $ProjectRoot 'docs\screenshot.png'
$screenshotAssetPath = Join-Path $artifactsDir "MusicDL-Portable-$Version-screenshot.png"

$bodyLines = @("MusicDL-Portable v$Version", '') + $notesLines + @(
    '',
    "![MusicDL-Portable v$Version 界面](https://raw.githubusercontent.com/$Repository/$Tag/docs/screenshot.png)"
)
New-Item -ItemType Directory -Force -Path $artifactsDir | Out-Null
Set-Content -LiteralPath $bodyPath -Value (($bodyLines -join "`n").TrimEnd()) -Encoding utf8NoBOM

$file = Get-Item -LiteralPath $artifactPath
$hash = (Get-FileHash -LiteralPath $artifactPath -Algorithm SHA256).Hash.ToLowerInvariant()
$metadata = [ordered]@{
    version        = $Version
    tag            = $Tag
    channel        = 'stable'
    platform       = 'win-x64'
    commit         = $commitHash
    artifactName   = $file.Name
    artifactSize   = $file.Length
    artifactSha256 = $hash
    artifactType   = 'portable-exe'
    screenshotName = "MusicDL-Portable-$Version-screenshot.png"
    sourceZipName  = "MusicDL-Portable-$Version-source.zip"
    changelog      = @($notesLines)
}
Set-Content -LiteralPath $metadataPath -Value ($metadata | ConvertTo-Json -Depth 4) -Encoding utf8NoBOM

$staging = Join-Path ([System.IO.Path]::GetTempPath()) "musicdl-source-$([guid]::NewGuid().ToString('N'))"
$excludedDirs = @('.git', '.venv', 'venv', 'artifacts', 'build', 'dist', 'downloads', 'musicdl_outputs', 'node_modules', '__pycache__')
function Copy-SourceTree([string]$source, [string]$target) {
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    foreach ($item in (Get-ChildItem -LiteralPath $source -Force)) {
        if ($item.PSIsContainer -and ($excludedDirs -contains $item.Name)) {
            continue
        }
        $destination = Join-Path $target $item.Name
        if ($item.PSIsContainer) {
            Copy-SourceTree $item.FullName $destination
        }
        else {
            Copy-Item -LiteralPath $item.FullName -Destination $destination -Force
        }
    }
}

try {
    Copy-SourceTree $ProjectRoot $staging
    if (Test-Path -LiteralPath $sourceZipPath) {
        Remove-Item -LiteralPath $sourceZipPath -Force
    }
    Compress-Archive -Path (Join-Path $staging '*') -DestinationPath $sourceZipPath -CompressionLevel Optimal
}
finally {
    if (Test-Path -LiteralPath $staging) {
        Remove-Item -LiteralPath $staging -Recurse -Force
    }
}

Copy-Item -LiteralPath $screenshotSource -Destination $screenshotAssetPath -Force

& gh release create $Tag `
    $artifactPath `
    $metadataPath `
    $sourceZipPath `
    $screenshotAssetPath `
    --repo $Repository `
    --title "MusicDL-Portable v$Version" `
    --notes-file $bodyPath `
    --verify-tag `
    --latest
if ($LASTEXITCODE -ne 0) {
    throw '创建 GitHub Release 失败。'
}

$releaseUrl = "https://github.com/$Repository/releases/tag/$Tag"
Write-Host "已发布：$releaseUrl"
gh release view $Tag --repo $Repository --json assets --jq '.assets[] | "  - \(.name)  (\(.size) 字节)"'

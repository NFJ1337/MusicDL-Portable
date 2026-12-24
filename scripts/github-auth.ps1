<#
.SYNOPSIS
读取 GitHub 凭据并写入当前进程的 GH_TOKEN，供 gh 命令使用。

.DESCRIPTION
依次尝试环境变量 GH_TOKEN、GITHUB_TOKEN、本机 Git 凭据管理器以及 gh auth token。
脚本不会输出 token 内容。
#>

function Get-GitHubToken {
    if (-not [string]::IsNullOrWhiteSpace($env:GH_TOKEN)) {
        return $env:GH_TOKEN
    }
    if (-not [string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN)) {
        return $env:GITHUB_TOKEN
    }

    $previousPrompt = $env:GIT_TERMINAL_PROMPT
    try {
        $env:GIT_TERMINAL_PROMPT = '0'
        $answer = "protocol=https`nhost=github.com`n`n" |
            & git -c credential.interactive=false credential fill 2>$null
    }
    catch {
        $answer = @()
    }
    finally {
        $env:GIT_TERMINAL_PROMPT = $previousPrompt
    }

    $passwordLine = @($answer) |
        Where-Object { $_ -like 'password=*' } |
        Select-Object -First 1
    if (-not [string]::IsNullOrWhiteSpace($passwordLine)) {
        return ($passwordLine -replace '^password=', '')
    }

    $gh = (Get-Command gh -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not [string]::IsNullOrWhiteSpace($gh)) {
        try {
            $token = @(& $gh auth token 2>$null | Select-Object -First 1)[0]
            if (-not [string]::IsNullOrWhiteSpace($token)) {
                return $token.Trim()
            }
        }
        catch {
        }
    }

    return $null
}

function Connect-GitHub {
    $token = Get-GitHubToken
    if ([string]::IsNullOrWhiteSpace($token)) {
        throw '取不到 GitHub 凭据：请先 gh auth login，或设置 GH_TOKEN 环境变量。'
    }

    $env:GH_TOKEN = $token
}

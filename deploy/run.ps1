#Requires -Version 5.1
<#
.SYNOPSIS
    一条口播 → 一条成片（盘点 → 转录 → 剪辑决策 → 渲染）

.DESCRIPTION
    按顺序跑完 helpers 下的四步，中间停下来让你看一眼要删哪几句，
    回车才继续渲染。产物全在视频旁边的 edit\ 目录，不动原文件。

.PARAMETER Video
    口播原片路径。拖拽到 run.bat 上也可以。

.PARAMETER Music
    背景音乐路径（可选）。不给就不混 BGM。

.PARAMETER Yes
    跳过人工确认，直接出片（批处理用）

.PARAMETER Force
    忽略转录缓存，强制重新转写（换了素材或改了 ASR 模型时用）

.PARAMETER Root
    安装根目录，默认 %LOCALAPPDATA%\video-use

.EXAMPLE
    .\run.ps1 -Video D:\raw\口播.mp4

.EXAMPLE
    .\run.ps1 -Video D:\raw\口播.mp4 -Music D:\bgm\轻快.mp3 -Yes
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Video,
    [string]$Music = "",
    [switch]$Yes,
    [switch]$Force,
    [string]$Root = ""
)

# 这里必须用 Continue：四个 helper 会把 ffmpeg / faster-whisper 的警告写到 stderr，
# 在 Stop 模式下会被当成终止性异常。成败一律靠退出码判断。
$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$SkillDir = Split-Path -Parent $PSScriptRoot
$Helpers = Join-Path $SkillDir "helpers"
if (-not $Root) { $Root = Join-Path $env:LOCALAPPDATA "video-use" }

function Find-Python {
    $marker = Join-Path $Root ".python"
    if (Test-Path $marker) {
        $p = (Get-Content $marker -Raw).Trim()
        if ($p -and (Test-Path $p)) { return $p }
    }
    foreach ($p in @(
            "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
            (Join-Path $Root "python311\python.exe"),
            "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
            "C:\Python311\python.exe"
        )) {
        if (Test-Path $p) { return $p }
    }
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $out = & py "-3.11" -c "import sys;print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { return $out.Trim() }
    }
    return $null
}

function Step([string]$No, [string]$Title) {
    Write-Host ""
    Write-Host "[$No] $Title" -ForegroundColor Cyan
}

$Py = Find-Python
if (-not $Py) {
    Write-Host "找不到 Python 3.11。先跑一次 deploy\deploy.ps1。" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path $Video)) {
    Write-Host "视频不存在：$Video" -ForegroundColor Red
    exit 1
}
$Video = (Resolve-Path $Video).Path
if ($Music -and -not (Test-Path $Music)) {
    Write-Host "背景音乐不存在：$Music" -ForegroundColor Red
    exit 1
}
if ($Music) { $Music = (Resolve-Path $Music).Path }

Write-Host ""
Write-Host "素材：$Video"
if ($Music) { Write-Host "配乐：$Music" }

Step "1/4" "盘点"
& $Py (Join-Path $Helpers "probe.py") $Video
if ($LASTEXITCODE -ne 0) { Write-Host "盘点失败，先解决素材问题" -ForegroundColor Red; exit 1 }

Step "2/4" "转录（本地 faster-whisper，不出网）"
$trArgs = @((Join-Path $Helpers "transcribe.py"), $Video)
if ($Force) { $trArgs += "--force" }
& $Py @trArgs
if ($LASTEXITCODE -ne 0) { Write-Host "转录失败" -ForegroundColor Red; exit 1 }

Step "3/4" "剪辑决策（本地大模型判断删哪几句）"
& $Py (Join-Path $Helpers "plan.py") $Video
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "剪辑决策失败。若是模型连不上，改 config.json 的 llm 配置，或加 --llm-mode online 重试。" -ForegroundColor Red
    exit 1
}

$editDir = Join-Path (Split-Path $Video -Parent) "edit"
$edlPath = Join-Path $editDir "edl.json"
$edl = Get-Content $edlPath -Raw -Encoding UTF8 | ConvertFrom-Json
$kept = 0.0
foreach ($s in $edl.segments) { $kept += ($s.end - $s.start) }
Write-Host ""
Write-Host ("原片 {0:N1}s → 成片预计 {1:N1}s（{2} 段）" -f [double]$edl.duration, $kept, $edl.segments.Count) -ForegroundColor Yellow

if (-not $Yes) {
    Write-Host ""
    Write-Host "确认无误按回车出片，输入 n 放弃（EDL 已存到 edit\edl.json，可以手动改）" -ForegroundColor Yellow
    $ans = Read-Host
    if ($ans -eq "n") {
        Write-Host "已停在剪辑清单，没有渲染。"
        exit 0
    }
}

Step "4/4" "渲染"
$rArgs = @((Join-Path $Helpers "render.py"), $Video)
if ($Music) { $rArgs += @("--music", $Music) }
& $Py @rArgs
if ($LASTEXITCODE -ne 0) { Write-Host "渲染失败" -ForegroundColor Red; exit 1 }

$final = Join-Path $editDir "final.mp4"
Write-Host ""
Write-Host "----------------------------------------------------------------" -ForegroundColor DarkGray
Write-Host "成片：$final" -ForegroundColor Green
Write-Host "字幕：$(Join-Path $editDir 'final.srt')"
Write-Host ("时长：{0:N1}s（原片 {1:N1}s，剪掉 {2:N1}s）" -f $kept, [double]$edl.duration, ([double]$edl.duration - $kept))
Write-Host ""

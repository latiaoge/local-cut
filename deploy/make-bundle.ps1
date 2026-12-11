#Requires -Version 5.1
<#
.SYNOPSIS
    在「旧电脑」上打一个离线包，拷到 U 盘后在新电脑上零联网部署。

.DESCRIPTION
    打包内容：
      ffmpeg\                   便携版 ffmpeg.exe / ffprobe.exe
      models\faster-whisper-small\
      wheelhouse\               pip 离线 wheel
      LOCAL CUT\          技能本体（含 deploy 脚本）

    新电脑上执行：
      deploy\deploy.ps1 -Offline E:\video-use-bundle

.PARAMETER Out
    输出目录，默认 桌面\video-use-bundle

.PARAMETER Root
    当前机器上的安装根目录，默认 %LOCALAPPDATA%\video-use

.EXAMPLE
    .\make-bundle.ps1
#>
[CmdletBinding()]
param(
    [string]$Out = "",
    [string]$Root = ""
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$SkillDir = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = Join-Path $env:LOCALAPPDATA "video-use" }
if (-not $Out) { $Out = Join-Path ([Environment]::GetFolderPath("Desktop")) "video-use-bundle" }

function Info([string]$m) { Write-Host "  $m" -ForegroundColor DarkGray }
function Ok([string]$m) { Write-Host "  [OK] $m" -ForegroundColor Green }

$cfgPath = Join-Path $SkillDir "config.json"
if (-not (Test-Path $cfgPath)) { throw "找不到 $cfgPath，先在当前机器上跑过 deploy.ps1" }
$cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json

Write-Host ""
Write-Host "打包到：$Out" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $Out | Out-Null

# ffmpeg
$ffDir = Join-Path $Out "ffmpeg"
New-Item -ItemType Directory -Force -Path $ffDir | Out-Null
Copy-Item $cfg.ffmpeg $ffDir -Force
Copy-Item $cfg.ffprobe $ffDir -Force
Ok "ffmpeg"

# 模型
$modelSrc = $cfg.asr.model
$modelDst = Join-Path $Out "models\faster-whisper-small"
if (-not (Test-Path $modelSrc)) { throw "模型目录不存在：$modelSrc" }
New-Item -ItemType Directory -Force -Path (Split-Path $modelDst -Parent) | Out-Null
Copy-Item $modelSrc $modelDst -Recurse -Force
Ok ("模型 {0:N0}MB" -f ((Get-ChildItem $modelDst -Recurse -File | Measure-Object Length -Sum).Sum / 1MB))

# wheel
$marker = Join-Path $Root ".python"
if (Test-Path $marker) {
    $py = (Get-Content $marker -Raw).Trim()
} else {
    $py = "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
}
if (-not (Test-Path $py)) { throw "找不到 Python：$py" }
$wh = Join-Path $Out "wheelhouse"
New-Item -ItemType Directory -Force -Path $wh | Out-Null
Info "下载 wheel 到 wheelhouse（约 60MB）"
& $py -m pip download --disable-pip-version-check -q -d $wh `
    -i https://pypi.tuna.tsinghua.edu.cn/simple `
    -r (Join-Path $SkillDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip download 失败" }
Ok ("wheel {0:N0}MB" -f ((Get-ChildItem $wh -File | Measure-Object Length -Sum).Sum / 1MB))

# 技能本体
$dstSkill = Join-Path $Out "LOCAL CUT"
if (Test-Path $dstSkill) { Remove-Item -Recurse -Force $dstSkill }
Copy-Item $SkillDir $dstSkill -Recurse -Force
Get-ChildItem $dstSkill -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Ok "技能本体"

$total = (Get-ChildItem $Out -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
Write-Host ""
Write-Host ("离线包就绪：{0}（{1:N0}MB）" -f $Out, $total) -ForegroundColor Green
Write-Host ""
Write-Host "新电脑上："
Write-Host ("  1. 整个文件夹拷过去，比如 E:\video-use-bundle")
Write-Host ("  2. 把 LOCAL CUT 放到 %USERPROFILE%\.workbuddy\skills\")
Write-Host ("  3. 跑 LOCAL CUT\deploy\deploy.ps1 -Offline E:\video-use-bundle")

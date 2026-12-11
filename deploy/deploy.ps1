#Requires -Version 5.1
<#
.SYNOPSIS
    LOCAL CUT 一键部署（Windows x64）

.DESCRIPTION
    在新电脑上把「口播自动剪辑」这套技能装好并自检，顺序：
      Python 3.11 → VC++ 运行库 → ffmpeg → pip 依赖 → ASR 模型 → 写 config.json → 自检

    所有组件默认装在 %LOCALAPPDATA%\video-use，不改系统 PATH。
    只有装 VC++ 运行库那一步会弹一次 UAC（缺它 ctranslate2 直接导入失败）。

.PARAMETER Root
    安装根目录，默认 %LOCALAPPDATA%\video-use

.PARAMETER Offline
    离线包目录（U 盘）。给了就完全不联网：ffmpeg / 模型 / wheel 全从包里拷。

.PARAMETER SkipModel
    跳过 ASR 模型下载（先跑通环境，模型以后再补）

.PARAMETER SkipVerify
    跳过最后的自检

.PARAMETER DryRun
    只打印将要做什么，不改动任何文件。第一次跑建议先加这个。

.PARAMETER NoSkillCopy
    不把技能复制到 %USERPROFILE%\.workbuddy\skills\（从别处试跑时用）

.EXAMPLE
    .\deploy.ps1 -DryRun

.EXAMPLE
    .\deploy.ps1

.EXAMPLE
    .\deploy.ps1 -Offline E:\video-use-bundle

.EXAMPLE
    .\deploy.ps1 -Root D:\tools\video-use
#>
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Offline = "",
    [switch]$SkipModel,
    [switch]$SkipVerify,
    [switch]$DryRun,
    [switch]$NoSkillCopy
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# 任何没被兜住的异常都要以非 0 退出，否则「部署失败」看起来和「部署成功」一样
trap {
    Write-Host ""
    Write-Host ("部署中断：{0}" -f $_.Exception.Message) -ForegroundColor Red
    Write-Host ("位置：{0} 第 {1} 行" -f $_.InvocationInfo.ScriptName, $_.InvocationInfo.ScriptLineNumber) -ForegroundColor DarkGray
    Write-Host "排查见 deploy\README-部署.md 的「常见故障」" -ForegroundColor Yellow
    exit 1
}

$SkillDir = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = Join-Path $env:LOCALAPPDATA "video-use" }
$Root = [IO.Path]::GetFullPath($Root)
$OfflineMode = ($Offline -ne "")
if ($OfflineMode) { $Offline = [IO.Path]::GetFullPath($Offline) }

$script:Failures = @()
$script:Py = $null

# --- 输出 ------------------------------------------------------

function Step([string]$No, [string]$Title) {
    Write-Host ""
    Write-Host "[$No] $Title" -ForegroundColor Cyan
}
function Ok([string]$Msg) { Write-Host "     [OK] $Msg" -ForegroundColor Green }
function Info([string]$Msg) { Write-Host "     $Msg" -ForegroundColor DarkGray }
function Warn([string]$Msg) { Write-Host "     [!]  $Msg" -ForegroundColor Yellow }
function Bad([string]$Msg) {
    Write-Host "     [X]  $Msg" -ForegroundColor Red
    $script:Failures += $Msg
}

# --- 调用原生程序 ----------------------------------------------
# PS 5.1 里 native 命令往 stderr 写东西会被 $ErrorActionPreference=Stop 当成
# 终止性错误抛出。pip 的警告、py 的「找不到运行时」、curl 的进度都会踩这个坑，
# 所以所有外部调用都临时降级成 Continue，靠退出码判断成败。

function Invoke-Capture([scriptblock]$Block) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $Block 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    $text = (@($out) | ForEach-Object { "$_" }) -join "`n"
    return [pscustomobject]@{ Code = $code; Text = $text }
}

function Invoke-Stream([scriptblock]$Block) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Block
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    return $code
}

function Download([string]$Url, [string]$Dest) {
    if ($DryRun) { Info "（演练）下载 $Url"; return }
    $parent = Split-Path -Parent $Dest
    if ($parent -and -not (Test-Path $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    Info "下载 $Url"
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        $r = Invoke-Capture { & curl.exe -L --fail --retry 2 --connect-timeout 20 -o $Dest $Url }
        if ($r.Code -ne 0) { throw "下载失败（curl 退出码 $($r.Code)）：$Url" }
    } else {
        Invoke-WebRequest -Uri $Url -OutFile $Dest -UseBasicParsing -TimeoutSec 900
    }
    if (-not (Test-Path $Dest)) { throw "下载后文件不存在：$Dest" }
}

function Test-Python([string]$Exe) {
    if (-not $Exe) { return $null }
    if (-not (Test-Path $Exe)) { return $null }
    $r = Invoke-Capture { & $Exe -c "import sys;print('%d.%d'%sys.version_info[:2])" }
    if ($r.Code -ne 0) { return $null }
    $ver = $r.Text.Trim()
    if ($ver -in @("3.10", "3.11", "3.12")) { return @{ Exe = $Exe; Ver = $ver } }
    return $null
}

function Find-Python {
    $cands = New-Object System.Collections.Generic.List[string]
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        foreach ($v in @("3.11", "3.12", "3.10")) {
            $r = Invoke-Capture { & py "-$v" -c "import sys;print(sys.executable)" }
            if ($r.Code -eq 0 -and $r.Text.Trim()) { $cands.Add($r.Text.Trim()) }
        }
    }
    foreach ($p in @(
            (Join-Path $Root "python311\python.exe"),
            "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
            "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
            "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
            "C:\Python311\python.exe",
            "C:\Python312\python.exe"
        )) { $cands.Add($p) }

    foreach ($c in $cands) {
        $r = Test-Python $c
        if ($r) { return $r }
    }
    return $null
}

function Install-Python {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        Info "尝试用 winget 安装 Python 3.11"
        Invoke-Capture {
            & winget install --id Python.Python.3.11 -e --scope user --silent `
                --accept-source-agreements --accept-package-agreements
        } | Out-Null
        $found = Find-Python
        if ($found) { return $found }
    }

    Info "改用官方安装包（静默安装到 $Root\python311）"
    $exe = Join-Path $env:TEMP "python-3.11.9-amd64.exe"
    Download "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" $exe

    $target = Join-Path $Root "python311"
    $argStr = '/quiet InstallAllUsers=0 PrependPath=0 Include_pip=1 Include_test=0 Include_launcher=0 TargetDir="' + $target + '"'
    $proc = Start-Process -FilePath $exe -ArgumentList $argStr -Wait -PassThru
    if ($proc.ExitCode -ne 0) { throw "Python 安装包返回 $($proc.ExitCode)" }
    Start-Sleep -Seconds 2
    return (Test-Python (Join-Path $target "python.exe"))
}

function Test-VCRuntime {
    return ((Test-Path "$env:WINDIR\System32\msvcp140.dll") -and
            (Test-Path "$env:WINDIR\System32\vcruntime140.dll"))
}

function Find-FFmpeg {
    $c = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    if ($c) {
        $dir = Split-Path $c.Source -Parent
        $probe = Join-Path $dir "ffprobe.exe"
        if (Test-Path $probe) { return @{ Ffmpeg = $c.Source; Ffprobe = $probe } }
    }
    foreach ($d in @(
            (Join-Path $Root "ffmpeg\bin"),
            (Join-Path $Root "ffmpeg"),
            "D:\XLIClaw\ffmpeg",
            "C:\ffmpeg\bin",
            "$env:LOCALAPPDATA\ffmpeg\bin"
        )) {
        $f = Join-Path $d "ffmpeg.exe"
        $p = Join-Path $d "ffprobe.exe"
        if ((Test-Path $f) -and (Test-Path $p)) { return @{ Ffmpeg = $f; Ffprobe = $p } }
    }
    return $null
}

function Install-FFmpeg {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        Info "尝试用 winget 安装 ffmpeg"
        Invoke-Capture {
            & winget install --id Gyan.FFmpeg -e --silent `
                --accept-source-agreements --accept-package-agreements
        } | Out-Null
        $found = Find-FFmpeg
        if ($found) { return $found }
    }

    Info "下载 ffmpeg 便携版（约 30MB）"
    $zip = Join-Path $env:TEMP "ffmpeg-essentials.zip"
    Download "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" $zip

    $tmp = Join-Path $env:TEMP ("ffmpeg-x-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    Expand-Archive -Path $zip -DestinationPath $tmp -Force
    $binSrc = Get-ChildItem -Path $tmp -Recurse -Directory -Filter "bin" |
        Where-Object { Test-Path (Join-Path $_.FullName "ffmpeg.exe") } |
        Select-Object -First 1
    if (-not $binSrc) { throw "解压后没找到 ffmpeg.exe" }

    $dest = Join-Path $Root "ffmpeg\bin"
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    Copy-Item -Path (Join-Path $binSrc.FullName "*") -Destination $dest -Force
    Remove-Item -Recurse -Force $tmp
    return (Find-FFmpeg)
}

function Write-Config([hashtable]$FF, [string]$ModelDir) {
    $path = Join-Path $SkillDir "config.json"
    $old = $null
    if (Test-Path $path) {
        try {
            $old = Get-Content $path -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch {
            Warn "旧 config.json 解析失败，将重新生成"
        }
    }

    if ($old) {
        # 已有配置：只改机器相关的那三处，其余（llm / subtitle / music / render）一律原样保留。
        # 重跑部署是为了修路径，不是把用户调好的参数改回去。
        $old.ffmpeg = $FF.Ffmpeg
        $old.ffprobe = $FF.Ffprobe
        if (-not $old.asr) {
            $old | Add-Member -NotePropertyName asr -NotePropertyValue ([pscustomobject]@{}) -Force
        }
        $old.asr | Add-Member -NotePropertyName model -NotePropertyValue $ModelDir -Force

        # music 段升过一次格式：gain_db 改成 bgm_offset_db，duck_db 的默认值也从 -13 改成 -8。
        # 老配置里没有 bgm_offset_db 就说明还是旧格式，整段换成新默认（path 保留）。
        if ($old.music -and -not ($old.music.PSObject.Properties.Name -contains "bgm_offset_db")) {
            $keepPath = if ($old.music.path) { $old.music.path } else { "" }
            $old.music = [ordered]@{
                path          = $keepPath
                bgm_offset_db = -10.0
                duck_db       = -8.0
                loop_xfade    = 0.05
                max_gain_db   = 24.0
            }
            Info "music 段是旧格式（gain_db / duck_db:-13），已换成新默认值"
        }

        $cfg = $old
    } else {
        $cfg = [ordered]@{
            ffmpeg   = $FF.Ffmpeg
            ffprobe  = $FF.Ffprobe
            asr      = [ordered]@{
                model        = $ModelDir
                device       = "cpu"
                compute_type = "int8"
                language     = "zh"
                beam_size    = 5
            }
            llm      = [ordered]@{
                mode               = "local"
                fallback_to_online = $true
                local              = [ordered]@{
                    api_base = "http://192.168.101.222:11434/api/chat"
                    api_key  = "sk-local"
                    model    = "qwen3.5:9b"
                    timeout  = 300
                }
                online             = [ordered]@{
                    api_base = "https://api.deepseek.com/v1/chat/completions"
                    api_key  = ""
                    model    = "deepseek-chat"
                    timeout  = 180
                }
            }
            subtitle = [ordered]@{
                font            = "Microsoft YaHei"
                max_chars       = 14
                max_lines       = 2
                max_cue_seconds = 5.0
                gap_break       = 0.35
                margin_ratio    = 0.06
            }
            # 字段名与 helpers/config.py 的 DEFAULTS 保持一致。多写一个没人读的键，
            # 少写一个就会让 load() 用默认值顶掉用户想改的那项。
            music    = [ordered]@{
                path          = ""
                bgm_offset_db = -10.0
                duck_db       = -8.0
                loop_xfade    = 0.05
                max_gain_db   = 24.0
            }
            render   = [ordered]@{
                crf_segment = 16
                crf_final   = 20
                preset      = "veryfast"
                lufs        = -14.0
            }
        }
    }
    $json = $cfg | ConvertTo-Json -Depth 8
    # 必须写无 BOM 的 UTF-8：Python 侧 json.loads 遇到 BOM 直接报错
    [IO.File]::WriteAllText($path, $json, (New-Object System.Text.UTF8Encoding($false)))
    Ok "已写 $path"
}

function Install-SkillCopy {
    $target = Join-Path $env:USERPROFILE ".workbuddy\skills\LOCAL CUT"
    $src = (Resolve-Path $SkillDir).Path
    $tgt = $null
    if (Test-Path $target) { $tgt = (Resolve-Path $target).Path }

    if ($tgt -and ($tgt -ieq $src)) {
        Ok "技能已在位：$target"
        return
    }
    if ($DryRun) { Info "（演练）把技能复制到 $target"; return }

    New-Item -ItemType Directory -Force -Path (Split-Path $target -Parent) | Out-Null
    if ($tgt) {
        Get-ChildItem -Path $src -Force |
            ForEach-Object { Copy-Item $_.FullName -Destination $target -Recurse -Force }
    } else {
        Copy-Item -Path $src -Destination $target -Recurse -Force
    }
    Get-ChildItem -Path $target -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Ok "技能已复制到 $target（重启 WorkBuddy 后生效）"
}

# ================================================================ 开跑

Write-Host ""
Write-Host "LOCAL CUT 一键部署" -ForegroundColor White
Write-Host ("  技能目录  : {0}" -f $SkillDir)
Write-Host ("  安装根目录: {0}" -f $Root)
if ($OfflineMode) { Write-Host ("  离线包    : {0}" -f $Offline) -ForegroundColor Yellow }
if ($DryRun) { Write-Host "  模式      : 演练（不改动任何文件）" -ForegroundColor Yellow }

if ($OfflineMode -and -not (Test-Path $Offline)) {
    Write-Host ""
    Write-Host "离线包目录不存在：$Offline" -ForegroundColor Red
    exit 1
}
if (-not $DryRun) {
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
}

# 1 Python ------------------------------------------------------
Step "1/7" "Python 3.10-3.12"
$py = Find-Python
if ($py) {
    Ok "已找到 Python $($py.Ver) → $($py.Exe)"
} elseif ($DryRun) {
    Info "（演练）本机没有，将安装 Python 3.11"
} else {
    $py = Install-Python
    if ($py) {
        Ok "已装 Python $($py.Ver) → $($py.Exe)"
    } else {
        Bad "没有可用的 Python 3.10-3.12。手动装 3.11：https://www.python.org/downloads/release/python-3119/"
    }
}
if ($py) {
    $script:Py = $py.Exe
    if (-not $DryRun) {
        # run.ps1 靠这个文件找回同一个解释器
        [IO.File]::WriteAllText((Join-Path $Root ".python"), $py.Exe,
            (New-Object System.Text.UTF8Encoding($false)))
    }
}
$Py = $script:Py

# 2 VC++ --------------------------------------------------------
Step "2/7" "VC++ 2015-2022 运行库"
if (Test-VCRuntime) {
    Ok "已安装（msvcp140.dll / vcruntime140.dll 都在）"
} elseif ($DryRun) {
    Info "（演练）缺运行库，将下载并静默安装 vc_redist.x64.exe"
} else {
    Warn "缺 msvcp140.dll —— 不装这个，ctranslate2 导入必失败"
    $vc = Join-Path $env:TEMP "vc_redist.x64.exe"
    try {
        Download "https://aka.ms/vs/17/release/vc_redist.x64.exe" $vc
        Info "静默安装（会弹一次 UAC，请点「是」）"
        $p = Start-Process -FilePath $vc -ArgumentList "/install /quiet /norestart" `
            -Wait -PassThru -Verb RunAs
        if (Test-VCRuntime) {
            Ok "已安装"
        } else {
            Bad "安装后仍缺运行库（退出码 $($p.ExitCode)）。手动装：$vc"
        }
    } catch {
        Bad "VC++ 运行库安装失败：$($_.Exception.Message)。手动装：$vc"
    }
}

# 3 ffmpeg ------------------------------------------------------
Step "3/7" "ffmpeg / ffprobe"
if ($OfflineMode -and (Test-Path (Join-Path $Offline "ffmpeg"))) {
    if (-not $DryRun) {
        $destBin = Join-Path $Root "ffmpeg"
        New-Item -ItemType Directory -Force -Path $destBin | Out-Null
        Copy-Item -Path (Join-Path $Offline "ffmpeg\*") -Destination $destBin -Recurse -Force
    }
    Info "从离线包拷贝 ffmpeg"
}
$ff = Find-FFmpeg
if (-not $ff -and -not $DryRun) { $ff = Install-FFmpeg }
if ($ff) {
    $ver = Invoke-Capture { & $ff.Ffmpeg -version }
    Ok "ffmpeg → $($ff.Ffmpeg)"
    Info ($ver.Text.Split("`n")[0])
} elseif ($DryRun) {
    Info "（演练）本机没有，将安装 ffmpeg 便携版"
    $ff = @{ Ffmpeg = ""; Ffprobe = "" }
} else {
    Bad "找不到 ffmpeg。手动下便携版解压到 $Root\ffmpeg\bin，或 winget install Gyan.FFmpeg"
    $ff = @{ Ffmpeg = ""; Ffprobe = "" }
}

# 4 pip 依赖 ----------------------------------------------------
Step "4/7" "Python 依赖（faster-whisper + requests）"
$req = Join-Path $SkillDir "requirements.txt"
if ($DryRun) {
    Info "（演练）pip install -r requirements.txt"
} elseif (-not $Py) {
    Bad "没有 Python，跳过依赖安装"
} else {
    Invoke-Capture { & $Py -m pip install --disable-pip-version-check -q --upgrade pip } | Out-Null

    $installed = $false
    if ($OfflineMode -and (Test-Path (Join-Path $Offline "wheelhouse"))) {
        $wheelhouse = Join-Path $Offline "wheelhouse"
        Info "离线安装（$wheelhouse）"
        $r = Invoke-Capture {
            & $Py -m pip install --disable-pip-version-check -q --no-index --find-links $wheelhouse -r $req
        }
        $installed = ($r.Code -eq 0)
        if (-not $installed) { Warn $r.Text }
    }
    if (-not $installed) {
        foreach ($m in @("https://pypi.tuna.tsinghua.edu.cn/simple",
                         "https://mirrors.aliyun.com/pypi/simple")) {
            Info "从 $m 安装"
            $r = Invoke-Capture {
                & $Py -m pip install --disable-pip-version-check -q --timeout 30 -i $m -r $req
            }
            if ($r.Code -eq 0) { $installed = $true; break }
            Warn "这个源失败了，换下一个"
        }
    }

    $chk = Invoke-Capture { & $Py -c "import faster_whisper, requests; print('ok')" }
    if ($installed -and $chk.Text.Trim() -eq "ok") {
        Ok "依赖已就绪"
    } else {
        Bad "依赖没装好。手动跑：`"$Py`" -m pip install -r `"$req`" -i https://pypi.tuna.tsinghua.edu.cn/simple"
    }
}

# 5 模型 --------------------------------------------------------
Step "5/7" "ASR 模型（faster-whisper-small，约 484MB）"
$modelDir = Join-Path $Root "models\faster-whisper-small"
if ($SkipModel) {
    Warn "按参数跳过；之后手动补：`"$Py`" `"$PSScriptRoot\fetch_model.py`" --dest `"$modelDir`""
} elseif ($DryRun) {
    Info "（演练）从 ModelScope 下载到 $modelDir"
} elseif ($OfflineMode -and (Test-Path (Join-Path $Offline "models\faster-whisper-small"))) {
    New-Item -ItemType Directory -Force -Path (Split-Path $modelDir -Parent) | Out-Null
    Copy-Item -Path (Join-Path $Offline "models\faster-whisper-small") -Destination $modelDir -Recurse -Force
    Ok "从离线包拷贝到 $modelDir"
} elseif ($Py) {
    $code = Invoke-Stream { & $Py (Join-Path $PSScriptRoot "fetch_model.py") --dest $modelDir }
    if ($code -eq 0) { Ok "模型就绪" } else { Bad "模型下载失败（退出码 $code）" }
} else {
    Bad "没有 Python，跳过模型下载"
}

if (-not $DryRun -and -not $SkipModel) {
    $need = @("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
    $miss = @($need | Where-Object { -not (Test-Path (Join-Path $modelDir $_)) })
    if ($miss.Count -gt 0) { Bad "模型目录不完整（缺 $($miss -join ', ')）：$modelDir" }
}

# 6 config ------------------------------------------------------
Step "6/7" "写 config.json"
$cfgPath = Join-Path $SkillDir "config.json"
if ($DryRun) {
    Info "（演练）写入 ffmpeg / 模型路径，其余配置原样保留"
} elseif ($ff.Ffmpeg) {
    Write-Config $ff $modelDir
    if ($Py) {
        $chk = Invoke-Capture { & $Py -c "import json;json.load(open(r'$cfgPath',encoding='utf-8'));print('ok')" }
        if ($chk.Text.Trim() -eq "ok") { Ok "config.json 可被 Python 正常解析" } else { Bad "config.json 解析失败" }
    }
} else {
    Warn "ffmpeg 未就绪，跳过 config.json"
}

# 7 自检 --------------------------------------------------------
Step "7/7" "自检"
if ($SkipVerify -or $DryRun) {
    Info "已跳过"
} elseif ($Py) {
    $code = Invoke-Stream { & $Py (Join-Path $PSScriptRoot "selftest.py") }
    if ($code -ne 0) { Bad "自检未通过（详见上面的 FAIL 项）" }
} else {
    Bad "没有 Python，无法自检"
}

# 收尾 ----------------------------------------------------------
if ($NoSkillCopy) {
    Info "按参数跳过：不复制到 .workbuddy\skills\"
} else {
    Install-SkillCopy
}

Write-Host ""
Write-Host "----------------------------------------------------------------"
if ($script:Failures.Count -eq 0) {
    Write-Host "部署完成" -ForegroundColor Green
    Write-Host ""
    Write-Host "  图形界面：" -NoNewline
    Write-Host (Join-Path $SkillDir "web\start.bat") -ForegroundColor Cyan
    Write-Host "  出片： " -NoNewline
    Write-Host ("`"{0}`" -Video `"D:\你的视频.mp4`" -Music `"D:\bgm.mp3`"" -f (Join-Path $PSScriptRoot "run.ps1"))
    Write-Host "  自检： " -NoNewline
    Write-Host ("`"{0}`" `"{1}`"" -f $Py, (Join-Path $PSScriptRoot "selftest.py"))
    Write-Host ""
    Write-Host "  图形界面能配旁白、做封面、拼多段；run.ps1 只管把一条片子剪干净。"
    Write-Host "  也可以把视频文件直接拖到 deploy\run.bat 上。"
    exit 0
}

Write-Host ("部署完成，但有 {0} 项没通过：" -f $script:Failures.Count) -ForegroundColor Yellow
foreach ($f in $script:Failures) { Write-Host "  - $f" -ForegroundColor Yellow }
Write-Host ""
Write-Host "排查顺序见 deploy\README-部署.md 的「常见故障」。"
exit 1

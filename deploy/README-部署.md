# 换电脑部署说明

目标：在新机器上把「口播自动剪辑」跑起来，**一条命令**，装完自带自检。

---

## 一、最短路径

```
1. 把整个 LOCAL CUT 文件夹拷到新电脑
   → C:\Users\<你的用户名>\.workbuddy\skills\LOCAL CUT

2. 双击 LOCAL CUT\deploy\deploy.bat
```

就这样。脚本会依次处理 Python、VC++ 运行库、ffmpeg、pip 依赖、ASR 模型，最后写
`config.json` 并自检，全绿就说明能出片了。

**装完怎么用**：双击 `web\start.bat`，浏览器自动打开 `http://127.0.0.1:8765/`。
左边选素材（可多选，顺序即拼接顺序）、选配乐、写一句主题，点「开始剪辑」。
默认同时开了局域网，启动窗口里会打印一条 `http://192.168.x.x:8765/?t=xxxx`，
手机连同一个 WiFi 用这条地址打开就行（详见第五节）。

第一次跑建议先加 `-DryRun` 看一眼它打算做什么（不改任何文件）：

```powershell
.\deploy\deploy.ps1 -DryRun
```

---

## 二、前置条件

| 项 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10/11 x64 | 依赖 `curl.exe`（Win10 1803+ 自带）和 PowerShell 5.1 |
| 磁盘 | 约 1.2 GB | ffmpeg 100MB + 模型 484MB + 依赖 200MB + 余量 |
| 网络 | 能访问 pypi 镜像和 ModelScope | 走离线包则完全不需要 |
| 网络（配音） | 能访问 `speech.platform.bing.com` | 只用自动配音时需要；edge-tts 是逆向接口，离线不可用 |
| 权限 | 普通用户即可 | 只有装 VC++ 运行库那一步会弹一次 UAC |
| 显卡 | 不需要 | 纯 CPU 推理，i5 级别即可 |

**不需要**预装 Python、ffmpeg、CUDA。也别用 Python 3.13——`ctranslate2` 在 3.13 上
没有可靠轮子，脚本只接受 3.10/3.11/3.12，实测通过的是 **3.11**。

---

## 三、两种装法

### A. 在线一键（默认）

```powershell
cd C:\Users\<你>\.workbuddy\skills\LOCAL CUT\deploy
.\deploy.ps1
```

脚本按顺序做七件事，每步都会打 `[OK]` / `[!]` / `[X]`：

| 步骤 | 做什么 | 失败会怎样 |
|---|---|---|
| 1 | 找 Python 3.10-3.12，没有就装 3.11 | 装不上则后续全跳过 |
| 2 | 查 `msvcp140.dll`，缺则装 vc_redist | 缺它 ctranslate2 必挂 |
| 3 | 找 ffmpeg，没有则 winget 或下便携版 | 没有它整条链路不成立 |
| 4 | `pip install`（清华源 → 阿里源） | 换源重试，仍失败给出手动命令 |
| 5 | 从 ModelScope 下 whisper-small | 可用 `-SkipModel` 跳过 |
| 6 | 写 `config.json`（只改三个机器路径，其余保留） | 旧格式的 `music` 段会自动迁移 |
| 7 | 跑 `selftest.py`，17 项检查 | 逐项列出 FAIL 原因 |

第 4 步装的是 `requirements.txt` 里的四个包：`faster-whisper`、`requests`，
以及只服务配音和封面的 `edge-tts`、`pillow`。后两个缺了不影响剪片，
自检里会以 `[WARN]` 提示而不是 `[FAIL]`。

常用参数：

```powershell
.\deploy.ps1 -SkipModel          # 先装环境，模型以后补
.\deploy.ps1 -SkipVerify         # 跳过自检
.\deploy.ps1 -Root D:\tools\vu   # 换个安装目录
.\deploy.ps1 -NoSkillCopy        # 不往 .workbuddy\skills\ 复制
```

### B. 离线 U 盘（新电脑不能上网 / 下载只有几 KB/s）

**在旧电脑上**打一个包：

```powershell
cd C:\Users\<你>\.workbuddy\skills\LOCAL CUT\deploy
.\make-bundle.ps1
# → 桌面\video-use-bundle\  （约 700MB：ffmpeg + 模型 + wheel + 技能本体）
```

**在新电脑上**：

```powershell
# 1. 把 video-use-bundle 整个拷过去，比如 E:\video-use-bundle
# 2. 把包里的 LOCAL CUT 放到 %USERPROFILE%\.workbuddy\skills\
# 3. 跑
.\deploy\deploy.ps1 -Offline E:\video-use-bundle
```

`-Offline` 模式下脚本完全不联网：ffmpeg 从包里拷、模型从包里拷、pip 用
`--no-index --find-links` 从 `wheelhouse` 装。

### C. 完全手动（不想跑脚本）

```powershell
# 1. Python 3.11 + VC++ 运行库
winget install Python.Python.3.11
winget install Microsoft.VCRedist.2015+.x64

# 2. ffmpeg 便携版解压到 %LOCALAPPDATA%\video-use\ffmpeg\bin

# 3. 依赖
& "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe" -m pip install `
  -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 4. 模型
& "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe" `
  deploy\fetch_model.py --dest "$env:LOCALAPPDATA\video-use\models\faster-whisper-small"

# 5. 手写 config.json（照 config.example.json 改 ffmpeg / asr.model 两个路径）

# 6. 自检
& "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe" deploy\selftest.py
```

---

## 四、部署后目录长什么样

```
%LOCALAPPDATA%\video-use\            ← 所有重资产都在这里，删掉等于卸载
├─ python311\                        仅当本机原本没有 3.10-3.12 时才存在
├─ ffmpeg\bin\ffmpeg.exe  ffprobe.exe
├─ models\faster-whisper-small\      484MB
└─ .python                           记录用哪个解释器，run.ps1 靠它

C:\Users\<你>\.workbuddy\skills\LOCAL CUT\
├─ SKILL.md                          技能说明（给 WorkBuddy 看）
├─ config.json                       部署时按本机实际路径生成
├─ config.example.json               配置模板（带字段说明，手改时照它抄）
├─ requirements.txt                  Python 依赖
├─ helpers\                          十四个脚本 + config.py（配置读取，不算脚本）：
│    probe / transcribe / llm / plan / subtitle / render
│    tts（旁白：写稿+edge-tts）/ cover（封面：抽帧+压字）
│    bgm（配乐：测响度+定位+循环交叉淡化）
│    assemble（拼片：多条已剪片段 → 一条，字幕自动平移）
│    shots（视觉索引：切镜头 + 打标签 → clip.json，给多素材编排用）
│    orchestrate（编排：N 份索引 → 一条 assembly.json，可直接渲染）
│    audit（成片体检：六项检查 → final.report.json）
│    degrade（降级标记：走保底做法时打一行，页面收进黄条）
├─ web\                              图形界面
│    server.py / pipeline.py / index.html / downloader.py / start.bat
│    access_token.txt                局域网访问码（首次启动自动生成）
├─ tests\test_regressions.py         回归测试，改 helpers 后跑一遍
└─ deploy\                           部署与运行脚本
```

`config.json` 是唯一跟机器绑定的文件。换电脑重跑 `deploy.ps1` 只会改它的
`ffmpeg` / `ffprobe` / `asr.model` 三个路径，**其余全部原样保留**——
你调过的 `llm`、`subtitle`、`music`、`tts`、`render` 都不会被覆盖。
（早期版本会整份重写，把配乐路径和避让深度都清掉，已修。）

### 4.1 config.json 里值得调的几项

字段全貌和注释照 `config.example.json` 抄。下面这几个是实际会想动的：

| 字段 | 默认 | 什么时候改 |
|---|---|---|
| `music.bgm_offset_db` | `-10` | 配乐整体太吵/太轻。它定义「没人说话时音乐比人声低多少」，换歌不用重调 |
| `music.duck_db` | `-8` | 一说话音乐就「掉下去」太明显，往 `-5` 调；说话时还盖住人声，往 `-10` |
| `music.duck_db` 与 `bgm_offset_db` 的关系 | — | 停顿段比人声低 `bgm_offset_db`（-10）；说话段再叠一层避让，实测低 14~18dB |
| `music.path` | 空 | 填一条常用 BGM 路径，之后每次渲染自动带上（也可以用 `--music` 临时指定） |
| `subtitle.font` | `Microsoft YaHei` | 想换黑体就填 `SimHei`，**名字必须是 Windows 里装了的字体名**，不是文件名 |
| `subtitle.margin_ratio` | `0.06` | 字幕离底边太近/太远。0.06 是画面高度的 6% |
| `subtitle.max_chars` | `14` | 一行放不下就折行。竖屏 720 宽建议 12~14，再大会压到人 |
| `llm.local.api_base` | 局域网那台 Ollama | 换机器/换 IP/换端口时改这里，末尾必须是 `/api/chat` |
| `llm.local.model` | `qwen3.5:9b` | 换模型。**视觉类功能（视觉索引、判烧录字幕）要求模型带 mmproj**，纯文本模型会退回像素判断 |
| `tts.voice` | `zh-TW-HsiaoChenNeural` | 旁白音色。`python -m edge_tts --list-voices` 列出全部中文 name，抄进来即可 |
| `asr.hole_cut` | `2.0` | 画外音/笑场超过几秒就直接挖掉。老是被挖掉正常说话就调大到 3 |
| `cover.head_seconds` | `1.2` | 封面贴到成片第一帧的时长。想更久设 `2`；只想要 `cover.jpg`、不想动片子就设 `0` |
| `audit.longest_segment_warn` | `15` | 单段超过这么长就提示「一段到底」。素材本来就是长镜头、不想被念就调大 |
| `audit.lufs_tolerance` | `1.0` | 成片响度与 `-14 LUFS` 的允许偏差，超两倍判不合格 |
| `audit.cps_warn` | `9` | 字幕每秒字数。说话快、字幕老是来不及读，可以调到 10，但别超 12 |
| `audit.duration_tolerance` | `0.5` | 成片与计划时长的容差（秒）。老被报「时长对不上」再调 |

改完想验证字段有没有写错，跑 `python deploy\selftest.py`——它会检查
`config.json` 有没有留下已经废弃的键（那种键写着但代码不读，最容易让人误以为生效了）。

---

## 五、怎么出片

### 5.1 图形界面（推荐）

双击 **`web\start.bat`**，浏览器自动打开 `http://127.0.0.1:8765/`。

窗口里会打印这些，第二行是手机要用的：

```
剪辑台已启动：http://127.0.0.1:8765/
  局域网   http://192.168.100.133:8765/?t=x7Kp2mQ9aZ
  访问码   x7Kp2mQ9aZ（写在 ...\web\access_token.txt，删掉文件会重新生成）
```

**为什么有访问码**：这套接口能列磁盘目录、起 ffmpeg、写文件。绑到 `0.0.0.0` 之后
同网段任何设备都能打，所以非本机来源必须带码；本机 `127.0.0.1` 打开不需要。
码只输一次，之后靠浏览器 cookie 记 30 天。

页面上能做的事：

| 功能 | 说明 |
|---|---|
| 多选素材 | 顺序即拼接顺序；分辨率/帧率/音量不同会自动统一。页面上不能打散重组，要打散用 `orchestrate.py`（见 5.5）或 `assemble.py`（见 5.3） |
| 配乐 | 可选。选视频文件会取它的音轨，自动做响度归一 + 人声避让 |
| 原片声音 | 默认**保留**（原片的人声和环境音都在）。素材本身有杂音就取消勾选「保留原片声音」：原片那条音轨整条不接进来，成片只留旁白和配乐 |
| 主题 | 一句话说清片子讲什么。既决定「哪些废话该删」，也决定没人声时旁白写什么 |
| 自动配音 | 素材里**没人说话**时，AI 按**真实镜头切点**分段（不硬切，短于 1.2s 的淡入帧并进邻段）、每个镜头看一帧，产出「**哪一秒画面上是什么**」的镜头表；写稿**一个镜头一段**，写的是**卖点**（画面里的东西算「这个产品具备什么」，要换成「省了什么 / 好了哪一步 / 用起来省不省心」，不许把物件名挨个念一遍），每个镜头第一句会钉在该镜头的起点上；配音**整段合成一次**（语调连贯），再按句切片、按镜头锚点重排句间停顿（每句字数按额度除法给、镜头边界最多停 1.2s、句间最多停 0.65s）；只够说一件事的短片（额度不到 30 字）不套三个方向，改讲一件事。素材里本来有人声、又**保留原声**时会跳过（否则两个人在讲同一件事）；但**关掉原片声音就一定配**——原声都不进成片了，不补旁白就是一条静音片。想自己写稿就填「旁白文案」（填了就不看画面） |
| 手机上传 | 素材选择器浏览的是**这台电脑**的磁盘，手机相册不在里面——点「手机上传…」从相册挑视频直接传到本机（落在 `C:\Users\<你>\Videos\手机上传\`），传完自动进素材列表，带进度。4GB 上限、同名不覆盖 |
| 封面 | 从成片抽帧 + 压标题（**画面正中**，配中心渐深遮罩），出 `cover.jpg`，并贴到成片第一帧（`cover.head_seconds`，默认 1.2s，字幕同步后移）。标题留空由 AI 写（≤10 字） |
| 贴链接 | 选素材/配乐的弹窗里有输入框，粘抖音/小红书/视频号分享链接直接下载来用 |
| 烧字幕 | 默认开。原片自带字幕时页面会提示并自动关掉（否则两层字叠一起）。检测先问本机视觉模型，模型不可用才回落到像素判断 |
| 成片体检 | 出片后自动跑，结论落在 `final.report.json`（时长/节奏/响度/字幕/画幅/产物六项）。**不合格或用了保底做法，成品上方会出现黄条** |

产物在页面上直接预览，也落盘在素材同级的 `edit_out\<时间_主题>\`：
`final.mp4`（首帧就是 `cover.jpg`）/ `cover.jpg` / `final.report.json`（体检单）/ `final.srt` /
`voiceover.txt`（有旁白时）/ `edl.json` / `degradations.json`（这次用了哪些保底做法）/
`scene.json`（有旁白时，AI 看到的画面事实，重跑复用）。
封面的原片备份在 `.work\body.mp4`，改标题重做封面时不会叠第二层。

**只在本机用**：`web\start.bat --host 127.0.0.1`（或 `python web\server.py --host 127.0.0.1`）。
不加这个参数就一直开着局域网。

### 5.2 拖拽 / 命令行

**拖拽**：把视频文件拖到 `deploy\run.bat` 上，一路回车。

**命令行**：

```powershell
cd C:\Users\<你>\.workbuddy\skills\LOCAL CUT\deploy
.\run.ps1 -Video D:\raw\口播.mp4 -Music D:\bgm\轻快.mp3
```

`run.ps1` 跑四步，第三步会停下来让你看「要删哪几句」，回车才继续：

1. **盘点** —— 时长/分辨率/音轨/峰值，峰值低于 -60 说明录错轨
2. **转录** —— 本地 faster-whisper，逐词时间戳，10 分钟片子约 1.5 分钟
3. **决策** —— 本地大模型判断删哪几句，打印清单，**人工确认**
4. **渲染** —— 按词边界剪切 → 烧字幕 → 混 BGM → 响度归一到 -14 LUFS

产物在视频旁边的 `edit\`：`final.mp4`（成片）、`final.srt`（字幕）、
`edl.json`（剪辑清单，可手改后重渲染）、`final.report.json`（体检单）。

**单看体检**（出完片也可以事后跑，它只读产物、不改片子）：

```powershell
cd C:\Users\<你>\.workbuddy\skills\LOCAL CUT
$PY = "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
& $PY helpers\audit.py D:\raw\edit\final.mp4 --edit-dir D:\raw\edit --cover
& $PY helpers\audit.py D:\raw\edit\final.mp4 --edit-dir D:\raw\edit --strict   # 不合格时退出码 2
```

参数：`-Yes` 跳过确认；`-Force` 忽略转录缓存重新转写。

**在 WorkBuddy 里**直接说「把这段口播剪一下」也会走同一套脚本。

`run.ps1` 只管「一条片子剪干净」，**不配旁白、不做封面、不拼多段**——那几件走 5.1 的图形界面。

### 5.3 拼已剪片段（多段合成一条）

已经有几条剪好的片段（各自带 `final.srt`），想拼成一条：

```powershell
python helpers\assemble.py D:\out\assembly.json
```

`assembly.json`：

```jsonc
{
  "canvas": {"width": 1080, "height": 1920, "fps": 30},   // 省了就取第一条的分辨率
  "clips": ["D:\\out\\a\\final.mp4", {"path": "D:\\out\\b\\final.mp4", "srt": "D:\\out\\b\\final.srt"}],
  "music": "D:\\bgm\\轻松.mp3",   // 可选
  "burn_subs": true,
  "out": "D:\\out\\合集.mp4"
}
```

它会做四件事：把每条按比例缩放补边到同一画布（不拉伸）、按平均音量把各段拉平、
把每条的字幕按前面所有片段的累计时长往后平移、再交给 `render.py` 统一烧字幕和归一到 -14 LUFS。
字幕默认按同名 `.srt` 找；文件名不一样就显式写 `srt` 字段。

可选参数：`--out` / `--music` / `--no-subs` / `--mute-source`（去掉原片声音，只留旁白和配乐）
/ `--dry-run`（只打印分段和字幕，不出片）。

### 5.4 给素材建视觉索引（多素材编排的前置）

素材多了以后，剪之前先让程序看懂画面：

```powershell
python helpers\shots.py D:\raw\clip_01.mp4 D:\raw\clip_02.mp4
```

每条素材旁边生成同名 `.json`（`clip_01.json`），内容是：

- `shots`：镜头区间 + 3~5 个标签 + 能不能用（`usable`）+ 画面里读到的文字（`ocr`）
- `summary`：这段讲什么（`topic`）、适合放在成片的哪个位置（`role`）

30 秒素材约 20 秒跑完。源文件没改就跳过、不重复请求模型；要重建加 `--force`。

**注意**：索引只描述画面，不做删除判断；视觉能力只在本机 9B 上可用（35B 那个端点没有 mmproj）。

### 5.5 多素材自动编排（把一堆碎片排成一条）

先用 5.4 把每条素材索引好，然后一条命令排成片：

```powershell
python helpers\orchestrate.py D:\raw --target 60 --out D:\out\assembly.json --render D:\out\final.mp4
```

`D:\raw` 里的每份 `.json` 都会被读进来（不是索引的 json 自动跳过）。不加 `--render` 就只产出清单，
清单本身就是给人改的：哪段先、哪段后、哪段不要，改完再渲染。

输出 `assembly.json` 就是一份 EDL（`canvas` + `segments`），`render.py` 直接能吃：

```jsonc
{
  "canvas": {"width": 736, "height": 1280, "fps": 24},
  "target": 60, "duration": 58.21,
  "segments": [
    {"source": "D:/raw/f05.mp4", "start": 0.0, "end": 7.27,
     "role": "hook", "tags": ["室内","人物特写"], "gain_db": -0.2}
  ]
}
```

四步里只有两步麻烦模型，其余都在代码里收口：

| 步 | 谁做 | 说明 |
|---|---|---|
| 候选 | 代码 | 去掉不可用/短于 0.8s/重复的镜头；单条素材最多 3 段且均匀分布；超长镜头按成片 1/6 截尾 |
| 选优 | 模型 | 每 18 个候选问一次，最多挑 k 个；返回越界/重复/乱序都能修 |
| 排序 | 模型 | 只让它「分三段」：开头 / 中间 / 结尾。比让它排全排列稳得多 |
| 校准 | 代码 | 按顺序装到目标时长，多出来截尾，不够从备选补（补在收尾段之前） |

**模型不行也不会出废片**：选优失败 → 按可用性兜底；排序失败 → 按 `role` 兜底；
挑少了 → 备选补齐；整个挂掉 → 仍然产出完整清单（顺序等于素材顺序）。

**已知限制**：素材本身带烧录字幕时，成片里会出现多套字幕样式（每条素材一套），
编排器不处理这个——要处理得裁掉那块画面，属于渲染阶段的事。

---

## 六、常见故障

| 症状 | 原因 | 处理 |
|---|---|---|
| `DLL load failed while importing _ext` | 缺 VC++ 运行库 | 装 `vc_redist.x64.exe`（脚本第 2 步）；装完重开终端 |
| `No suitable Python runtime found` | 没有 3.11，或只有 3.13 | 装 3.11，脚本第 1 步会自动装 |
| pip 下载只有几 KB/s | 官方源在国内很慢 | 脚本已默认清华源；手动时加 `-i https://pypi.tuna.tsinghua.edu.cn/simple` |
| 模型下载卡住 | ModelScope 抖动 | 重跑 `deploy\fetch_model.py`，已下好的文件会跳过 |
| 字幕显示成方块 | 找不到 `msyh.ttc` | 装「微软雅黑」（Win 自带），或改 `config.json` 的 `subtitle.font` 为 `SimHei` |
| `找不到 ffmpeg` | 路径没写进 config | 重跑 `deploy.ps1`，或手动改 `config.json` 的 `ffmpeg` / `ffprobe` |
| 剪辑决策报「连不上」 | 局域网 LLM 没开 / IP 变了 | 改 `config.json` 的 `llm.local.api_base`，或 `llm.mode` 切 `online` 并填 key |
| 删除占比超上限 | 模型判得太狠 | 加 `--max-cut-ratio 0.7`，或换更大的 LLM |
| 禁止运行脚本 | 执行策略 | `deploy.bat` 已带 `-ExecutionPolicy Bypass`；直接跑 `.ps1` 才会遇到 |
| 控制台中文乱码 | 代码页不是 UTF-8 | 用 `deploy.bat` / `run.bat` 启动（内部已 `chcp 65001`）；新版 `server.py` 会自己把输出对齐到当前代码页，直接 `python web\server.py` 也不花 |
| 双击 `web\start.bat` 报 `'?server.py…' 不是内部或外部命令`，或去找 `C:\Windows\system32\server.py` | 旧版 `start.bat` 是 UTF-8 带中文注记，cmd 按代码页解析时行被错位吞并 | 已修：整份文件改成纯 ASCII（和 `deploy.bat` 同一规矩）。升级到这个版本即可，不要给 `.bat` 加中文注释 |
| 页面「日志」里中文是一串 `�` | 旧版子进程按 GBK 写、父进程按 UTF-8 解 | 已修：`run_cmd` 给子进程注入 `PYTHONIOENCODING=utf-8`。重启服务即可 |
| 手机打不开 `http://192.168.x.x:8765/` | Windows 防火墙没放行 | 首次启动弹窗勾**专用网络**；或去「允许应用通过防火墙」给 python.exe 放行 |
| 手机打开是「请输入访问码」 | 正常，远程访问要码 | 用启动窗口里带 `?t=` 的完整地址，或输 `web\access_token.txt` 里那串 |
| 输过码又要求输 | cookie 过期（30 天）或换了浏览器 | 重新打开带 `?t=` 的地址 |
| 昨天能连今天连不上 | 内网 IP 随 DHCP 变了 | 看启动窗口新打印的地址；路由器上给这台机器做 IP 绑定可固定 |
| 手机上点「选择视频」，看到的全是电脑的目录 | 正常：那个选择器浏览的就是**这台电脑**的磁盘，手机相册不在里面 | 用旁边的「手机上传…」，从相册挑；传完落在 `Videos\手机上传\`，自动进素材列表 |
| 手机上传一直 0%，或传到一半断 | 大文件走 WiFi 不稳 / 手机锁屏断网 / 离开同一个网段 | 保持亮屏重试；确认手机和电脑连的是同一个 WiFi（不是 4G）；传到一半的文件服务端会自动删掉，不会留半截素材 |
| 手机上传提示「文件太大」 | 单条上限 4GB | 先在手机相册里裁短，或用数据线拷到电脑再用「选择视频」 |
| 手机上传成功了，但素材列表里没有 | 页面是旧版本（没有上传入口） | 强刷页面（下拉刷新或清缓存）再试；服务端 `/api/upload` 在升级后就有 |
| 提示「没装 edge-tts」/ 配音失败 | 依赖缺失或没网 | `python -m pip install edge-tts`；配音必须联网，不想联网就把「自动配音」勾掉 |
| 旁白写的和画面对不上 | AI 没看画面（本机模型离线），或镜头表没覆盖到关键画面 | 看日志里「画面事实 / 画面分段：…」那两块对不对；黄条有 `tts.scene_unavailable` 就是没看成。对不上就在页面自己填文案。注意：**每个镜头第一句**是钉在镜头切换点上的，镜头**内部**的句子仍可能提前或拖后（本机 9B 写不出能量好长度的句子）|
| 旁白像在念说明书 / 一点卖点都没有 | 老版本的写稿 prompt 只写了「别复述画面」，没写「要怎么写成卖点」，模型就把画面里的东西挨个念一遍（实测产出：「不锈钢电火灶配燃气灶。电磁炉烤箱功能全，抽油烟保整洁。」） | 已修：写稿改成按「省了什么 / 好了哪一步 / 省不省心」几个方向写，单一性能型产品（比如抽油烟机）可以直接把这个本事讲透；画面里东西多时**整段最多提 2 个名字**。仍不满意就在页面填「旁白文案」 |
| 旁白听着赶 | 稿子写超了（本机模型不守字数），语速已压到下限 `RATE_MIN`（-12%）还不够 | 现在超字数会先压一次、压不动就整句删一句；仍超黄条里会有 `tts.voice_short` 或字幕「N 字/秒」超过 9。想稳就自己填一段 68 字左右的稿 |
| 旁白像「一段一段黏起来」/ 句间有明显接缝 | 老版本是逐句合成再拼，每句都从头起调、句末收死 | 已修：现在整段合成一条、只切句间静音。还听着断就先看 `voiceover.mp3` 是不是老产物（重新出片即可）|
| 句间停顿太长 / 太齐 | 停顿上限 `GAP_SOFT`（0.65s）是拍的数，没经过主观确认 | 改 `helpers/tts.py` 里的 `GAP_SOFT`（句间）、`GAP_MAX`（镜头边界）、`GAP_FLOOR`（下限）|
| 旁白听着赶 | 稿子写超了（本机模型不守字数），语速已压到下限 `RATE_MIN`（-12%）还不够 | 现在会先压一次、压不动就整句删一句。仍赶就看黄条有没有 `tts.voice_short`；想稳就自己填一段 68 字左右的稿。体检单「字幕最快 N 字/秒」也可以参考，超过 9 就是念太快 |
| 日志出现「稿里写了画面里没有的东西…已按画面重写一遍」 | 第一次写的稿把 `missing` 里的东西当成了画面，已自动重写 | 正常流程，不是错误。最终稿会打在它下面，看一眼没问题就行 |
| 关掉了原片声音，成片却没配音、整条静音 | 老版本只看「素材里有没有人声」决定要不要配音：素材有人说话就跳过，完全没管原声已经被删了 | 已修：关掉原片声音时一定配旁白（原声不进成片，就不存在「两个人讲同一件事」）。老作业重新出片即可；字幕也会跟着新旁白重做 |
| 页面提示「画面底部像是有字，已取消烧字幕」，但成片里其实原来没字 | 老版本靠像素判断，不锈钢台面 / 白色桌面会被当成白字 | 已修：现在先问视觉模型，模型不可用才回落像素法。旧版本升级后重开页面即可 |
| 选完素材停 1~2 秒才出提示 | 正常：在等视觉模型判有没有自带字幕 | 模型离线时会等 3 秒然后回落像素判断，不影响出片 |
| 自检报「config.json 无过时字段」 | 配置里还留着已废弃的键（如 `music.gain_db`） | 按 `config.example.json` 补齐对应段，删掉旧键。或重跑 `deploy.ps1`，它会自动迁移 `music` 段 |
| 自检报「全部 helper 可导入」失败 | 部署包复制不完整，或 `helpers\` 里缺 .py | 重跑 `deploy.ps1`，或从离线包重新拷 `LOCAL CUT` |
| 成片上方黄条列着「视觉判字幕不可用，改用像素法」 | 本机视觉模型离线/不带 mmproj，判自带字幕退回了像素法 | 片子照样能用。要准确判断就按 4.1 换带视觉的模型；黄条只是提醒你「这次判得可能不准」 |
| 体检单说「有人声却一条字幕都没有」 | 烧字幕被关掉了，或字幕时间轴跑出了片尾 | 先看黄条有没有 `probe.subs_*`；是误判就重新勾上「烧字幕」再跑一次 |
| 成片整条没声音 | 取消了「保留原片声音」，又没配乐、也没生成旁白 | 黄条会写 `audio.silent`（体检判「留意」不判不合格）。勾回原片声音、或加一条配乐 |
| 取消「保留原片声音」后，原片里说的话听不到了 | 这个勾选去掉的是**整条**原片音轨，人声和环境音一起没 | 黄条会写 `audio.muted_speech` 并报出词数。只想压掉杂音就该勾回来（目前没有「只去噪不删人声」这档） |
| 体检单说「最长一段 20s」 | 素材本身是一个长镜头，剪辑没切 | 不是错。要更碎就用 `orchestrate.py` 从多条素材里排，或在 `plan.py` 里调小段长 |

自检单独跑：

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe" deploy\selftest.py
```

它会自己合成 2 秒画面 + 两条中文字幕烧一遍，所以字体、libass、编码问题都能提前暴露。

---

## 七、迁移清单（老机器要带走什么）

| 带什么 | 为什么 | 不带会怎样 |
|---|---|---|
| `LOCAL CUT\` 整个目录 | 代码 + 部署脚本 | 什么都没有 |
| `models\faster-whisper-small\` | 484MB，重下要几分钟 | 脚本会重下 |
| `ffmpeg\bin\` | 100MB，重下看网速 | 脚本会重下或 winget |
| `config.json` 里的 `llm` 段 | 局域网 IP 因机器而异 | 新机器上要重填 |
| `web\access_token.txt` | 局域网访问码，带走就不用给手机重输 | 新机器首次启动会重新生成 |

前两项和 ffmpeg 都可以让 `make-bundle.ps1` 一次打包。

---

## 八、卸载

```powershell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\video-use"
Remove-Item -Recurse -Force "$env:USERPROFILE\.workbuddy\skills\LOCAL CUT"
```

没有注册表、没有服务、没有系统 PATH 改动。装过的 VC++ 运行库留着（别的软件也要用）。

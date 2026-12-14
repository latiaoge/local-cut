# LOCAL CUT

> **全本地视频剪辑台** —— 自动剪辑、格式转换、绿幕抠图、时间线精剪，一个浏览器全搞定。**完全本机离线**：素材、转写、大模型决策、配音、成片全程不出本机，断网也能剪片。

方法论参考开源项目 [video-use](https://github.com/browser-use/video-use)，但**不是 fork**：改为 `faster-whisper` 本地转录（模型一次下载后离线可用）、中文硬字幕、开箱即用的 Web 界面 + 命令行双入口。

**演示视频**：[免费完全离线 AI 本地粗剪视频工具（哔哩哔哩）](https://bili2233.cn/XNRAbjE)

## 本机离线能力

- **多模态大模型**：本机 Ollama 跑 `gemma4:e4b`，负责剪辑决策与看画面理解（视觉打标签、判烧录字幕、旁白写稿），全程本地，无需云端 API
- **本机 TTS**：旁白用 Windows 系统自带语音，通过 `comtypes` + `SAPI.SpVoice` 文件流直接合成音频，**不联网、不依赖任何在线服务**
- **离线闭环**：转写（faster-whisper）→ 决策/视觉（Ollama）→ 配音（SAPI）→ 渲染（ffmpeg）全部留在本机；模型与 ffmpeg 首次下载后可完全断网运行

## 界面预览

**自动剪辑台** — 素材、声音、主题与旁白模块化配置，右侧实时监视器：

![自动剪辑台主界面](images/auto-edit-main.png)

**长片高光剪辑** — 长素材自动切片，逐条预览成片与出片体检报告：

![长片高光剪辑结果](images/highlight-edit.png)

**时间线剪辑** — 多轨编辑台（开发中），素材/字幕/音频分轨排布，右侧 AI 助手与成片参数面板：

![时间线剪辑台](images/timeline-editor.jpg)

## 功能特性

### 1. 自动剪辑（短片 + 长片高光）

- **短片一键出片**：转写 → 本地 LLM 判断删口误/重说/语气词 → 词边界精确剪切 → 烧中文硬字幕 → 混 BGM → 响度归一 → 出封面 → 出片体检，全程自动
- **长片切高光**：30 分钟~3 小时的长素材，自动挑出 N 条 15~60 秒能直接发的高光片段，逐条渲染、出封面、体检。并回自动剪辑表单，字幕/封面/比例/清晰度全部沿用主流程；生成后可在候选卡改选重渲，取消勾选不删已出片子
- **智能旁白**：素材无人声时抽帧让多模态大模型看画面、按主题写稿，用本机 SAPI 语音合成（离线，不联网）
- **自动封面**：抽帧挑选 + 标题压字，贴到第一帧（适配抖音/视频号首帧即封面规则）
- **出片体检**：时长、响度、字幕密度等自动检查，黄条提示保底做法，落盘 `final.report.json`

### 2. 格式转换

- **视频容器**：MP4 / MOV / MKV / WebM / AVI / FLV / TS —— 目标容器兼容源编码时秒级 `-c copy` 换壳（视频流 MD5 不变），不兼容才重编
- **纯音频导出**：MP3 / M4A / WAV / FLAC / OGG
- **画幅转换**：9:16 / 16:9 / 4:5 / 1:1 / 21:9 等，`pad`（留黑）/ `crop`（铺满）/ `blur`（模糊背景）三种适配，按短边算分辨率（如 9:16 → 1080×1920）
- **字体切换**：按 `family name` 正确识别，字号与每行字数按画幅自动算

### 3. 绿幕抠图

- 色键抠图：自动从画面四角取中位色作键色 + `despill` 去绿边（实测绿边残留 0 像素）
- 三种输出：透明 MOV（ProRes 4444，12-bit alpha）、透明 WebM（VP9 yuva420p）、垫背景合成（纯色/图片/视频）
- 独立工具，不与自动剪辑混用（成片流水线不保留 alpha 通道）

### 4. 时间线剪辑（类似剪映，开发中）

- 多轨编辑台：画面轨 / 字幕轨 / 旁白轨 / 音频轨，剪映式布局（左素材库、中预览、右参数、下时间线）
- 像素坐标时间线（`Ctrl+滚轮` 缩放）、分割/删除/前移、素材拖入轨道、音画分离
- 快捷键对齐剪映（`Ctrl+B`/`Ctrl+K` 分割、`↑/↓` 跳刀口等），操作可撤销
- 自动剪辑出的作业、以及长片切片作业都能直接进时间线精剪
- ⚠️ **仍在开发中**：关键帧、滤镜、画中画、多时间线尚未实现

### 其他

- **一句话入口**：说「转成 9:16，字幕用霞鹜文楷，然后自动剪辑」，自动翻译成表单参数（正则优先、模型补空）
- **贴链接下载**：素材/配乐弹窗粘贴抖音/小红书/视频号分享链接即可下载
- **局域网访问**：同一 WiFi 手机可访问剪辑台
- **Web + CLI 双入口**：浏览器点选即可，命令行走同一套 helpers

## 快速开始（Windows）

### 1. 首次部署

```powershell
# 用 PowerShell 进入项目目录，一键安装 Python / VC++ 运行库 / ffmpeg / 依赖 / 模型并自检
.\deploy\deploy.ps1
```

或双击 `deploy\deploy.bat`。换电脑重跑一次即可，脚本会按本机情况生成 `config.json`。完整说明见 [`deploy/README-部署.md`](deploy/README-部署.md)。

> 环境有问题先跑 `python deploy\selftest.py` 定位，不要猜。

### 2. 启动 Web 界面

```bat
web\start.bat
```

浏览器自动打开 `http://127.0.0.1:8765/`。左侧选素材和配乐、写一句主题，点「开始剪辑」，右侧看进度和成品。

默认绑定 `0.0.0.0`，同一 WiFi 下手机可访问（需带访问码，码存在 `web/access_token.txt`）。只在本机使用可加 `--host 127.0.0.1`。

### 3. 命令行入口

```bash
PY="/path/to/python.exe"   # Python 3.10-3.12，推荐 3.11
SK="./helpers"

$PY $SK/probe.py raw.mp4
$PY $SK/transcribe.py raw.mp4
$PY $SK/plan.py raw.mp4 --topic "这条片子讲什么"
$PY $SK/render.py raw.mp4 --music bgm.mp3
$PY $SK/audit.py DIR/final.mp4 --edit-dir DIR --cover
```

## 环境要求

**操作系统**：Windows 10 / Windows 11（x64）

**实测配置**（可流畅运行）：

**本机设备实测**（本人机器，可流畅运行）：

| 部件 | 配置 |
|---|---|
| 处理器 | Intel Core i5-14400 @ 2.50 GHz |
| 机带 RAM | 16.0 GB，速度 4800 MHz |
| 显卡 | Intel UHD Graphics 730（128 MB）—— 非必需，转写走 CPU int8 |
| 存储 | 954 GB（已使用 88 GB）；项目含模型与 ffmpeg 约 1.1 GB |

> 无独立显卡也能跑：ASR 走 CPU int8，实测 i5-14400 上 26 秒口播转录约 3.6 秒（约 7 倍速）。

| 组件 | 版本 / 说明 |
|---|---|
| Python | **3.10–3.12**（推荐 3.11）；3.13 上 ctranslate2 的 DLL 加载会失败 |
| ffmpeg / ffprobe | 便携版即可，无需安装 |
| ASR | faster-whisper 1.2.1 + ctranslate2 4.9.1，CPU int8 |
| ASR 模型 | `faster-whisper-small`（约 484MB，部署脚本自动下载） |
| 多模态 LLM | 本机 Ollama（`gemma4:e4b`），负责剪辑决策与画面理解，离线可用 |
| 本机 TTS | `comtypes` + `SAPI.SpVoice` 文件流（Windows 系统语音，离线） |
| 可选 | Pillow（封面）；edge-tts（联网旁白备选） |

Python 依赖：

```bash
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

## 配置

`config.json` 由部署脚本按本机实际情况生成，路径一律以它为准，不要在代码里硬编码。字段结构见 `config.example.json`（复制后按需修改）。优先级：命令行参数 > 环境变量 > `config.json` > 内置默认值。

## 目录结构

```
.
├── SKILL.md              # 完整使用说明（工作流、判据、迭代记录）
├── config.example.json   # 配置模板
├── helpers/              # 核心剪辑脚本（probe/transcribe/plan/render/bgm/cover/audit...）
├── web/                  # Web 界面与后端（server.py / pipeline.py / start.bat）
├── deploy/               # 部署、自检、离线打包脚本与部署文档
├── assets/               # 字体等静态资源
├── images/               # README 界面预览截图
├── models/               # ASR 模型（Git LFS，部署脚本可自动下载）
├── ffmpeg/               # ffmpeg 便携版（Git LFS，部署脚本可自动下载）
└── data/                 # 运行时数据（素材库 db、缩略图等，不入库）
```

## 关于大文件（Git LFS）

`ffmpeg/*.exe` 与 `models/faster-whisper-small/model.bin` 均超过 GitHub 单文件 100MB 限制，通过 **Git LFS** 跟踪。克隆后如需完整本地文件：

```bash
git lfs pull
```

不想拉 LFS 大文件也可跳过——运行 `deploy/deploy.ps1` 会自动下载模型和 ffmpeg。

## 隐私与安全

- 素材、转录、成片全部留在本地，无任何上传
- `config.json`（含内网地址与本机路径）、`web/access_token.txt`（访问码）、`data/`（素材库）已加入 `.gitignore`，不会入库
- 线上 API 的 key 默认为空；如需使用，在 `config.json` 的 `llm.online.api_key` 中填写，切勿提交

## 许可

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)（非商业许可）：

- **允许**：个人学习、研究、测试、私人娱乐、爱好者/业余项目等非商业用途，可自由使用、修改、分发（须保留许可与版权声明）。
- **商业使用需授权**：任何商业用途（收费产品/服务、企业生产经营、客户交付、SaaS 等）须事先获得作者书面许可。请通过 [GitHub @latiaoge](https://github.com/latiaoge) 联系洽谈。

方法论参考 [browser-use/video-use](https://github.com/browser-use/video-use)（MIT），本项目为独立重写实现，非 fork；上游方法论不受版权保护，本项目未复制其代码。

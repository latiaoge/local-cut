# LOCAL CUT

> 全本地的口播视频自动剪辑：给一段讲话/口播原片，自动转写、剪掉口误重说与语气词、烧中文硬字幕、配背景音乐，直接出成片 mp4。

核心链路：**转写 → 本地大模型决定删哪几句 → 按词边界剪切 → 烧中文字幕 → 混 BGM → 响度归一**。素材与成片全程不出本机（首次下载 ASR 模型除外），剪辑决策走局域网上的本地大模型，也可切换为线上 API。

## 与 video-use 的关系

本项目的方法论参考了开源项目 [video-use](https://github.com/browser-use/video-use)，但**不是 fork**，而是针对中文口播场景重写的本地化实现：

- 上游依赖 ElevenLabs 付费转录；本项目改用 `faster-whisper` 本地转录，模型一次下载后离线可用
- 上游字幕默认英文两词全大写；本项目默认中文硬字幕（14 字/行、最多 2 行）
- 上游通过聊天式 agent 驱动；本项目提供开箱即用的 Web 界面 + 命令行双入口

## 功能特性

- **自动去废话**：转写后由本地 LLM 判断删除口误、重说、语气词，按词边界精确剪切
- **中文硬字幕**：逐词时间戳驱动，自动断句、控制单行字数与停留时长
- **BGM 自动混音**：响度归一 + sidechain 人声避让，换歌不用手调参数
- **智能配旁白**：素材无人声时抽帧让 AI 看画面，按主题写稿并用 edge-tts 合成
- **自动封面**：从成片抽帧挑选，压上标题并贴到第一帧（适配抖音/视频号首帧即封面的规则）
- **出片体检**：自动检查时长、响度、字幕密度等，黄条提示所有"保底做法"，并落盘 `final.report.json`
- **Web + CLI 双入口**：浏览器点选素材即可剪辑，命令行走同一套 helpers
- **支持贴链接下载**：素材/配乐弹窗可粘贴抖音/小红书/视频号分享链接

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

| 部件 | 配置 |
|---|---|
| CPU | Intel Core i5-14400 @ 2.50 GHz |
| 内存 | 16.0 GB DDR5 4800 MHz |
| 显卡 | Intel UHD Graphics 730（128 MB）—— 非必需，转写走 CPU int8 |
| 存储 | 954 GB（已用 64 GB）；项目含模型与 ffmpeg 约 1.1 GB |

> 无独立显卡也能跑：ASR 走 CPU int8，实测 i5-14400 上 26 秒口播转录约 3.6 秒（约 7 倍速）。

| 组件 | 版本 / 说明 |
|---|---|
| Python | **3.10–3.12**（推荐 3.11）；3.13 上 ctranslate2 的 DLL 加载会失败 |
| ffmpeg / ffprobe | 便携版即可，无需安装 |
| ASR | faster-whisper 1.2.1 + ctranslate2 4.9.1，CPU int8 |
| ASR 模型 | `faster-whisper-small`（约 484MB，部署脚本自动下载） |
| LLM | 默认本地 Ollama（`qwen3.5:9b`），可切 OpenAI 兼容线上 API |
| 可选 | edge-tts（旁白，需联网）、Pillow（封面） |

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

方法论参考 [browser-use/video-use](https://github.com/browser-use/video-use)（MIT）。本项目为独立重写实现。

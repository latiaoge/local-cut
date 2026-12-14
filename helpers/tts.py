"""无口播素材的旁白：先看画面 → 按画面事实写稿 → edge-tts 合成 → 出词级时间戳。

只暴露一个后端协议：synth(text, voice, rate) -> (mp3, duration, words)。
换其它引擎只改 synth()，调用方（pipeline / render）不动。

合成有两条路：先 edge-tts（联网，带词级时间戳），用不了就换本机 SAPI 语音
（不联网；时间戳是按句/小句/字摊出来的，见 synth_local）。

字数与时长：中文口播实测约 4.3 字/秒。写稿给的是区间，不保证精确，
超长由调用方按实际时长压缩（atempo），这里只管把话说清楚。

**写稿前先抽帧问视觉**：只给主题时模型会照着「主题该有的样子」编——电火灶素材
画面里一个火星都没有，稿子却写「蓝焰一拧就着，锅底烧得通红」。所以先把画面里
确实出现的东西列成事实，再让模型在这份事实里写，最后校验一遍有没有写到画面
没有的明火。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import config
import degrade
import llm
import shots
import subtitle

DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"

BACKEND = ""          # 这一条作业最后用成的引擎："edge" / "local"（空 = 还没合成过）
LOCAL_VOICE = ""      # 本机语音实际用的音色名（写进 voiceover.json，别冒充 edge 音色）


def _edge_ready() -> str:
    """edge-tts 现在能不能用：空串 = 能用，否则一句话说清为什么不能。

    只拉一次音色列表（实测 1.3s）：它同时验证了装包、联网、音色这三件事，
    比「试合成一句」便宜，也不会在 TTS 服务上留一条垃圾音频。
    """
    try:
        import edge_tts
    except ImportError:
        return "没装 edge-tts"
    try:
        voices = asyncio.run(asyncio.wait_for(edge_tts.list_voices(), 10))
    except Exception as e:  # noqa: BLE001 - 断网/接口变更都归到这里
        return f"连不上（{type(e).__name__}）"
    if DEFAULT_VOICE not in {str(v.get("ShortName") or "") for v in voices}:
        return f"音色表里没有 {DEFAULT_VOICE}"
    return ""


def ready() -> tuple[bool, str, str]:
    """配音现在能不能用：返回 (能不能, 一句说明, 用哪个引擎 edge|local)。

    以前 edge-tts 不可用就等于「这条不配旁白」——它要联网，合成那一步才抛，
    而那时剪、写、字幕已经全做完。现在断网不再是死路：本机 SAPI 语音还在，
    降一档接着念（音色差一截、字幕差半拍，但片子有声音）；两条都不行才真配不了。
    """
    forced = _forced()
    if forced == "local":
        ok, why = local_ready()
        if not ok:
            return False, f"指定走本机语音，但本机语音也不行（{why}）", ""
        return True, f"按 LOCAL_CUT_TTS=local 指定的，音色 {why}", "local"
    edge_why = _edge_ready()
    if not edge_why:
        return True, "", "edge"
    ok, why = local_ready()
    if ok:
        return True, f"edge-tts {edge_why}，改走本机音色 {why}", "local"
    return False, f"edge-tts {edge_why}；本机语音也不行（{why}）", ""

SYSTEM = (
    "你是短视频口播文案。只输出正文，不要标题、不要分点、不要解释、不要引号、不要括号注释。"
)

# 实测 9B 在“约 82 字”时会写到 99 字，给区间比给单点更稳
#
# 「按三个角度各写一句」是这一版的核心：只写「要卖点不要清单」，9B 照样把画面里的
# 设备名挨个念一遍（实测 3/3 全是「A 配 B。C 功能全。」）。改成给它三个**要填的槽**
# （省了什么 / 快在哪 / 省心在哪），它才肯离开「报设备名」这个动作——裸输出 3/3 变卖点。
BLOCK_PROMPT = """主题：{topic}
{want}{angle}这是一条 {duration:.0f} 秒短视频的旁白，画面一共 {n} 个镜头，现在只写第 {k} 个（{a:.1f}~{b:.1f} 秒）。
这个镜头里真实发生：{what}

先想清楚：按这个主题，这条片子到底在讲哪一件事。旁白从头到尾只讲这一件事。

旁白不是解说词，是有人在旁边顺口说的那句话：
- 一个镜头只挑**一个**细节说。画面里的人、物、动作挨个念，念到第三样就是报菜名
- 必须带你的意思：一个发现、一个反差、一句大实话、一点情绪。只把看到的复述一遍，等于没说
- 环境（背景里的杂物、远处的东西、天色）不写，除非整条片子讲的就是这个地方
- 写完自检：这句话换一条同类画面也照样成立，说明你只是在描述画面——重写

画面是给你判断「什么能说」的，不是台词本：
- 只写跟主题有关的画面内容；画面里跟主题无关的东西（背景里的灯、路过的车、边上的杂物）一律不提
- 画面里没有的人、物、事、数字一律不写，也不要写成正在发生
- 不要照单念画面：不写「左边是什么、右边是什么」，不把看到的东西挨个报一遍
- 整段最多提 1~2 个具体东西的名字，而且必须是主题要用到的

{prev}写 {n_lo}~{n_hi} 句、{lo}~{hi} 字，只写这一段：不要开场套话，不要总结全片。
只输出这一段话。

怎么找话说（按主题挑最合适的一条，不要全用）：
{angles}

写稿必须守住：
1. 一句一个意思，每句 {per} 字，短句为主，读出来像人自然说话
   （这一段的字数额度是 {lo}~{hi} 字，按句数分下来每句就这么多，写满就超了）
   宁可少讲一个角度，也不许为了省字把两件事挤成一个词（念出来听不懂）；
   用日常说法，不要自己造词
2. 不许用「功能齐全」「一应俱全」「省时省心」「省心省力」「更高效」「满足需求」「品质之选」
   这类空话——除非主题就是在讲这个东西好在哪，而且画面里确实看得见它
3. 不要开口先报东西的名字再逐个评价；没有东西可讲，就讲这个场面本身发生的事
4. 不要「大家好」「本期」「接下来」这类开场套话，直接从内容讲起
5. 不要网络热词和地域性俚语（配音是台湾口音，读大陆网络梗会很怪）
6. 不要编造参数、价格、承诺（保修、包邮、免费安装）；画面里没有的数值一律不写
7. 不要写镜头、画面、片段、秒数这些拍摄术语"""

# 短片先「想清楚说什么」再写：直接让它写，它就会把画面描述一遍。
# 这一步只要一句话——你想让人注意到什么——写稿时只拿这句话，不拿画面清单。
# 实测（6.8s 喂鸽子）直接写出来的稿是「鸽子低头啄食，行人走过广场。秋天树木金黄，
# 地面铺满地砖。」：四句全是画面，一句自己的话都没有。有这句在前，才有「它啄一口
# 就抬头看我一眼」这种话。
# 示范里**一个能抄的实词都不能留**。教训（12-11）：上一版示范是 12-08 喂鸽子素材的
# 实测原话（「好：它啄一口就抬头看我一眼」「坏：鸽子和行人在广场上，树木金黄」），
# 结果「办公桌 + 显示器」这种没有事件可写的画面，模型没话说，就把示范当素材抄了：
# 三条作业的旁白全在讲鸽子，第一条的视角甚至跟「好」那句一字不差。9B 分不清
# 「这是示范」和「这是这一条要写的内容」——所以示范只能用不含实物名的通用句，
# 并明写不许用；出来后还要再核一遍（见 angle_leaks）。
ANGLE_PROMPT = """主题：{topic}
画面里真实发生：{facts}
这条片子 {duration:.0f} 秒，只说得了一件事。

先别写旁白，只回答一个问题：如果这条片子是你拍的，你想让人**注意到**什么？
- 是你的发现或感觉，不是画面描述：不写「谁在做什么」，不报东西的名字
- 只讲一件事
- 一句话，不超过 {n} 字，不要引号，不要解释

示范（**别的片子**的句子，只示范语气，里面的词一个都不许用）：
好：我本来没打算停下来，是它让我多看了一眼
坏：这个在左，那个在右，桌上还摆着别的
只输出这一句话。"""

# 第二次不带示范：万一模型就是爱抄，宁可不给样子，只给要求。
ANGLE_PROMPT_BARE = """主题：{topic}
画面里真实发生：{facts}
这条片子 {duration:.0f} 秒，只说得了一件事。

先别写旁白，只回答一个问题：如果这条片子是你拍的，你想让人**注意到**什么？
- 是你的发现或感觉，不是画面描述：不写「谁在做什么」，不报东西的名字
- 只讲一件事，一句说完，不超过 {n} 字，不要引号，不要解释
- 画面里没有的东西一律不许出现，也不要提任何示范性质的例子
只输出这一句话。"""

# 写过的示范原句全留在这里：模型照着哪一版抄都能认出来。
# 这份清单只记「我们给过模型什么样子」，跟素材是什么类型无关——换任何视频都通用。
# 不做「鸽子 / 广场 / 地砖」这类具体词黑名单：那是给一条片子打的补丁，
# 换个素材（写成煎牛排、写成开机画面）就漏，而且下次照样要加词。
_ANGLE_SAMPLE_TEXTS = (
    "我本来没打算停下来，是它让我多看了一眼",
    "这个在左，那个在右，桌上还摆着别的",
    # 12-08 喂鸽子素材时期的旧示范（12-11 之前一直在用）
    "它啄一口就抬头看我一眼，怕人又舍不得走",
    "鸽子和行人在广场上，树木金黄",
)


def _bigrams(text: str) -> set[str]:
    body = re.sub(r"[^\u4e00-\u9fff]", "", text)
    return {body[i:i + 2] for i in range(len(body) - 1)}


def angle_leaks(txt: str) -> str:
    """这句「想让人注意到什么」是不是照着示范抄的。返回原因，空串表示干净。

    判据只有一条：跟某句示范原句的 bigram 重合过半就算照抄。
    阈值拿 12-11 三条真实稿校准过（分母是这句自己的 bigram 数）：

    | 句子 | 对旧示范的重合 | 判定 |
    |---|---|---|
    | 「它啄一口就抬头看我一眼，怕人又舍不得走」（一字不差） | 1.00 | 抄 |
    | 「鸽子啄食时抬头偷看，既怕我又舍不得走」（换了主语） | 0.31 | 抄 |
    | 「屏幕静止时，只有那抹数字生命在呼吸」（正常人话） | 0.00 | 干净 |
    | 「它不在的时候，屋里反而更吵」（正常人话） | 0.00 | 干净 |

    所以阈值取 0.3，再要求共用 4 个以上 bigram——短句靠两三个词撞上不算抄。
    它抓不住「整个换掉说法」的抄，那种靠示范本身不含实词来根治（见 ANGLE_PROMPT 注释）。
    """
    got = _bigrams(txt)
    if not got:
        return ""
    for sample in _ANGLE_SAMPLE_TEXTS:
        shared = got & _bigrams(sample)
        if len(shared) >= 4 and len(shared) / len(got) >= 0.3:
            return "几乎照抄示范原句"
    return ""


# 三个方向都按「主题 + 画面事实」给，不假设画面里有产品：
# 老版本整段是卖点框架（省了什么/快在哪/省心在哪），9B 会直接套模板——
# 实测一条喂鸽子素材被写成「高品质设备功能齐全，省时省心又高效」，跟主题画面都没关系。
ANGLES_FIRST = """· 这个画面里正在发生什么（只挑跟主题有关的那一下）
· 这件事对看的人意味着什么，或者说明了什么
· 如果画面里确实有工具、产品、手艺，它替人解决了什么（没有就别硬套）
句子不够就把某个方向拆细，不要重复同一个意思。"""

ANGLES_REST = """前面已经讲过的不许再讲，也别换个说法讲同一个意思，换方向：
· 同一个场面里的另一处细节（仍然跟主题有关）
· 这件事往下会怎么样，或者为什么值得看
· 谁最需要它、什么场合最合适（有就写，没有就别硬套）
句子不够就把某个方向拆细，不要重复同一个意思。"""

# 短片的退路：六七秒的片子额度只有二十来字、最多两句，三个方向一个都摊不开。
# 硬套的结果实测过——「蓝衣男看鸽，石球旁自食，省事又安静」：两个方向各占半句，
# 第三个方向编了个「省事又安静」凑数。短片只说得了一件事，就让它把这一件事说清楚。
ANGLES_SHORT = """这条片子短，只够说**一件事**，不要分三个方向：
就讲这个场面里最打动你的那一下——你注意到什么、它让你觉得怎样。
一句说完。不要描述画面里有什么（「A 在左，B 在右」），也不要编一句评价凑数。"""


BLOCK_PAD = 0.5      # 镜头之间按半秒换气算，字数预算扣掉它

# 三个方向各一句、每句至少 10 字 = 30 字，少于这个额度就摊不开，走 ANGLES_SHORT。
# 六七秒的片子额度只有 20~25 字（sentence_range 的下限还是 3 句），硬套的结果实测过：
# 「蓝衣男看鸽，石球旁自食，省事又安静。」——两个方向各占半句，第三个编了凑数。
SHORT_HI = 30



def _clean(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```.*?\n|```$", "", text, flags=re.S)
    text = text.strip().strip('"“”\'')
    return re.sub(r"\s*\n+\s*", "", text)


SCENE_PROMPT = """主题：{topic}
这是同一条短视频里按时间顺序抽的 {n} 帧（编号 0~{last}），每一帧代表**一个镜头**
（同一个镜头只抽一帧，所以每帧内容可能差别很大）。
只说你**确实看见**的东西，供写旁白的人参考。

一、逐帧说明（这个镜头里是什么）
- idx: 帧编号
- what: 画面上**是什么、在做什么**，不超过 18 字，写成「谁 + 在做什么」或「什么东西 + 什么状态」，
  例如「一个人在台子前忙」「白色的台面，东西摆得整齐」。
  不要写视角、景别、构图（特写、全景、近景、远景、侧拍、俯拍、视角…），
  也不要写「展示」「呈现」这类拍摄动作——这些是拍的人关心的事，不是观众看的；
  看不出内容就给空字符串

二、整条片子的概括
- subjects: 画面里的主要人物/物体，3~6 个，每个 2~10 字（用画面里的说法，例如「白色的机器」「黑色的台面」「圆形的壶」）
- actions: 画面里正在发生的事，最多 3 条，每条不超过 16 字（静止的、看不出在做什么就空着）
- setting: 拍摄环境，不超过 14 字
- onscreen_text: 画面里能读到的文字，没有就空字符串
- missing: 按上面这个主题，观众容易以为会有、但画面里**其实没出现**的东西，最多 4 条，每条 2~8 字。
  只看画面判断，不要按主题猜；确实都在画面里就给空数组
- unsure: 看不清、不能确定的内容，没有就空字符串
只输出 JSON，不要解释：
{{"frames":[{{"idx":0,"what":""}}],"subjects":[],"actions":[],"setting":"",
"onscreen_text":"","missing":[],"unsure":""}}"""

# 一条片子最多看这么几帧：一次视觉调用能喂完，也不至于为了这张表多等一轮
MAX_FRAMES = 6
WIN_MIN = 1.2     # 比这更短的镜头并进邻段（淡入帧、闪白）

SCENE_CACHE_V = 3  # 画面事实的结构版本：这一版分段改成按真实镜头，旧缓存要重建一次


def _norm_scene(data: dict, windows: list[tuple[float, float]]) -> dict:
    """模型返回兜成固定结构。缺的字段给空值，不做语义补全。

    `windows` 是我们自己切的时间段；模型的逐帧说明按位置贴回去，
    这样「第几秒画面上是什么」不依赖模型自己报时间（它报的时间基本不准）。
    """
    def texts(key: str, limit: int, width: int) -> list[str]:
        got = data.get(key)
        if not isinstance(got, list):
            return []
        return [str(x).strip()[:width] for x in got if str(x).strip()][:limit]

    frames = data.get("frames")
    whats = [""] * len(windows)
    if isinstance(frames, list):
        for item in frames:
            if not isinstance(item, dict):
                continue
            idx = item.get("idx")
            if not isinstance(idx, int) or not 0 <= idx < len(whats):
                continue
            whats[idx] = str(item.get("what") or "").strip()[:24]

    return {
        "subjects": texts("subjects", 6, 10),
        "actions": texts("actions", 3, 16),
        "setting": str(data.get("setting") or "").strip()[:14],
        "onscreen_text": str(data.get("onscreen_text") or "").strip()[:60],
        "missing": texts("missing", 4, 8),
        "unsure": str(data.get("unsure") or "").strip()[:60],
        "windows": [{"from": round(a, 3), "to": round(b, 3), "what": w}
                    for (a, b), w in zip(windows, whats)],
    }


def scene_brief(scene: dict | None) -> str:
    """视觉事实 → 给模型看的一小段人话（不是 JSON，免得它复述结构）。"""
    if not scene:
        return "（没能看到画面，只能按主题写，别写具体画面细节）"
    bits: list[str] = []
    if scene.get("subjects"):
        bits.append("能看到：" + "、".join(scene["subjects"]))
    if scene.get("actions"):
        bits.append("正在发生：" + "、".join(scene["actions"]))
    if scene.get("setting"):
        bits.append("环境：" + scene["setting"])
    if scene.get("onscreen_text"):
        bits.append("画面上的字：" + scene["onscreen_text"])
    if scene.get("unsure"):
        bits.append("看不清、不要写：" + scene["unsure"])
    return "；".join(bits) + "。" if bits else "（画面信息不足）"


def scene_focus(scene: dict | None) -> str:
    """写稿用：只说「正在发生什么」，不给「画面里有什么」的清单，也不给环境。

    清单是报菜名的源头。实测把 subjects 交给模型后，稿子写「白鸽静静站着，头顶吊灯亮着光」——
    吊灯是背景，跟「看鸽子吃饭」毫无关系，可它就在清单里，模型顺手就念了。

    环境更糟：上一版在 prompt 里写「环境（背景，别念）：铺着地砖的户外广场」，模型照样
    念出「地面铺满地砖」。写「别念」它反而更想写，所以干脆不给——环境只留在
    核对用的 scene_brief 里（核对要它，写稿不要它）。
    """
    if not scene:
        return ""
    bits: list[str] = []
    acts = [a for a in (scene.get("actions") or []) if a][:2]
    if acts:
        bits.append("；".join(acts))
    if scene.get("onscreen_text"):
        bits.append("画面上的字：" + scene["onscreen_text"])
    if scene.get("unsure"):
        bits.append("看不清、不要写：" + scene["unsure"])
    if bits:
        return "；".join(bits) + "。"
    subs = [s for s in (scene.get("subjects") or []) if s][:2]
    return ("画面几乎不动，只有：" + "、".join(subs) + "。") if subs else ""


def window_table(scene: dict | None) -> str:
    """逐段说明 → 给写稿模型看的「画面按时间走」那张表。"""
    wins = [w for w in (scene or {}).get("windows") or [] if w.get("what")]
    if len(wins) < 2:
        return "（没分出时间段，按整体画面写）"
    return "\n".join(f"{w['from']:.1f}~{w['to']:.1f}s：{w['what']}" for w in wins)


def pick_windows(cuts: list[float], total: float, max_frames: int = MAX_FRAMES) -> list[tuple[float, float]]:
    """按**真实镜头**分段：切点在哪就断在哪，镜头太短就并进邻段。

    这里曾经为了「让写稿的人知道第 3 秒和第 8 秒有什么不同」，把超过 3.5 秒的
    镜头再硬切成几段——结果适得其反：两个 10 秒的固定机位被切成 6 段，同一帧画面
    被模型写成六种不一样的描述，后段才出现的「厨师翻炒」被写进了前段，写稿照抄，
    观众看到的就是「画面里没人，旁白在说厨师翻炒」。硬切出来的边界画面并没有变化，
    只是凭空多给了模型五次说错的机会。所以现在只按真镜头切。
    """
    if total <= 0:
        return []
    bounds = [0.0] + sorted(c for c in cuts if 0.0 < c < total) + [total]
    merged: list[tuple[float, float]] = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a <= 1e-3:
            continue
        # 只看新来的这一段够不够短还不够：连着三个 0.9s 的闪白会一路并成一段。
        # 所以还要求「已经并出来的这段」也仍然偏短，才继续往里塞。
        if merged and b - a < WIN_MIN and merged[-1][1] - merged[-1][0] < WIN_MIN:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    # 段数超了就把「合计最短」的相邻两段并起来：一次视觉调用喂得完，顺序也不乱
    while len(merged) > max_frames:
        i = min(range(len(merged) - 1),
                key=lambda k: (merged[k][1] - merged[k][0]) + (merged[k + 1][1] - merged[k + 1][0]))
        merged[i:i + 2] = [(merged[i][0], merged[i + 1][1])]
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def to_source(segments: list[dict], at: float) -> float:
    """成片时间 → 源视频时间（EDL 可能剪掉了中间几段）。"""
    off = 0.0
    for s in segments:
        a, b = float(s["start"]), float(s["end"])
        if at <= off + (b - a):
            return a + max(0.0, at - off)
        off += b - a
    return float(segments[-1]["end"]) if segments else at


REVIEW_PROMPT = """主题：{topic}
这条片子画面里确实出现了：{facts}
画面按时间走的顺序：
{windows}
按这个主题，观众容易以为会有、但画面里其实没出现：{missing}

下面是给它配的旁白稿：
{script}

只查三件事，确实有才算：
1. 稿子把画面里没有的东西，写成了看得见、正在发生、或者已经用上的样子
2. 稿子跑题：讲的是另一件事，跟主题和画面都对不上
   （例：画面里正在做的是甲，稿子却在讲乙有什么好处）
3. 稿子在照本宣科：把画面里的东西一个接一个报出来（人、动作、背景，三样以上），
   或者整句只是描述、换一条同类画面也照样成立，没有一句是它自己的看法
   （例：稿子按顺序说「谁站在哪儿、旁边摆着什么、远处是什么颜色」，一样一样点完）

不算：
- 只提一两个跟主题有关的东西；同一个意思换个说法
- 程度形容、感叹、号召；明确说「没有 / 看不到 X」的否定说法
- 画面里确实有这个东西，稿子讲它的用处、好处、能做到什么（是「它能做什么」，
  不是「它此刻正在做什么」）。实测把这条去掉，「这东西用起来很快」这种正常卖点
  会被判跑题，然后补句、压缩连着跑，稿子反而更差。

只输出一个 JSON，不要解释：
{{"bad":false,"why":"","quotes":["有问题的那句原文，逐字照抄，最多 3 条"]}}
没问题就给 false、空字符串和空数组。quotes 只能从上面的稿子里整句复制，不要改写、不要自己造句。"""


def split_sentences(text: str) -> list[str]:
    """按句末标点切句，保留标点。"""
    return [p for p in re.split(r"(?<=[。！？；])", text) if p.strip()]


# 「照本宣科」的机械判据：一句话跟画面事实几乎同义，就是照抄。
# 阈值 0.45 是拿实测稿校准的：「鸽子低头啄食」对事实「鸽子在地面低头啄食」= 0.80，
# 而「它啄一口就抬头看我一眼」对同一条事实只有 0.24——前者是抄，后者是人话。
COPY_SIM = 0.45


def copy_sentences(text: str, scene: dict | None) -> list[str]:
    """找出「基本等于在念画面」的分句（逗号也算断点）。

    只跟事实（人物/动作/环境）比字面相似度，不判断文采：这段代码不替模型写稿，
    它只负责在稿子明显是描述时按一次重写。宁可漏判，不要误杀——误杀一次要重写，
    重写出来的稿子不一定更好（实测过 45 字变 46 字）。

    按分句而不是按句号比：真机那条稿是「鸽子低头啄食，行人走过广场。」——一个句号里
    藏了两句描述，按句号数只有 1 条，判不出来。
    """
    from difflib import SequenceMatcher

    facts = [str(x).strip() for k in ("subjects", "actions", "setting")
             for x in ([scene.get(k)] if k == "setting" else (scene.get(k) or []))
             if str(x).strip()]
    if not facts:
        return []
    hits: list[str] = []
    for part in re.split(r"(?<=[。！？；，、])", text):
        body = part.strip("。！？；，、 ")
        if len(body) < 4:
            continue
        best = max((SequenceMatcher(None, body, f).ratio() for f in facts), default=0.0)
        if best >= COPY_SIM:
            hits.append(part.strip())
    return hits


def review_script(cfg: dict, text: str, scene: dict | None, topic: str) -> tuple[bool, list[str]]:
    """查三件事：写成了画面没有的东西 / 跑题 / 照单念画面。

    老版本只查「主题容易以为有、画面里其实没有」那一小撮，missing 为空就整段跳过，
    而且明确放行「讲产品功能、用途、优点的泛讲」。结果一条喂鸽子素材写成
    「高品质设备功能齐全，省时省心又高效」——画面、主题两头不沾，却完全合规。
    现在每次都查，判据换成三问，跑题也算不合格。

    仍要求模型把问题句逐字抄回来，并且只认原文里找得到的整句：模型常把「它以为
    该有的句子」写进 quotes，拿它去改稿只会越改越远。

    返回 (有没有问题, 相关整句)。核对失败按「没问题」放行并记降级。
    """
    if not scene:
        return False, []
    missing = scene.get("missing") or []
    try:
        data = llm.chat_json(cfg, [{"role": "user", "content": REVIEW_PROMPT.format(
            topic=topic.strip(), facts=scene_brief(scene), windows=window_table(scene),
            missing="、".join(missing) or "（没有容易误解的东西）", script=text)}],
            fallback=False)
    except Exception as e:  # noqa: BLE001 - 核对失败不该卡住配音
        print(f"  [warn] 画面核对失败，按「没问题」放行：{type(e).__name__}: {str(e)[:100]}")
        degrade.note("tts.review_unavailable",
                     f"没能核对旁白和画面是否一致（{type(e).__name__}），稿子可能有编的画面")
        return False, []
    if data.get("bad") is not True:
        return False, []
    # 只认能在原文里找到的整句：模型常常把「它以为该有的句子」写进 quotes
    lines = split_sentences(text)
    quotes = [str(q).strip() for q in (data.get("quotes") or []) if str(q).strip()]
    picked = [q for q in quotes if any(q in line or line.strip("。！？；") in q for line in lines)]
    return True, picked[:3]


def usable_seconds(duration: float) -> float:
    """旁白从头说起、末尾留 1 秒收尾：能念的时长比成片短 1 秒。"""
    return max(2.0, duration - 1.0)


# 字数区间：按「含句间停顿」的有效语速算。上一轮是 4.1~4.6（那会儿句间停顿全交给
# edge-tts，等于不留停顿余量）。留出停顿余量后收到 3.55~3.85——同样 20.3s 的片子
# 从 86 字降到 68~74 字，省下来的时间用来把语速降一档（实测净语速 7.0 → 6.6 字/秒）。
CPS_LO, CPS_HI = 3.55, 3.85

# 硬删兜底（trim_to_budget）的余量：CPS_HI 是按「含停顿、还留余量」算的保守值，
# 而实测原速净语速 5.74 字/秒、语速还能再 +6%，所以真正念得下的字数 ≈ hi × 1.25。
# 按这个量删，语速落在 0% 附近——既不用渲染端加速，也不会短到靠 -12% 拖时间。
TRIM_SLACK = 1.25

# 停顿/切片的参数：锚点边界与句间各一个上限、下限、末尾留白、语速可调范围、切点判定、切片余量
GAP_MAX = 1.20           # 镜头边界最多停这么久（对齐优先，可以停长一点）
# 句与句之间的**常态**停顿。实测这条链路上 edge-tts 自己给的停顿是：逗号 0.28s、句号 0.78s，
# 0.45 正好落在「句号比逗号长一截、但不像念完一段」的位置，接近真人换一口气。
# 原来句间一律顶到 GAP_SOFT=0.65（比逗号长一倍多），9 句的片子光句间就是 5.2s 空白、
# 每两秒念一句停一下——「一句一停」的节拍器感正是「配音不顺畅」听感的主要来源。
GAP_SENT = 0.45
GAP_SOFT = 0.65          # 富余时间最多把句间停顿撑到这里（再长就是在等下一句）
GAP_FLOOR = 0.22         # 再紧也要留一口气，不能让两句话连成一片
TAIL = 0.15
RATE_MIN, RATE_MAX = -12, 6

# 二次修复：语速顶到上下限还不合，说明是**稿子字数**不对，值不值得再合成一遍看「要补几个字」。
# 别再拿剩余空白当门槛：那块空白是**已经慢下来之后**剩下的，量出来偏小。实测 10.1s 那条
# 33 字 2 句只剩 0.95s，差一寸被按秒的门槛挡掉，可目标明明要 40 字——0.3 秒的空白换 7 个字，
# 正是这笔账里最划算的一笔。一句至少 4 个字才成形，补不到 5 个字就不值得再合成一遍。
# 只补一轮：第二轮还不行就不是字数的事了（模型写不动/画面时长本身不配），循环下去只会更差。
RETUNE_EXTRA = 5
CUT_NEAR = 0.45          # 句末离画面切点多近算「正好在切点上」
LEAD = 0.05              # 每句切片起点比首词早 50ms，别把字头切掉
PART_TAIL = 0.03         # 每句尾巴至少留 30ms，避免切在字尾上出爆音
# 中间句往后最多吃到 200ms：词边界给的 end 是「字念完」，后面还挂着几十到一百多毫秒
# 的衰减（实测句号后 -20dB 的电平还能再撑 140ms，最长的到 +160ms）。切在 end+30ms 等于
# 把每个字的尾音削掉再接静音——每句结尾都「顿」一下，这是「配音不顺畅」最直接的那一半。
# 200ms 是量出来的：定 120ms 时有 2/5 句的尾部静音起点还在上限之外，没吃到。
TAIL_MID = 0.20
TAIL_END = 0.30          # 最后一句后面没得吃，自己留足
FADE_OUT = 0.03          # 每片尾巴淡出 30ms：正常切点已在静音里（空转），被 TAIL_MID 卡住时兜住「咔」声


def sentence_range(duration: float) -> tuple[int, int]:
    """句数区间：一句大约占 2~3 秒，句子数和片子的节奏才对得上。

    这就是「配音节奏和视频匹配」的另一半：光缩短句子不够，句数还得跟时长成比例，
    否则 20 秒的片子只写 5 句，句子之间只能各停 1.4 秒，听起来是等着念。
    """
    return max(2, round(duration / 3.0)), max(3, round(duration / 2.2))


def word_range(duration: float) -> tuple[int, int]:
    """按可用时长算字数区间。

    两个坑都踩过：一是按成片时长算（留白被当成能念的字，天生偏长 5%）；
    二是 4.1~4.6 字/秒——那是「句间不留停顿」的算法。现在句间停顿由我们排（占 20%），
    剩下的时长才归语音，所以上限降到 4.45。
    """
    span = usable_seconds(duration)
    lo = max(12, round(span * CPS_LO))
    return lo, max(lo + 8, round(span * CPS_HI))


COMPRESS_PROMPT = """下面这段旁白是给 {duration:.0f} 秒短视频写的，写长了：{n} 字，要 {lo}~{hi} 字。
它是卖点稿，删的时候按这个顺序：
1. 先删物件名的罗列和堆起来的形容词（「高品质」「专业级」「功能齐全」这类可有可无的修饰）
2. 再把两句意思相近的合并成一句
3. 「省了什么 / 快在哪 / 哪里省心」这几个好处要留着，但要说得更短——宁可把好处讲得省一点，
   也不能把整句换成设备名，更不能反过来越删越长
一定要压到 {hi} 字以内：超了配音就得赶着念，宁少一句也不要赶。
只删不加，保留原有先后顺序，不要新增任何内容或卖点。只输出压缩后的这一段话。"""

SPLIT_PROMPT = """下面这段是给 {duration:.0f} 秒短视频的旁白，句子太长：{n} 句，最长一句 {longest} 字，
念起来一口气下不来。请只做断句：在意思断开的地方用句号把长句拆短，
不加内容、不删内容、不改措辞，最终 {n_lo}~{n_hi} 句，每句 8~16 字。
只输出断好句的这一段话。"""


def soften_sentences(text: str, limit: int = 18) -> str:
    """把超过 limit 字的句子在逗号/顿号处切开——只把「，」换成「。」，一个字都不增删。

    这是断句重写失败后的机械兜底：本地模型经常用逗号串四个并列写到 25~30 字，
    让它只断句它也不肯。逗号本来就是短停顿的地方，换成句号只会更长一点，
    不会把意思切断，而分句配音的停顿终于有地方可落。
    """
    out: list[str] = []
    for sent in split_sentences(text):
        body = sent.rstrip("。！？；")
        tail = sent[len(body):] or "。"
        if len(body) <= limit:
            out.append(sent)
            continue
        parts: list[str] = []
        cur = ""
        for clause in re.split(r"(?<=[，、])", body):
            if cur and len(cur) + len(clause) > limit:
                parts.append(cur)
                cur = clause
            else:
                cur += clause
        if cur:
            parts.append(cur)
        if len(parts) <= 1:
            out.append(sent)
            continue
        out.append("".join(p[:-1] + "。" if p.endswith(("，", "、")) else p
                           for p in parts[:-1]) + parts[-1].rstrip("，、") + tail)
    return "".join(out)


def split_long_sentences(cfg: dict, text: str, duration: float) -> str:
    """句子太长就让它只断句重写一次（不改措辞），仍不行再用机械兜底。

    为什么要管句长：分句配音的停顿只能落在句末。一句 25 字连着念 4 秒，然后停 1.3 秒，
    就是上一轮听感「句内赶、句间空」的成因。本地模型不守 prompt 里的句数，只能事后纠正。
    """
    n_lo, n_hi = sentence_range(duration)
    sents = split_sentences(text)
    longest = max((len(s) for s in sents), default=0)
    if len(sents) >= max(2, n_lo - 2) and longest <= 20:
        return text
    print(f"  稿子 {len(sents)} 句，最长 {longest} 字，让模型只断句重写一次", flush=True)
    out = _clean(llm.chat(cfg, [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": SPLIT_PROMPT.format(
            duration=duration, n=len(sents), longest=longest, n_lo=n_lo, n_hi=n_hi)},
        {"role": "assistant", "content": text},
        {"role": "user", "content": f"只断句，{n_lo}~{n_hi} 句。只输出这一段话。"},
    ]))
    if len(out) >= 8 and max((len(s) for s in split_sentences(out)), default=99) < longest:
        text = out
    else:
        print("  [warn] 断句重写没变短，改按逗号机械断句", flush=True)
    return soften_sentences(text)


MIN_PROMPT = """这段只有 {n} 字，念不满 {duration:.1f} 秒（要 {lo}~{hi} 字），后面会空出好几秒。
补一句，接在最后，别重复上面已经讲过的意思：可以讲什么人最适合这个场面，或者另一个具体的好处。
原有句子不动，每句 {per} 字左右。只输出补完的整段话。"""


DROP_PROMPT = """这段旁白有 {n} 字，太长，念出来会赶：要 {hi} 字以内。
做法只有一条：**整句删掉最弱的一句**，剩下的句子一个字都不许改。
不要改写、不要合并、不要换说法。只输出删完的那段话。"""


def trim_to_budget(text: str, hi: int) -> str:
    """模型压不动时的确定性兜底：整句往下删，删到「原速也念得下」为止。

    9B 对「压到 54 字」没有执行力（实测 102 → 98，只掉了 4 个字），对「整句删一句」
    也常常原样返回。而 98 字塞进 12.85 秒的代价是渲染端加速 1.42×——听着就是「赶」；
    三次降级提示都喊过了，稿子还是那么长，所以这里不再指望模型。

    **只整句删，不在句子中间砍**：砍在字中间会出来「点击播。」这种断词，比说少一句更难听。

    删到多少为止：`hi` 是按 3.85 字/秒（含停顿余量）算的，而这条链路上 edge-tts 的
    原速净语速实测 5.74 字/秒（98 字念 17.07s），加上 RATE_MAX 还能再加 6%，
    所以真正念得下的字数大约是 `hi × 1.25`。按这个量删，语速就在 0% 附近，
    既不用渲染端加速，也不会短到要靠 -12% 拖时间。开头那句一定留住。
    """
    target = round(hi * TRIM_SLACK)
    if len(text) <= target:
        return text
    sents = split_sentences(text)
    keep = len(sents)
    while keep > 2 and len("".join(sents[:keep])) > target:
        keep -= 1
    return "".join(sents[:keep])


def fit_length(cfg: dict, text: str, lo: int, hi: int, duration: float) -> str:
    """超字数就让模型压一次。压不动就整句删一句，再不行按句硬删到预算。

    本地模型基本不守 prompt 里写的字数（实测上限 93 写 108），压一遍比调十次 prompt 实在。
    「压到 N 字」它是做不到的（实测 51 字压完 51 字，甚至 46→51），但「整句删一句」
    它能做到（51 → 42）。所以第二步换个更小的动作给它，而不是反复说「再压短一点」。
    两步都不动就进第三步 trim_to_budget()——确定性删句，不再指望模型。
    """
    if len(text) <= hi:
        return text
    print(f"  稿子 {len(text)} 字，超过 {hi} 字上限，让模型压一次", flush=True)
    msgs = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": COMPRESS_PROMPT.format(duration=duration, n=len(text),
                                                           lo=lo, hi=hi)},
        {"role": "assistant", "content": text},
        {"role": "user", "content": f"压到 {lo}~{hi} 字。只输出这一段话。"},
    ]
    out = _clean(llm.chat(cfg, msgs))
    if len(out) < 8:
        print("  [warn] 压缩后的稿太短，保留原稿", flush=True)
        return text
    if len(out) > round(hi * 1.05):
        # 9B 压不动就干脆不改；「整句删一句」是它能执行的更小动作
        kept = _clean(llm.chat(cfg, [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": DROP_PROMPT.format(n=len(out), hi=hi)},
            {"role": "assistant", "content": out},
            {"role": "user", "content": "整句删一句，其余照抄。只输出删完的那段话。"},
        ]))
        if 8 <= len(kept) < len(out) and len(kept) >= round(lo * 0.6):
            print(f"  压不动，整句删一句：{len(out)} → {len(kept)} 字", flush=True)
            out = kept
    if len(out) > round(hi * TRIM_SLACK):
        # 模型两步都没压动：改成按句硬删。留着超长稿交给渲染端加速，就是 1.4× 的「赶」
        trimmed = trim_to_budget(out, hi)
        if len(trimmed) >= 8 and len(trimmed) < len(out):
            print(f"  压不动，按句删到 {len(trimmed)} 字（删掉 {len(out) - len(trimmed)} 字）："
                  "宁可少说一句，也不让渲染端把整条旁白加速", flush=True)
            degrade.note("tts.script_trimmed",
                         f"稿子 {len(out)} 字、上限 {hi} 字，模型压不动，按句删到 {len(trimmed)} 字"
                         "（删的是结尾那几句）；少了一句信息，但不会听着赶")
            out = trimmed
    if len(out) > round(hi * 1.1):
        # 只剩单句超长这一种：没法整句删（删了就没了），只能让渲染端加速兜底
        print(f"  [warn] 压缩后还有 {len(out)} 字（上限 {hi}），念得下但会偏快", flush=True)
    else:
        print(f"  压缩后 {len(out)} 字", flush=True)
    return out


def pad_short(cfg: dict, text: str, block: dict, duration: float) -> str:
    """不到字数下限就让模型补一句。

    这一版要把稿子写成卖点，9B 就容易写短：给 32~40 字的额度，它写 27 字，语速已经
    压到 -12% 还有 2 秒空着（degrade: tts.voice_short）。超了要压、短了要补，
    两头都得管，不然「有卖点」换来的是一段没念满的旁白。
    """
    lo, hi = block["lo"], block["hi"]
    if len(text) >= lo or duration < 5:
        return text
    print(f"  稿子 {len(text)} 字，不到 {lo} 字下限，让模型补一句", flush=True)
    out = _clean(llm.chat(cfg, [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": MIN_PROMPT.format(
            n=len(text), duration=duration, lo=lo, hi=hi, per=block["per"])},
        {"role": "assistant", "content": text},
        {"role": "user", "content": f"补一句，凑到 {lo}~{hi} 字。只输出补完的整段话。"},
    ]))
    if len(out) > len(text) and len(out) <= round(hi * 1.3):
        print(f"  补到 {len(out)} 字：{out}", flush=True)
        return out
    print(f"  [warn] 补句没补到位（{len(out)} 字），保留原稿", flush=True)
    return text


def _scene_key(source: Path, segments: list[dict]) -> dict:
    st = source.stat()
    return {"size": st.st_size, "mtime": round(st.st_mtime, 1),
            "segments": [[round(float(s["start"]), 2), round(float(s["end"]), 2)]
                         for s in segments]}


def edl_segments(edit_dir: Path) -> list[dict]:
    try:
        data = json.loads((edit_dir / "edl.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data.get("segments") or []


def read_scene(cfg: dict, source: Path, edit_dir: Path, topic: str = "",
               cuts: list[float] | None = None) -> dict | None:
    """抽帧问视觉：这条片子画面里到底有什么，且**每个时间段**画面上是什么。

    返回 None 表示「看不了画面」（模型不可用、抽帧全失败）。调用方退回按主题写稿，
    但要记一条降级——否则用户永远不知道自己听到的稿子是凭空编的。
    """
    segments = edl_segments(edit_dir)
    duration = sum(float(s["end"]) - float(s["start"]) for s in segments) or 0.0
    key = _scene_key(source, segments)
    key["topic"] = topic.strip()
    key["v"] = SCENE_CACHE_V
    cache = edit_dir / "scene.json"
    if cache.exists():
        try:
            old = json.loads(cache.read_text(encoding="utf-8"))
            if old.get("key") == key and old.get("scene"):
                print(f"  画面事实（复用上次结果）：{scene_brief(old['scene'])}", flush=True)
                return old["scene"]
        except (OSError, json.JSONDecodeError):
            pass

    windows = pick_windows(cuts or [], duration)
    try:
        with tempfile.TemporaryDirectory(prefix="vu_scene_") as tmp:
            picked: list[tuple[tuple[float, float], Path]] = []
            for i, (a, b) in enumerate(windows):
                p = Path(tmp) / f"f{i}.jpg"
                if shots.grab_frame(cfg, source, to_source(segments, (a + b) / 2), p):
                    picked.append(((a, b), p))
            if not picked:
                raise RuntimeError("一帧都没抽出来")
            images = [base64.b64encode(p.read_bytes()).decode() for _, p in picked]
            msgs = [{"role": "user", "content": SCENE_PROMPT.format(
                topic=topic.strip() or "（没给主题）", n=len(images), last=len(images) - 1),
                "images": images}]
            data = llm.chat_json(cfg, msgs, fallback=False)
    except Exception as e:  # noqa: BLE001 - 看不了画面不该让配音整个失败
        print(f"  [warn] 看画面失败，退回按主题写稿：{type(e).__name__}: {str(e)[:100]}")
        degrade.note("tts.scene_unavailable",
                     f"没能看画面（{type(e).__name__}），旁白只按主题写，"
                     "可能与画面不符；想稳妥就自己填文案")
        return None

    # 帧抽失败的那段不参与对齐：段和说明必须一一对应，否则整张表的时间就全错了
    scene = _norm_scene(data, [w for w, _ in picked])
    cache.write_text(json.dumps({"key": key, "scene": scene}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    print(f"  画面事实：{scene_brief(scene)}", flush=True)
    print("  画面分段：\n" + "\n".join("    " + ln for ln in window_table(scene).splitlines()),
          flush=True)
    return scene


def _per_sentence(lo: int, hi: int, n_lo: int, n_hi: int) -> str:
    """每句该多长 = 总字数额度 ÷ 句数。

    prompt 里原来写死「每句 8~16 字」，可 10 秒片子的额度只有 32~40 字：3 句 × 16 字
    就是 48 字，模型照着「8~16」写，稿子必然超，然后压不下去、只能把语速顶到 +6%。
    两个数在 prompt 里互相打架，模型当然挑好写的那头。
    """
    per_hi = max(8, hi // max(1, n_lo))
    # 下限卡在 10 字：一句 7 个字念出来是半截话（实测出过「省下一台灶具占地方」）
    per_lo = min(per_hi, max(10, lo // max(1, n_hi)))
    return f"{per_lo}~{per_hi}" if per_lo < per_hi else f"{per_hi}"


def angle_of(cfg: dict, topic: str, scene: dict | None, duration: float) -> str:
    """开写前先定这一条「想让人注意到什么」——一句话，不是画面描述。

    直接写稿时模型会把画面逐条念出来（这是「照本宣科」的根）；先让它说一句自己的话，
    写稿时只拿这一句、不拿画面清单，稿子才有立场。定不出来就空着退回直接写，
    不能因为这一步失败就不出片。

    这句会被 block_prompt 以「别扩展、别换」焊进正文，所以它错一次，整篇稿子就错到底
    （12-11 那次三条作业全在讲鸽子）。因此出来必须过 angle_leaks：
    抄了示范就换一版不带示范的 prompt 重定，还抄就干脆不用，让稿子回到画面事实上。
    """
    facts = scene_focus(scene) or scene_brief(scene)
    # 画面一点可写的事实都没读出来时不设视角：没有依据的「想让人注意到什么」
    # 只能是凭空编的。这条跟素材类型无关，换任何视频都成立。
    # scene_brief 看不出东西时给的是「（画面信息不足）」这类占位串，不是事实——
    # 直接拿它去问，等于让模型对着「信息不足」编一句。
    if not facts or facts.startswith("（"):
        print("  [warn] 画面没读出可写的事实，不设视角，按主题直接写", flush=True)
        return ""
    for tpl in (ANGLE_PROMPT, ANGLE_PROMPT_BARE):
        try:
            txt = _clean(llm.chat(cfg, [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": tpl.format(
                    topic=topic.strip(), facts=facts, duration=duration, n=20)}]))
        except Exception as e:  # noqa: BLE001 - 失败就退回直接写
            print(f"  [warn] 没定出这条想讲什么（{type(e).__name__}），直接写稿", flush=True)
            return ""
        txt = txt.strip().strip("。！？")
        # 太短/太长都不当视角用；带两个顿号基本又在罗列画面，不如不给
        if not 4 <= len(txt) <= 40 or txt.count("、") >= 2:
            print(f"  [warn] 这句视角不像人话（{txt[:24]}），直接写稿", flush=True)
            return ""
        leak = angle_leaks(txt)
        if not leak:
            print(f"  这一条只讲一件事：{txt}", flush=True)
            return txt
        print(f"  [warn] 这句视角{leak}（{txt[:24]}），换一版不含示范的重定", flush=True)
    print("  [warn] 两次都在抄示范，这次不设视角，按画面事实直接写", flush=True)
    return ""


def block_prompt(topic: str, duration: float, n: int, k: int,
                 block: dict, prev: str = "", want: str = "") -> str:
    """一段稿的提示词。所有调用点都走这里，改一处就够。

    want 是用户写在主题框里的要求原话（「旁白要符合主题」）。原样给它、但明写
    不要念出来：9B 分不清「这是给我的指令」和「这是要写的内容」，不写死这句，
    稿子里会出现「要符合主题」这种把要求当台词念出来的句子。
    """
    angle = f"这一条只讲这一点（别扩展、别换）：{block['angle']}\n" if block.get("angle") else ""
    return BLOCK_PROMPT.format(
        topic=topic.strip(), duration=duration, n=n, k=k,
        want=(f"用户另外交代的（照做；这句话本身不要念进旁白）：{want.strip()}\n" if want.strip() else ""),
        a=block["from"], b=block["to"],
        what=block.get("what") or "（这段看不出具体在做什么，按主题写，别编画面细节）",
        prev=prev, angles=block["angles"], lo=block["lo"], hi=block["hi"],
        per=block["per"], n_lo=block["n_lo"], n_hi=block["n_hi"], angle=angle)


def plan_blocks(scene: dict | None, duration: float) -> list[dict]:
    """按镜头分块：一个镜头一段，字数与句数按这个镜头有多长给。

    分块不只是为了写作——句子和镜头的对应关系定下来之后，配音才知道每一段该在
    哪一秒开口（build_voiceover 的 anchors 就是它算出来的）。
    """
    wins = [w for w in (scene or {}).get("windows") or [] if w.get("what")]
    if len(wins) < 2:
        lo, hi = word_range(duration)
        n_lo, n_hi = sentence_range(duration)
        return [{"from": 0.0, "to": round(duration, 3), "what": scene_focus(scene),
                 "lo": lo, "hi": hi, "n_lo": n_lo, "n_hi": n_hi, "angle": "",
                 "angles": ANGLES_SHORT if hi < SHORT_HI else ANGLES_FIRST,
                 "per": _per_sentence(lo, hi, n_lo, n_hi)}]
    blocks: list[dict] = []
    for i, w in enumerate(wins):
        span = float(w["to"]) - float(w["from"])
        lo = max(6, round((span - BLOCK_PAD) * CPS_LO))
        hi = max(lo + 4, round((span - BLOCK_PAD) * CPS_HI))
        n_lo = max(1, round(span / 3.0))
        n_hi = max(n_lo + 1, round(span / 2.0))
        blocks.append({"from": round(float(w["from"]), 3), "to": round(float(w["to"]), 3),
                       "what": w["what"], "lo": lo, "hi": hi, "n_lo": n_lo, "n_hi": n_hi,
                       "angle": "",
                       "angles": (ANGLES_SHORT if hi < SHORT_HI else
                                  ANGLES_FIRST if i == 0 else ANGLES_REST),
                       "per": _per_sentence(lo, hi, n_lo, n_hi)})
    return blocks


def _polish_block(cfg: dict, text: str, topic: str, scene: dict | None, block: dict,
                  single: bool = False, want: str = "") -> str:
    """一段稿的三道收尾：按**这个镜头**的画面核一次 → 断句 → 压到这一段的字数。

    核对只拿这一段的画面比：整条片子的「正在发生」里有厨师，但灶台特写那个镜头
    里一个人也没有，拿全片事实去核，这一段就永远对不上。

    `single` 表示整条片子就这一段（短片/单镜头）。这种稿最容易变成一句画面描述，
    所以额外用 copy_sentences 判一次「是不是在念画面」——只在这种稿上做，
    多镜头稿每段只分配到几秒，判据容易误杀。
    """
    span = block["to"] - block["from"]
    facts = {"subjects": [block["what"]] if block["what"] else [],
             "actions": [], "setting": "", "onscreen_text": "", "unsure": "",
             "windows": [], "missing": (scene or {}).get("missing") or []}
    offscene, quotes = review_script(cfg, text, facts, topic)
    # 只有能定位到原文的句子才改。定位不到，说明模型是在凭印象判，重写多半更差
    # （实测产品片被误判一次，重写后 45 字，比原稿还长）。
    if offscene and not quotes:
        print("  稿子可能跟主题或画面对不上，但定位不到具体句子，这次不改", flush=True)
    elif offscene:
        print(f"  稿子跟主题或画面对不上：「{'」「'.join(quotes)}」，按画面重写一次", flush=True)
        # 反馈里只说「哪几句不对」，不再重复 missing 清单：把清单再念一遍，
        # 模型会顺手写成「这里没有 A，也没有 B」，反而更不像旁白。
        fix = (f"这几句有问题：「{'」「'.join(quotes)}」——"
               "要么写成了画面里没有的东西，要么跟主题对不上，要么在照单念画面。")
        again = _clean(llm.chat(cfg, [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": block_prompt(topic, span, 1, 1, block, want=want)},
            {"role": "assistant", "content": text},
            {"role": "user", "content": (
                fix + "去掉这些说法，其余照原样写，别去声明「没有什么」。"
                f"整段重写一遍，写 {block['lo']}~{block['hi']} 字。只输出这一段话。")},
        ]))
        if len(again) >= 8:
            # 只核对一次、只重写一次，不再复核：小模型对「画面声称」和「正常形容」分不清，
            # 第二次复核误报率比命中率高。重写不计降级——它没有降低交付标准。
            print(f"  已按画面重写一遍：{again}", flush=True)
            text = again

    if single and scene:
        hits = copy_sentences(text, scene)
        if len(hits) >= 2:
            print(f"  稿子在念画面：「{''.join(hits)}」——改成一句人话", flush=True)
            again = _clean(llm.chat(cfg, [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": block_prompt(topic, span, 1, 1, block, want=want)},
                {"role": "assistant", "content": text},
                {"role": "user", "content": (
                    f"这几句是在把画面念一遍：「{''.join(hits)}」。"
                    "只留其中一件事，其余的删掉；再补一句它给你的感觉或你的发现（不是描述）。"
                    f"整段写 {block['lo']}~{block['hi']} 字。只输出这一段话。")},
            ]))
            # 改完必须真的少抄一句才算数：模型有时只是换个说法再描述一遍
            if len(again) >= 8 and len(copy_sentences(again, scene)) < len(hits):
                print(f"  已改成一句人话：{again}", flush=True)
                text = again

    text = split_long_sentences(cfg, text, span)
    text = fit_length(cfg, text, block["lo"], block["hi"], span)
    padded = pad_short(cfg, text, block, span)
    if padded != text:
        # 补进来的那一句常把总字数顶过上限（实测 27 → 46），补完还得再压一次
        text = fit_length(cfg, padded, block["lo"], block["hi"], span)
    # 压缩那一步会把断好的句子又用逗号串回去（它就是删重复形容），所以最后再过一次断句
    return soften_sentences(text)


def write_script(cfg: dict, topic: str, duration: float,
                 scene: dict | None = None, want: str = "") -> tuple[str, list[int]]:
    """按镜头逐段写，返回 (整段文案, 每个镜头几句)。

    为什么按镜头分开写：把整条片子的画面表一次喂给 9B，它还是会在第 3 秒写
    「厨师在灶前翻炒」——那个镜头里是一个人也没有的灶台特写。整段写，模型只记得
    「这类产品该有的样子」，记不住「哪一秒画面上是什么」。分开写，这一段只拿得到
    这一个镜头的画面，写错的机会就没了；顺带拿到了「哪几句属于哪个镜头」。
    """
    if not topic.strip():
        raise SystemExit("素材里没有人声，需要旁白，但没给主题：请在页面上填主题，或直接粘贴文案")
    blocks = plan_blocks(scene, duration)
    single = len(blocks) == 1
    if single:
        # 短片先定一句「你想让人注意到什么」，写稿只拿这一句 + 正在发生的动作
        blocks[0]["angle"] = angle_of(cfg, topic, scene, duration)
    texts: list[str] = []
    counts: list[int] = []
    prev = ""
    for k, b in enumerate(blocks, 1):
        text = _clean(llm.chat(cfg, [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": block_prompt(topic, duration, len(blocks), k, b, prev, want)}]))
        if len(text) < 4:
            print(f"  [warn] 第 {k} 个镜头一句都没写出来，这段不配旁白", flush=True)
            continue
        text = _polish_block(cfg, text, topic, scene, b, single=single, want=want)
        texts.append(text)
        counts.append(len([s for s in split_sentences(text) if s.strip()]))
        # 只给尾巴 24 字时，模型换个说法又把同样的角度讲一遍（实测第二个镜头直接复刻
        # 「省下一台炉位 / 不用等 / 台面一擦就净」）。给整段才知道哪些话已经说过。
        prev = f"前面几个镜头已经写过的（不要重复，也别换个说法讲同一个意思）：{text}。\n"
    if not texts:
        raise SystemExit("模型一句都没写出来，请直接在页面上填文案")
    return "".join(texts), counts


def _probe_duration(cfg: dict, path: Path) -> float:
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise SystemExit(f"读不出旁白时长：{path}")


def synth_edge(cfg: dict, text: str, out_mp3: Path, voice: str = DEFAULT_VOICE,
               rate: str = "+0%") -> tuple[float, list[dict]]:
    """整段合成一条 mp3，返回 (时长, 词级时间戳)。

    只合成「整段」，不再一句一次请求：分开合成等于把一句话的语调掐成 N 截，
    每截都从头起调、句末收死，拼起来就是用户说的「一段一段黏起来，不流畅」。
    整段读一遍语调是连的，句间停顿我们事后按句末切点重新摊（见 build_voiceover）。
    """
    try:
        import edge_tts
    except ImportError:
        raise SystemExit("没装 edge-tts：py -3.11 -m pip install edge-tts")

    async def run() -> tuple[bytes, list[dict]]:
        com = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
        audio = bytearray()
        words: list[dict] = []
        async for ch in com.stream():
            if ch["type"] == "audio":
                audio += ch["data"]
            elif ch["type"] == "WordBoundary":
                # offset/duration 单位是 100ns
                words.append({"text": ch["text"],
                              "start": round(ch["offset"] / 1e7, 3),
                              "end": round((ch["offset"] + ch["duration"]) / 1e7, 3)})
        return bytes(audio), words

    try:
        data, words = asyncio.run(run())
    except Exception as e:  # noqa: BLE001 - 断网/接口变更都归到这里
        raise SystemExit(f"edge-tts 合成失败（要联网）：{type(e).__name__}: {e}")
    if not data:
        raise SystemExit("edge-tts 没有返回音频")
    if not words:
        raise SystemExit("edge-tts 没有返回词边界，无法给旁白配字幕")
    out_mp3.write_bytes(data)
    return _probe_duration(cfg, out_mp3), words


# ---- 本机语音：edge-tts 用不了时的兜底（不联网） -------------------------------
#
# 做法参考 D:\XLIClaw（SAPI 落文件），但没用它那层 pyttsx3：实测同一个 engine
# 连续第二次 save_to_file 会挂死（第一句正常，第二句把进程拖死）。改成每句新开
# 一个 SAPI 文件流，稳，而且顺手拿到每句的真实时长。
#
# 代价要说清：SAPI 的 WordBoundary 只发给音频设备，落文件时一个都不发（实测异步
# 落盘连结束状态都不翻）。所以**没有词级时间戳**，只能摊：
#   句界 = 这句 wav 的实测时长（准）
#   小句 = 句内的停顿（SAPI 在逗号上停得很长，实测 0.45s），停顿段数跟小句数对上就一段一句
#   字   = 段内按字数摊（汉字 1，英文词按 0.6 字宽）
# 句与句之间不另插静音：SAPI 每句自带约 0.8s 收尾静音，正好给 slice_spans 下刀。

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z]+|\d+(?:\.\d+)?")


def _forced() -> str:
    """固定用哪个引擎（LOCAL_CUT_TTS=edge|local）：断网自测、或就想用本机声音时用。"""
    return (os.environ.get("LOCAL_CUT_TTS") or "").strip().lower()


def _comtypes():
    """拿 comtypes（SAPI 靠它调）；没装返回 None，别让 import 失败拖垮整条作业。"""
    try:
        import comtypes
        import comtypes.client  # noqa: F401 - 让 client 子模块可用
    except ImportError:
        return None
    return comtypes


def _sapi_voices() -> list[str]:
    """本机 SAPI 的音色描述；拿不到（没 SAPI / COM 起不来）给空表。"""
    ct = _comtypes()
    if not ct:
        return []
    names: list[str] = []
    ct.CoInitialize()
    try:
        sp = ct.client.CreateObject("SAPI.SpVoice")
        voices = sp.GetVoices()
        names = [voices.Item(i).GetDescription() for i in range(voices.Count)]
        voices = sp = None
    except Exception:  # noqa: BLE001 - 没有 SAPI / COM 初始化失败都归到这里
        names = []
    finally:
        ct.CoUninitialize()
    return names


def local_ready() -> tuple[bool, str]:
    """本机语音能不能念中文：返回 (能不能, 音色名或原因)。"""
    if not _comtypes():
        return False, "没装 comtypes（本机语音要用它调 SAPI）"
    names = _sapi_voices()
    if not names:
        return False, "本机没有可用的 SAPI 音色"
    zh = [n for n in names if "Chinese" in n or "中文" in n]
    if not zh:
        return False, ("本机只有英文音色，念不了中文"
                       "（设置 → 时间和语言 → 语音 → 添加中文语音）")
    return True, zh[0]


def _tokens(text: str) -> list[str]:
    """按「一个汉字 / 一个英文词 / 一个数」切：字幕和摊时间都用这个粒度。"""
    return _TOKEN_RE.findall(text)


def _weight(tok: str) -> float:
    """这个 token 念出来占多久：汉字算 1，英文/数字按 0.6 个字宽（最短也占 1）。"""
    return 1.0 if "\u4e00" <= tok[0] <= "\u9fff" else max(1.0, 0.6 * len(tok))


def _clauses(sentence: str) -> list[list[str]]:
    """按逗号/顿号/冒号切小句：SAPI 在这些标点上会停一下，摊字要按它分段。"""
    out: list[list[str]] = []
    for part in re.split(r"[，,、：:]", sentence):
        toks = _tokens(part)
        if toks:
            out.append(toks)
    return out


def _speech_spans(cfg: dict, wav: Path, total: float) -> list[tuple[float, float]]:
    """这句音频里真正在说话的那几段（掐掉首尾静音和词间停顿）。"""
    sil = [(a, b) for a, b in silence_spans(cfg, wav, dur=0.06) if b - a >= 0.06]
    spans: list[tuple[float, float]] = []
    at = 0.0
    for a, b in sil:
        if a - at >= 0.06:
            spans.append((at, a))
        at = max(at, b)
    if total - at >= 0.06:
        spans.append((at, total))
    return [(round(a, 3), round(b, 3)) for a, b in spans] or [(0.0, round(total, 3))]


def _spread_across(tokens: list[str], spans: list[tuple[float, float]]) -> list[dict]:
    """把一串 token 顺着「说话时间」摊开：停顿段跳过，字不落进静音里。"""
    span_len = sum(b - a for a, b in spans)
    total_w = sum(_weight(t) for t in tokens) or 1.0

    def at(frac: float) -> float:
        t = frac * span_len
        for a, b in spans:
            if t <= b - a:
                return a + t
            t -= b - a
        return spans[-1][1]

    out: list[dict] = []
    cum = 0.0
    for tok in tokens:
        w = _weight(tok)
        out.append({"text": tok,
                    "start": round(at(cum / total_w), 3),
                    "end": round(at((cum + w) / total_w), 3)})
        cum += w
    return out


def _place(sentence: str, spans: list[tuple[float, float]]) -> list[dict]:
    """这句的时间戳：小句数跟停顿段数对上就一段一句，对不上就整句顺着说话时间摊。

    对上时才分段：SAPI 在逗号上停 0.45s（实测），不按停顿分的话，逗号后面的
    字会整体早半个拍子——字幕看着就是「话还没到，字先出来了」。
    """
    clauses = _clauses(sentence)
    if len(clauses) > 1 and len(clauses) == len(spans):
        out: list[dict] = []
        for toks, (a, b) in zip(clauses, spans):
            out += _spread_across(toks, [(a, b)])
        return out
    return _spread_across([t for c in clauses for t in c], spans)


def _sapi_write(ct, sp, text: str, wav: Path) -> None:
    """一句念成一个 wav。每句新开流（同一 engine 连写第二个文件会挂死，实测）。"""
    stream = ct.client.CreateObject("SAPI.SpFileStream")
    stream.Open(str(wav), 3)      # SSFMCreateForWrite
    try:
        sp.AudioOutputStream = stream
        sp.Speak(text)            # 同步；异步写文件流永远不结束（实测）
    finally:
        try:
            stream.Close()
        except Exception:         # noqa: BLE001 - 已经关过就算了
            pass


def _concat(cfg: dict, wavs: list[Path], out_mp3: Path, tempo: float = 1.0) -> None:
    """逐句 wav 拼成一条 mp3，顺手按 rate 的倍率变速（atempo，比 SAPI 的整数档准）。"""
    args: list[str] = []
    for w in wavs:
        args += ["-i", str(w)]
    chain = "".join(f"[{i}:a]" for i in range(len(wavs)))
    filt = f"{chain}concat=n={len(wavs)}:v=0:a=1"
    if abs(tempo - 1.0) > 1e-3:
        filt += f",atempo={tempo:.4f}"
    filt += "[a]"
    r = subprocess.run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error", *args,
                        "-filter_complex", filt, "-map", "[a]",
                        "-c:a", "libmp3lame", "-b:a", "128k", str(out_mp3)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out_mp3.exists():
        raise SystemExit(f"拼接本机语音失败：{(r.stderr or '')[-600:]}")


def synth_local(cfg: dict, text: str, out_mp3: Path,
                rate: str = "+0%") -> tuple[float, list[dict]]:
    """本机语音念一遍：逐句落盘量时长 → 拼成一条 → 时间戳按句/小句/字摊。"""
    global LOCAL_VOICE
    ct = _comtypes()
    if not ct:
        raise SystemExit("没装 comtypes：本机语音要用它调 SAPI（pip install comtypes）")
    ok, why = local_ready()
    if not ok:
        raise SystemExit(f"本机语音念不了：{why}")

    sentences = [s for s in split_sentences(text) if _tokens(s)]
    if not sentences:
        raise SystemExit("这段稿子没有能念出来的字")
    try:
        pct = int(str(rate).strip().rstrip("%") or 0)
    except ValueError:
        pct = 0
    tempo = 1 + pct / 100

    words: list[dict] = []
    ct.CoInitialize()
    try:
        with tempfile.TemporaryDirectory(prefix="vu_local_tts_") as tmp:
            sp = ct.client.CreateObject("SAPI.SpVoice")
            voices = sp.GetVoices()
            zh = [voices.Item(i) for i in range(voices.Count)
                  if "Chinese" in voices.Item(i).GetDescription()
                  or "中文" in voices.Item(i).GetDescription()]
            if not zh:
                raise SystemExit("本机语音里没有中文音色")
            token = zh[0]
            sp.Voice = token
            LOCAL_VOICE = token.GetDescription()
            wavs: list[Path] = []
            at = 0.0
            for i, sent in enumerate(sentences):
                wav = Path(tmp) / f"s{i:03d}.wav"
                _sapi_write(ct, sp, sent, wav)
                total = _probe_duration(cfg, wav)
                for w in _place(sent, _speech_spans(cfg, wav, total)):
                    words.append({"text": w["text"],
                                  "start": round(at + w["start"], 3),
                                  "end": round(at + w["end"], 3)})
                wavs.append(wav)
                at += total
            token = voices = sp = None
            _concat(cfg, wavs, out_mp3, tempo)
    finally:
        ct.CoUninitialize()
    if not words:
        raise SystemExit("本机语音一句都没念出来")
    # 变速后时长按同倍率缩：先摊在「原速时间轴」上再整体除，切点才对得上音频
    if abs(tempo - 1.0) > 1e-3:
        words = [{"text": w["text"], "start": round(w["start"] / tempo, 3),
                  "end": round(w["end"] / tempo, 3)} for w in words]
    return _probe_duration(cfg, out_mp3), words


def synth(cfg: dict, text: str, out_mp3: Path, voice: str = DEFAULT_VOICE,
          rate: str = "+0%") -> tuple[float, list[dict]]:
    """合成旁白：先 edge-tts，用不了就换本机语音——没网也能把话说上。

    换引擎只换这一次：一条作业一旦用了本机语音，后面再合成也用它。不然同一条稿子
    两遍念出来时长差一截，build_voiceover 按换档重合成的那一遍会跟第一遍对不上。
    """
    global BACKEND
    forced = _forced()
    if BACKEND == "local" or forced == "local":
        BACKEND = "local"
        return synth_local(cfg, text, out_mp3, rate)
    try:
        dur, words = synth_edge(cfg, text, out_mp3, voice, rate)
    except SystemExit as e:
        if forced == "edge":
            raise
        ok, why = local_ready()
        if not ok:
            raise SystemExit(f"{e}；本机语音也用不了（{why}）")
        print(f"  edge-tts 用不了（{e}）→ 改用本机语音：{why}", flush=True)
        degrade.note("tts.local_voice",
                     f"edge-tts 用不了（{e}），这条旁白改用本机语音（{why}）："
                     "不联网也能念完；时间戳按句锚定、句内按停顿摊，字幕可能差半拍")
        BACKEND = "local"
        return synth_local(cfg, text, out_mp3, rate)
    BACKEND = "edge"
    return dur, words


def attach_punct(text: str, words: list[dict]) -> list[dict]:
    """edge-tts 的词边界不带标点，按原文把标点贴回前一个词，字幕读起来才有停顿。"""
    punct = subtitle.PUNCT_BREAK
    out: list[dict] = []
    pos = 0
    for w in words:
        at = text.find(w["text"], pos)
        if at == -1:
            out.append(dict(w))
            continue
        end = at + len(w["text"])
        tail = ""
        while end < len(text) and text[end] in punct:
            tail += text[end]
            end += 1
        out.append({**w, "text": w["text"] + tail})
        pos = end
    return out


def timeline_cuts(cfg: dict, source: Path, edit_dir: Path) -> list[float]:
    """画面切点在「成片时间轴」上的位置。

    分句配音时用它决定哪几个句间停顿该长一点：画面一换、话音换口气，听感才对得上。
    段外的切点丢掉，贴着段边界的也丢掉——那里本来就被剪了一刀，不需要额外停顿。
    """
    segments = edl_segments(edit_dir)
    if not segments:
        return []
    try:
        cuts = shots.scene_cuts(cfg, source)
    except SystemExit:
        return []
    total = sum(float(s["end"]) - float(s["start"]) for s in segments)
    out: list[float] = []
    for t in cuts:
        off = 0.0
        for s in segments:
            a, b = float(s["start"]), float(s["end"])
            if a < t < b:
                out.append(round(off + t - a, 3))
                break
            off += b - a
    return [c for c in out if 0.8 < c < total - 0.8]


def plan_gaps(durs: list[float], room: float, cuts: list[float] | None = None,
              natural: list[float] | None = None) -> list[float]:
    """每两句之间留多久：先留住朗读自带的停顿，再把富余摊给镜头边界，最后才摊给句间。

    不再「剩余时间平均切成 N 份」——那样每处都一样长，听着像节拍器。
    常态给 GAP_SENT；富余时间先给贴着画面切点的那几处（画面一换、话音换口气，这是
    唯一「该停长一点」的位置），句间只在还有剩的时候才往上撑，撑到 GAP_SOFT 为止，
    再剩下的留到片尾——宁可片尾空一点，也不把每句话之间都拉成一样长。
    """
    n = len(durs)
    if n <= 1:
        return []
    # edge-tts 每个句号后自带 0.78 秒，先按 GAP_SENT 收一下：话没变快，只是喘得短了
    base = [min(GAP_SENT, max(0.0, float(g))) for g in (natural or [])][:n - 1]
    base += [0.0] * (n - 1 - len(base))
    rest = room - TAIL - sum(durs) - sum(base)
    if rest <= 0:
        return [round(g, 3) for g in base]   # 已经塞不下：保持自然停顿，剩下的交给渲染端加速
    ends: list[float] = []
    acc = 0.0
    for i, d in enumerate(durs[:-1]):
        acc += d + base[i]
        ends.append(acc)
    cuts = cuts or []
    near = [any(abs(e - c) <= CUT_NEAR for c in cuts) for e in ends]
    caps = [GAP_MAX if k else GAP_SOFT for k in near]
    gaps = list(base)
    # 两轮：先切点旁的（上限 GAP_MAX），再其余的（上限 GAP_SOFT），各自按剩余容量摊
    for idx in ([i for i in range(n - 1) if near[i]],
                [i for i in range(n - 1) if not near[i]]):
        spare = sum(max(0.0, caps[i] - gaps[i]) for i in idx)
        if rest <= 0.001 or spare <= 0:
            continue
        take = min(rest, spare)
        room_i = {i: max(0.0, caps[i] - gaps[i]) for i in idx}
        for i in idx:
            gaps[i] = round(gaps[i] + take * room_i[i] / spare, 3)
        rest -= take
    return [round(g, 3) for g in gaps]


def pick_rate(base: float, want: float) -> str:
    """按「需要的时长」反推语速档。edge-tts 的 rate 是百分比，时长 ≈ base / (1+pct/100)。

    ±10% 以内听不出换档，所以只在真的需要放慢/加快时才换；换一次要重新合成整段。
    """
    if base <= 0 or want <= 0:
        return "+0%"
    pct = (base / want - 1) * 100
    return f"{int(round(max(RATE_MIN, min(RATE_MAX, pct)))):+d}%"


RETUNE_ADD = """这是一条短视频的旁白，现在念完还差约 {gap:.1f} 秒没填满：{text}
在最后补一句**不超过 {cap} 个字**的短句，讲一个前面没提过的具体好处。
不要重复上面说过的意思，只输出这一句。"""


def retune_need(chars: int, n_sent: int, speech: float, rate: str, room: float) -> dict | None:
    """这一遍合成完了：稿子比画面短多少？短得多就值得补一句再合成一遍。

    只治「偏短」这一头（语速顶到 -12% 还填不满 = 听着拖）。偏长那一头本来就有三条路
    兜着：模型压一次 → 整句删一句 → 按句硬删（trim_to_budget），再不行才交给渲染端加速；
    偏短这一头以前只有一句「多写 8~10 字」的提示，谁也没去写——这是补上那条路。

    「原速净语速」现场量，不用固定常数：93 字念 17.07s 还是 33 字念 6.67s，不同 voice、
    不同标点密度都不一样。已知这一遍用了 rate、说话 speech 秒、念了 chars 字，
    原速语速就是 chars / (speech × (1 + rate))——走到这里 rate 一定是 -12%，所以是 × 0.88。

    目标字数按「补完会是几句」算：补一句就多一处停顿，字数预算要扣掉那一处。
    按补之前的句数算，会把稿子写长、补完还是塞不下——实测 33 字那条补到 46 字，
    到头来还得 +6% 再加速 1.05×。
    """
    if speech <= 0 or chars <= 0 or int(rate.rstrip("%")) > RATE_MIN:
        return None                              # 语速没顶到下限：换个档就解决了
    cps = chars / (speech * (1 + RATE_MIN / 100))    # 原速下每秒几个字
    n_new = min(6, n_sent + 1)                       # 补一句，句数只多一句
    want = room - TAIL - GAP_SENT * (n_new - 1)      # 补完之后留给「说话」的时间
    target = round(want * cps)
    # 差多少按**这一遍的句数**算（还没改稿，停顿就是这么多），不能拿 n_new 的预算去比：
    # 33 字 1 句那条按 1 句算差 1.19s（该补），按 2 句算只差 0.74s（会被判成「不用补」）。
    # 这个数只用来在提示词里告诉模型「还差多少秒」，不再当门槛——门槛看要补几个字。
    gap = (room - TAIL - GAP_SENT * (n_sent - 1)) - speech
    if target - chars < RETUNE_EXTRA:
        return None
    return {"target": target, "extra": target - chars, "gap": round(gap, 2),
            "speech": speech, "room": room, "cps": round(cps, 2)}


def retune_script(cfg: dict, text: str, need: dict) -> str:
    """补一句，接在原文后面——**只让模型做这一件事**。

    早先一版是「整段重写成 39 字、3 句、别新增没讲过的卖点」，9B 直接理解成「压缩」：
    实测连跑 4 次全是 28 字，比原稿还短；把要求改成「补一句 8 字左右」它又写了 46~72 字。
    整段重写这件事它接不住。而「补一句不超过 N 字」它落得很准（实测 3 次 5/5/7 字）。

    顺带一个好处：原来那几句是过了画面核对和字数关的，整段重写会把它们一起换掉；
    只追加一句，已经核过的句子一个字都不会动。

    接受条件：补完落在目标 ±(extra×0.4) 字以内。补歪了就丢掉、保留原稿——
    宁可继续用原来那版（至少句式是核过的），也不要把一版更差的稿子顶上；
    补过头比没补更糟：补多了又得 +6% 再加速，等于换个方向犯同一个错。
    """
    target, extra = need["target"], need["extra"]
    print(f"  二次修复：稿子偏短（现在 {len(text)} 字，差 {need['gap']:.1f}s，"
          f"目标 {target} 字），补一句再合成", flush=True)
    line = _clean(llm.chat(cfg, [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": RETUNE_ADD.format(
            gap=need["gap"], text=text, cap=max(6, extra))},
    ])).rstrip("。！？，、；：,;:!? ")
    if not 4 <= len(line) <= extra + 8:
        print(f"  [warn] 补的那句不合适（{len(line)} 字：{line}），保留原稿", flush=True)
        return text
    # 原稿末尾常常没有标点（模型一口气写完一整段），直接接会把两句黏成一句
    sep = "" if text.endswith(("。", "！", "？", "；")) else "。"
    out = text + sep + line + "。"
    if abs(len(out) - target) > max(3, round(extra * 0.4)):
        print(f"  [warn] 补完 {len(out)} 字，离目标 {target} 太远，保留原稿", flush=True)
        return text
    print(f"  补到 {len(out)} 字：{line}。", flush=True)
    return soften_sentences(out)


def group_words(words: list[dict]) -> list[list[dict]]:
    """按句末标点把词分组，一组就是一句。

    attach_punct 已经把「。」贴在句末那个词上了，所以这里只看词尾字符，
    不用再拿原文做一次字符对齐。
    """
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        cur.append(w)
        if str(w.get("text") or "")[-1:] in "。！？；":
            groups.append(cur)
            cur = []
    if cur:
        if groups:
            groups[-1].extend(cur)
        else:
            groups.append(cur)
    return groups


def silence_spans(cfg: dict, src: Path, noise: float = -45.0,
                  dur: float = 0.03) -> list[tuple[float, float]]:
    """整段录音里哪些区间是静音（秒），给切句尾巴用。

    为什么需要它：词边界给的 `end` 是「这个字念完」的时刻，波形在那之后还要衰减
    几十到一百多毫秒（实测句号后仍有 -20dB 的电平，最长撑到 +140ms）。切在
    end+30ms 就是把每个字的尾音硬削掉、接一段数字静音——每一句结尾都会「顿」一下。
    拿到静音区间就能把切点挪到「真的安静下来」的位置，尾音自然收掉。

    读不出来（文件不存在/ffmpeg 报错）就返回空表，调用方退回固定尾巴。
    """
    r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(src),
                        "-af", f"silencedetect=noise={noise}dB:d={dur}", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    spans: list[tuple[float, float]] = []
    start: float | None = None
    for m in re.finditer(r"silence_(start|end):\s*(-?[\d.]+)", r.stderr or ""):
        t = float(m.group(2))
        if m.group(1) == "start":
            start = t
        elif start is not None:
            spans.append((start, t))
            start = None
    return spans


def slice_spans(groups: list[list[dict]], total: float | None = None,
                silences: list[tuple[float, float]] | None = None) -> list[tuple[float, float]]:
    """每句在整段录音里的区间：首词前留 LEAD，末词后留一点尾巴。

    中间句的尾巴优先切在**静音起点**上（`silences` 给了才做）：尾音衰减留在切片里，
    切点落在已经低于 -45dB 的地方。没有静音数据时退回 PART_TAIL=30ms——那样切在
    衰减中间，靠 join_spans 的 30ms 淡出兜住，听感比有静音数据差一档。

    但**别想着往后多吃一点**：多吃会占掉锚点要的时间，实测锚点晚了 0.09s，
    好容易对上的镜头切换又跑了。所以上限卡在 TAIL_MID=120ms。

    真正坏的是**最后一句**：它后面没有静音可吃。所以末句留 TAIL_END，并 clamp 到音频末尾。

    相邻两段不许重叠：末词后那点尾巴如果已经压到下一句的字头就砍掉，
    否则 atrim 会把同一小段音频算两次。
    """
    a_list = [max(0.0, round(g[0]["start"] - LEAD, 3)) for g in groups]
    b_list: list[float] = []
    for i, g in enumerate(groups):
        end = float(g[-1]["end"])
        if i + 1 < len(groups):
            b = end + PART_TAIL
            if silences:
                for s0, _ in silences:
                    if end - 0.05 <= s0 <= end + TAIL_MID:
                        b = max(b, s0 + 0.005)
                        break
            b = round(min(b, end + TAIL_MID), 3)
        else:
            b = round(end + TAIL_END, 3)
        if total:
            b = min(b, round(float(total), 3))
        b_list.append(b)
    for i in range(len(a_list) - 1):
        b_list[i] = min(b_list[i], round(a_list[i + 1] - 0.01, 3))
    return list(zip(a_list, b_list))


def plan_starts(spans: list[tuple[float, float]], gaps: list[float]) -> list[float]:
    """每句拼好之后在旁白时间轴上的起点（第一句从 0 开始）。"""
    starts: list[float] = []
    acc = 0.0
    for i, (a, b) in enumerate(spans):
        starts.append(round(acc, 3))
        acc += (b - a) + (gaps[i] if i < len(gaps) else 0.0)
    return starts


def shift_groups(groups: list[list[dict]], spans: list[tuple[float, float]],
                 starts: list[float]) -> list[dict]:
    """词时间戳平移到拼好的旁白时间轴：减去本句切片起点，再加上本句的新起点。"""
    out: list[dict] = []
    for g, (a, _), s in zip(groups, spans, starts):
        d = s - a
        out += [{**w, "start": round(w["start"] + d, 3),
                 "end": round(w["end"] + d, 3)} for w in g]
    return out


def join_spans(cfg: dict, src: Path, spans: list[tuple[float, float]],
               gaps: list[float], out_mp3: Path) -> float:
    """从整段录音里按句切片，每片后面补停顿，再拼成一条 mp3。

    切的是同一次朗读的音频（不是 N 次合成拼起来），所以句内语调是连的；
    我们只动了句与句之间的静音长度。
    """
    chains: list[str] = []
    for i, (a, b) in enumerate(spans):
        gap = gaps[i] if i < len(gaps) else 0.0
        pad = f",apad=pad_dur={gap:.3f}" if gap > 0.001 else ""
        # 每片尾巴都淡出：切点落在静音里时是空转；被 TAIL_MID 卡住、切在衰减中时，
        # 这 30ms 至少不会「咔」一声（只给末片淡出过一次，中间那几句是裸切的）
        fade = (f",afade=t=out:st={b - a - FADE_OUT:.3f}:d={FADE_OUT}"
                if b - a > FADE_OUT * 2 else "")
        chains.append(f"[0:a]aresample=48000,"
                      f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                      f"atrim=start={a:.3f}:end={b:.3f},asetpts=N/SR/TB{fade}{pad}[a{i}]")
    labels = "".join(f"[a{i}]" for i in range(len(spans)))
    chains.append(f"{labels}concat=n={len(spans)}:v=0:a=1[aout]")
    r = subprocess.run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(src), "-filter_complex", ";".join(chains),
                        "-map", "[aout]", "-c:a", "libmp3lame", "-b:a", "128k", str(out_mp3)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out_mp3.exists():
        raise SystemExit(f"拼接旁白失败：{(r.stderr or '')[-600:]}")
    return _probe_duration(cfg, out_mp3)


def fit_gaps(durs: list[float], gaps: list[float], room: float,
             protect: set[int] | None = None) -> list[float]:
    """总长超了就把停顿收一点（有下限），别全丢给渲染端去加速。

    edge-tts 整段读下来每个句号后面都给 0.8 秒，句数一多就白拿走四分之一时长；
    稿子再稍微写长一点，整条就超。这时候先收停顿最划算——话没变快，只是喘得短了。
    镜头边界那几处（protect）不动：那几处一动，刚对上的画面又跑了。
    """
    protect = protect or set()
    over = sum(durs) + sum(gaps) + TAIL - room
    if over <= 0.02:
        return gaps
    spare = [max(0.0, g - GAP_FLOOR) for g in gaps]
    for i in protect:
        if i < len(spare):
            spare[i] = 0.0
    total = sum(spare)
    if total <= 0:
        return gaps
    k = min(1.0, over / total)
    return [round(g - spare[i] * k, 3) for i, g in enumerate(gaps)]


def anchor_gaps(durs: list[float], natural: list[float], anchors: dict[int, float],
                room: float) -> list[float]:
    """镜头边界的停顿由锚点定：锚点说这句该在哪一秒开口，上一句的停顿就多长。

    锚点之前的时间一律不许乱动——在锚点前面加时间或收时间，都会被下一处锚点
    「吃掉」，还把已经对上的句子推走。富余时间只摊在最后一个锚点之后。
    同一个镜头里的句子之间用 GAP_SENT：这几句是一个镜头一口气讲完的，句间不该是
    「一句一停」，只有镜头换的那一处才值得停长（那处由锚点决定）。
    """
    edges = {i for i in anchors if i > 0}
    last = max(anchors) if anchors else -1
    gaps: list[float] = []
    acc = 0.0
    for i in range(len(durs) - 1):
        acc += durs[i]
        if i + 1 in edges:
            # 锚点说了算，但两头都夹住：压到 0 会两句连成一片，拉太长是等人说话
            gap = max(GAP_FLOOR, min(GAP_MAX, anchors[i + 1] - acc))
        else:
            gap = min(GAP_SENT, natural[i]) if i < len(natural) else 0.0
        gaps.append(round(max(0.0, gap), 3))
        acc += gaps[-1]
    free = [i for i in range(len(gaps)) if i >= last and i + 1 not in edges]
    extra = room - TAIL - sum(durs) - sum(gaps)
    if free and extra > 0.05:
        share = extra / len(free)
        for i in free:
            gaps[i] = round(min(GAP_SOFT, gaps[i] + share), 3)
    return gaps


def build_voiceover(cfg: dict, sentences: list[str], out_mp3: Path, voice: str,
                    room: float, cuts: list[float] | None = None,
                    counts: list[int] | None = None, bounds: list[float] | None = None,
                    delay: float = 0.0) -> tuple[float, list[dict], list[float], str]:
    """整段合成一条 → 按句切片 → 重新摊句间停顿（有镜头锚点就按镜头起点摆）。

    语速也只换一档：先按原速量出整段读下来有多长，用「要填满 room」反推 rate，
    换档后重合成一次。整段的时长本身就是语速的答案，不需要逐句去凑。

    `counts` / `bounds` 是每个镜头写了几句、每个镜头从第几秒开始（write_script 给的）。
    两者数量对得上、句数也刚好对得上时，每个镜头的第一句就锚在那个镜头的起点上——
    画面一换，话音也换。对不上就退化成按自然停顿铺开，不乱猜。
    """
    sentences = [s for s in sentences if s.strip()] or [" "]
    text = "".join(sentences)
    with tempfile.TemporaryDirectory(prefix="vu_vo_") as tmp:
        raw = Path(tmp) / "read.mp3"
        read_dur, words = synth(cfg, text, raw, voice, "+0%")
        groups = group_words(attach_punct(text, words))
        speech = round(sum(g[-1]["end"] - g[0]["start"] for g in groups), 3)
        # 语速只按「说话本身」算，不把停顿算进去：把停顿也算进去，为了填满时长
        # 就会越念越快，然后靠长停顿补——正是「句内赶、句间空」的来源。
        # 停顿按**常态** GAP_SENT 估，不按上限估：句间短下来的时间还给语音，
        # 语速就不必再为填时间压一档。实测同一条 84 字/3 镜头的片子：旧版为了填时间
        # 顶到 +6%（听着赶），改后回到 +0%，总长一样是 19.2s。
        want = max(1.0, room - TAIL - GAP_SENT * (len(groups) - 1))
        rate = pick_rate(speech, want)
        if rate != "+0%":
            read_dur, words = synth(cfg, text, raw, voice, rate)
            groups = group_words(attach_punct(text, words))
        spans = slice_spans(groups, read_dur, silence_spans(cfg, raw))
        durs = [b - a for a, b in spans]
        natural = [round(spans[i + 1][0] - spans[i][1], 3) for i in range(len(spans) - 1)]
        anchors: dict[int, float] = {}
        if counts and bounds and len(counts) == len(bounds) and sum(counts) == len(spans):
            at = 0
            for k, n in enumerate(counts):
                anchors[at] = max(0.0, float(bounds[k]) - delay)
                at += n
        if anchors:
            gaps = anchor_gaps(durs, natural, anchors, room)
            # 只收最后一个锚点之后的停顿：前面收了也会被下一处锚点重新吃掉
            gaps = fit_gaps(durs, gaps, room, protect=set(range(max(anchors))))
            print(f"  按镜头摆位：{'、'.join(f'{i}句→{t:.1f}s' for i, t in sorted(anchors.items()))}",
                  flush=True)
        else:
            gaps = fit_gaps(durs, plan_gaps(durs, room, cuts, natural), room)
        total = join_spans(cfg, raw, spans, gaps, out_mp3)
        words = shift_groups(groups, spans, plan_starts(spans, gaps))
        print(f"  配音 {len(spans)} 句：原速说话 {speech:.2f}s → 目标 {want:.2f}s，"
              f"语速取 {rate}", flush=True)
    return total, words, gaps, rate


def main() -> None:
    ap = argparse.ArgumentParser(description="按主题写旁白并合成")
    ap.add_argument("--edit-dir", type=Path, required=True)
    ap.add_argument("--duration", type=float, required=True, help="成片时长（秒）")
    ap.add_argument("--topic", default="")
    ap.add_argument("--text", default="", help="直接给稿，跳过模型写稿")
    ap.add_argument("--want", default="",
                    help="主题框里写的要求原话（「旁白要符合主题」），写稿时照做")
    ap.add_argument("--source", type=Path, default=None,
                    help="成片要用的画面来源（抽帧看内容用）。不给就只按主题写稿")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    edit = args.edit_dir.resolve()
    edit.mkdir(parents=True, exist_ok=True)

    cuts: list[float] = []
    if args.source:
        cuts = timeline_cuts(cfg, args.source.resolve(), edit)
        if cuts:
            print(f"  画面切点 {len(cuts)} 个：" +
                  "、".join(f"{c:.1f}s" for c in cuts[:6]), flush=True)

    scene: dict | None = None
    counts: list[int] | None = None
    if args.text.strip():
        text = _clean(args.text)
    else:
        if args.source:
            scene = read_scene(cfg, args.source.resolve(), edit, args.topic, cuts)
        else:
            print("（没给 --source，看不到画面，只按主题写稿）", flush=True)
        text, counts = write_script(cfg, args.topic, args.duration, scene, args.want)
    (edit / "voiceover.txt").write_text(text + "\n", encoding="utf-8")
    print(f"旁白稿（{len(text)} 字）：{text}", flush=True)

    mp3 = edit / "voiceover.mp3"
    # 旁白从头说起，末尾留 1 秒收尾；可用时长就是成片时长减去这点留白
    room = usable_seconds(args.duration)
    delay = float(cfg["tts"]["delay"])
    bounds = [b["from"] for b in plan_blocks(scene, args.duration)] if counts else []

    def one_pass(txt: str):
        sents = [s for s in split_sentences(txt) if s.strip()] or [txt]
        dur, w, g, rt = build_voiceover(cfg, sents, mp3, args.voice, room, cuts,
                                        counts, bounds, delay)
        return sents, dur, w, g, rt

    sentences, duration, words, gaps, rate = one_pass(text)
    # 这一遍真正「说话」的时长（不含句间停顿与末尾留白），反推原速净语速用
    speech = round(duration - sum(gaps) - TAIL, 3)

    # 二次修复：语速顶到 -12% 还填不满，说明是**稿子字数**不对，不是语速不对。
    # 拿这一遍量出来的净语速算出「该多少字」，补一句上去再合成一遍（见 retune_need）。
    # 只补一轮：第二轮还不行就不是字数的事了（模型写不动 / 画面时长本身不配），
    # 转下去只会更差。用户自己粘的稿（--text）不动：那是他要说的话，我们只负责念。
    retried = False
    if not args.text.strip():
        need = retune_need(len(text), len(sentences), speech, rate, room)
        if need:
            fixed = retune_script(cfg, text, need)
            if fixed != text:
                retried = True
                before = len(sentences)
                text = fixed
                (edit / "voiceover.txt").write_text(text + "\n", encoding="utf-8")
                print(f"  旁白稿（{len(text)} 字）：{text}", flush=True)
                # 补的那句接在最后，算在最后一个镜头的账上：这样每个镜头的第一句
                # 还落在它自己的起点上（画面一换话音就换），别为了补一句把镜头锚点丢了。
                if counts and len([s for s in split_sentences(text) if s.strip()]) == before + 1:
                    counts = counts[:-1] + [counts[-1] + 1]
                sentences, duration, words, gaps, rate = one_pass(text)
                speech = round(duration - sum(gaps) - TAIL, 3)
                if counts and len(sentences) != sum(counts):
                    print(f"  句数 {before} → {len(sentences)}，这一遍不按镜头起点摆位", flush=True)
                again = retune_need(len(text), len(sentences), speech, rate, room)
                if again:
                    print(f"  [warn] 补完仍差 {again['gap']:.1f}s，只修一轮（剩下的留给渲染端）",
                          flush=True)
                else:
                    print("  二次修复后回到正常语速", flush=True)

    # 旁白比可用时长短是常态（末尾本来就要留白），别用 atempo 去把它「拉长到刚好填满」：
    # 实测那条 4.51s 对 4.66s 的旁白被减速 3.2%，atempo 是相位声码器，减速会让句尾发闷、
    # 字头变软——和「一段一段不流畅」是同一类听感。只有真超了才加速，短了就留着尾巴。
    speed = round(duration / room, 4)
    if speed <= 1.0:
        speed = 1.0
    pace = f"{len(sentences)} 句 / 语速 {rate}"
    if gaps:
        pace += f"/ 句间停顿 {min(gaps):.2f}~{max(gaps):.2f}s"
    if speed > 1.02:
        print(f"旁白 {duration:.2f}s 长于可用 {room:.2f}s → 渲染时加速 {speed:.3f}×（{pace}）",
              flush=True)
    else:
        print(f"旁白 {duration:.2f}s / 可用 {room:.2f}s（{pace}）", flush=True)
    if duration < room - 1.2:
        # 稿子太短/句子太少：停顿已经到上限还是铺不满，尾巴会空一截。
        # 这里**不按 4 字/秒折算字数**：中英混排的稿子字数跟时长不成比例（实测 136 字
        # 念 20.3s = 6.7 字每秒，一半是英文词和箭头），按 4 字/秒算会让人加一堆字还不够。
        # 按这条自己的净语速折，并且先把「默认会收画面」说清楚——很多人以为是自己写少了。
        per = len(text) / max(speech, 0.1)
        degrade.note("tts.voice_short",
                     f"旁白 {duration:.1f}s，画面 {args.duration:.1f}s，还差 {room - duration:.1f}s："
                     f"按这条的语速（{per:.1f} 字/秒）大约再写 {round((room - duration) * per)} 字"
                     f"能填满；不加就把画面收在 {duration + 0.6:.1f}s")
    if rate == f"{RATE_MIN:+d}%":
        # 语速压到下限还是这个长度：说明稿子比画面短，在靠「拖慢」填时间。
        # 拖慢是「不顺畅」的另一半——句子被拖长了，句间还得再停，听感就是念稿。
        degrade.note("tts.rate_floor",
                     f"稿子偏短，语速已放慢到 {rate} 才填画面，听着会有点拖"
                     + ("（自动补写一轮仍不够）" if retried else "")
                     + "；再写几句就能回原速")
    if speed > 1.08:
        # 加速超过 8% 会发紧（atempo 是相位声码器）：宁可删稿，也别一直压音频
        degrade.note("tts.atempo_heavy",
                     f"旁白比画面长，渲染要加速 {speed:.2f}× 才塞得下；"
                     "加速超过 8% 听感会发紧，优先删稿（每句删几个字）")

    if BACKEND == "local":
        print(f"  引擎：本机语音（{LOCAL_VOICE}），不联网", flush=True)
    data = {"text": text, "voice": LOCAL_VOICE or args.voice,
            "engine": BACKEND or "edge", "duration": round(duration, 3),
            "room": round(room, 3), "speed": round(speed, 4),
            "rate": rate, "sentences": len(sentences),
            "gaps": [round(g, 3) for g in gaps], "cuts": cuts,
            "scene": scene, "words": words}
    (edit / "voiceover.json").write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    print(f"→ {mp3.name} / voiceover.json", flush=True)


if __name__ == "__main__":
    sys.exit(main())

"""统一 LLM 客户端：本地 Ollama / 线上 OpenAI 兼容接口，可切换、可回退。

配置见 config.py 的 llm 段：
    mode=local  → 打 api_base（形如 http://host:11434/api/chat，Ollama 协议）
    mode=online → 打 api_base（形如 https://api.xxx.com/v1/chat/completions，OpenAI 协议）

本地失败且 fallback_to_online 为真时，自动用线上配置重试一次。
"""

from __future__ import annotations

import json
import re

import requests

import config
import degrade


def _is_ollama(conf: dict) -> bool:
    return "/api/chat" in conf["api_base"] or conf.get("mode") == "local"


def _call_ollama(conf: dict, messages: list[dict]) -> str:
    body = {
        "model": conf["model"],
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.2, "num_ctx": 32768},
    }
    headers = {"Content-Type": "application/json"}
    if conf.get("api_key"):
        headers["Authorization"] = f"Bearer {conf['api_key']}"
    r = requests.post(conf["api_base"], json=body, headers=headers, timeout=conf["timeout"])
    r.raise_for_status()
    return r.json()["message"]["content"]


def list_models(conf: dict) -> list[str]:
    """列出这台 Ollama 上装了哪些模型（只有本地模式有意义）。

    api_base 形如 http://host:11434/api/chat，tags 就在同一个前缀上。
    页面上填模型名没法靠背，列出来让人点一下。
    """
    base = conf["api_base"].split("/api/")[0]
    r = requests.get(base + "/api/tags", timeout=5)
    r.raise_for_status()
    return [m["name"] for m in (r.json().get("models") or []) if m.get("name")]


def _probe(conf: dict) -> tuple[bool, str]:
    """探一次「这台机器上模型到底能不能用」，返回 (能不能, 不能的原因)。

    只做最便宜的那一下：
      · 本地 Ollama → 拉 /api/tags 看服务在不在、模型装没装（实测 0.1s）；
      · 线上 → 发一条只有一个字的请求，max_tokens=1（不生成内容，只验通）。
    不拿「发一句正式请求」当探测：9B 冷启动要几十秒，那等于每条片子先空等一轮。
    """
    if _is_ollama(conf):
        base = conf["api_base"].split("/api/")[0]
        try:
            r = requests.get(base + "/api/tags", timeout=5)
            r.raise_for_status()
            names = [str(m.get("name") or "") for m in (r.json().get("models") or [])]
        except Exception as e:  # noqa: BLE001 - 连不上就是连不上，原因只要一句
            return False, f"本地模型服务连不上（{type(e).__name__}）"
        want = str(conf.get("model") or "")
        # Ollama 的 model 带 :latest 后缀，只比冒号前面那截
        if not any(n == want or n.split(":")[0] == want.split(":")[0] for n in names if n):
            return False, f"本地服务上没装 {want}"
        return True, ""

    if not conf.get("api_key"):
        return False, "线上没配 api_key"
    try:
        r = requests.post(conf["api_base"],
                          json={"model": conf["model"], "max_tokens": 1, "temperature": 0,
                                "messages": [{"role": "user", "content": "1"}]},
                          headers={"Authorization": f"Bearer {conf['api_key']}"},
                          timeout=8)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        return False, f"线上模型连不上（{type(e).__name__}）"
    return True, ""


def ready(cfg: dict, mode: str | None = None) -> tuple[bool, str]:
    """模型现在能不能用。给「得先决定走哪条路」的调用方用（plan 按音频剪、管线选步骤）。

    每次现探、不做进程内缓存：用户可能刚把模型修好就点重跑，缓存住一个旧的 False
    只会让人以为「怎么修都没用」。探测本身只要 0.1s（本地）到 1s（线上）。
    """
    return _probe(config.llm_conf(cfg, mode))


def _call_openai(conf: dict, messages: list[dict]) -> str:
    body = {"model": conf["model"], "messages": messages, "temperature": 0.2}
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {conf['api_key']}"}
    r = requests.post(conf["api_base"], json=body, headers=headers, timeout=conf["timeout"])
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def chat(cfg: dict, messages: list[dict], mode: str | None = None,
         fallback: bool = True) -> str:
    """fallback=False 时本地失败直接抛原异常，不尝试线上。

    给「失败了就回落到别的办法」的调用方用（比如 probe 的视觉判字幕）：
    否则线上没配 key 会 raise SystemExit，把整个渲染进程一起带走。
    """
    conf = config.llm_conf(cfg, mode)
    caller = _call_ollama if _is_ollama(conf) else _call_openai
    try:
        return caller(conf, messages)
    except Exception as e:
        print(f"[llm] {conf['mode']} 调用失败：{type(e).__name__}: {e}")
        if not fallback:
            raise
        if conf["mode"] == "local" and cfg["llm"]["fallback_to_online"]:
            online = config.llm_conf(cfg, "online")
            if not online.get("api_key"):
                raise SystemExit("本地 LLM 不可用，线上 api_key 也未配置，无法继续")
            print(f"[llm] 回退到线上：{online['model']}")
            degrade.note("llm.fallback",
                         f"本地模型调用失败（{type(e).__name__}），已改用线上 {online['model']}")
            return _call_openai(online, messages)
        raise


def _drop_trailing_comma(text: str) -> str:
    """删掉 `,]` `,}` 这种尾逗号；字符串里的内容一个字都不碰。

    本地模型最容易在这里翻车：`"score": 90,\\n}` 报出来就是
    「Expecting value」——说的是值的位置，罪魁却是那个多余的逗号。
    字符串里同样会出现「，}」这类中文原文，所以必须认引号状态，不能直接正则替换。
    """
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:      # 转义：连同后一个字符一起抄过去
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
        elif c == ",":                        # 逗号后面只有空白就跟着 ] 或 }，是多余的那一个
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "]}":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _line_at(text: str, lineno: int, colno: int, width: int = 120) -> str:
    """把出错的那一行摘出来（太长就围着出错列截一段）——日志里没有它等于没线索。"""
    lines = text.split("\n")
    if not 1 <= lineno <= len(lines):
        return ""
    line = lines[lineno - 1]
    cur = max(0, min(len(line), colno - 1))
    a = max(0, cur - width // 2)
    seg = line[a:a + width].strip()
    return ("…" if a else "") + seg + ("…" if a + width < len(line) else "")


def parse_json(text: str) -> dict:
    """从模型输出里抠出第一个 JSON 对象，容忍 markdown 围栏、前后废话和尾逗号。

    解析失败时抛的 ValueError 里带「第几行第几列 + 那一行原文」：这句话会一路
    传到页面和 TERMINAL，少了它就只能看到一句 `Expecting value`，没法定位。
    """
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"模型没有返回 JSON：{text[:200]}")
    body = text[start:end + 1]
    try:
        return json.loads(body)
    except json.JSONDecodeError as e:
        fixed = _drop_trailing_comma(body)
        if fixed != body:
            try:
                data = json.loads(fixed)
            except json.JSONDecodeError:
                pass
            else:
                degrade.note("llm.json_repaired",
                             "模型输出的 JSON 带尾逗号，已自动修正后解析")
                return data
        raise ValueError(
            f"模型输出的 JSON 解析失败：{e.msg}"
            f"（第 {e.lineno} 行第 {e.colno} 列），那一行是：{_line_at(body, e.lineno, e.colno)}"
        ) from e


def chat_json(cfg: dict, messages: list[dict], mode: str | None = None,
              fallback: bool = True) -> dict:
    raw = chat(cfg, messages, mode, fallback)
    try:
        return parse_json(raw)
    except (ValueError, json.JSONDecodeError) as e:
        # 把「错在哪一行、那一行长什么样」原样喂回去：只说「不是合法 JSON」
        # 模型会照着同一处再错一遍。
        print(f"[llm] JSON 解析失败（{e}），收紧指令后重试一次")
        messages = messages + [
            {"role": "assistant", "content": raw[:1500]},
            {"role": "user", "content": (
                f"上面的输出不是合法 JSON，具体是：{e}\n"
                "按这个位置改掉那一处，只输出一个 JSON 对象："
                "不要解释、不要 markdown 围栏、不要尾逗号。")},
        ]
        return parse_json(chat(cfg, messages, mode, fallback))

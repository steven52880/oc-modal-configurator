"""opencode 变体生成规则（variant.ts 子集的 Python 移植）。

移植依据：opencode tag v2.4.3 `packages/core/src/variant.ts`（HOSTS 表来自
`packages/core/src/aisdk-native.ts`）。参考原文见 temp/opencode-ref-v2.4.3/。

目标：生成与 opencode 完全一致的变体，即「假如这个模型在 opencode 模型库里，opencode 会生成的变体」。
所以这里逐字照搬原实现，包括它已知的怪行为（见 claude_info 的注释），不做任何“改进”。

只移植 5 个通用协议：
- anthropicMessages（@ai-sdk/anthropic）
- openaiResponses（@ai-sdk/openai）
- openResponses（@ai-sdk/xai）
- openaiChat（@ai-sdk/openai-compatible，nvidia 例外，见 HOSTS 说明）
- gemini（@ai-sdk/google）
这 5 个协议只产生 settings，没有 body / headers。

变体用 (id, settings) 元组列表表示，与原 Variants 数组一一对应。
"""

from __future__ import annotations

import math
import re
from typing import Callable

SUPPORTED_PROTOCOLS = {
    "@ai-sdk/anthropic": "anthropicMessages",
    "@ai-sdk/openai": "openaiResponses",
    "@ai-sdk/xai": "openResponses",
    "@ai-sdk/openai-compatible": "openaiChat",
    "@ai-sdk/google": "gemini",
}

# 会让 opencode 改用厂商专属实现的「提供商 key -> npm 集合」（aisdk-native.ts 的 HOSTS）。
# 命中时 opencode 不会走上面的通用协议，本工具无法保证一致，故不生成。
_PROTOCOL_NPMS = {"@ai-sdk/openai-compatible", "@ai-sdk/anthropic", "@ai-sdk/openai"}


def _protocols(*_names: str) -> set[str]:
    return set(_PROTOCOL_NPMS)


HOSTS: dict[str, set[str]] = {
    "alibaba": _protocols("alibaba"),
    "alibaba-cn": _protocols("alibaba"),
    "alibaba-coding-plan": _protocols("alibaba"),
    "alibaba-coding-plan-cn": _protocols("alibaba"),
    "alibaba-token-plan": _protocols("alibaba"),
    "alibaba-token-plan-cn": _protocols("alibaba"),
    "baseten": {"@ai-sdk/openai-compatible"},
    "cloudflare-ai-gateway": {
        "@ai-sdk/anthropic",
        "@ai-sdk/openai",
        "@ai-sdk/openai-compatible",
        "ai-gateway-provider",
    },
    "cohere": {"@ai-sdk/openai-compatible"},
    "cloudflare-workers-ai": {"@ai-sdk/openai-compatible"},
    "deepseek": {"@ai-sdk/openai-compatible"},
    "digitalocean": {"@ai-sdk/openai-compatible"},
    "fireworks-ai": {"@ai-sdk/openai-compatible"},
    "google-vertex": {"@ai-sdk/openai-compatible", "@ai-sdk/mistral"},
    "kimi-for-coding": _protocols("moonshot"),
    "meta": _protocols("meta"),
    "minimax": _protocols("minimax"),
    "minimax-cn": _protocols("minimax"),
    "minimax-coding-plan": _protocols("minimax"),
    "minimax-cn-coding-plan": _protocols("minimax"),
    "moonshotai": _protocols("moonshot"),
    "moonshotai-cn": _protocols("moonshot"),
    "zai": {"@ai-sdk/openai-compatible"},
    "zai-coding-plan": _protocols("zai-coding-plan"),
    "zhipuai": {"@ai-sdk/openai-compatible"},
    "zhipuai-coding-plan": _protocols("zai-coding-plan"),
}

EFFORTS = ["low", "medium", "high"]
ENCRYPTED_REASONING = ["reasoning.encrypted_content"]
ANTHROPIC_OUTPUT_TOKEN_MAX = 32_000
DEFAULT_OUTPUT_LIMIT = 32_000


def adaptive_thinking() -> dict:
    return {"type": "adaptive", "display": "summarized"}


def vendor_specific_host(provider_key: str | None, npm: str) -> bool:
    """提供商 key 会让 opencode 改用厂商专属实现时返回 True。"""
    if not provider_key:
        return False
    if npm in HOSTS.get(provider_key, ()):
        return True
    # openaiCompatible 协议对 providerID == nvidia 会转去 nvidiaChat
    return npm == "@ai-sdk/openai-compatible" and provider_key == "nvidia"


def supports_from_options(options: object, reasoning: bool | None) -> list[dict]:
    """对应 supports()：reasoning_options -> [toggle, effort, budget_tokens]（固定顺序）。"""
    if reasoning is False or not isinstance(options, list):
        return []
    items = [item for item in options if isinstance(item, dict)]
    first = lambda kind: next((item for item in items if item.get("type") == kind), None)  # noqa: E731
    result: list[dict] = []
    if first("toggle"):
        result.append({"type": "toggle"})
    effort = first("effort")
    if effort:
        values = effort.get("values")
        # 缺少 values 时保持 None，协议函数会像 opencode 的 `support.values ?? 默认列表` 一样回退到默认档位
        result.append(
            {
                "type": "effort",
                "values": [v for v in values if isinstance(v, str) and v != "default"]
                if isinstance(values, list)
                else None,
            }
        )
    budget = first("budget_tokens")
    if budget:
        support: dict = {"type": "budget_tokens"}
        for key in ("min", "max"):
            value = budget.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                support[key] = value
        result.append(support)
    return result


def resolve(
    protocol: str, model_id: str, output: int, supports: list[dict], vendor: str | None = None
) -> list[tuple[str, dict]]:
    """对应 resolve()：返回去重后的 (id, settings) 列表。

    vendor 只在 openaiChat 协议下用于补全 toggle 档（见 compatible_toggle）。
    """
    run = _PROTOCOL_FUNCS[protocol]
    toggle_result: list[tuple[str, dict]] = []
    if any(s["type"] == "toggle" for s in supports):
        toggle_result = (
            compatible_toggle(vendor, model_id)
            if protocol == "openaiChat"
            else run(model_id, output, {"type": "toggle"})
        )
    effort = next((s for s in supports if s["type"] == "effort"), None)
    budget = next((s for s in supports if s["type"] == "budget_tokens"), None)
    main = run(model_id, output, effort) if effort else run(model_id, output, budget) if budget else toggle_result
    variants = [v for v in toggle_result if v[0] == "none"] + main
    seen: set[str] = set()
    unique = []
    for variant_id, settings in variants:
        if variant_id not in seen:
            seen.add(variant_id)
            unique.append((variant_id, settings))
    return unique


# ---------------------------------------------------------------- 通用小工具


def _efforts(values: list[str], spell: Callable[[str], dict]) -> list[tuple[str, dict]]:
    return [(effort, spell(effort)) for effort in values]


def _toggle(off: dict, on: dict) -> list[tuple[str, dict]]:
    return [("none", off), ("thinking", on)]


def _budgets(
    output: int, support: dict, spell: Callable[[int], dict], ceiling: int | None = None
) -> list[tuple[str, dict]]:
    ceiling = output if ceiling is None else ceiling
    limit = support.get("max")
    maximum = min(ceiling - 1 if limit is None else limit, output - 1, ceiling - 1)
    if maximum <= 0:
        return []
    high = min(max(support.get("min") or 0, math.floor((maximum + 1) / 2)), maximum)
    return [("high", spell(_int(high))), ("max", spell(_int(maximum)))]


def _int(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


# ---------------------------------------------------------------- Claude


def claude_info(model_id: str) -> dict:
    # 注意：两条正则与 manual 判定逐字照搬 opencode。带日期后缀的旧 ID（如
    # claude-3-7-sonnet-20250219）会被 family_first 先匹配成 sonnet-20250219，主版本被解析成
    # 20250219，于是 manual 为 False。这是 opencode 的已知行为，这里刻意保持一致。
    family_first = re.search(r"(?:claude-)?(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[.-](\d+))?", model_id, re.I | re.A)
    version_first = re.search(r"claude-(\d+)(?:[.-](\d+))?-(opus|sonnet|haiku|fable|mythos)", model_id, re.I | re.A)

    def group(match: re.Match | None, index: int) -> str | None:
        return match.group(index) if match else None

    def first_present(*values: str | None) -> str | None:  # 对应 JS 的 ??
        return next((v for v in values if v is not None), None)

    family = first_present(group(family_first, 1), group(version_first, 3))
    family = family.lower() if family else None
    major_text = first_present(group(family_first, 2), group(version_first, 1))
    major = int(major_text) if major_text is not None else None  # None 对应 NaN
    minor = int(first_present(group(family_first, 3), group(version_first, 2), "0"))
    manual = (major == 3 and minor == 7) or (major == 4 and minor < 6)
    always = family in ("fable", "mythos") or "mythos-preview" in model_id.lower()
    return {"family": family, "major": major, "minor": minor, "manual": manual, "always": always}


def _manual_thinking(output: int) -> dict | None:
    tokens = min(16_000, output - 1)
    if tokens < 1024:
        return None
    return {"settings": {"thinking": {"type": "enabled", "budgetTokens": tokens}}}


def anthropic_messages(model_id: str, output: int, support: dict) -> list[tuple[str, dict]]:
    info = claude_info(model_id)
    opus45 = info["family"] == "opus" and info["major"] == 4 and info["minor"] == 5
    kind = support["type"]
    if kind == "effort":
        if info["manual"] and not opus45:
            return anthropic_messages(model_id, output, {"type": "budget_tokens", "min": 1024})
        thinking = _manual_thinking(output) if opus45 else {"settings": {"thinking": adaptive_thinking()}}
        if not thinking:
            return []
        defaults = (
            [*EFFORTS, "max"] if info["major"] == 4 and info["minor"] == 6 else [*EFFORTS, "xhigh", "max"]
        )
        values = [e for e in (support.get("values") if support.get("values") is not None else defaults)
                  if not info["always"] or e != "none"]
        return _efforts(
            values,
            lambda effort: {"thinking": {"type": "disabled"}}
            if effort == "none"
            else {**thinking["settings"], "effort": effort},
        )
    if kind == "toggle":
        if info["always"]:
            return []
        thinking = _manual_thinking(output) if info["manual"] else {"settings": {"thinking": adaptive_thinking()}}
        if not thinking:
            return []
        return _toggle({"thinking": {"type": "disabled"}}, thinking["settings"])
    return _budgets(
        output,
        support,
        lambda tokens: {"thinking": {"type": "enabled", "budgetTokens": tokens}},
        ANTHROPIC_OUTPUT_TOKEN_MAX,
    )


# ---------------------------------------------------------------- OpenAI 系


def _responses_effort(effort: str) -> dict:
    return {"reasoningEffort": effort, "reasoningSummary": "auto", "include": list(ENCRYPTED_REASONING)}


def openai_responses(model_id: str, output: int, support: dict) -> list[tuple[str, dict]]:
    if support["type"] != "effort":
        return []
    values = support.get("values")
    return _efforts(values if values is not None else ["none", "minimal", *EFFORTS, "xhigh"], _responses_effort)


def open_responses(model_id: str, output: int, support: dict) -> list[tuple[str, dict]]:
    if support["type"] != "effort":
        return []
    values = support.get("values")
    return _efforts(values if values is not None else EFFORTS, _responses_effort)


def openai_chat(model_id: str, output: int, support: dict) -> list[tuple[str, dict]]:
    if support["type"] != "effort":
        return []
    values = support.get("values")
    return _efforts(values if values is not None else EFFORTS, lambda effort: {"reasoningEffort": effort})


# ---------------------------------------------------------------- OpenAI 兼容协议的 toggle（有意偏离）

# 厂商 -> 写法族。键是 models.dev 的提供商 ID。
_TOGGLE_FAMILY = {
    "deepseek": "deepseek",
    "moonshotai": "moonshot",
    "moonshotai-cn": "moonshot",
    "kimi-for-coding": "moonshot",
    "zai": "zai",
    "zhipuai": "zai",
    "zai-coding-plan": "zai",
    "zhipuai-coding-plan": "zai",
    **{
        name: "alibaba"
        for name in (
            "alibaba",
            "alibaba-cn",
            "alibaba-coding-plan",
            "alibaba-coding-plan-cn",
            "alibaba-token-plan",
            "alibaba-token-plan-cn",
        )
    },
}


def pick_toggle_vendor(*candidates: str | None) -> str | None:
    """按优先级返回第一个已知写法的厂商 ID，都不认识返回 None。"""
    return next((c for c in candidates if c and c in _TOGGLE_FAMILY), None)


def compatible_toggle(vendor: str | None, model_id: str) -> list[tuple[str, dict]]:
    """openai-compatible 下「可完全关闭思考」的 none / thinking 两档。

    【有意偏离 opencode】opencode 通用 openaiChat 对 toggle 返回空；这是用户的决定：
    改为套用 opencode 对应厂商专属协议（deepseekChat / moonshotChat / zaiChat / alibabaChat）
    的 toggle 分支。因为这里走通用兼容协议，非白名单键会原样进请求体，所以写的是
    请求体上的字段名（alibaba 在 opencode 里是 settings.enableThinking，这里直接写 enable_thinking）。
    """
    family = _TOGGLE_FAMILY.get(vendor or "")
    lowered = model_id.lower()
    if family == "deepseek":
        return _toggle({"thinking": {"type": "disabled"}}, {"thinking": {"type": "enabled"}})
    if family == "moonshot":
        # moonshotChat：fixed 无变体；只有 k2.5 / k2.6 可开关
        fixed = "k2-thinking" in lowered or "k2.7-code" in lowered or "k2-7-code" in lowered
        toggleable = any(tag in lowered for tag in ("k2.5", "k2-5", "k2.6", "k2-6"))
        if fixed or not toggleable:
            return []
        return _toggle({"thinking": {"type": "disabled"}}, {"thinking": {"type": "enabled"}})
    if family == "zai":
        # zaiChat：GLM 5.3+ 或 coding-plan 厂商、以及解析不出版本的模型都是 latest，无 toggle
        version = re.search(r"glm-?(\d+)(?:(?:[.-]|p)(\d+))?", lowered, re.A)
        major = int(version.group(1)) if version else None
        minor = int(version.group(2) or 0) if version else 0
        coding = "coding-plan" in (vendor or "")
        latest = coding or major is None or major > 5 or (major == 5 and minor >= 3)
        if latest:
            return []
        return _toggle(
            {"thinking": {"type": "disabled"}},
            {"thinking": {"type": "enabled", "clear_thinking": False}},
        )
    if family == "alibaba":
        return _toggle({"enable_thinking": False}, {"enable_thinking": True})
    return []


# ---------------------------------------------------------------- Gemini


def gemini(model_id: str, output: int, support: dict) -> list[tuple[str, dict]]:
    kind = support["type"]
    if kind == "effort":
        values = support.get("values")
        return _efforts(
            values if values is not None else EFFORTS,
            lambda effort: {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": effort}},
        )
    if kind == "toggle":
        return _toggle(
            {"thinkingConfig": {"includeThoughts": False, "thinkingBudget": 0}},
            {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": -1}},
        )
    return _budgets(
        output, support, lambda tokens: {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": tokens}}
    )


_PROTOCOL_FUNCS = {
    "anthropicMessages": anthropic_messages,
    "openaiResponses": openai_responses,
    "openResponses": open_responses,
    "openaiChat": openai_chat,
    "gemini": gemini,
}

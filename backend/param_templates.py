"""模型参数模板引擎：生成与 opencode v2.4.3 完全一致的变体。

思路：假如这个模型在 opencode 模型库里，opencode 会生成什么变体，这里就生成什么。
档位取自 models.dev（reasoning_options），写法照搬 opencode 的 variant.ts
（移植见 backend/variant_rules.py）。工具内没有厂商默认表，也不按模型 ID 前缀猜厂商。

受管字段只有 variants / interleaved / temperature 三项，永远不生成、不触碰模型 options。

单个结果的形状::

    {
        "status": "ok" | "unmatched" | "unsupported_npm",
        "variants": dict | None,           # None = 不改动；{} = 显式「无变体」；非空 = 整体替换
        "interleaved": bool | str | None,  # None = 不改动；str 为流字段名
        "temperature": bool | None,        # None = 不改动
        "remove": list[str],               # 需要显式删除的字段，目前只可能是 "interleaved"
        "notes": list[str],                # 给用户看的说明
    }

规则：
- 未匹配到模型库：status="unmatched"，所有字段 None、remove 为空，即完全不改动。
- temperature：opencode 2.x 会丢弃该字段（runtime_major >= 2 时返回 None 并说明）；否则模型库给出布尔值就写入。
- interleaved：只有 @ai-sdk/openai-compatible 需要。字符串写入；布尔值在 2.x 下会被丢弃，不改动；
  其它协议一律放进 remove。
- variants：reasoning=false -> {}；其余按 opencode 的 resolve() 规则生成，变体内容就是 opencode 变体的 settings。
  有意偏离 opencode：@ai-sdk/openai-compatible 下模型库标了 toggle（可完全关闭思考）时，
  按厂商（deepseek / moonshot / zai / alibaba）套用 opencode 对应专属协议的 toggle 写法生成 none 档
  （见 variant_rules.compatible_toggle）；厂商未知则不生成并说明。提供商 key 会让 opencode 改用厂商专属实现，或 npm 不在支持范围
  -> status="unsupported_npm"、variants None。
"""

from __future__ import annotations

from backend.errors import ServiceError
from backend.metadata_service import MetadataService
from backend.variant_rules import (
    DEFAULT_OUTPUT_LIMIT,
    SUPPORTED_PROTOCOLS,
    pick_toggle_vendor,
    resolve,
    supports_from_options,
    vendor_specific_host,
)

DEFAULT_NPM = "@ai-sdk/openai-compatible"
COMPATIBLE_NPM = "@ai-sdk/openai-compatible"


def generate(metadata: MetadataService, item: dict, runtime_major: int | None = None) -> dict:
    """为单个模型生成参数。item: {modelKey, modelId?, providerHint?, npm?, limitOutput?}。"""
    if not isinstance(item, dict):
        raise ServiceError("invalid_document", "生成参数的每一项必须是对象")
    model_key = str(item.get("modelKey") or "").strip()
    model_id = item.get("modelId")
    lookup = model_id.strip() if isinstance(model_id, str) and model_id.strip() else model_key
    hint = item.get("providerHint") if isinstance(item.get("providerHint"), str) else None
    npm_raw = item.get("npm")
    npm = npm_raw.strip() if isinstance(npm_raw, str) and npm_raw.strip() else DEFAULT_NPM
    v2 = runtime_major is not None and runtime_major >= 2

    result = _empty(model_key, npm)
    defaults = metadata.match(lookup, hint)
    if not defaults.get("found"):
        result["status"] = "unmatched"
        result["notes"].append("未匹配到模型库，未生成参数")
        return result
    result["matchedProviderId"] = defaults.get("matchedProviderId")
    result["matchedModelId"] = defaults.get("matchedModelId")

    capabilities = defaults.get("capabilities") or {}
    temperature = capabilities.get("temperature")
    if v2:
        result["notes"].append("opencode 2.x 会丢弃 temperature 字段，未写入")
    elif isinstance(temperature, bool):
        result["temperature"] = temperature

    catalog_interleaved = defaults.get("interleaved")
    if npm != COMPATIBLE_NPM:
        result["remove"].append("interleaved")
    elif isinstance(catalog_interleaved, str):
        result["interleaved"] = catalog_interleaved
    elif isinstance(catalog_interleaved, bool):
        # 2.x 会丢弃布尔写法：不改动用户已有值；旧版本保持原逻辑
        if not v2:
            if catalog_interleaved:
                result["interleaved"] = True
            else:
                result["remove"].append("interleaved")
    else:
        result["remove"].append("interleaved")

    protocol = SUPPORTED_PROTOCOLS.get(npm)
    if protocol is None:
        result["status"] = "unsupported_npm"
        result["notes"].append(f"协议 {npm} 暂不支持生成变体")
        return result
    if vendor_specific_host(hint, npm):
        result["status"] = "unsupported_npm"
        result["notes"].append(f"提供商 key「{hint}」会让 opencode 改用厂商专属实现，暂不支持生成")
        return result

    reasoning = capabilities.get("reasoning")
    supports = supports_from_options(defaults.get("reasoningOptions"), reasoning)
    if reasoning is False:
        result["variants"] = {}
        return result
    if not supports:
        if reasoning is True:
            result["variants"] = {}
            result["notes"].append("模型库标记支持推理但未给出档位，opencode 不会生成变体")
        else:
            result["notes"].append("模型库未给出推理档位，未改动变体")
        return result

    vendor = pick_toggle_vendor(defaults.get("matchedProviderId"), defaults.get("canonicalProvider"))
    if protocol == "openaiChat" and vendor is None and any(s["type"] == "toggle" for s in supports):
        result["notes"].append("模型库标记可关闭思考，但不知道该厂商的关闭写法，未生成 none 档")
    output = _output_limit(item.get("limitOutput"), (defaults.get("limit") or {}).get("output"))
    variants = resolve(protocol, str(lookup), output, supports, vendor)
    if not variants:
        result["variants"] = {}
        result["notes"].append("按 opencode 规则，该模型在此协议下没有可生成的变体")
        return result
    result["variants"] = {variant_id: settings for variant_id, settings in variants}
    return result


def generate_many(metadata: MetadataService, items: list, runtime_major: int | None = None) -> list[dict]:
    if not isinstance(items, list):
        raise ServiceError("invalid_document", "生成参数的参数必须是数组")
    return [generate(metadata, item, runtime_major) for item in items]


def _output_limit(configured: object, catalog: object) -> int:
    """输出上限：配置 limit.output > 模型库 limit.output > opencode 默认 32000。"""
    for value in (configured, catalog):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    return DEFAULT_OUTPUT_LIMIT


def _empty(model_key: str, npm: str) -> dict:
    return {
        "modelKey": model_key,
        "npm": npm,
        "status": "ok",
        "matchedProviderId": None,
        "matchedModelId": None,
        "variants": None,
        "interleaved": None,
        "temperature": None,
        "remove": [],
        "notes": [],
    }

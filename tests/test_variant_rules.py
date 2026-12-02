"""variant_rules / param_templates 与 opencode v2.4.3 的对照测试。

用例来源（temp/opencode-ref-v2.4.3/）：
- packages__core__test__variant.test.ts：Messages / Claude 版本拼写 / xAI / Chat Completions 直连 / models.dev v2 reasoning
- packages__core__test__config__provider.test.ts 约 970-1053 行的端到端期望
"""

import json
import tempfile
import unittest
from pathlib import Path

from backend.metadata_service import MetadataService
from backend.param_templates import generate
from backend.variant_rules import claude_info, resolve, supports_from_options

ENC = ["reasoning.encrypted_content"]
ADAPTIVE = {"type": "adaptive", "display": "summarized"}


def run(protocol, model_id, supports, output=32_000):
    return resolve(protocol, model_id, output, supports)


def as_dict(variants):
    return {variant_id: settings for variant_id, settings in variants}


def responses(effort):
    return {"reasoningEffort": effort, "reasoningSummary": "auto", "include": ENC}


class SupportsTests(unittest.TestCase):
    # variant.test.ts 565-575 行
    def test_supports(self):
        self.assertEqual(supports_from_options([], False), [])
        self.assertEqual(supports_from_options([], True), [])
        options = [
            {"type": "budget_tokens", "min": 1024, "max": 8000},
            {"type": "effort", "values": ["default", "low"]},
            {"type": "toggle"},
        ]
        self.assertEqual(
            supports_from_options(options, True),
            [
                {"type": "toggle"},
                {"type": "effort", "values": ["low"]},
                {"type": "budget_tokens", "min": 1024, "max": 8000},
            ],
        )

    def test_effort_order_preserved(self):
        got = supports_from_options([{"type": "effort", "values": ["high", "low", "max"]}], True)
        self.assertEqual(got[0]["values"], ["high", "low", "max"])


class MessagesTests(unittest.TestCase):
    # variant.test.ts 17-55 行（Anthropic Messages 部分）
    def test_opus_45_effort_with_budget(self):
        got = run("anthropicMessages", "claude-opus-4-5", [
            {"type": "effort", "values": ["low", "high"]},
            {"type": "budget_tokens", "min": 1024},
        ])
        thinking = {"type": "enabled", "budgetTokens": 16_000}
        self.assertEqual(got, [("low", {"effort": "low", "thinking": thinking}),
                               ("high", {"effort": "high", "thinking": thinking})])

    def test_opus_48_effort(self):
        got = run("anthropicMessages", "claude-opus-4-8", [{"type": "effort", "values": ["low", "max"]}])
        self.assertEqual(got, [("low", {"effort": "low", "thinking": ADAPTIVE}),
                               ("max", {"effort": "max", "thinking": ADAPTIVE})])

    # variant.test.ts 83-105 行
    def test_claude_version_spellings(self):
        for model_id in ["claude-sonnet-3.7", "claude-sonnet-3-7", "claude-3.7-sonnet", "claude-3-7-sonnet"]:
            got = run("anthropicMessages", model_id, [{"type": "effort"}])
            self.assertEqual(got, [
                ("high", {"thinking": {"type": "enabled", "budgetTokens": 16000}}),
                ("max", {"thinking": {"type": "enabled", "budgetTokens": 31999}}),
            ], model_id)

    def test_future_model_default_efforts(self):
        # supports 为 [{type: effort}]（无 values）时走默认档位
        got = run("anthropicMessages", "claude-opus-6", [{"type": "effort"}])
        self.assertEqual([v[0] for v in got], ["low", "medium", "high", "xhigh", "max"])
        self.assertTrue(all(s == {"effort": i, "thinking": ADAPTIVE} for i, s in got))

    def test_haiku_45_budget_only(self):
        got = run("anthropicMessages", "claude-haiku-4-5", [{"type": "budget_tokens", "min": 1024, "max": 64000}], 64_000)
        self.assertEqual(got, [
            ("high", {"thinking": {"type": "enabled", "budgetTokens": 16000}}),
            ("max", {"thinking": {"type": "enabled", "budgetTokens": 31999}}),
        ])

    def test_dated_legacy_id_is_misparsed_like_opencode(self):
        # opencode 已知行为：带日期后缀的旧 ID 主版本被解析成 20250219，manual 为 False
        info = claude_info("claude-3-7-sonnet-20250219")
        self.assertEqual(info["major"], 20250219)
        self.assertFalse(info["manual"])


class XaiTests(unittest.TestCase):
    # variant.test.ts 180-203 行
    def test_catalog_levels(self):
        got = run("openResponses", "grok-4.6", [{"type": "effort", "values": ["low", "medium", "high", "xhigh"]}])
        self.assertEqual(got, [(e, responses(e)) for e in ["low", "medium", "high", "xhigh"]])

    def test_none_level(self):
        got = run("openResponses", "grok-4.3", [{"type": "effort", "values": ["none", "low"]}])
        self.assertEqual(got, [("none", responses("none")), ("low", responses("low"))])

    def test_default_levels(self):
        got = run("openResponses", "grok-4.6", [{"type": "effort"}])
        self.assertEqual([v[0] for v in got], ["low", "medium", "high"])


class ChatTests(unittest.TestCase):
    # variant.test.ts 205 行起：直连 Chat Completions（openaiChat 部分）
    def test_effort_only(self):
        got = run("openaiChat", "deepseek-v4-flash", [
            {"type": "toggle"}, {"type": "effort", "values": ["low", "high", "max"]}])
        self.assertEqual(got, [(e, {"reasoningEffort": e}) for e in ["low", "high", "max"]])

    def test_toggle_only_is_empty(self):
        self.assertEqual(run("openaiChat", "kimi-k2.6", [{"type": "toggle"}]), [])


class GoogleTests(unittest.TestCase):
    def test_effort(self):
        got = run("gemini", "gemini-3.1-pro", [{"type": "effort", "values": ["low", "high"]}])
        self.assertEqual(got, [
            (e, {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": e}}) for e in ["low", "high"]])


class ModelsDevEndToEndTests(unittest.TestCase):
    # provider.test.ts 985-1047 行
    def test_sonnet_45_budget(self):
        got = run("anthropicMessages", "claude-sonnet-4-5", [{"type": "budget_tokens", "min": 1024}], 64_000)
        self.assertEqual(got, [
            ("high", {"thinking": {"type": "enabled", "budgetTokens": 16_000}}),
            ("max", {"thinking": {"type": "enabled", "budgetTokens": 31_999}}),
        ])

    def test_openai_effort_skips_default(self):
        supports = supports_from_options([{"type": "effort", "values": ["default", "low", "high"]}], True)
        self.assertEqual(run("openaiResponses", "effort", supports),
                         [("low", responses("low")), ("high", responses("high"))])

    def test_mistral_like_chat(self):
        got = run("openaiChat", "magistral-medium", [{"type": "effort", "values": ["low", "high"]}])
        self.assertEqual(got, [("low", {"reasoningEffort": "low"}), ("high", {"reasoningEffort": "high"})])


def model(options, reasoning=True, output=64_000, **extra):
    return {"id": "x", "reasoning": reasoning, "temperature": True,
            "limit": {"context": 200000, "output": output}, "reasoning_options": options, **extra}


CATALOG = {
    "lab": {
        "id": "lab",
        "npm": "@ai-sdk/openai-compatible",
        "models": {
            name: {**spec, "id": name}
            for name, spec in {
                "claude-opus-5-5": model([{"type": "effort", "values": ["low", "medium", "high", "xhigh", "max"]}]),
                "claude-haiku-5-5": model([{"type": "toggle"}]),
                "claude-sonnet-4-5": model([{"type": "toggle"}, {"type": "budget_tokens", "min": 1024}]),
                "claude-opus-4-5": model([
                    {"type": "toggle"}, {"type": "effort", "values": ["low", "medium", "high"]},
                    {"type": "budget_tokens", "min": 1024}]),
                "claude-fable-1": model([{"type": "toggle"}, {"type": "effort", "values": ["none", "low", "high"]}]),
                "gpt-6.2-sol": model([{"type": "effort", "values": ["low", "medium", "high", "xhigh", "max"]}]),
                "mystery-toggle": model([{"type": "toggle"}]),
                "gemini-3.6-flash": model([{"type": "effort", "values": ["minimal", "low", "medium", "high"]}]),
                "kimi-k3": model([{"type": "effort", "values": ["low", "high", "max"]}],
                                 interleaved={"field": "reasoning_content"}),
                "plain": model(None, reasoning=False),
                "bare-true": model(None, reasoning=True),
                "bare-unknown": {"id": "bare-unknown", "limit": {"context": 1000, "output": 100}},
            }.items()
        },
    },
    "deepseek": {"id": "deepseek", "npm": "@ai-sdk/openai-compatible", "models": {
        "deepseek-v4-flash": {"id": "deepseek-v4-flash", **model([{"type": "toggle"}, {"type": "effort", "values": ["low", "high", "max"]}])}}},
    "moonshotai": {"id": "moonshotai", "npm": "@ai-sdk/openai-compatible", "models": {
        "kimi-k2.6": {"id": "kimi-k2.6", **model([{"type": "toggle"}])},
        "kimi-k2-thinking": {"id": "kimi-k2-thinking", **model([{"type": "toggle"}])}}},
    "zhipuai": {"id": "zhipuai", "npm": "@ai-sdk/openai-compatible", "models": {
        "glm-4.6": {"id": "glm-4.6", **model([{"type": "toggle"}])},
        "glm-5.3": {"id": "glm-5.3", **model([{"type": "toggle"}])}}},
    "alibaba": {"id": "alibaba", "npm": "@ai-sdk/openai-compatible", "models": {
        "qwen3-max": {"id": "qwen3-max", **model([{"type": "toggle"}])}}},
    "resale": {"id": "resale", "npm": "@ai-sdk/openai-compatible", "models": {
        "ds-resold": {"id": "ds-resold", "canonical_model_id": "deepseek/deepseek-v4-flash",
                      **model([{"type": "toggle"}])}}},
}


class GenerateScenarioTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        cache = root / "api.json"
        cache.write_text(json.dumps(CATALOG), encoding="utf-8")
        self.service = MetadataService(cache, root / "api.meta.json")

    def tearDown(self):
        self.directory.cleanup()

    def gen(self, key, npm, hint=None, major=None, **extra):
        return generate(self.service, {"modelKey": key, "npm": npm, "providerHint": hint, **extra}, major)

    def test_opus_55_adaptive(self):
        got = self.gen("claude-opus-5-5", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["low", "medium", "high", "xhigh", "max"])
        self.assertTrue(all(s == {"thinking": ADAPTIVE, "effort": e} for e, s in got.items()))

    def test_haiku_55_toggle(self):
        got = self.gen("claude-haiku-5-5", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["none", "thinking"])
        self.assertEqual(got["none"], {"thinking": {"type": "disabled"}})
        self.assertEqual(got["thinking"], {"thinking": ADAPTIVE})

    def test_sonnet_45_toggle_budget(self):
        got = self.gen("claude-sonnet-4-5", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["none", "high", "max"])
        self.assertEqual(got["high"], {"thinking": {"type": "enabled", "budgetTokens": 16000}})
        self.assertEqual(got["max"], {"thinking": {"type": "enabled", "budgetTokens": 31999}})

    def test_opus_45_toggle_effort_budget(self):
        got = self.gen("claude-opus-4-5", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["none", "low", "medium", "high"])
        self.assertEqual(got["none"], {"thinking": {"type": "disabled"}})
        for effort in ("low", "medium", "high"):
            self.assertEqual(got[effort], {"thinking": {"type": "enabled", "budgetTokens": 16000}, "effort": effort})

    def test_fable_has_no_none(self):
        got = self.gen("claude-fable-1", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["low", "high"])

    def test_gpt_on_openai(self):
        got = self.gen("gpt-6.2-sol", "@ai-sdk/openai")["variants"]
        self.assertEqual(list(got), ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(got["low"], responses("low"))

    def test_deepseek_on_compatible(self):
        got = self.gen("deepseek-v4-flash", "@ai-sdk/openai-compatible")["variants"]
        self.assertEqual(list(got), ["none", "low", "high", "max"])
        self.assertEqual(got["none"], {"thinking": {"type": "disabled"}})
        self.assertEqual(got["max"], {"reasoningEffort": "max"})

    def test_toggle_only_compatible_is_empty(self):
        # 厂商未知：不生成 none 档，说明原因
        result = self.gen("mystery-toggle", "@ai-sdk/openai-compatible")
        self.assertEqual(result["variants"], {})
        self.assertIn("不知道该厂商的关闭写法", result["notes"][-2])

    def test_compatible_toggle_by_vendor(self):
        moon = self.gen("kimi-k2.6", "@ai-sdk/openai-compatible")["variants"]
        self.assertEqual(moon, {"none": {"thinking": {"type": "disabled"}}, "thinking": {"thinking": {"type": "enabled"}}})
        self.assertEqual(self.gen("kimi-k2-thinking", "@ai-sdk/openai-compatible")["variants"], {})
        glm = self.gen("glm-4.6", "@ai-sdk/openai-compatible")["variants"]
        self.assertEqual(glm["none"], {"thinking": {"type": "disabled"}})
        self.assertEqual(glm["thinking"], {"thinking": {"type": "enabled", "clear_thinking": False}})
        self.assertEqual(self.gen("glm-5.3", "@ai-sdk/openai-compatible")["variants"], {})
        qwen = self.gen("qwen3-max", "@ai-sdk/openai-compatible")["variants"]
        self.assertEqual(qwen, {"none": {"enable_thinking": False}, "thinking": {"enable_thinking": True}})

    def test_compatible_toggle_via_canonical_provider(self):
        got = self.gen("ds-resold", "@ai-sdk/openai-compatible")["variants"]
        # 转售条目经 canonical_model_id 匹配到 deepseek 原厂条目，沿用原厂的档位与厂商写法
        self.assertEqual(list(got), ["none", "low", "high", "max"])
        self.assertEqual(got["none"], {"thinking": {"type": "disabled"}})

    def test_toggle_unchanged_on_other_protocols(self):
        # 回归：anthropic / gemini 的 toggle 不受厂商逻辑影响
        got = self.gen("claude-haiku-5-5", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(list(got), ["none", "thinking"])
        gem = self.gen("qwen3-max", "@ai-sdk/google")["variants"]
        self.assertEqual(gem["none"], {"thinkingConfig": {"includeThoughts": False, "thinkingBudget": 0}})

    def test_gemini_on_google(self):
        got = self.gen("gemini-3.6-flash", "@ai-sdk/google")["variants"]
        self.assertEqual(list(got), ["minimal", "low", "medium", "high"])
        self.assertEqual(got["minimal"], {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "minimal"}})

    def test_non_claude_on_anthropic(self):
        got = self.gen("kimi-k3", "@ai-sdk/anthropic")["variants"]
        self.assertEqual(got, {e: {"thinking": ADAPTIVE, "effort": e} for e in ["low", "high", "max"]})

    def test_vendor_hosts_unsupported(self):
        for hint in ("deepseek", "nvidia"):
            result = self.gen("deepseek-v4-flash", "@ai-sdk/openai-compatible", hint=hint)
            self.assertEqual(result["status"], "unsupported_npm", hint)
            self.assertIsNone(result["variants"])
            self.assertIn(hint, result["notes"][-1])
        # 同一 key 下 npm 不在映射里则不受影响
        self.assertEqual(self.gen("claude-opus-5-5", "@ai-sdk/google", hint="deepseek")["status"], "ok")

    def test_reasoning_flags(self):
        self.assertEqual(self.gen("plain", "@ai-sdk/openai")["variants"], {})
        true_only = self.gen("bare-true", "@ai-sdk/openai")
        self.assertEqual(true_only["variants"], {})
        self.assertTrue(true_only["notes"])
        unknown = self.gen("bare-unknown", "@ai-sdk/openai")
        self.assertIsNone(unknown["variants"])
        self.assertTrue(unknown["notes"])

    def test_limit_output_override(self):
        # limitOutput=2000 -> budgets 上限 1999，high = floor(2000/2)=1000 向上取 min=1024
        got = self.gen("claude-sonnet-4-5", "@ai-sdk/anthropic", limitOutput=2000)["variants"]
        self.assertEqual(got["max"], {"thinking": {"type": "enabled", "budgetTokens": 1999}})
        self.assertEqual(got["high"], {"thinking": {"type": "enabled", "budgetTokens": 1024}})

    def test_runtime_major_two_drops_temperature_and_bool_interleaved(self):
        self.assertIs(self.gen("kimi-k3", "@ai-sdk/openai-compatible", major=1)["temperature"], True)
        two = self.gen("kimi-k3", "@ai-sdk/openai-compatible", major=2)
        self.assertIsNone(two["temperature"])
        self.assertEqual(two["interleaved"], "reasoning_content")
        self.assertEqual(self.gen("kimi-k3", "@ai-sdk/openai-compatible")["temperature"], True)


if __name__ == "__main__":
    unittest.main()

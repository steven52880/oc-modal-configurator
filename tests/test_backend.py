import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.bridge import Bridge
from backend.ccswitch_service import CcSwitchService
from backend.errors import ServiceError
from backend.config_service import ConfigService, document_from_raw, to_raw
from backend.fields import CACHE_TTL_PATTERN, DROPPED_META_KEYS, is_duration_words, model_prefix
from backend.metadata_service import MetadataService
from backend.param_templates import generate
from backend.paths import PROJECT_ROOT, catalog_cache_path
from backend.provider_probe import models_url, parse_models_payload
from backend.secrets import describe_api_key, resolve_secret
from backend.settings_store import SettingsStore


ROOT = PROJECT_ROOT
SAMPLE = ROOT / "api.json"
USER_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"


def redact(value):
    if isinstance(value, dict):
        return {
            key: ("<redacted>" if str(key).lower() in {"apikey", "api_key"} else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class ConfigTests(unittest.TestCase):
    def test_round_trip_preserves_unknown_fields_and_interleaved_shape(self):
        raw = {
            "plugin": ["package"],
            "$schema": None,
            "provider": {
                "demo": {
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {
                        "baseURL": "https://example.test/v1",
                        "apiKey": "{env:DEMO_KEY}",
                        "setCacheKey": False,
                        "timeout": False,
                        "headers": {"X-Test": "1"},
                        "custom": {"keep": True},
                    },
                    "models": {
                        "demo-model": {
                            "name": "Demo",
                            "interleaved": {"field": "reasoning_content"},
                            "limit": {"context": 128000, "output": 4096, "input": 1000},
                            "modalities": {"input": ["text", "image"], "output": ["text"]},
                            "variants": {"low": {"reasoningEffort": "low"}, "high": {}},
                            "attachment": False,
                            "tool_call": True,
                            "cost": {"input": 1, "output": 2, "tiers": [{"input": 3}]},
                            "family": "demo",
                            "unknownFlag": True,
                        }
                    },
                }
            },
        }
        document = document_from_raw(raw, Path("demo.json"), True, 1)
        self.assertEqual(document["providers"][0]["models"][0]["interleaved"], "reasoning_content")
        self.assertEqual(to_raw(document), raw)

    def test_save_writes_backup_and_detects_external_change(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.json"
            service = ConfigService(path)
            document = service.load()
            document["providers"] = [
                {
                    "key": "local",
                    "name": "Local",
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": "https://example.test/v1", "apiKey": "secret", "setCacheKey": True},
                    "optionsExtra": {},
                    "extra": {},
                    "models": [],
                }
            ]
            saved = service.save(document)
            self.assertIsNone(saved["backupPath"])
            self.assertTrue(path.is_file())
            document["mtimeNs"] = saved["mtimeNs"]
            backed_up = service.save(document)
            self.assertTrue(Path(backed_up["backupPath"]).is_file())
            document["mtimeNs"] = backed_up["mtimeNs"]
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            with self.assertRaises(Exception) as caught:
                service.save(document)
            self.assertEqual(caught.exception.code, "conflict")
            forced = service.save(document, force=True)
            self.assertTrue(forced["backupPath"].endswith(".bak"))

    def test_non_schema_meta_keys_are_dropped(self):
        raw = {
            "provider": {
                "p": {
                    "models": {
                        "m": {
                            "family": "fam",
                            "release_date": "2025-01-01",
                            "status": "beta",
                            "last_updated": "2025-02-01",
                            "knowledge": "2024-10",
                            "open_weights": False,
                            "canonical_model_id": "x/y",
                            "description": "desc",
                        }
                    }
                }
            }
        }
        document = document_from_raw(raw, Path("demo.json"), True, 1)
        model = document["providers"][0]["models"][0]
        self.assertEqual(model["extra"], {})
        self.assertEqual(
            to_raw(document)["provider"]["p"]["models"]["m"],
            {"family": "fam", "release_date": "2025-01-01", "status": "beta"},
        )

    def test_model_provider_npm_round_trip_and_empty_omitted(self):
        raw = {"provider": {"p": {"models": {"m": {"provider": {"npm": "@ai-sdk/anthropic"}}}}}}
        document = document_from_raw(raw, Path("demo.json"), True, 1)
        model = document["providers"][0]["models"][0]
        self.assertEqual(model["provider"]["npm"], "@ai-sdk/anthropic")
        self.assertEqual(to_raw(document), raw)
        model["provider"]["npm"] = ""
        self.assertEqual(to_raw(document)["provider"]["p"]["models"]["m"], {})

    def test_duplicate_provider_key_is_rejected(self):
        document = document_from_raw({}, Path("new.json"), False, None)
        document["providers"] = [
            {"key": "same", "name": None, "npm": None, "options": {}, "optionsExtra": {}, "extra": {}, "models": []},
            {"key": "same", "name": None, "npm": None, "options": {}, "optionsExtra": {}, "extra": {}, "models": []},
        ]
        with self.assertRaises(Exception) as caught:
            to_raw(document)
        self.assertEqual(caught.exception.code, "validation_error")

    def test_user_config_round_trip_when_present(self):
        if not USER_CONFIG.is_file():
            self.skipTest("no user opencode.json")
        raw = json.loads(USER_CONFIG.read_text(encoding="utf-8-sig"))
        document = document_from_raw(raw, USER_CONFIG, True, 1)
        produced = to_raw(document)
        expected = json.loads(json.dumps(raw))
        for provider in (expected.get("provider") or {}).values():
            for model in (provider.get("models") or {}).values():
                for key in DROPPED_META_KEYS:
                    model.pop(key, None)
        self.assertEqual(redact(produced), redact(expected))
        self.assertEqual(
            produced["provider"][next(iter(raw["provider"]))]["options"]["apiKey"],
            raw["provider"][next(iter(raw["provider"]))]["options"]["apiKey"],
        )


class SettingsTests(unittest.TestCase):
    def test_single_file_merge_and_quarantine(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            store = SettingsStore(path)
            saved = store.update({"splitRatio": 0.55, "window": {"width": 1600, "height": 1000}})
            self.assertEqual(saved["splitRatio"], 0.55)
            self.assertEqual(saved["window"]["width"], 1600)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 1)
            path.write_text("{", encoding="utf-8")
            restored = store.load()
            self.assertEqual(restored["splitRatio"], 0.4)
            self.assertTrue(any(item.name.startswith("settings.json.bad") for item in path.parent.iterdir()))

    def test_minimized_window_position_is_discarded(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(Path(directory) / "settings.json")
            saved = store.update({"window": {"width": 1298, "height": 818, "x": -21332, "y": -21332}})
            self.assertIsNone(saved["window"]["x"])
            self.assertIsNone(saved["window"]["y"])
            self.assertEqual(saved["window"]["width"], 1298)
            kept = store.update({"window": {"x": -1200, "y": 40}})
            self.assertEqual((kept["window"]["x"], kept["window"]["y"]), (-1200, 40))

    def test_runtime_cache_is_outside_the_repository(self):
        previous = os.environ.pop("OC_APP_CONFIG_DIR", None)
        try:
            cache = catalog_cache_path().resolve()
            self.assertNotEqual(cache, (ROOT / "api.json").resolve())
            self.assertNotIn(str(ROOT.resolve()), str(cache))
        finally:
            if previous is not None:
                os.environ["OC_APP_CONFIG_DIR"] = previous


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.cache = root / "api.json"
        self.meta = root / "api.meta.json"
        self.cache.write_text(json.dumps(MINI_CATALOG), encoding="utf-8")
        self.service = MetadataService(self.cache, self.meta)

    def tearDown(self):
        self.directory.cleanup()

    def test_provider_hint_wins_when_that_catalog_record_is_useful(self):
        found = self.service.match("gpt-6-astra", "azure")
        self.assertEqual(found["matchKind"], "provider")
        self.assertEqual(found["matchedProviderId"], "azure")

    def test_official_exact_record_beats_a_thinner_copy(self):
        found = self.service.match("gpt-6-astra")
        self.assertEqual(found["matchedProviderId"], "openai")
        self.assertEqual(found["matchKind"], "exact")
        self.assertEqual(found["variants"], {"low": {}, "high": {}})
        self.assertEqual(found["limit"]["context"], 100)

    def test_alias_follows_canonical_official_record(self):
        found = self.service.match("deepseek-flash", "mammotion")
        self.assertEqual(found["matchKind"], "canonical")
        self.assertEqual(found["matchedProviderId"], "deepseek")
        self.assertEqual(found["matchedModelId"], "deepseek-v4-flash")
        self.assertEqual(found["limit"]["context"], 1048576)

    def test_missing_model_and_empty_catalog_search(self):
        self.assertFalse(self.service.match("missing-model")["found"])
        empty = MetadataService(Path(self.directory.name) / "absent.json", self.meta)
        status = empty.status()
        self.assertEqual(status["origin"], "empty")
        self.assertFalse(status["available"])
        self.assertEqual(self.service.status()["sources"][0]["id"], "models.dev")
        listed = self.service.search(query="flash")
        self.assertEqual(listed["groups"][0]["prefix"], "deepseek")

    def test_reload_local_picks_up_a_file_placed_after_startup(self):
        cache = Path(self.directory.name) / "placed.json"
        meta = Path(self.directory.name) / "placed.meta.json"
        service = MetadataService(cache, meta)
        self.assertEqual(service.status()["origin"], "empty")
        cache.write_text(json.dumps(MINI_CATALOG), encoding="utf-8")
        reloaded = service.reload_local()
        self.assertTrue(reloaded["available"])
        self.assertGreater(reloaded["modelCount"], 0)
        self.assertTrue(service.match("gpt-6-astra")["found"])

    def test_sample_catalog_is_readable_but_not_the_default_cache(self):
        if not SAMPLE.is_file():
            self.skipTest("development sample is absent")
        before = SAMPLE.stat().st_mtime_ns
        sample = MetadataService(SAMPLE, Path(self.directory.name) / "sample.meta.json")
        found = sample.match("gpt-6-astra", "mammotion-openai")
        self.assertTrue(found["found"])
        self.assertEqual(found["matchedProviderId"], "openai")
        self.assertIsInstance(found["limit"]["context"], int)
        alias = sample.match("deepseek-flash")
        self.assertTrue(alias["found"])
        self.assertIsInstance(alias["limit"]["context"], int)
        self.assertEqual(SAMPLE.stat().st_mtime_ns, before)
        self.assertFalse((ROOT / "api.meta.json").exists())


class ProbeAndSecretTests(unittest.TestCase):
    def test_models_url_and_payload(self):
        self.assertEqual(models_url("https://example.test/v1/"), "https://example.test/v1/models")
        self.assertEqual(models_url("https://example.test/v1/models"), "https://example.test/v1/models")
        parsed = parse_models_payload({"data": [{"id": "gpt-6-astra", "owned_by": "openai"}, "kimi-k2"]})
        self.assertEqual([item["id"] for item in parsed], ["gpt-6-astra", "kimi-k2"])
        self.assertEqual(model_prefix("openai/gpt-6-astra"), "gpt")
        self.assertEqual(model_prefix("~deepseek/deepseek-flash-latest"), "deepseek")

    def test_secret_preview_does_not_return_the_value(self):
        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "key.txt"
            key_file.write_text("super-secret\n", encoding="utf-8")
            described = describe_api_key("{file:%s}" % key_file)
            self.assertEqual(described["kind"], "file")
            self.assertNotIn("super-secret", json.dumps(described))
            self.assertEqual(resolve_secret("{file:%s}" % key_file), "super-secret")
        os.environ["OC_TEST_TOKEN"] = "env-secret"
        try:
            self.assertEqual(resolve_secret("{env:OC_TEST_TOKEN}"), "env-secret")
            self.assertNotIn("env-secret", json.dumps(describe_api_key("{env:OC_TEST_TOKEN}")))
        finally:
            del os.environ["OC_TEST_TOKEN"]


class BridgeTests(unittest.TestCase):
    def test_load_save_uses_isolated_settings_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bridge = Bridge(
                ConfigService(root / "opencode.json"),
                MetadataService(root / "cache.json", root / "cache.meta.json"),
                SettingsStore(root / "settings.json"),
            )
            loaded = bridge.load_config(str(root / "opencode.json"))
            self.assertTrue(loaded["ok"])
            document = loaded["data"]
            document["preserved"] = {"plugin": ["keep"]}
            document["providers"] = [
                {
                    "key": "local",
                    "name": "Local",
                    "npm": "@ai-sdk/openai",
                    "options": {"baseURL": "https://example.test/v1", "apiKey": "{env:DEMO_KEY}", "setCacheKey": True},
                    "optionsExtra": {},
                    "extra": {},
                    "models": [{"key": "gpt-6-astra", "name": "Astra", "extra": {}, "meta": {}, "options": {}, "variants": {}}],
                }
            ]
            saved = bridge.save_config(document)
            self.assertTrue(saved["ok"], saved)
            self.assertEqual(json.loads((root / "settings.json").read_text(encoding="utf-8"))["lastConfigPath"], str(root / "opencode.json"))
            again = bridge.load_config(str(root / "opencode.json"))
            self.assertEqual(again["data"]["preserved"]["plugin"], ["keep"])
            self.assertEqual(again["data"]["providers"][0]["models"][0]["key"], "gpt-6-astra")


CCSWITCH_DDL = """
CREATE TABLE providers (id TEXT NOT NULL, app_type TEXT NOT NULL, name TEXT NOT NULL, settings_config TEXT NOT NULL, website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, icon TEXT, icon_color TEXT, meta TEXT NOT NULL DEFAULT '{}', is_current BOOLEAN NOT NULL DEFAULT 0, in_failover_queue BOOLEAN NOT NULL DEFAULT 0, cost_multiplier TEXT NOT NULL DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT, PRIMARY KEY (id, app_type));
CREATE TABLE provider_endpoints (id INTEGER PRIMARY KEY AUTOINCREMENT, provider_id TEXT NOT NULL, app_type TEXT NOT NULL, url TEXT NOT NULL, added_at INTEGER, FOREIGN KEY (provider_id, app_type) REFERENCES providers(id, app_type) ON DELETE CASCADE);
PRAGMA user_version = 24;
"""

ALPHA = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "Alpha",
    "options": {"baseURL": "https://a.test/v1", "apiKey": "{env:ALPHA_KEY}"},
    "models": {"m1": {"name": "M1"}},
}
DBONLY = {"npm": "@ai-sdk/openai-compatible", "name": "DB Only", "options": {"baseURL": "https://d.test/v1"}, "models": {}}


class CcSwitchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.db = root / "cc-switch.db"
        self.live = root / "opencode.json"
        self.running = False
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.executescript(CCSWITCH_DDL)
            rows = [
                ("alpha", "opencode", "Alpha", json.dumps(ALPHA), None, 1000, 1, '{"liveConfigManaged":true}', "star", "2.5"),
                ("omo", "opencode", "OMO", json.dumps({"agents": {}}), "omo", 1001, 0, "{}", None, "1.0"),
                ("v2", "opencode", "V2", json.dumps({"package": "x", "settings": {}}), None, 1002, 2, "{}", None, "1.0"),
                ("dbonly", "opencode", "DB Only", json.dumps(DBONLY), None, 1003, 3, '{"liveConfigManaged":false}', None, "1.0"),
                ("alpha", "claude", "Claude Alpha", json.dumps({"env": {}}), None, 1004, 0, "{}", None, "1.0"),
            ]
            conn.executemany(
                "INSERT INTO providers (id, app_type, name, settings_config, category, created_at, sort_index, meta, icon, cost_multiplier) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.execute("INSERT INTO provider_endpoints (provider_id, app_type, url) VALUES ('alpha', 'opencode', 'https://a.test')")
            conn.commit()
        self.live.write_text(
            json.dumps({"$schema": "https://opencode.ai/config.json", "plugin": ["keep"], "provider": {"alpha": ALPHA}}),
            encoding="utf-8",
        )
        self.service = CcSwitchService(self.db, self.live, lambda: self.running)

    def tearDown(self):
        self.directory.cleanup()

    def query(self, sql, params=()):
        with closing(sqlite3.connect(str(self.db))) as conn:
            return conn.execute(sql, params).fetchall()

    def live_data(self):
        return json.loads(self.live.read_text(encoding="utf-8"))

    def provider(self, document, key):
        return next(item for item in document["providers"] if item["key"] == key)

    def set_version(self, version):
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.execute(f"PRAGMA user_version = {int(version)}")

    def test_load_lists_editable_and_locks_others(self):
        document = self.service.load()
        self.assertEqual(document["source"], "ccswitch")
        self.assertEqual(document["schemaVersion"], 24)
        self.assertEqual(document["verifiedSchema"], 24)
        self.assertFalse(document["schemaUnverified"])
        self.assertEqual([item["key"] for item in document["providers"]], ["alpha", "dbonly"])
        locked = {item["key"]: item["reason"] for item in document["lockedProviders"]}
        self.assertEqual(set(locked), {"omo", "v2"})
        self.assertIn("OMO", locked["omo"])
        self.assertIn("V2", locked["v2"])
        self.assertEqual(document["driftedProviders"], [])
        self.assertEqual(document["livePath"], str(self.live))

    def test_unsupported_schema_version_blocks_load_and_save(self):
        self.set_version(18)
        # Skipping only applies to versions newer than the verified range.
        for accepted in (None, 99):
            with self.assertRaises(ServiceError) as caught:
                self.service.load(accepted_schema=accepted)
            self.assertEqual(caught.exception.code, "ccswitch_unsupported")
            self.assertIn("v19–v24", caught.exception.message)
            with self.assertRaises(ServiceError) as caught:
                self.service.save(
                    {"source": "ccswitch", "providers": [], "mtimeNs": "x"}, force=True, accepted_schema=accepted
                )
            self.assertEqual(caught.exception.code, "ccswitch_unsupported")
        self.assertEqual(len(self.query("SELECT id FROM providers WHERE app_type='opencode'")), 4)

    def test_newer_schema_version_requires_explicit_skip(self):
        self.set_version(25)
        live_before = self.live.read_bytes()
        for accepted in (None, 24):
            with self.assertRaises(ServiceError) as caught:
                self.service.load(accepted_schema=accepted)
            self.assertEqual(caught.exception.code, "ccswitch_newer")
            self.assertIn("v25", caught.exception.message)
            with self.assertRaises(ServiceError) as caught:
                self.service.save(
                    {"source": "ccswitch", "providers": [], "mtimeNs": "x"}, force=True, accepted_schema=accepted
                )
            self.assertEqual(caught.exception.code, "ccswitch_newer")
        self.assertEqual(len(self.query("SELECT id FROM providers WHERE app_type='opencode'")), 4)
        self.assertEqual(self.live.read_bytes(), live_before)
        self.assertFalse(self.db.with_name(self.db.name + ".oc-modal.bak").exists())
        document = self.service.load(accepted_schema=25)
        self.assertEqual(document["schemaVersion"], 25)
        self.assertEqual(document["verifiedSchema"], 24)
        self.assertTrue(document["schemaUnverified"])
        self.provider(document, "alpha")["name"] = "Alpha Skipped"
        self.service.save(document, accepted_schema=25)
        self.assertEqual(
            self.query("SELECT name FROM providers WHERE id='alpha' AND app_type='opencode'"), [("Alpha Skipped",)]
        )
        self.assertEqual(self.live_data()["provider"]["alpha"]["name"], "Alpha Skipped")

    def test_skipped_version_check_still_requires_provider_columns(self):
        db = Path(self.directory.name) / "no-meta.db"
        with closing(sqlite3.connect(str(db))) as conn:
            conn.executescript(
                "CREATE TABLE providers (id TEXT NOT NULL, app_type TEXT NOT NULL, name TEXT NOT NULL, "
                "settings_config TEXT NOT NULL, category TEXT, created_at INTEGER, sort_index INTEGER, "
                "PRIMARY KEY (id, app_type));\nPRAGMA user_version = 25;"
            )
        service = CcSwitchService(db, self.live, lambda: False)
        with self.assertRaises(ServiceError) as caught:
            service.load(accepted_schema=25)
        self.assertEqual(caught.exception.code, "ccswitch_unsupported")
        self.assertIn("meta", caught.exception.message)
        with self.assertRaises(ServiceError) as caught:
            service.save({"source": "ccswitch", "providers": [], "mtimeNs": "x"}, force=True, accepted_schema=25)
        self.assertEqual(caught.exception.code, "ccswitch_unsupported")

    def test_update_preserves_columns_and_writes_live(self):
        document = self.service.load()
        alpha = self.provider(document, "alpha")
        alpha["name"] = "Alpha Renamed"
        alpha["options"]["baseURL"] = "https://a2.test/v1"
        saved = self.service.save(document)
        row = self.query(
            "SELECT name, settings_config, meta, icon, cost_multiplier, sort_index FROM providers WHERE id='alpha' AND app_type='opencode'"
        )[0]
        self.assertEqual(row[0], "Alpha Renamed")
        self.assertEqual(json.loads(row[1])["options"]["baseURL"], "https://a2.test/v1")
        self.assertEqual(row[2:], ('{"liveConfigManaged":true}', "star", "2.5", 1))
        self.assertEqual(self.query("SELECT name FROM providers WHERE app_type='claude'"), [("Claude Alpha",)])
        live = self.live_data()
        self.assertEqual(live["plugin"], ["keep"])
        self.assertEqual(live["$schema"], "https://opencode.ai/config.json")
        self.assertEqual(live["provider"]["alpha"]["options"]["baseURL"], "https://a2.test/v1")
        self.assertNotIn("dbonly", live["provider"])
        self.assertTrue(Path(saved["backupPath"]).is_file())
        self.assertTrue(saved["backupPath"].endswith(".oc-modal.bak"))
        self.assertTrue(Path(saved["liveBackupPath"]).is_file())
        self.assertEqual(saved["mtimeNs"], self.service.load()["mtimeNs"])

    def test_insert_assigns_order_and_managed_meta(self):
        document = self.service.load()
        document["providers"].append(
            {"key": "beta", "name": "Beta", "npm": "@ai-sdk/openai", "options": {"baseURL": "https://b.test/v1"},
             "optionsExtra": {}, "extra": {}, "models": []}
        )
        self.service.save(document)
        row = self.query(
            "SELECT name, category, sort_index, meta, created_at, cost_multiplier FROM providers WHERE id='beta' AND app_type='opencode'"
        )[0]
        self.assertEqual(row[:4], ("Beta", None, 4, '{"liveConfigManaged":true}'))
        self.assertGreater(row[4], 0)
        self.assertEqual(row[5], "1.0")
        self.assertIn("beta", self.live_data()["provider"])

    def test_delete_cascades_and_removes_from_live(self):
        document = self.service.load()
        document["providers"] = [item for item in document["providers"] if item["key"] != "alpha"]
        self.service.save(document)
        self.assertEqual(self.query("SELECT id FROM providers WHERE id='alpha' AND app_type='opencode'"), [])
        self.assertEqual(self.query("SELECT id FROM provider_endpoints"), [])
        self.assertEqual(len(self.query("SELECT id FROM providers WHERE id='alpha' AND app_type='claude'")), 1)
        self.assertEqual(len(self.query("SELECT id FROM providers WHERE id IN ('omo','v2')")), 2)
        self.assertNotIn("alpha", self.live_data()["provider"])

    def test_db_only_row_is_not_written_to_live(self):
        document = self.service.load()
        self.provider(document, "dbonly")["options"]["baseURL"] = "https://d2.test/v1"
        self.service.save(document)
        stored = json.loads(self.query("SELECT settings_config FROM providers WHERE id='dbonly'")[0][0])
        self.assertEqual(stored["options"]["baseURL"], "https://d2.test/v1")
        self.assertNotIn("dbonly", self.live_data()["provider"])

    def test_locked_key_collision_is_rejected(self):
        document = self.service.load()
        document["providers"].append(
            {"key": "omo", "name": None, "npm": None, "options": {}, "optionsExtra": {}, "extra": {}, "models": []}
        )
        with self.assertRaises(ServiceError) as caught:
            self.service.save(document)
        self.assertEqual(caught.exception.code, "validation_error")
        self.assertEqual(json.loads(self.query("SELECT settings_config FROM providers WHERE id='omo'")[0][0]), {"agents": {}})

    def test_conflict_after_external_change_and_force(self):
        document = self.service.load()
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.execute("UPDATE providers SET name='Changed' WHERE id='dbonly' AND app_type='opencode'")
            conn.commit()
        with self.assertRaises(ServiceError) as caught:
            self.service.save(document)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(self.query("SELECT name FROM providers WHERE id='dbonly'"), [("Changed",)])
        self.service.save(document, force=True)
        self.assertEqual(self.query("SELECT name FROM providers WHERE id='dbonly'"), [("DB Only",)])

    def test_running_cc_switch_blocks_save(self):
        document = self.service.load()
        self.provider(document, "alpha")["name"] = "Nope"
        before = self.db.read_bytes()
        live_before = self.live.read_bytes()
        self.running = True
        with self.assertRaises(ServiceError) as caught:
            self.service.save(document)
        self.assertEqual(caught.exception.code, "ccswitch_running")
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.live.read_bytes(), live_before)
        self.assertFalse(self.db.with_name(self.db.name + ".oc-modal.bak").exists())

    def test_drift_prefers_live_content(self):
        changed = dict(ALPHA, options={"baseURL": "https://live.test/v1"})
        self.live.write_text(json.dumps({"provider": {"alpha": changed}}), encoding="utf-8")
        document = self.service.load()
        self.assertEqual(document["driftedProviders"], ["alpha"])
        self.assertEqual(self.provider(document, "alpha")["options"]["baseURL"], "https://live.test/v1")

    def test_live_v2_provider_locks_row_and_jsonc_blocks_save(self):
        self.live.write_text(json.dumps({"providers": {"alpha": {}}, "provider": {}}), encoding="utf-8")
        document = self.service.load()
        self.assertIn("alpha", [item["key"] for item in document["lockedProviders"]])
        jsonc = Path(self.directory.name) / "opencode.jsonc"
        jsonc.write_text("{ // comment\n}", encoding="utf-8")
        service = CcSwitchService(self.db, jsonc, lambda: False)
        loaded = service.load()
        self.assertTrue(loaded["notices"])
        with self.assertRaises(ServiceError) as caught:
            service.save(loaded)
        self.assertEqual(caught.exception.code, "ccswitch_live_unsupported")

    def test_missing_db(self):
        service = CcSwitchService(Path(self.directory.name) / "absent.db", self.live, lambda: False)
        with self.assertRaises(ServiceError) as caught:
            service.load()
        self.assertEqual(caught.exception.code, "ccswitch_missing")

    def test_bridge_routes_ccswitch_documents(self):
        root = Path(self.directory.name)
        bridge = Bridge(
            ConfigService(root / "plain.json"),
            MetadataService(root / "cache.json", root / "cache.meta.json"),
            SettingsStore(root / "settings.json"),
            self.service,
        )
        loaded = bridge.load_ccswitch()
        self.assertTrue(loaded["ok"], loaded)
        saved = bridge.save_config(loaded["data"])
        self.assertTrue(saved["ok"], saved)
        self.assertFalse((root / "plain.json").exists())
        self.assertEqual(bridge.get_app_info()["data"]["ccswitchDbPath"], str(self.db))
        self.assertEqual(bridge.load_config(str(root / "plain.json"))["data"]["source"], "opencode")

    def test_bridge_skip_version_check_is_remembered_per_version(self):
        root = Path(self.directory.name)
        bridge = Bridge(
            ConfigService(root / "plain.json"),
            MetadataService(root / "cache.json", root / "cache.meta.json"),
            SettingsStore(root / "settings.json"),
            self.service,
        )
        refused = bridge.accept_ccswitch_schema()
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"]["code"], "invalid_request")
        self.set_version(25)
        blocked = bridge.load_ccswitch()
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "ccswitch_newer")
        accepted = bridge.accept_ccswitch_schema()
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(accepted["data"]["ccswitchAcceptedSchema"], 25)
        self.assertEqual(bridge.get_settings()["data"]["ccswitchAcceptedSchema"], 25)
        loaded = bridge.load_ccswitch()
        self.assertTrue(loaded["ok"], loaded)
        self.assertTrue(loaded["data"]["schemaUnverified"])
        saved = bridge.save_config(loaded["data"])
        self.assertTrue(saved["ok"], saved)
        self.set_version(26)
        again = bridge.load_ccswitch()
        self.assertFalse(again["ok"])
        self.assertEqual(again["error"]["code"], "ccswitch_newer")

    def test_settings_config_source(self):
        store = SettingsStore(Path(self.directory.name) / "settings.json")
        self.assertEqual(store.load()["configSource"], "opencode")
        self.assertEqual(store.update({"configSource": "ccswitch"})["configSource"], "ccswitch")
        self.assertEqual(store.load()["configSource"], "ccswitch")
        self.assertEqual(store.update({"configSource": "bogus"})["configSource"], "ccswitch")
        (Path(self.directory.name) / "settings.json").write_text(json.dumps({"configSource": "bogus"}), encoding="utf-8")
        self.assertEqual(store.load()["configSource"], "opencode")

    def test_settings_accepted_schema(self):
        path = Path(self.directory.name) / "settings.json"
        store = SettingsStore(path)
        self.assertIsNone(store.load()["ccswitchAcceptedSchema"])
        self.assertEqual(store.update({"ccswitchAcceptedSchema": 25})["ccswitchAcceptedSchema"], 25)
        self.assertEqual(store.load()["ccswitchAcceptedSchema"], 25)
        for bogus in ("x", True, -1, 0):
            self.assertEqual(store.update({"ccswitchAcceptedSchema": bogus})["ccswitchAcceptedSchema"], 25)
        self.assertEqual(store.update({"configSource": "ccswitch"})["ccswitchAcceptedSchema"], 25)
        self.assertIsNone(store.update({"ccswitchAcceptedSchema": None})["ccswitchAcceptedSchema"])
        self.assertIsNone(store.load()["ccswitchAcceptedSchema"])
        path.write_text(json.dumps({"ccswitchAcceptedSchema": True}), encoding="utf-8")
        self.assertIsNone(store.load()["ccswitchAcceptedSchema"])


MINI_CATALOG = {
    "openai": {
        "id": "openai",
        "npm": "@ai-sdk/openai",
        "name": "OpenAI",
        "models": {
            "gpt-6-astra": {
                "id": "gpt-6-astra",
                "name": "GPT 6 Astra",
                "canonical_model_id": "openai/gpt-6-astra",
                "attachment": True,
                "reasoning": True,
                "tool_call": True,
                "temperature": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 100, "output": 50, "input": 80},
                "cost": {"input": 2, "output": 10},
                "reasoning_options": [{"type": "effort", "values": ["high", "low"]}],
                "family": "gpt",
            }
        },
    },
    "azure": {
        "id": "azure",
        "npm": "@ai-sdk/azure",
        "name": "Azure",
        "models": {
            "gpt-6-astra": {
                "id": "gpt-6-astra",
                "name": "azure copy",
                "canonical_model_id": "openai/gpt-6-astra",
                "limit": {"context": 1, "output": 1},
            },
            "deepseek-flash": {
                "name": "alias",
                "canonical_model_id": "deepseek/deepseek-v4-flash",
            },
        },
    },
    "deepseek": {
        "id": "deepseek",
        "npm": "@ai-sdk/openai-compatible",
        "name": "DeepSeek",
        "models": {
            "deepseek-v4-flash": {
                "name": "DeepSeek Flash",
                "canonical_model_id": "deepseek/deepseek-v4-flash",
                "limit": {"context": 1048576, "output": 8192},
                "modalities": {"input": ["text"], "output": ["text"]},
                "reasoning_options": [{"type": "effort", "values": ["none", "high"]}],
            }
        },
    },
}


PARAM_CATALOG = {
    "anthropic": {
        "id": "anthropic",
        "npm": "@ai-sdk/anthropic",
        "models": {
            "claude-opus-5-5": {
                "id": "claude-opus-5-5",
                "reasoning": True,
                "temperature": False,
                "limit": {"context": 200000, "output": 64000},
                "reasoning_options": [{"type": "effort", "values": ["low", "medium", "high", "xhigh", "max"]}],
            }
        },
    },
    "openai": {
        "id": "openai",
        "npm": "@ai-sdk/openai",
        "models": {
            "gpt-5.6-sol": {
                "id": "gpt-5.6-sol",
                "reasoning": True,
                "temperature": False,
                "limit": {"context": 400000, "output": 128000},
                "reasoning_options": [
                    {"type": "effort", "values": ["none", "low", "medium", "high", "xhigh", "max"]}
                ],
            },
            "gpt-plain": {
                "id": "gpt-plain",
                "reasoning": False,
                "temperature": True,
                "limit": {"context": 128000, "output": 16000},
            },
        },
    },
    "moonshotai": {
        "id": "moonshotai",
        "npm": "@ai-sdk/openai-compatible",
        "models": {
            "kimi-k3": {
                "id": "kimi-k3",
                "reasoning": True,
                "temperature": False,
                "interleaved": {"field": "reasoning_content"},
                "limit": {"context": 262144, "output": 32768},
                "reasoning_options": [{"type": "effort", "values": ["low", "high", "max"]}],
            }
        },
    },
    "google": {
        "id": "google",
        "npm": "@ai-sdk/google",
        "models": {
            "gemini-3.8-flash": {
                "id": "gemini-3.8-flash",
                "reasoning": True,
                "temperature": True,
                "limit": {"context": 1048576, "output": 65536},
                "reasoning_options": [{"type": "effort", "values": ["low", "medium", "high"]}],
            }
        },
    },
    "zhipuai": {
        "id": "zhipuai",
        "npm": "@ai-sdk/openai-compatible",
        "models": {
            "glm-4.6": {
                "id": "glm-4.6",
                "reasoning": True,
                "temperature": True,
                "interleaved": {"field": "reasoning_content"},
                "limit": {"context": 204800, "output": 131072},
                "reasoning_options": [{"type": "toggle"}],
            }
        },
    },
    "deepseek": {
        "id": "deepseek",
        "npm": "@ai-sdk/openai-compatible",
        "models": {
            "deepseek-v4-pro": {
                "id": "deepseek-v4-pro",
                "reasoning": True,
                "temperature": True,
                "interleaved": {"field": "reasoning_content"},
                "limit": {"context": 1048576, "output": 65536},
                "reasoning_options": [{"type": "toggle"}, {"type": "effort", "values": ["low", "high", "max"]}],
            }
        },
    },
}


class ParamTemplateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        cache = root / "api.json"
        cache.write_text(json.dumps(PARAM_CATALOG), encoding="utf-8")
        self.service = MetadataService(cache, root / "api.meta.json")

    def tearDown(self):
        self.directory.cleanup()

    def gen(self, key, npm, hint=None, major=1):
        result = generate(self.service, {"modelKey": key, "npm": npm, "providerHint": hint}, major)
        self.assertNotIn("options", result)
        return result

    def test_claude_on_anthropic(self):
        result = self.gen("claude-opus-5-5", "@ai-sdk/anthropic")
        self.assertEqual(result["status"], "ok")
        adaptive = {"type": "adaptive", "display": "summarized"}
        self.assertEqual(
            result["variants"],
            {e: {"thinking": adaptive, "effort": e} for e in ("low", "medium", "high", "xhigh", "max")},
        )
        self.assertIsNone(result["interleaved"])
        self.assertIn("interleaved", result["remove"])
        self.assertIs(result["temperature"], False)

    def test_gpt_on_openai(self):
        result = self.gen("gpt-5.6-sol", "@ai-sdk/openai")
        self.assertEqual(list(result["variants"]), ["none", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual(
            result["variants"]["none"],
            {"reasoningEffort": "none", "reasoningSummary": "auto", "include": ["reasoning.encrypted_content"]},
        )
        self.assertIs(result["temperature"], False)

    def test_kimi_on_openai_compatible_and_on_anthropic(self):
        result = self.gen("kimi-k3", "@ai-sdk/openai-compatible")
        self.assertEqual(
            result["variants"],
            {e: {"reasoningEffort": e} for e in ("low", "high", "max")},
        )
        self.assertEqual(result["interleaved"], "reasoning_content")
        self.assertEqual(result["remove"], [])
        switched = self.gen("kimi-k3", "@ai-sdk/anthropic")
        self.assertIsNone(switched["interleaved"])
        self.assertIn("interleaved", switched["remove"])
        adaptive = {"type": "adaptive", "display": "summarized"}
        self.assertEqual(switched["variants"]["low"], {"thinking": adaptive, "effort": "low"})

    def test_gemini_on_google(self):
        result = self.gen("gemini-3.8-flash", "@ai-sdk/google")
        self.assertEqual(
            result["variants"]["medium"],
            {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "medium"}},
        )
        self.assertIs(result["temperature"], True)

    def test_toggle_only_on_compatible_gets_vendor_none(self):
        result = self.gen("glm-4.6", "@ai-sdk/openai-compatible")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            result["variants"],
            {
                "none": {"thinking": {"type": "disabled"}},
                "thinking": {"thinking": {"type": "enabled", "clear_thinking": False}},
            },
        )
        self.assertEqual(result["interleaved"], "reasoning_content")

    def test_toggle_with_effort_puts_none_first_on_compatible(self):
        result = self.gen("deepseek-v4-pro", "@ai-sdk/openai-compatible")
        self.assertEqual(list(result["variants"]), ["none", "low", "high", "max"])
        self.assertEqual(result["variants"]["none"], {"thinking": {"type": "disabled"}})
        self.assertEqual(result["variants"]["high"], {"reasoningEffort": "high"})

    def test_non_reasoning_model_clears_variants(self):
        result = self.gen("gpt-plain", "@ai-sdk/openai")
        self.assertEqual(result["variants"], {})
        self.assertIs(result["temperature"], True)

    def test_runtime_two_drops_temperature(self):
        result = self.gen("gpt-plain", "@ai-sdk/openai", major=2)
        self.assertIsNone(result["temperature"])

    def test_unknown_npm_and_unmatched(self):
        unknown = self.gen("kimi-k3", "@openrouter/ai-sdk-provider")
        self.assertEqual(unknown["status"], "unsupported_npm")
        self.assertIsNone(unknown["variants"])
        self.assertTrue(unknown["notes"])
        missing = self.gen("no-such-model", "@ai-sdk/openai")
        self.assertEqual(missing["status"], "unmatched")
        self.assertIsNone(missing["variants"])
        self.assertIsNone(missing["interleaved"])
        self.assertIsNone(missing["temperature"])
        self.assertEqual(missing["remove"], [])

    def test_default_npm_and_bridge(self):
        result = self.gen("kimi-k3", None)
        self.assertEqual(result["npm"], "@ai-sdk/openai-compatible")
        root = Path(self.directory.name)
        bridge = Bridge(ConfigService(root / "o.json"), self.service, SettingsStore(root / "s.json"))
        envelope = bridge.generate_model_params([{"modelKey": "kimi-k3", "npm": "@ai-sdk/xai"}])
        self.assertTrue(envelope["ok"])
        self.assertEqual(
            envelope["data"][0]["variants"]["low"],
            {"reasoningEffort": "low", "reasoningSummary": "auto", "include": ["reasoning.encrypted_content"]},
        )

class FormatAndCacheTests(unittest.TestCase):
    NO_RUNTIME = {"available": False, "version": None, "major": None}

    def load(self, raw, runtime=None):
        return document_from_raw(raw, Path("x.json"), True, 1, runtime or self.NO_RUNTIME)

    def v2_raw(self):
        return {
            "plugin": ["p"],
            "providers": {
                "demo": {
                    "canonical": "demo",
                    "name": "Demo",
                    "env": ["DEMO_KEY"],
                    "package": "@ai-sdk/openai-compatible",
                    "compatibility": {"mode": "chat"},
                    "settings": {"baseURL": "https://example.test/v1", "timeout": 1000},
                    "headers": {"X-Test": "1"},
                    "body": {"a": 1},
                    "models": {
                        "m1": {
                            "modelID": "m1-id",
                            "name": "M1",
                            "family": "fam",
                            "releaseDate": "2025-01-01",
                            "disabled": True,
                            "capabilities": {
                                "tools": True,
                                "temperature": False,
                                "reasoning": {"supported": True, "effort": ["low", "high"]},
                                "input": ["text", "image"],
                                "output": ["text"],
                            },
                            "compatibility": {"reasoningField": "reasoning_content", "other": {"k": 1}},
                            "variants": [
                                {"id": "low", "settings": {"effort": "low"}, "headers": {"H": "v"}},
                                {"id": "high", "body": {"x": 1}},
                            ],
                            "cost": {"input": 1, "output": 2, "cache": {"read": 0.1, "write": 0.2}},
                            "settings": {"compaction": {"auto": True}, "cache": {"ttl": "1h"}},
                            "limit": {"context": 1000, "output": 100},
                        },
                        "m2": {"modelID": "m2", "cost": [{"input": 1, "output": 2}]},
                    },
                }
            },
        }

    def test_v1_round_trip_unchanged(self):
        raw = {"provider": {"d": {"npm": "n", "models": {"m": {"id": "x", "tool_call": True, "options": {"a": 1}}}}}}
        doc = self.load(raw)
        self.assertEqual(doc["format"], "v1")
        out = to_raw(doc)
        self.assertEqual(out, raw)
        self.assertNotIn("providers", out)

    def test_v2_round_trip_equal(self):
        raw = self.v2_raw()
        doc = self.load(raw)
        self.assertEqual(doc["format"], "v2")
        model = doc["providers"][0]["models"][0]
        self.assertTrue(model["attachment"])
        self.assertEqual(model["interleaved"], "reasoning_content")
        self.assertEqual(model["cache"]["ttl"], "1h")
        out = to_raw(doc)
        self.assertEqual(out, raw)
        self.assertNotIn("provider", out)

    def test_both_containers_keep_provider(self):
        raw = {"provider": {"old": {"npm": "x"}}, "providers": {"new": {"package": "y", "models": {}}}}
        doc = self.load(raw)
        self.assertEqual(doc["format"], "v2")
        self.assertEqual(doc["preserved"]["provider"], {"old": {"npm": "x"}})
        self.assertEqual(to_raw(doc), raw)

    def test_detect_format(self):
        self.assertEqual(self.load({"provider": {}})["format"], "v1")
        self.assertEqual(self.load({"providers": {}})["format"], "v2")
        doc = self.load({}, {"available": True, "version": "2.2.7", "major": 2})
        self.assertEqual((doc["format"], doc["formatSource"]), ("v2", "runtime"))
        self.assertIn("providers", to_raw(doc))
        doc = self.load({})
        self.assertEqual((doc["format"], doc["formatSource"]), ("v1", "default"))
        self.assertEqual(doc["opencode"], self.NO_RUNTIME)
        with self.assertRaises(ServiceError):
            to_raw({**doc, "format": "v3"})

    def test_cache_read_write_both_formats(self):
        cache = {"ttl": "5m", "warming": {"interval": "4.5 minutes", "duration": "1 hour"}}
        v1 = {"provider": {"d": {"models": {"m": {"options": {"cache": cache, "x": 1}}}}}}
        doc = self.load(v1)
        self.assertEqual(doc["providers"][0]["models"][0]["cache"]["ttl"], "5m")
        self.assertEqual(to_raw(doc), v1)
        v2 = {"providers": {"d": {"models": {"m": {"settings": {"cache": {"warming": True}}}}}}}
        self.assertEqual(to_raw(self.load(v2)), v2)

    def test_cache_unset_stays_absent(self):
        raw = {"provider": {"d": {"models": {"m": {"options": {"x": 1}}}}}}
        out = to_raw(self.load(raw))
        self.assertEqual(out, raw)
        self.assertNotIn("cache", out["provider"]["d"]["models"]["m"]["options"])

    def test_invalid_cache_survives(self):
        for bad in ("oops", {"ttl": "1h", "warming": 5}):
            raw = {"provider": {"d": {"models": {"m": {"options": {"cache": bad}}}}}}
            doc = self.load(raw)
            model = doc["providers"][0]["models"][0]
            self.assertEqual(model["cache"], {"ttl": None, "warming": None})
            self.assertEqual(to_raw(doc), raw)

    def test_cache_validation(self):
        def doc_with(cache):
            doc = self.load({"provider": {"d": {"models": {"m": {}}}}})
            doc["providers"][0]["models"][0]["cache"] = cache
            return doc

        for bad in (
            {"ttl": "1 hour", "warming": None},
            {"ttl": None, "warming": {"interval": "5m", "duration": None}},
            {"ttl": None, "warming": {"interval": None, "duration": "auto"}},
        ):
            with self.assertRaises(ServiceError) as ctx:
                to_raw(doc_with(bad))
            self.assertEqual(ctx.exception.code, "validation_error")
        for good in (
            {"ttl": "1h", "warming": {"interval": "4 minutes", "duration": "1 hour"}},
            {"ttl": "30s", "warming": {"interval": "auto", "duration": None}},
        ):
            to_raw(doc_with(good))
        self.assertTrue(is_duration_words("4.5 minutes"))
        self.assertFalse(is_duration_words("5m"))
        self.assertTrue(CACHE_TTL_PATTERN.match("1h"))


if __name__ == "__main__":
    unittest.main()

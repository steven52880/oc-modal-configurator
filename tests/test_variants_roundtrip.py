import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.ccswitch_service import CcSwitchService
from backend.config_service import document_from_raw, to_raw
from tests.test_backend import CCSWITCH_DDL

NO_RUNTIME = {"available": False, "version": None, "major": None}


def load(raw):
    return document_from_raw(raw, Path("x.json"), True, 1, NO_RUNTIME)


def v1_raw(**model):
    return {"provider": {"p": {"npm": "@ai-sdk/openai-compatible", "models": {"m": model}}}}


def v2_raw(**model):
    return {
        "providers": {
            "p": {"package": "@ai-sdk/openai-compatible", "models": {"m": model}}
        }
    }


def v1_model(raw):
    return raw["provider"]["p"]["models"]["m"]


def v2_model(raw):
    return raw["providers"]["p"]["models"]["m"]


class VariantsRoundTripTests(unittest.TestCase):
    def test_v1_omitted_stays_omitted(self):
        doc = load(v1_raw(name="M"))
        model = doc["providers"][0]["models"][0]
        self.assertFalse(model["variantsExplicitEmpty"])
        self.assertNotIn("variants", v1_model(to_raw(doc)))

    def test_v1_explicit_empty_round_trips(self):
        raw = v1_raw(name="M", variants={})
        doc = load(raw)
        model = doc["providers"][0]["models"][0]
        self.assertTrue(model["variantsExplicitEmpty"])
        self.assertEqual(v1_model(to_raw(doc))["variants"], {})
        self.assertEqual(to_raw(doc), raw)

    def test_v1_non_empty_round_trips(self):
        raw = v1_raw(name="M", variants={"low": {"reasoningEffort": "low"}, "high": {}})
        doc = load(raw)
        self.assertFalse(doc["providers"][0]["models"][0]["variantsExplicitEmpty"])
        self.assertEqual(to_raw(doc), raw)

    def test_v1_non_empty_wins_over_flag(self):
        doc = load(v1_raw(name="M", variants={}))
        model = doc["providers"][0]["models"][0]
        model["variants"] = {"low": {}}
        model["variantsExplicitEmpty"] = True
        self.assertEqual(v1_model(to_raw(doc))["variants"], {"low": {}})

    def test_v1_flag_false_drops_empty(self):
        doc = load(v1_raw(name="M", variants={}))
        doc["providers"][0]["models"][0]["variantsExplicitEmpty"] = False
        self.assertNotIn("variants", v1_model(to_raw(doc)))

    def test_v2_omitted_stays_omitted(self):
        doc = load(v2_raw(name="M"))
        self.assertFalse(doc["providers"][0]["models"][0]["variantsExplicitEmpty"])
        self.assertNotIn("variants", v2_model(to_raw(doc)))

    def test_v2_explicit_empty_round_trips(self):
        raw = v2_raw(name="M", variants=[])
        doc = load(raw)
        self.assertTrue(doc["providers"][0]["models"][0]["variantsExplicitEmpty"])
        self.assertEqual(v2_model(to_raw(doc))["variants"], [])
        self.assertEqual(to_raw(doc), raw)

    def test_v2_non_empty_round_trips(self):
        raw = v2_raw(name="M", variants=[{"id": "low", "settings": {"reasoningEffort": "low"}}, {"id": "high"}])
        doc = load(raw)
        self.assertFalse(doc["providers"][0]["models"][0]["variantsExplicitEmpty"])
        self.assertEqual(to_raw(doc), raw)

    def test_v2_flag_false_drops_empty(self):
        doc = load(v2_raw(name="M", variants=[]))
        doc["providers"][0]["models"][0]["variantsExplicitEmpty"] = False
        self.assertNotIn("variants", v2_model(to_raw(doc)))


class CcSwitchVariantsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.db = root / "cc-switch.db"
        self.live = root / "opencode.json"
        provider = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Alpha",
            "options": {"baseURL": "https://a.test/v1"},
            "models": {"empty": {"name": "E", "variants": {}}, "omitted": {"name": "O"}},
        }
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.executescript(CCSWITCH_DDL)
            conn.execute(
                "INSERT INTO providers (id, app_type, name, settings_config, category, created_at, sort_index, meta, icon, cost_multiplier) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("alpha", "opencode", "Alpha", json.dumps(provider), None, 1000, 1, '{"liveConfigManaged":true}', None, "1.0"),
            )
            conn.commit()
        self.live.write_text(json.dumps({"provider": {"alpha": provider}}), encoding="utf-8")
        self.service = CcSwitchService(self.db, self.live, lambda: False)

    def tearDown(self):
        self.directory.cleanup()

    def test_explicit_empty_survives_save(self):
        document = self.service.load()
        models = {m["key"]: m for m in document["providers"][0]["models"]}
        self.assertTrue(models["empty"]["variantsExplicitEmpty"])
        self.assertFalse(models["omitted"]["variantsExplicitEmpty"])
        self.service.save(document)
        with closing(sqlite3.connect(str(self.db))) as conn:
            row = conn.execute("SELECT settings_config FROM providers WHERE id='alpha'").fetchone()
        stored = json.loads(row[0])["models"]
        self.assertEqual(stored["empty"]["variants"], {})
        self.assertNotIn("variants", stored["omitted"])
        live = json.loads(self.live.read_text(encoding="utf-8"))["provider"]["alpha"]["models"]
        self.assertEqual(live["empty"]["variants"], {})
        self.assertNotIn("variants", live["omitted"])


if __name__ == "__main__":
    unittest.main()

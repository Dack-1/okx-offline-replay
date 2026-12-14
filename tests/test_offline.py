import json
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from okx_amd.fixtures import example_document
from okx_amd.offline import load_market, run_document
from okx_amd.signal_rules import load_config
from okx_amd.storage import DAY, HOUR, encode


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads(encode(example_document()))

    def test_built_in_has_one_intent_one_late_miss_and_no_fills(self):
        out = run_document(self.doc)
        self.assertEqual(len(out["events"]), 269)
        self.assertEqual(out["states"]["ENTRY_INTENT"], 1)
        self.assertEqual(Counter(x["reason"] for x in out["events"])["LATE_SIGNAL"], 1)
        self.assertFalse(out["pnl_computed"])
        self.assertEqual(out["fills_simulated"], 0)
        self.assertTrue(all(row["quantity_after"] is None for row in out["events"]))

    def test_reproducible_event_and_config_hashes(self):
        a, b = run_document(self.doc), run_document(json.loads(encode(self.doc)))
        self.assertEqual(a, b)

    def test_every_used_time_is_visible(self):
        for row in run_document(self.doc)["events"]:
            for dep in row["dependencies"]:
                if dep.get("known_at") is not None:
                    self.assertLessEqual(dep["known_at"], row["decision_time"])
            if row["ranking"] and row["ranking"]["known_at"] is not None:
                self.assertLessEqual(row["ranking"]["known_at"], row["decision_time"])

    def test_no_network_needed(self):
        with patch("socket.socket", side_effect=AssertionError("no socket")), \
             patch("urllib.request.urlopen", side_effect=AssertionError("no URL")):
            self.assertEqual(run_document(self.doc)["states"]["ENTRY_INTENT"], 1)

    def test_future_rank_is_unavailable(self):
        row = self.doc["rankings"][15]
        row["known_at"] += 1
        cfg, _ = load_config()
        market = load_market(self.doc, cfg)
        rank = market.rank((self.doc["instruments"][0]["instId"], "fixture"),
                           row["cutoff"], row["cutoff"])
        self.assertEqual(rank["status"], "RANK_UNKNOWN")
        self.assertIsNone(rank["sha256"])

    def test_missing_funding_is_not_zero(self):
        self.doc["expected_funding"] = []
        r = run_document(self.doc)
        self.assertNotIn("ENTRY_INTENT", r["states"])
        self.assertTrue(any(e["reason"] == "DATA_GAP" for e in r["events"]))

    def test_reject_future_fabrication_and_unconfirmed(self):
        row = self.doc["candles"][0]
        row["known_at"] = row["end"] - 1
        with self.assertRaisesRegex(ValueError, "before its hour closes"):
            run_document(self.doc)
        row["known_at"], row["confirm"] = row["end"], "0"
        with self.assertRaisesRegex(ValueError, "UNCONFIRMED"):
            run_document(self.doc)

    def test_conflicting_versions_do_not_make_a_bar(self):
        row = dict(self.doc["candles"][0])
        row["low"] = str(int(row["low"]) - 1)
        self.doc["candles"].append(row)
        m = load_market(self.doc, load_config()[0])
        self.assertIsNone(m.candles[1].at((row["instId"], row["batch"]), row["stream"],
                                          row["start"], row["known_at"]))

    def test_input_window_and_duplicate_ranking_validation(self):
        self.doc["rankings"].append(self.doc["rankings"][0])
        with self.assertRaisesRegex(ValueError, "duplicate ranking"):
            run_document(self.doc)
        self.doc["end"] += 90 * DAY
        with self.assertRaisesRegex(ValueError, "90 days"):
            run_document(self.doc)

    def test_cli_example_roundtrip_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            base, dataset, loaded = [Path(d) / n for n in ("base", "case", "loaded")]
            def cli(*args):
                return subprocess.run([sys.executable, "-m", "okx_amd", *map(str, args)],
                                      text=True, capture_output=True, check=False)
            for args in (("example","--output",dataset), ("replay","--output",base),
                         ("replay","--input",dataset,"--output",loaded)):
                p = cli(*args)
                self.assertEqual(p.returncode, 0, p.stderr)
            a, b = [json.loads(p.read_text()) for p in (base, loaded)]
            for key in ("input_sha256", "events_sha256", "states"):
                self.assertEqual(a[key], b[key])
            self.assertEqual(a["source"], "SYNTHETIC")
            self.assertEqual(b["source"], "USER_SUPPLIED_UNVERIFIED")
            before = base.read_bytes()
            self.assertEqual(cli("replay","--output",base).returncode, 2)
            self.assertEqual(base.read_bytes(), before)

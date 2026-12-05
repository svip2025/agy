#!/usr/bin/env python3
"""Atomic state.json load/save + .bak fallback recovery — no network, no live account."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import daemon as d
from bot import planner
from bot import statefile


def _good(tag="v1"):
    return {
        "plans": {},
        "protections": {tag: True},
        "invalidated_structures": [tag],
    }


class AtomicStateTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.path = os.path.join(self.td.name, "state.json")
        self.bak = self.path + ".bak"

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def test_save_writes_via_tmp_and_replace(self):
        statefile.save_state(self.path, _good("old"))
        replaced = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replaced.append((os.path.abspath(src), os.path.abspath(dst)))
            if os.path.abspath(dst) == os.path.abspath(self.path):
                self.assertEqual(self._read(self.path)["protections"], {"old": True})
                self.assertTrue(src.endswith(".tmp"))
                self.assertTrue(os.path.isfile(src))
                self.assertEqual(self._read(src)["protections"], {"new": True})
            return real_replace(src, dst)

        with mock.patch("os.replace", spy_replace):
            statefile.save_state(self.path, _good("new"))
        dests = [dst for _src, dst in replaced]
        self.assertEqual(dests[0], os.path.abspath(self.path))
        self.assertIn(os.path.abspath(self.bak), dests)
        self.assertEqual(self._read(self.path)["protections"], {"new": True})
        self.assertEqual(self._read(self.bak)["protections"], {"new": True})
        self.assertEqual(sorted(os.listdir(self.td.name)), ["state.json", "state.json.bak"])

    def test_failed_tmp_write_leaves_previous_state_and_bak(self):
        statefile.save_state(self.path, _good("old"))

        def dump_fail(*_a, **_k):
            raise OSError("disk full")

        with mock.patch("json.dump", dump_fail):
            with self.assertRaises(OSError):
                statefile.save_state(self.path, _good("new"))
        self.assertEqual(self._read(self.path)["protections"], {"old": True})
        self.assertEqual(self._read(self.bak)["protections"], {"old": True})
        self.assertEqual(sorted(os.listdir(self.td.name)), ["state.json", "state.json.bak"])

    def test_failed_replace_leaves_previous_state_and_bak(self):
        statefile.save_state(self.path, _good("old"))
        real_replace = os.replace

        def replace_fail(src, dst):
            if os.path.abspath(dst) == os.path.abspath(self.path):
                raise OSError("replace failed")
            return real_replace(src, dst)

        with mock.patch("os.replace", replace_fail):
            with self.assertRaises(OSError):
                statefile.save_state(self.path, _good("new"))
        self.assertEqual(self._read(self.path)["protections"], {"old": True})
        self.assertEqual(self._read(self.bak)["protections"], {"old": True})

    def test_failed_bak_write_does_not_clobber_previous_bak(self):
        statefile.save_state(self.path, _good("old"))
        real_write = statefile._atomic_write

        def write_main_only(path, data):
            if os.path.abspath(path) == os.path.abspath(self.bak):
                raise OSError("bak fail")
            return real_write(path, data)

        logs = []
        with mock.patch.object(statefile, "_atomic_write", side_effect=write_main_only):
            statefile.save_state(self.path, _good("new"), log=logs.append)
        self.assertEqual(self._read(self.path)["protections"], {"new": True})
        self.assertEqual(self._read(self.bak)["protections"], {"old": True})
        self.assertTrue(any("bak write failed" in m for m in logs))

    def test_load_recovers_truncated_main_from_bak_and_repairs_main(self):
        statefile.save_state(self.path, _good("ok"))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"plans": {')
        logs = []
        loaded = statefile.load_state(self.path, log=logs.append)
        self.assertEqual(loaded["protections"], {"ok": True})
        self.assertEqual(loaded["invalidated_structures"], ["ok"])
        self.assertEqual(self._read(self.path)["protections"], {"ok": True})
        self.assertTrue(any("unreadable" in m and "trying bak" in m for m in logs))
        self.assertTrue(any("recovered state from" in m for m in logs))

    def test_load_missing_main_uses_bak(self):
        statefile.save_state(self.path, _good("ok"))
        os.remove(self.path)
        logs = []
        loaded = statefile.load_state(self.path, log=logs.append)
        self.assertEqual(loaded["protections"], {"ok": True})
        self.assertEqual(self._read(self.path)["protections"], {"ok": True})
        self.assertTrue(any("state missing" in m for m in logs))

    def test_load_both_bad_raises_and_does_not_invent_empty(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{")
        with open(self.bak, "w", encoding="utf-8") as f:
            f.write("{")
        with self.assertRaises(statefile.StateCorruptError) as ctx:
            statefile.load_state(self.path)
        self.assertIn("refusing to invent empty state", str(ctx.exception))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{")
        with open(self.bak, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{")

    def test_load_both_missing_raises(self):
        with self.assertRaises(statefile.StateCorruptError) as ctx:
            statefile.load_state(self.path)
        self.assertIn("refusing to invent empty state", str(ctx.exception))

    def test_non_object_json_is_invalid(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump([1, 2, 3], f)
        with self.assertRaises(statefile.StateCorruptError):
            statefile.load_state(self.path)

    def test_daemon_save_load_use_statefile(self):
        logs = []
        with mock.patch.object(d, "STATE", self.path), mock.patch.object(d, "log", logs.append):
            d.save(_good("d"))
            self.assertTrue(os.path.isfile(self.bak))
            self.assertEqual(d.load()["protections"], {"d": True})
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("{")
            recovered = d.load()
            self.assertEqual(recovered["protections"], {"d": True})
            self.assertTrue(any("recovered state from" in m for m in logs))

    def test_planner_write_state_merge_preserves_and_recovers(self):
        result = {
            "plans": {"BTCUSDC": {"long": {"status": "pending"}}},
            "flat_reason": "",
            "equity": 5000,
            "asof": "2026-11-26T04:00:00+08:00",
            "mark": {},
            "spot": {},
            "slots_used": 1,
            "reason_detail": ["ok"],
        }
        statefile.save_state(
            self.path,
            {
                "protections": {"keep": 1},
                "invalidated_structures": ["x"],
                "plans": {},
            },
        )
        with mock.patch.object(planner, "STATE", self.path):
            out = planner.write_state_merge(result)
            self.assertEqual(out["protections"], {"keep": 1})
            self.assertEqual(out["invalidated_structures"], ["x"])
            self.assertEqual(out["plans"]["BTCUSDC"]["long"]["status"], "pending")
            self.assertEqual(self._read(self.bak)["protections"], {"keep": 1})
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("{")
            out2 = planner.write_state_merge(result)
            self.assertEqual(out2["protections"], {"keep": 1})
            self.assertEqual(out2["invalidated_structures"], ["x"])
            self.assertEqual(self._read(self.path)["protections"], {"keep": 1})


if __name__ == "__main__":
    unittest.main()

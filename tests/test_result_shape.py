#!/usr/bin/env python3
"""Result shape contract tests against examples/backend_result.sample.json."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from dank_lookup_core import MAX_QUERY_CHARS, lookup  # noqa: E402
from test_core import FakeClient, MissingClient, config_for_tests  # noqa: E402


SAMPLE_PATH = ROOT / "examples" / "backend_result.sample.json"
# "runtime" is added by the CLI wrapper (bin/dank-lookup), not core lookup().
CLI_ONLY_KEYS = frozenset({"runtime"})


class ResultShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sample = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
        cls.required_keys = frozenset(sample.keys()) - CLI_ONLY_KEYS

    def _run_lookup(self, query: str, client) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config_for_tests()), encoding="utf-8")
            result, _vault = lookup(
                query,
                config_path=cfg_path,
                request_id="shape-test",
                sequence=1,
                client=client,
            )
            return result

    def test_all_lookup_paths_match_required_keys_and_have_identical_shape(self):
        hit = self._run_lookup(
            "word",
            FakeClient(
                installed={"EnDict"},
                responses={
                    ("EnDict", "word"): [
                        {"dict": "EnDict", "word": "word", "definition": "a unit of language"}
                    ]
                },
            ),
        )
        with mock.patch.dict(
            os.environ, {"DANK_LOOKUP_TOKENIZER": "/definitely/missing"}, clear=False
        ):
            segmented = self._run_lookup(
                "為甚麼會這樣",
                FakeClient(
                    installed={"HanDict"},
                    responses={
                        ("HanDict", "甚麼"): [
                            {"dict": "HanDict", "word": "甚麼", "definition": "what"}
                        ]
                    },
                ),
            )
        empty_query = self._run_lookup("   ", FakeClient(installed={"EnDict"}))
        query_too_long = self._run_lookup(
            "a" * (MAX_QUERY_CHARS + 10), FakeClient(installed={"EnDict"})
        )
        sdcv_missing = self._run_lookup("word", MissingClient())

        self.assertEqual(hit["backend"], "sdcv")
        self.assertEqual(hit["available_modes"], ["en"])
        self.assertTrue(segmented["segmented"])
        self.assertEqual(empty_query["error"]["code"], "empty_query")
        self.assertEqual(query_too_long["error"]["code"], "query_too_long")
        self.assertEqual(sdcv_missing["error"]["code"], "sdcv_missing")
        self.assertEqual(sdcv_missing["backend"], "unavailable")

        paths = {
            "hit": hit,
            "segmented": segmented,
            "empty_query": empty_query,
            "query_too_long": query_too_long,
            "sdcv_missing": sdcv_missing,
        }
        key_sets = {}
        for name, result in paths.items():
            with self.subTest(path=name):
                keys = frozenset(result.keys())
                missing = self.required_keys - keys
                self.assertEqual(missing, frozenset(), f"{name} missing required keys: {sorted(missing)}")
                self.assertNotIn("backends_used", keys)
                key_sets[name] = keys

        baseline = key_sets["hit"]
        for name, keys in key_sets.items():
            with self.subTest(compare=name):
                self.assertEqual(keys, baseline)


if __name__ == "__main__":
    unittest.main()

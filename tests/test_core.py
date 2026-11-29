#!/usr/bin/env python3
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from dank_lookup_core import (  # noqa: E402
    INCOMPLETE_SOURCE_WARNINGS,
    MAX_INLINE_FULL_CHARS,
    SdcvClient,
    TRUNCATION_MARKER,
    _fallback_segment,
    _mode_score,
    _preview_limits,
    _segment,
    builtin_config,
    candidate_modes,
    clean_definition,
    detect_features,
    lookup,
    render_entries,
    resolve_definition_format,
    load_config,
    source_exact_only,
)
from dank_lookup_sdcv_stdin import (  # noqa: E402
    MAX_SDCV_QUERY_BYTES,
    STDERR_CAP_BYTES,
    SdcvProtocolError,
    SdcvSession,
    build_fuzzy_frame,
    normalise_sdcv_query,
    parse_empty_eof,
    parse_frame,
    parse_protocol_stdout,
    plan_exact_frame,
    protocol_argv,
    run_bounded_protocol,
)


def write_shell(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text("#!/bin/sh\nset -eu\n" + textwrap.dedent(body).lstrip(), encoding="utf-8")
    path.chmod(0o755)
    return path


class FakeClient:
    backend_id = "sdcv"
    incomplete_warnings = INCOMPLETE_SOURCE_WARNINGS
    available = True

    def __init__(self, installed=(), responses=None):
        self.installed = set(installed)
        self.responses = responses or {}
        self.backend_ns = 1_000_000
        self.clock_ns = time.monotonic_ns
        self.deadline_ns = None
        self.cancel_event = None
        self.budget_exhausted = False
        self.calls = []
        self.candidate_policies = []

    def source_installed(self, source):
        return source["name"] in self.installed

    def query(self, source, query, *, candidates="all"):
        self.calls.append((source["name"], query))
        self.candidate_policies.append((source["name"], candidates))
        return list(self.responses.get((source["name"], query), [])), None

    def close(self):
        return None


class MissingClient(FakeClient):
    available = False


class TokenBudgetClient(FakeClient):
    def query(self, source, query, *, candidates="all"):
        self.calls.append((source["name"], query))
        if len(query) < 3:
            self.budget_exhausted = True
            return [], "lookup_budget_exhausted"
        return [], None


def config_for_tests():
    return {
        "version": 2,
        "preview": {"max_entry_chars": 64, "max_body_chars": 180},
        "modes": {
            "han": {
                "label": "Han",
                "default_for": ["han"],
                "sources": [{"name": "HanDict", "when": "han", "allow_related": False}],
            },
            "en": {
                "label": "English",
                "default_for": ["latin"],
                "sources": [{"name": "EnDict", "when": "latin", "allow_related": True}],
            },
            "ja": {
                "label": "Japanese",
                "default_for": ["kana", "han"],
                "sources": [{"name": "JaDict", "when": ["kana", "han"], "allow_related": False}],
            },
            "yue": {
                "label": "Cantonese",
                "default_for": ["han"],
                "sources": [{"name": "YueDict", "when": "han", "allow_related": False}],
            },
        },
        "fallback": {"mock": False, "unfiltered": False},
    }


class DetectionRoutingTests(unittest.TestCase):
    def test_builtin_config_has_exact_fresh_mode_ids(self):
        self.assertEqual(list(builtin_config()["modes"]), ["han", "en", "ja", "yue"])

    def test_fresh_configs_declare_boolean_exact_only_policy(self):
        fresh_configs = [
            builtin_config(),
            json.loads(
                (ROOT / "language-packs/default-config.json").read_text(encoding="utf-8")
            ),
        ]
        for config in fresh_configs:
            sources = [
                source
                for mode in config["modes"].values()
                for source in mode.get("sources", [])
            ]
            self.assertTrue(sources)
            self.assertTrue(all(isinstance(source.get("exact_only"), bool) for source in sources))

    def test_mixed_script_character_order_does_not_change_candidates(self):
        cfg = config_for_tests()
        first = detect_features("USB接口")
        second = detect_features("接口USB")
        self.assertEqual(first, second)
        self.assertEqual(candidate_modes(cfg, first), candidate_modes(cfg, second))
        self.assertEqual(candidate_modes(cfg, first), ["han", "en", "ja", "yue"])

    def test_greek_and_cyrillic_script_detection_and_custom_routing(self):
        cfg = config_for_tests()
        cfg["modes"]["el"] = {
            "label": "Ελληνικά",
            "enabled": True,
            "default_for": ["greek"],
            "sources": [{"name": "LSJ Greek", "when": "greek", "exact_only": True}],
        }
        cfg["modes"]["ru"] = {
            "label": "Русский",
            "enabled": True,
            "default_for": ["cyrillic"],
            "sources": [{"name": "Ru-En Custom", "when": "cyrillic", "exact_only": True}],
        }

        greek = detect_features("ἀλήθεια")
        self.assertTrue(greek["has_greek"])
        self.assertFalse(greek["has_cyrillic"])
        self.assertEqual(greek["scripts"], ["greek"])
        self.assertNotIn("unknown", greek["classes"])
        self.assertEqual(candidate_modes(cfg, greek), ["el"])

        cyrillic = detect_features("Достоевский")
        self.assertTrue(cyrillic["has_cyrillic"])
        self.assertFalse(cyrillic["has_greek"])
        self.assertEqual(cyrillic["scripts"], ["cyrillic"])
        self.assertNotIn("unknown", cyrillic["classes"])
        self.assertEqual(candidate_modes(cfg, cyrillic), ["ru"])

        mixed_a = detect_features("λόγος logos")
        mixed_b = detect_features("logos λόγος")
        self.assertEqual(mixed_a, mixed_b)
        self.assertIn("mixed", mixed_a["classes"])
        self.assertEqual(candidate_modes(cfg, mixed_a), ["en", "el"])

    def test_detect_features_handles_nfd_polytonic_greek_and_nfkc_ohm_sign(self):
        nfc = detect_features("ἀλήθεια")
        nfd = detect_features(unicodedata.normalize("NFD", "ἀλήθεια"))
        self.assertEqual(nfd, nfc)
        self.assertTrue(nfd["has_greek"])
        self.assertEqual(nfd["scripts"], ["greek"])

        ohm = detect_features("\u2126")
        omega = detect_features("Ω")
        self.assertEqual(ohm, omega)
        self.assertTrue(ohm["has_greek"])
        self.assertEqual(ohm["scripts"], ["greek"])
        self.assertNotIn("unknown", ohm["classes"])

    def test_fallback_segment_handles_greek_cyrillic_mixed_and_multiword_latin(self):
        self.assertEqual(_fallback_segment("hello world"), ["hello", "world"])
        self.assertEqual(_fallback_segment("μῆνιν ἄειδε θεά"), ["μῆνιν", "ἄειδε", "θεά"])
        self.assertEqual(
            _fallback_segment(unicodedata.normalize("NFD", "μῆνιν ἄειδε θεά")),
            ["μῆνιν", "ἄειδε", "θεά"],
        )
        self.assertEqual(_fallback_segment("Война и мир"), ["Война", "и", "мир"])
        self.assertEqual(_fallback_segment("λόγος logos"), ["λόγος", "logos"])
        self.assertEqual(_fallback_segment("λόγοςlogos"), ["λόγος", "logos"])
        self.assertEqual(_fallback_segment("\u2126 foo"), ["Ω", "foo"])

    def test_mode_score_and_lookup_honor_custom_priority_boost_on_mixed_queries(self):
        cfg = config_for_tests()
        cfg["modes"]["el"] = {
            "label": "Ελληνικά",
            "enabled": True,
            "default_for": ["greek"],
            "priority_boost": ["greek"],
            "sources": [{"name": "LSJ Greek", "when": "greek", "exact_only": True}],
        }
        cfg["modes"]["ru"] = {
            "label": "Русский",
            "enabled": True,
            "default_for": ["cyrillic"],
            "priority_boost": ["cyrillic"],
            "sources": [{"name": "Ru-En Custom", "when": "cyrillic", "exact_only": True}],
        }

        greek_mixed = detect_features("λόγος logos")
        self.assertEqual(_mode_score("en", cfg["modes"]["en"], greek_mixed), 20)
        self.assertEqual(_mode_score("el", cfg["modes"]["el"], greek_mixed), 120)
        self.assertEqual(_mode_score("ru", cfg["modes"]["ru"], greek_mixed), 0)

        cyrillic_mixed = detect_features("Война war")
        self.assertEqual(_mode_score("en", cfg["modes"]["en"], cyrillic_mixed), 20)
        self.assertEqual(_mode_score("ru", cfg["modes"]["ru"], cyrillic_mixed), 120)
        self.assertEqual(_mode_score("el", cfg["modes"]["el"], cyrillic_mixed), 0)

        # Existing built-in default boosts remain intact.
        self.assertEqual(_mode_score("ja", {"default_for": ["han", "kana"]}, detect_features("猫かな")), 120)
        self.assertEqual(_mode_score("yue", {"default_for": ["han"]}, detect_features("唔好")), 120)

        greek_query = "λόγος logos"
        greek_client = FakeClient(
            installed={"EnDict", "LSJ Greek"},
            responses={
                ("EnDict", greek_query): [{"dict": "EnDict", "word": greek_query, "definition": "en exact"}],
                ("LSJ Greek", greek_query): [{"dict": "LSJ Greek", "word": greek_query, "definition": "el exact"}],
            },
        )
        greek_result, _ = self._lookup_with(cfg, greek_client, greek_query)
        self.assertEqual(greek_result["default_mode"], "el")
        self.assertEqual(greek_result["available_modes"], ["en", "el"])

        cyrillic_query = "Война war"
        cyrillic_client = FakeClient(
            installed={"EnDict", "Ru-En Custom"},
            responses={
                ("EnDict", cyrillic_query): [{"dict": "EnDict", "word": cyrillic_query, "definition": "en exact"}],
                ("Ru-En Custom", cyrillic_query): [
                    {"dict": "Ru-En Custom", "word": cyrillic_query, "definition": "ru exact"}
                ],
            },
        )
        cyrillic_result, _ = self._lookup_with(cfg, cyrillic_client, cyrillic_query)
        self.assertEqual(cyrillic_result["default_mode"], "ru")
        self.assertEqual(cyrillic_result["available_modes"], ["en", "ru"])

    def test_language_packs_accepts_custom_modes_beyond_core_subset(self):
        script_path = ROOT / "language-packs" / "dank-lookup-language-packs"
        loader = importlib.machinery.SourceFileLoader("dank_lookup_language_packs", str(script_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)

        manifest = json.loads((ROOT / "language-packs" / "manifest.json").read_text(encoding="utf-8"))
        manifest["modes"]["grc"] = {"label": "Ancient Greek", "dictionary_ids": ["lsj"]}
        manifest["modes"]["ru"] = {"label": "Русский", "dictionary_ids": ["ru-en"]}
        manifest["dictionaries"].extend(
            [
                {
                    "id": "lsj",
                    "dictionary_name": "LSJ Greek",
                    "modes": ["grc"],
                    "redistribution": "unverified",
                    "payload_included": False,
                },
                {
                    "id": "ru-en",
                    "dictionary_name": "Ru-En Custom",
                    "modes": ["ru"],
                    "redistribution": "unverified",
                    "payload_included": False,
                },
            ]
        )
        module.validate_manifest(manifest)

        missing_core = json.loads(json.dumps(manifest))
        del missing_core["modes"]["yue"]
        with self.assertRaises(ValueError):
            module.validate_manifest(missing_core)

        undeclared_dict_mode = json.loads(json.dumps(manifest))
        undeclared_dict_mode["dictionaries"][-1]["modes"] = ["lat"]
        with self.assertRaises(ValueError):
            module.validate_manifest(undeclared_dict_mode)

        with tempfile.TemporaryDirectory() as directory:
            source_cfg = pathlib.Path(directory) / "default-config.json"
            dest_cfg = pathlib.Path(directory) / "config.json"
            cfg = builtin_config()
            cfg["modes"]["grc"] = {"label": "Ancient Greek", "enabled": True, "default_for": ["greek"], "sources": []}
            source_cfg.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertTrue(module.install_config(source_cfg, dest_cfg))
            self.assertIn("grc", json.loads(dest_cfg.read_text(encoding="utf-8"))["modes"])

    def test_kana_boosts_ja_without_hiding_other_exact_modes(self):
        query = "猫かな"
        responses = {
            (name, query): [{"dict": name, "word": query, "definition": f"{name} exact"}]
            for name in ("HanDict", "JaDict", "YueDict")
        }
        result, _ = self._lookup_with(config_for_tests(), FakeClient(responses=responses, installed={"HanDict", "JaDict", "YueDict"}), query)
        self.assertEqual(result["default_mode"], "ja")
        self.assertEqual(result["available_modes"], ["han", "ja", "yue"])

    def test_cantonese_marker_boosts_yue_without_hiding_other_exact_modes(self):
        query = "唔好"
        responses = {
            (name, query): [{"dict": name, "word": query, "definition": f"{name} exact"}]
            for name in ("HanDict", "JaDict", "YueDict")
        }
        result, _ = self._lookup_with(config_for_tests(), FakeClient(responses=responses, installed={"HanDict", "JaDict", "YueDict"}), query)
        self.assertEqual(result["default_mode"], "yue")
        self.assertEqual(result["available_modes"], ["han", "ja", "yue"])

    def test_mode_installation_status_is_independent_of_current_script(self):
        client = FakeClient(installed={"HanDict", "EnDict", "JaDict"})
        result, _ = self._lookup_with(config_for_tests(), client, "word")
        self.assertEqual(result["candidate_modes"], ["en"])
        self.assertEqual(result["installed_modes"], ["han", "en", "ja"])
        self.assertEqual(result["unavailable_modes"], ["yue"])

    def test_exact_and_related_are_strictly_separate(self):
        query = "word"
        client = FakeClient(
            installed={"EnDict"},
            responses={
                ("EnDict", query): [
                    {"dict": "EnDict", "word": "word", "definition": "exact"},
                    {"dict": "EnDict", "word": "words", "definition": "related"},
                ]
            },
        )
        result, _ = self._lookup_with(config_for_tests(), client, query)
        self.assertIn("exact", result["results_by_mode"]["en"]["body"])
        self.assertNotIn("related", result["results_by_mode"]["en"]["body"])
        self.assertIn("related", result["related_by_mode"]["en"]["body"])
        self.assertNotIn("exact", result["related_by_mode"]["en"]["body"])

    def test_exact_only_true_rejects_non_exact_headwords(self):
        cfg = config_for_tests()
        cfg["modes"]["en"]["sources"][0]["exact_only"] = True
        query = "word"
        client = FakeClient(
            installed={"EnDict"},
            responses={
                ("EnDict", query): [
                    {"dict": "EnDict", "word": "word", "definition": "exact"},
                    {"dict": "EnDict", "word": "words", "definition": "related"},
                ]
            },
        )
        result, _ = self._lookup_with(cfg, client, query)
        self.assertIn("exact", result["results_by_mode"]["en"]["body"])
        self.assertNotIn("en", result["related_by_mode"])

    def test_exact_only_true_accepts_nfkc_casefold_equal_headword(self):
        cfg = config_for_tests()
        cfg["modes"]["en"]["sources"][0]["exact_only"] = True
        query = "STRASSE"
        client = FakeClient(
            installed={"EnDict"},
            responses={
                ("EnDict", query): [
                    {"dict": "EnDict", "word": "Straße", "definition": "casefold exact"}
                ]
            },
        )
        result, _ = self._lookup_with(cfg, client, query)
        self.assertIn("casefold exact", result["results_by_mode"]["en"]["body"])
        self.assertNotIn("en", result["related_by_mode"])

    def test_exact_only_false_retains_bounded_related_candidates(self):
        cfg = config_for_tests()
        cfg["modes"]["en"]["sources"][0].update(
            {"exact_only": False, "allow_related": False}
        )
        query = "word"
        client = FakeClient(
            installed={"EnDict"},
            responses={
                ("EnDict", query): [
                    {"dict": "EnDict", "word": "words", "definition": "related"}
                ]
            },
        )
        result, _ = self._lookup_with(cfg, client, query)
        self.assertEqual(result["results_by_mode"], {})
        self.assertIn("related", result["related_by_mode"]["en"]["body"])

    def test_exact_only_no_match_and_multi_dictionary_policy(self):
        cfg = config_for_tests()
        cfg["modes"]["en"]["sources"] = [
            {"name": "Strict", "when": "latin", "exact_only": True},
            {"name": "Related", "when": "latin", "exact_only": False},
        ]
        query = "word"
        client = FakeClient(
            installed={"Strict", "Related"},
            responses={
                ("Strict", query): [
                    {"dict": "Strict", "word": "unrelated", "definition": "must drop"}
                ],
                ("Related", query): [
                    {"dict": "Related", "word": "words", "definition": "keep related"}
                ],
            },
        )
        result, _ = self._lookup_with(cfg, client, query)
        self.assertEqual(result["results_by_mode"], {})
        related = result["related_by_mode"]["en"]["body"]
        self.assertIn("keep related", related)
        self.assertNotIn("must drop", related)
        self.assertTrue(source_exact_only({"exact_only": True, "allow_related": True}))
        self.assertFalse(source_exact_only({"exact_only": False, "allow_related": False}))

    def test_missing_sdcv_is_structured_error(self):
        result, vault = lookup("word", client=MissingClient())
        self.assertEqual(result["backend"], "unavailable")
        self.assertEqual(result["error"]["code"], "sdcv_missing")
        self.assertEqual(vault, {"entries": {}, "full_blobs": {}})

    def test_fresh_home_builtin_modes_are_unavailable_without_dictionaries(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_config = pathlib.Path(directory) / "fresh-home/config.json"
            result, _ = lookup("word", config_path=missing_config, client=FakeClient(installed=set()))
        self.assertFalse(result["config"]["loaded"])
        self.assertEqual(result["config"]["warning"], "config_not_found_using_builtin")
        self.assertEqual(result["installed_modes"], [])
        self.assertEqual(result["unavailable_modes"], ["han", "en", "ja", "yue"])
        self.assertEqual(result["available_modes"], [])

    def test_fresh_no_tokenizer_uses_honest_indexed_fallback_segmentation(self):
        query = "為甚麼會這樣"
        client = FakeClient(
            installed={"HanDict"},
            responses={("HanDict", "甚麼"): [{"dict": "HanDict", "word": "甚麼", "definition": "what"}]},
        )
        with mock.patch.dict(os.environ, {"DANK_LOOKUP_TOKENIZER": "/definitely/missing"}, clear=False):
            result, _ = self._lookup_with(config_for_tests(), client, query)
        self.assertTrue(result["segmented"])
        self.assertEqual(result["segmentation"]["engine"], "fallback-script-ngram")
        self.assertEqual(result["segmentation"]["warning"], "fallback_segmentation_nonlinguistic")
        item = next(item for item in result["token_items"] if item["token"] == "甚麼")
        self.assertIn(item["key"], result["results_by_token"])

    def test_pre_stdin_tokenizer_is_reported_as_incompatible(self):
        # The v0.7.1 tokenizer only took positional text; it answers the
        # stdin CLI with a usage error and no tokens.
        with tempfile.TemporaryDirectory() as directory:
            tokenizer = write_shell(
                pathlib.Path(directory) / "old-tokenize",
                """
                printf 'unknown option: --stdin\\n' >&2
                exit 0
                """,
            )
            client = FakeClient(
                installed={"HanDict"},
                responses={("HanDict", "甚麼"): [{"dict": "HanDict", "word": "甚麼", "definition": "what"}]},
            )
            with mock.patch.dict(os.environ, {"DANK_LOOKUP_TOKENIZER": str(tokenizer)}, clear=False):
                result, _ = self._lookup_with(config_for_tests(), client, "為甚麼會這樣")
        self.assertTrue(result["segmented"])
        self.assertEqual(result["segmentation"]["engine"], "fallback-script-ngram")
        self.assertEqual(result["segmentation"]["warning"], "tokenizer_incompatible")

    def test_fallback_segmentation_preserves_duplicate_tokens_with_indexed_keys_and_caps_count(self):
        query = "人" * 100
        client = FakeClient(
            installed={"HanDict"},
            responses={("HanDict", "人人"): [{"dict": "HanDict", "word": "人人", "definition": "people"}]},
        )
        with mock.patch.dict(os.environ, {"DANK_LOOKUP_TOKENIZER": "/definitely/missing"}, clear=False):
            result, _ = self._lookup_with(config_for_tests(), client, query)
        self.assertEqual(len(result["tokens"]), 24)
        self.assertEqual(result["tokens"][0], result["tokens"][1])
        self.assertEqual(result["token_items"][0]["key"], "0:人人")
        self.assertEqual(result["token_items"][1]["key"], "1:人人")

    def test_core_rejects_over_limit_query_before_backend_calls(self):
        client = FakeClient(installed={"EnDict"})
        result, _ = self._lookup_with(config_for_tests(), client, "a" * 5000)
        self.assertEqual(result["error"]["code"], "query_too_long")
        self.assertTrue(result["query_truncated"])
        self.assertEqual(len(result["query"]), 4096)
        self.assertEqual(client.calls, [])

    def test_token_lookup_budget_warning_promotes_to_top_level_timeout(self):
        client = TokenBudgetClient(installed={"HanDict"})
        with mock.patch.dict(os.environ, {"DANK_LOOKUP_TOKENIZER": "/definitely/missing"}, clear=False):
            result, _ = self._lookup_with(config_for_tests(), client, "人人人")
        self.assertFalse(result["segmented"])
        self.assertIn("lookup_budget_exhausted", result["warnings"])
        self.assertEqual(result["error"]["code"], "lookup_timeout")

    def test_token_cut_short_by_budget_is_reported_at_top_level(self):
        class LateBudgetClient(FakeClient):
            budget_exhausted = False

            def query(self, source, query, *, candidates="all"):
                self.calls.append((source["name"], query))
                if query == "甲甲":
                    return [{"dict": source["name"], "word": query, "definition": "first"}], None
                if query == "甲甲乙乙":
                    return [], None
                self.budget_exhausted = True
                return [], "lookup_budget_exhausted"

        client = LateBudgetClient(installed={"HanDict"})
        with mock.patch.dict(os.environ, {"DANK_LOOKUP_TOKENIZER": "/definitely/missing"}, clear=False):
            result, _ = self._lookup_with(config_for_tests(), client, "甲甲乙乙")
        self.assertTrue(result["segmented"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["available_modes"], [])
        self.assertEqual([item["key"] for item in result["token_items"]], ["0:甲甲", "1:甲乙", "2:乙乙"])
        self.assertEqual(result["incomplete_tokens"], ["1:甲乙", "2:乙乙"])
        self.assertEqual(result["incomplete_modes"], ["han"])

    def test_complete_lookup_reports_no_incomplete_tokens(self):
        client = FakeClient(
            installed={"HanDict"},
            responses={("HanDict", "人"): [{"dict": "HanDict", "word": "人", "definition": "person"}]},
        )
        result, _ = self._lookup_with(config_for_tests(), client, "人")
        self.assertEqual(result["incomplete_tokens"], [])
        self.assertEqual(result["incomplete_modes"], [])

    def _lookup_with(self, cfg, client, query):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            return lookup(query, config_path=path, request_id="test", sequence=7, client=client)


class ProductionTimeoutBoundaryTests(unittest.TestCase):
    @staticmethod
    def _config(path: pathlib.Path, sources: list[str], source_ms: int, overall_ms: int) -> pathlib.Path:
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "source_timeout_ms": source_ms,
                    "lookup_timeout_ms": overall_ms,
                    "modes": {
                        "en": {
                            "label": "English",
                            "default_for": ["latin"],
                            "sources": [
                                {"name": name, "when": "latin", "allow_related": False}
                                for name in sources
                            ],
                        }
                    },
                    "fallback": {"mock": False, "unfiltered": False},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_source_timeout_kills_and_reaps_direct_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            pid_file = root / "pid"
            fake = write_shell(
                root / "slow-sdcv",
                """
                for argument do
                    if [ "$argument" = "--list-dicts" ]; then
                        printf "%s\\n" "Dictionary's name   Word count" "SlowDict    1"
                        exit 0
                    fi
                done
                printf '%s\\n' "$$" > "$FAKE_PID_FILE"
                exec sleep 5
                """,
            )
            config = self._config(root / "config.json", ["SlowDict"], 100, 1000)
            client = SdcvClient(executable=str(fake), timeout=0.1)
            started = time.monotonic()
            with mock.patch.dict(os.environ, {"FAKE_PID_FILE": str(pid_file)}, clear=False):
                client.environment["FAKE_PID_FILE"] = str(pid_file)
                result, _vault = lookup("word", config_path=config, client=client)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.8)
            self.assertIn("sdcv_source_timeout", result["warnings"])
            child_pid = int(pid_file.read_text(encoding="utf-8"))
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_overall_deadline_caps_multiple_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            call_log = root / "calls"
            fake = write_shell(
                root / "bounded-sdcv",
                """
                for argument do
                    if [ "$argument" = "--list-dicts" ]; then
                        printf "%s\\n" "Dictionary's name   Word count" "FirstDict    1" "SecondDict    1"
                        exit 0
                    fi
                done
                printf '%s\\n' "$*" >> "$FAKE_CALL_LOG"
                exec sleep 0.18
                """,
            )
            config = self._config(
                root / "config.json", ["FirstDict", "SecondDict"], 200, 250
            )
            client = SdcvClient(executable=str(fake), timeout=0.2)
            client.environment["FAKE_CALL_LOG"] = str(call_log)
            started = time.monotonic()
            result, _vault = lookup("word", config_path=config, client=client)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 0.8)
            self.assertEqual(result["error"]["code"], "lookup_timeout")
            self.assertIn("lookup_budget_exhausted", result["warnings"])
            self.assertEqual(result["incomplete_modes"], ["en"])
            self.assertEqual(len(call_log.read_text(encoding="utf-8").splitlines()), 2)

    def test_result_returned_after_overall_deadline_is_rejected(self):
        now = 1_000_000_000
        observed_timeout: list[float] = []

        def clock_ns() -> int:
            return now

        def late_runner(argv, **kwargs):
            nonlocal now
            observed_timeout.append(kwargs["timeout"])
            now += 200_000_000
            return subprocess.CompletedProcess(
                argv,
                0,
                '[{"dict":"LateDict","word":"word","definition":"late"}]\n',
                "",
            )

        client = SdcvClient(
            executable="/bin/true",
            timeout=1.0,
            runner=late_runner,
            clock_ns=clock_ns,
        )
        client.deadline_ns = now + 100_000_000
        result = client._run(["/bin/true"])
        self.assertIsNone(result)
        self.assertTrue(client.budget_exhausted)
        self.assertAlmostEqual(observed_timeout[0], 0.1)


class SdcvBoundedProtocolTests(unittest.TestCase):
    def test_sustained_stderr_cap_kills_and_reaps_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            parent_pid_file = root / "parent.pid"
            child_pid_file = root / "child.pid"
            producer = root / "stderr-producer"
            producer.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import os
                    import pathlib
                    import time

                    pathlib.Path(os.environ["PARENT_PID_FILE"]).write_text(
                        str(os.getpid()), encoding="ascii"
                    )
                    child = os.fork()
                    if child == 0:
                        pathlib.Path(os.environ["CHILD_PID_FILE"]).write_text(
                            str(os.getpid()), encoding="ascii"
                        )
                        chunk = b"x" * (64 * 1024)
                        while True:
                            os.write(2, chunk)
                    while True:
                        time.sleep(1)
                    """
                ),
                encoding="utf-8",
            )
            producer.chmod(0o755)
            environment = os.environ.copy()
            environment.update(
                {
                    "PARENT_PID_FILE": str(parent_pid_file),
                    "CHILD_PID_FILE": str(child_pid_file),
                }
            )

            run, _stdout = run_bounded_protocol(
                name="sustained-stderr",
                argv=[str(producer)],
                environment=environment,
                query="word",
                timeout_seconds=0.25,
            )

            self.assertEqual(run["termination_reason"], "stderr_cap")
            self.assertEqual(run["returncode"], -signal.SIGKILL)
            self.assertEqual(
                [
                    decision
                    for decision in run["runner_decisions"]
                    if decision
                    in {"timeout", "cancelled", "stdout_cap", "stderr_cap", "wait_timeout"}
                ],
                ["stderr_cap"],
            )
            self.assertEqual(run["stderr_stored_bytes"], STDERR_CAP_BYTES)
            self.assertGreater(run["stderr_bytes"], STDERR_CAP_BYTES)
            self.assertLessEqual(run["stderr_bytes"], STDERR_CAP_BYTES + 1)
            self.assertTrue(run["process_group_reaped"])
            for pid_file in (parent_pid_file, child_pid_file):
                pid = int(pid_file.read_text(encoding="ascii"))
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)


class StdinAdapterTests(unittest.TestCase):
    def test_stderr_cap_is_reported_distinctly_and_stops_followup_queries(self):
        calls = []

        def protocol_runner(**kwargs):
            calls.append(kwargs)
            return (
                {
                    "returncode": -9,
                    "termination_reason": "stderr_cap",
                    "stdout_bytes": 0,
                    "stderr_bytes": STDERR_CAP_BYTES + 1,
                    "choice_prompt_count": 0,
                    "process_group_reaped": True,
                },
                b"",
            )

        client = SdcvClient(
            executable="/bin/true",
            protocol_runner=protocol_runner,
        )
        entries, warning = client.query(
            {"name": "FixtureDict", "allow_related": False},
            "word",
        )
        self.assertEqual(entries, [])
        self.assertEqual(warning, "sdcv_stderr_cap")
        self.assertEqual(len(calls), 1)

    def test_sdcv_query_is_a_protocol_payload_not_an_argv_or_environment_value(self):
        calls = []

        def protocol_runner(**kwargs):
            calls.append(kwargs)
            query = kwargs["query"]
            payload = json.dumps(
                [{"dict": "FixtureDict", "word": query, "definition": "exact"}],
                ensure_ascii=False,
            ).encode("utf-8")
            stdout = b"Enter word or phrase: " + query.encode("utf-8") + b"\n" + payload + b"\nEnter word or phrase: \n"
            return (
                {
                    "returncode": 0,
                    "termination_reason": None,
                    "stdout_bytes": len(stdout),
                    "choice_prompt_count": 0,
                    "process_group_reaped": True,
                },
                stdout,
            )

        query = "private $(query) 日本語"
        client = SdcvClient(
            executable="/bin/true",
            protocol_runner=protocol_runner,
        )
        entries, warning = client.query(
            {"name": "FixtureDict", "allow_related": False},
            query,
        )
        self.assertIsNone(warning)
        self.assertEqual(entries[0]["word"], query)
        self.assertEqual(calls[0]["query"], query)
        self.assertNotIn(query, calls[0]["argv"])
        self.assertNotIn(query, calls[0]["environment"].values())
        self.assertEqual(calls[0]["environment"]["SDCV_HISTFILE"], "/dev/null")
        self.assertEqual(calls[0]["environment"]["SDCV_HISTSIZE"], "0")

    def test_related_candidate_protocol_uses_the_gate_proven_choice_frame(self):
        choices = []

        def protocol_runner(**kwargs):
            query = kwargs["query"]
            choices.append(kwargs["choice"])
            if query.startswith("/"):
                stdout = (
                    b"Enter word or phrase: /wrod\n"
                    b"[0)FixtureDict-->word\n"
                    b"Your choice[-1 to abort]: 0\n"
                    b'{"dict":"FixtureDict","word":"word","definition":"exact"}]\n'
                    b"Enter word or phrase: \n"
                )
                prompt_count = 1
            elif query == "word":
                stdout = (
                    b"Enter word or phrase: word\n"
                    b'[{"dict":"FixtureDict","word":"word","definition":"exact"}]\n'
                    b"Enter word or phrase: \n"
                )
                prompt_count = 0
            else:
                stdout = (
                    b"Enter word or phrase: wrod\n[]\n"
                    b"Enter word or phrase: \n"
                )
                prompt_count = 0
            return (
                {
                    "returncode": 0,
                    "termination_reason": None,
                    "stdout_bytes": len(stdout),
                    "choice_prompt_count": prompt_count,
                    "process_group_reaped": True,
                },
                stdout,
            )

        client = SdcvClient(executable="/bin/true", protocol_runner=protocol_runner)
        entries, warning = client.query(
            {"name": "FixtureDict", "allow_related": False},
            "wrod",
        )
        self.assertIsNone(warning)
        self.assertEqual([entry["word"] for entry in entries], ["word"])
        self.assertEqual(choices, [None, 0, None])

    @staticmethod
    def _headword_protocol_runner(headwords, calls):
        """Fake sdcv: exact search hits `headwords`; fuzzy lists all of them."""

        def protocol_runner(**kwargs):
            query = kwargs["query"]
            calls.append((query, kwargs["choice"]))
            head = f"Enter word or phrase: {query}\n".encode("utf-8")
            tail = b"\nEnter word or phrase: \n"
            if query.startswith("/"):
                options = "".join(
                    f"{index})FixtureDict-->{word}\n" for index, word in enumerate(headwords)
                )
                first = json.dumps(
                    {"dict": "FixtureDict", "word": headwords[0], "definition": "first"},
                    ensure_ascii=False,
                )
                stdout = head + f"[{options}Your choice[-1 to abort]: 0\n{first}]".encode("utf-8") + tail
                prompt_count = 1
            else:
                found = [
                    {"dict": "FixtureDict", "word": word, "definition": f"def {word}"}
                    for word in headwords
                    if word == query
                ]
                stdout = head + json.dumps(found, ensure_ascii=False).encode("utf-8") + tail
                prompt_count = 0
            return (
                {
                    "returncode": 0,
                    "termination_reason": None,
                    "stdout_bytes": len(stdout),
                    "choice_prompt_count": prompt_count,
                    "process_group_reaped": True,
                },
                stdout,
            )

        return protocol_runner

    def test_exact_only_uncased_query_runs_one_sdcv_process(self):
        # A CJK query has no case/NFKC variants, so an exact-only source needs
        # only its exact search; fuzzy candidates would all be discarded.
        calls = []
        runner = self._headword_protocol_runner(["春", "春天", "春節", "青春"], calls)
        client = SdcvClient(executable="/bin/true", protocol_runner=runner)
        entries, warning = client.query({"name": "FixtureDict"}, "春", candidates="variants")
        self.assertIsNone(warning)
        self.assertEqual([entry["word"] for entry in entries], ["春"])
        self.assertEqual(calls, [("春", None)])

    def test_exact_only_cased_query_fetches_only_casefold_variants(self):
        calls = []
        runner = self._headword_protocol_runner(["Linux", "Linum", "lignum", "LINUX"], calls)
        client = SdcvClient(executable="/bin/true", protocol_runner=runner)
        entries, warning = client.query({"name": "FixtureDict"}, "linux", candidates="variants")
        self.assertIsNone(warning)
        self.assertEqual(sorted(entry["word"] for entry in entries), ["LINUX", "Linux"])
        fetched = [query for query, choice in calls if not query.startswith("/")]
        self.assertEqual(fetched, ["linux", "Linux", "LINUX"])

    def test_fallback_candidates_fetch_everything_only_without_an_exact_entry(self):
        calls = []
        runner = self._headword_protocol_runner(["Linum", "Cinura", "jinx"], calls)
        client = SdcvClient(executable="/bin/true", protocol_runner=runner)
        entries, _warning = client.query({"name": "FixtureDict"}, "Linux", candidates="fallback")
        self.assertEqual([entry["word"] for entry in entries], ["Linum", "Cinura", "jinx"])

        calls.clear()
        runner = self._headword_protocol_runner(["Linux", "Linum", "Cinura"], calls)
        client = SdcvClient(executable="/bin/true", protocol_runner=runner)
        entries, _warning = client.query({"name": "FixtureDict"}, "Linux", candidates="fallback")
        self.assertEqual([entry["word"] for entry in entries], ["Linux"])
        self.assertEqual([query for query, _choice in calls], ["Linux", "/Linux"])

    def test_lookup_passes_candidate_policy_from_source_policy(self):
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "sources": [
                        {"name": "Exact", "when": "any", "exact_only": True},
                        {"name": "Fuzzy", "when": "any", "exact_only": False},
                    ]
                }
            },
        }
        client = FakeClient(installed=["Exact", "Fuzzy"])
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            lookup("word", config_path=path, client=client)
            v1 = {"version": 1, "modes": {"en": {"sources": [
                {"name": "Exact", "when": "any", "exact_only": True, "allow_related": True},
            ]}}}
            path.write_text(json.dumps(v1), encoding="utf-8")
            lookup("word", config_path=path, client=client)
        self.assertEqual(
            client.candidate_policies,
            [("Exact", "variants"), ("Fuzzy", "all"), ("Exact", "fallback")],
        )

    def test_v1_config_allow_related_keeps_related_row(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config.json"
            sources = [
                {"name": "Gcide", "when": "any", "exact_only": True, "allow_related": True},
                {"name": "Wikt", "when": "any", "exact_only": True, "allow_related": False},
                {"name": "Moe", "when": "cjk", "exact_only": False, "allow_related": False},
            ]
            for version in (1, 2):
                path.write_text(json.dumps({"version": version, "modes": {"en-en": {"sources": sources}}}),
                                encoding="utf-8")
                config, metadata = load_config(path)
                policy = [source_exact_only(source) for source in config["modes"]["en-en"]["sources"]]
                if version == 1:
                    self.assertEqual(policy, [False, True, True])
                    self.assertEqual(metadata["legacy_related_policy"], "v1_allow_related")
                else:
                    self.assertEqual(policy, [True, True, False])
                    self.assertNotIn("legacy_related_policy", metadata)

    def test_exact_homograph_prompt_is_aborted_and_every_entry_fetched(self):
        # words.hk lists 為 (wai4, wai6) behind a choice prompt even for an
        # exact search; an unanswered prompt used to block until timeout.
        calls = []
        options = b"[0)FixtureDict-->\xe7\x82\xba\n1)FixtureDict-->\xe7\x82\xba\n"
        head = "Enter word or phrase: 為\n".encode("utf-8")

        def protocol_runner(**kwargs):
            query, choice = kwargs["query"], kwargs["choice"]
            calls.append((query, choice))
            if query.startswith("/"):
                stdout = "Enter word or phrase: /為\n[]\nEnter word or phrase: \n".encode("utf-8")
                return {"returncode": 0, "termination_reason": None, "stdout_bytes": len(stdout),
                        "choice_prompt_count": 0, "process_group_reaped": True}, stdout
            if choice is None:
                stdout = head + options + b"Your choice[-1 to abort]: -1\n]\nEnter word or phrase: \n"
                return {"returncode": 0, "termination_reason": None, "stdout_bytes": len(stdout),
                        "choice_prompt_count": 1, "choice_aborted": True,
                        "process_group_reaped": True}, stdout
            entry = json.dumps({"dict": "FixtureDict", "word": "為", "definition": f"wai{choice}"},
                               ensure_ascii=False).encode("utf-8")
            stdout = (head + options + f"Your choice[-1 to abort]: {choice}\n".encode("ascii")
                      + entry + b"]\nEnter word or phrase: \n")
            return {"returncode": 0, "termination_reason": None, "stdout_bytes": len(stdout),
                    "choice_prompt_count": 1, "process_group_reaped": True}, stdout

        client = SdcvClient(executable="/bin/true", protocol_runner=protocol_runner)
        entries, warning = client.query({"name": "FixtureDict", "allow_related": False}, "為")
        self.assertIsNone(warning)
        self.assertEqual([entry["definition"] for entry in entries], ["wai0", "wai1"])
        self.assertEqual([choice for query, choice in calls if not query.startswith("/")], [None, 0, 1])

    def test_unanswered_choice_prompt_is_aborted_by_protocol_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_shell(
                pathlib.Path(directory) / "homograph-sdcv",
                """
                printf 'Enter word or phrase: '
                read -r word
                printf '%s\\n[0)FixtureDict-->%s\\n1)FixtureDict-->%s\\n' "$word" "$word" "$word"
                printf 'Your choice[-1 to abort]: '
                read -r choice
                printf '%s\\n]\\n' "$choice"
                printf 'Enter word or phrase: '
                read -r rest || true
                printf '\\n'
                """,
            )
            started = time.monotonic()
            run, stdout = run_bounded_protocol(
                name="sdcv", argv=[str(fake)], environment=dict(os.environ),
                query="為", choice=None, timeout_seconds=2.0,
            )
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertIsNone(run["termination_reason"])
            self.assertTrue(run["choice_aborted"])
            parsed = parse_protocol_stdout(stdout, query="為", choice=-1)
            self.assertEqual(parsed["entries"], [])
            self.assertEqual(len(parsed["options"]), 2)

    def test_external_tokenizer_receives_query_only_on_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            argv_log = root / "argv"
            stdin_log = root / "stdin"
            tokenizer = write_shell(
                root / "tokenizer",
                """
                printf '%s\n' "$*" > "$TOKENIZER_ARGV_LOG"
                IFS= read -r query
                printf '%s' "$query" > "$TOKENIZER_STDIN_LOG"
                printf '{"tokens":["%s"]}\n' "$query"
                """,
            )
            query = "私密查詢"
            environment = {
                "DANK_LOOKUP_TOKENIZER": str(tokenizer),
                "TOKENIZER_ARGV_LOG": str(argv_log),
                "TOKENIZER_STDIN_LOG": str(stdin_log),
            }
            with mock.patch.dict(os.environ, environment, clear=False):
                tokens, engine, warning = _segment(
                    query,
                    detect_features(query),
                    {},
                )
            self.assertEqual(tokens, [query])
            self.assertEqual(engine, "external-tokenizer")
            self.assertIsNone(warning)
            self.assertEqual(stdin_log.read_text(encoding="utf-8"), query)
            argv = argv_log.read_text(encoding="utf-8")
            self.assertIn("--stdin", argv)
            self.assertNotIn(query, argv)

    def test_external_tokenizer_streams_stdout_and_stderr_caps_then_reaps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            tokenizer = root / "tokenizer"
            tokenizer.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import os
                    import pathlib
                    import sys

                    sys.stdin.readline()
                    pid = os.getpid()
                    pathlib.Path(os.environ["TOKENIZER_PID_FILE"]).write_text(str(pid), encoding="ascii")
                    progress = pathlib.Path(os.environ["TOKENIZER_PROGRESS_FILE"])
                    progress_fd = os.open(progress, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    output = 2 if os.environ["TOKENIZER_STREAM"] == "stderr" else 1
                    chunk = b"x" * (64 * 1024)
                    written = 0
                    while True:
                        os.write(output, chunk)
                        written += len(chunk)
                        os.write(progress_fd, f"{written}\\n".encode("ascii"))
                    """
                ),
                encoding="utf-8",
            )
            tokenizer.chmod(0o755)
            for stream in ("stdout", "stderr"):
                with self.subTest(stream=stream):
                    pid_file = root / f"{stream}.pid"
                    progress_file = root / f"{stream}.progress"
                    environment = {
                        "DANK_LOOKUP_TOKENIZER": str(tokenizer),
                        "TOKENIZER_PID_FILE": str(pid_file),
                        "TOKENIZER_PROGRESS_FILE": str(progress_file),
                        "TOKENIZER_STREAM": stream,
                    }
                    started = time.monotonic()
                    with mock.patch.dict(os.environ, environment, clear=False):
                        tokens, engine, warning = _segment(
                            "私密查詢",
                            detect_features("私密查詢"),
                            {},
                            timeout_seconds=2.0,
                        )
                    duration = time.monotonic() - started
                    self.assertLess(
                        duration,
                        1.5,
                        f"{stream} reached timeout instead of its byte cap",
                    )
                    self.assertNotEqual(engine, "external-tokenizer")
                    self.assertIsNotNone(warning)
                    self.assertTrue(tokens)
                    pid = int(pid_file.read_text(encoding="ascii"))
                    self.assertFalse(pathlib.Path(f"/proc/{pid}").exists())
                    observed = max(
                        int(line)
                        for line in progress_file.read_text(encoding="ascii").splitlines()
                        if line.isdigit()
                    )
                    self.assertGreaterEqual(observed, 896 * 1024)
                    self.assertLessEqual(observed, 2 * 1024 * 1024)


FAKE_SESSION_SDCV = """
# Interactive fake sdcv: --list-dicts, else prompt/echo/JSON until stdin EOF.
# "/q" lists ten candidates behind a choice prompt; "為" has two homographs.
for argument do
    if [ "$argument" = "--list-dicts" ]; then
        printf "%s\\n" "Dictionary's name   Word count" "Gcide    1" "WordNet    1"
        exit 0
    fi
done
dict=Gcide
previous=""
for argument do
    [ "$previous" = "--use-dict" ] && dict=$argument
    previous=$argument
done
printf '%s %s\\n' "$$" "$*" >> "$FAKE_CALL_LOG"
while :; do
    printf 'Enter word or phrase: '
    IFS= read -r query || { printf '\\n'; exit 0; }
    printf '%s\\n' "$query"
    case "$query" in
        /*)
            word=${query#/}
            printf '['
            index=0
            while [ $index -lt 10 ]; do
                printf '%s)%s-->%s%s\\n' $index "$dict" "$word" $index
                index=$((index+1))
            done
            printf 'Your choice[-1 to abort]: '
            IFS= read -r choice || exit 0
            printf '%s\\n' "$choice"
            if [ "$choice" = "-1" ]; then printf ']\\n'
            else printf '{"dict":"%s","word":"%s%s","definition":"fuzzy"}]\\n' "$dict" "$word" "$choice"; fi
            ;;
        為)
            printf '[0)%s-->為\\n1)%s-->為\\nYour choice[-1 to abort]: ' "$dict" "$dict"
            IFS= read -r choice || exit 0
            printf '%s\\n' "$choice"
            if [ "$choice" = "-1" ]; then printf ']\\n'
            else printf '{"dict":"%s","word":"為","definition":"wai%s"}]\\n' "$dict" "$choice"; fi
            ;;
        slow)
            sleep 5
            ;;
        Linux)
            printf '[{"dict":"%s","word":"Linux","definition":"os"}]\\n' "$dict"
            ;;
        Linux[0-9])
            printf '[{"dict":"%s","word":"%s","definition":"candidate"}]\\n' "$dict" "$query"
            ;;
        *)
            printf '[]\\n'
            ;;
    esac
done
"""


class SdcvSyntaxFramePlanningTests(unittest.TestCase):
    """Pure-function unit tests for sdcv query normalisation and frame builders."""

    def test_normalise_folds_whitespace_without_nfkc(self):
        self.assertEqual(normalise_sdcv_query("  hello\t\r\nworld  "), ("hello world", None))
        self.assertEqual(
            normalise_sdcv_query("a\x0bb\x0cc\u0085d\u2028e\u2029f"),
            ("a b c d e f", None),
        )
        # Combining marks, polytonic Greek, and compatibility characters must not be NFKC-rewritten.
        for sample in (
            "e\u0301",
            "\u00e9",
            "\u1f04\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2",
            "\u03b1\u0313\u0301\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2",
            "\u1fbe",
            "\uff0a\uff1f",
            "\u2126",
        ):
            self.assertEqual(normalise_sdcv_query(sample), (sample, None))

    def test_normalise_rejects_control_characters_and_empty(self):
        for bad in ("\x00", "a\x00b", "\x04", "\x1b[A", "a\x07b", "a\x7fb", "\x80", "\x9f", "  \x1b  "):
            self.assertEqual(normalise_sdcv_query(bad), (None, "control_character"), msg=repr(bad))
        for empty in ("", "   ", "\t\n\r\x0b\x0c\u0085\u2028\u2029"):
            self.assertEqual(normalise_sdcv_query(empty), (None, "empty_after_normalise"), msg=repr(empty))

    def test_plan_exact_frame_rejects_sdcv_meta_syntax(self):
        for rejected in ("*", "?", "a*b", "a?b", r"\*", r"\?", r"a\*b", "/x", "|x", "  /x", "\t|x"):
            self.assertEqual(plan_exact_frame(rejected), (None, "unsupported_query_syntax"), msg=repr(rejected))

    def test_plan_exact_frame_allows_literals_and_fullwidth(self):
        for allowed in (r"a\b", "a\\", "\\", "x/y", "x|y", "＊", "？", "a＊b", "a？b", "Linux", "run"):
            self.assertEqual(plan_exact_frame(allowed), (allowed, None), msg=repr(allowed))
        self.assertEqual(plan_exact_frame("  x/y\tz  "), ("x/y z", None))

    def test_plan_exact_frame_enforces_byte_limit(self):
        exact_limit = "a" * MAX_SDCV_QUERY_BYTES
        self.assertEqual(plan_exact_frame(exact_limit), (exact_limit, None))
        self.assertEqual(
            plan_exact_frame("a" * (MAX_SDCV_QUERY_BYTES + 1)),
            (None, "query_too_long_for_backend"),
        )
        # Multi-byte UTF-8: 1366 * 3 = 4098 bytes > 4096 even though chars < 4096.
        self.assertEqual(plan_exact_frame("漢" * 1365), ("漢" * 1365, None))
        self.assertEqual(plan_exact_frame("漢" * 1366), (None, "query_too_long_for_backend"))

    def test_build_fuzzy_frame_prefixes_without_escaping(self):
        self.assertEqual(build_fuzzy_frame("Linux"), ("/Linux", None))
        self.assertEqual(build_fuzzy_frame("  a\tb  "), ("/a b", None))
        self.assertEqual(build_fuzzy_frame("a*b"), ("/a*b", None))
        self.assertEqual(build_fuzzy_frame("a?b"), ("/a?b", None))
        self.assertEqual(build_fuzzy_frame("/x"), ("//x", None))
        self.assertEqual(build_fuzzy_frame("|x"), ("/|x", None))
        self.assertEqual(build_fuzzy_frame("＊？"), ("/＊？", None))
        self.assertEqual(build_fuzzy_frame("\x1b[A"), (None, "control_character"))
        self.assertEqual(build_fuzzy_frame(" \n\t "), (None, "empty_after_normalise"))
        self.assertEqual(
            build_fuzzy_frame("a" * MAX_SDCV_QUERY_BYTES),
            (None, "query_too_long_for_backend"),
        )
        self.assertEqual(
            build_fuzzy_frame("a" * (MAX_SDCV_QUERY_BYTES - 1)),
            ("/" + "a" * (MAX_SDCV_QUERY_BYTES - 1), None),
        )

    def test_session_ask_rejects_unsafe_raw_frames(self):
        session = SdcvSession(name="sdcv", argv=["/bin/true"], environment={})
        for bad in ("", "a\nb", "a\rb", "a\tb", "\x00", "\x04", "\x1b[A", "\u0085", "\u2028", "\u2029", "|x"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                session.ask(bad)
        self.assertEqual(session.starts, 0)


@unittest.skipUnless(
    subprocess.run(["which", "sdcv"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    "real sdcv binary required",
)
class SdcvSyntaxBoundaryAndSessionTests(unittest.TestCase):
    """End-to-end boundary (B01-B26) and same-session interference (S1-S6) tests against real sdcv."""

    BOOK = "DANK_SYNTAX_BOUNDARY"

    @classmethod
    def setUpClass(cls):
        from probe_sdcv_syntax import build_stardict_sorted_dictionary

        cls._tempdir = tempfile.TemporaryDirectory(prefix="dank-syntax-e2e-")
        cls.root = pathlib.Path(cls._tempdir.name)
        cls.data_dir = cls.root / "stardict"
        dic_dir = cls.data_dir / "dic"
        dic_dir.mkdir(parents=True, mode=0o700)
        build_stardict_sorted_dictionary(
            dic_dir,
            {
                "bookname": cls.BOOK,
                "sametypesequence": "m",
                "entries": [
                    {"word": "*", "definition": "def-star"},
                    {"word": "?", "definition": "def-qmark"},
                    {"word": "a*b", "definition": "def-a-star-b"},
                    {"word": "a?b", "definition": "def-a-qmark-b"},
                    {"word": "a\\b", "definition": "def-a-bs-b"},
                    {"word": "a\\", "definition": "def-a-trailing-bs"},
                    {"word": "/x", "definition": "def-slash-x"},
                    {"word": "|x", "definition": "def-pipe-x"},
                    {"word": "x/y", "definition": "def-x-slash-y"},
                    {"word": "x|y", "definition": "def-x-pipe-y"},
                    {"word": "＊", "definition": "def-fullwidth-star"},
                    {"word": "？", "definition": "def-fullwidth-qmark"},
                    {"word": "a b", "definition": "def-a-space-b"},
                    {"word": "ab", "definition": "def-ab-no-space"},
                    {"word": "a b c", "definition": "def-a-b-c"},
                    {"word": "a b c d", "definition": "def-a-b-c-d"},
                    {"word": "axb", "definition": "def-axb"},
                    {"word": "Linux", "definition": "def-Linux"},
                    {"word": "run", "definition": "def-run"},
                    {"word": "runs", "definition": "def-runs"},
                    {"word": "dup", "definition": "def-dup-one"},
                    {"word": "dup", "definition": "def-dup-two"},
                    {"word": "e\u0301", "definition": "def-e-nfd"},
                    {"word": "\u00e9", "definition": "def-e-nfc"},
                    {"word": "\u1f04\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "definition": "def-anthropos-nfc"},
                    {"word": "\u03b1\u0313\u0301\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "definition": "def-anthropos-nfd"},
                    {"word": "\u1fbe", "definition": "def-prosgegrammeni"},
                ],
            },
        )
        cls.source = {"name": cls.BOOK, "data_dir": str(cls.data_dir), "exact_only": True}
        cls.source_related = {"name": cls.BOOK, "data_dir": str(cls.data_dir), "exact_only": False}
        cls.config_path = cls.root / "config.json"
        cls.config_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "stardict_data_dir": [str(cls.data_dir)],
                    "modes": {
                        "all": {
                            "label": "All",
                            "enabled": True,
                            "default_for": ["latin", "greek", "han", "unknown"],
                            "sources": [
                                {"name": cls.BOOK, "when": "any", "exact_only": True, "allow_related": False}
                            ],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls):
        cls._tempdir.cleanup()

    def _client(self) -> SdcvClient:
        return SdcvClient(timeout=3.0, data_dirs=[str(self.data_dir)])

    def test_boundaries_b01_to_b11_syntax_and_literals(self):
        client = self._client()
        try:
            # B01-B04, B07: rejected with unsupported_query_syntax, no session spawned.
            for bad in ("*", "?", "a*b", "a?b", r"\*", r"\?", "/x", "|x"):
                entries, warning = client.query(self.source_related, bad, candidates="all")
                self.assertEqual(entries, [], msg=repr(bad))
                self.assertEqual(warning, "unsupported_query_syntax", msg=repr(bad))
            self.assertEqual(client._sessions, {})

            # B05, B06, B08-B11: exact literal hits.
            for word, expected_def in (
                (r"a\b", "def-a-bs-b"),
                ("a\\", "def-a-trailing-bs"),
                ("x/y", "def-x-slash-y"),
                ("x|y", "def-x-pipe-y"),
                ("＊", "def-fullwidth-star"),
                ("？", "def-fullwidth-qmark"),
            ):
                entries, warning = client.query(self.source, word, candidates="variants")
                self.assertIsNone(warning, msg=repr(word))
                self.assertEqual([e["word"] for e in entries], [word], msg=repr(word))
                self.assertEqual(entries[0]["definition"].strip(), expected_def, msg=repr(word))
        finally:
            self.assertIsNone(client.close())

    def test_boundaries_b12_to_b21_whitespace_controls_and_detector_isolation(self):
        client = self._client()
        try:
            # B12-B16: whitespace folding hits space-separated headwords.
            for raw, expected_word, expected_def in (
                ("a\tb", "a b", "def-a-space-b"),
                ("a\nb", "a b", "def-a-space-b"),
                ("a\r\nb", "a b", "def-a-space-b"),
                ("a\x0bb\x0cc", "a b c", "def-a-b-c"),
                ("a\u0085b\u2028c\u2029d", "a b c d", "def-a-b-c-d"),
            ):
                entries, warning = client.query(self.source, raw, candidates="variants")
                self.assertIsNone(warning, msg=repr(raw))
                self.assertEqual([e["word"] for e in entries], [expected_word], msg=repr(raw))
                self.assertEqual(entries[0]["definition"].strip(), expected_def, msg=repr(raw))

            # B13 lookup() preserves raw query/title and keeps detect_data() multi-line rejection intact.
            res_multi, _ = lookup("a\nb", config_path=self.config_path)
            self.assertEqual(res_multi["query"], "a\nb")
            self.assertEqual(res_multi["title"], "a\nb")
            self.assertEqual(res_multi["available_modes"], ["all"])
            self.assertIn("def-a-space-b", res_multi["body"])

            res_date_multi, _ = lookup("2026-11-28\n2026-11-29", config_path=self.config_path)
            self.assertEqual(res_date_multi["detections"], [])

            # B17: empty after normalise.
            for empty in ("", "   ", "\t\n\r\u2028\u2029"):
                entries, warning = client.query(self.source, empty, candidates="variants")
                self.assertEqual(entries, [])
                self.assertEqual(warning, "empty_after_normalise")

            # B18-B21: control characters.
            for ctrl in ("\x00", "a\x00b", "\x04", "\x1b[A", "\x07", "\x7f", "\x80", "\x9f"):
                entries, warning = client.query(self.source, ctrl, candidates="variants")
                self.assertEqual(entries, [], msg=repr(ctrl))
                self.assertEqual(warning, "control_character", msg=repr(ctrl))
        finally:
            self.assertIsNone(client.close())

    def test_boundaries_b22_to_b26_length_unicode_homograph_and_candidate_skip(self):
        client = self._client()
        try:
            # B22: byte limit enforcement and safe near-limit pass-through with COLUMNS=32768.
            entries, warning = client.query(self.source, "a" * (MAX_SDCV_QUERY_BYTES + 1), candidates="variants")
            self.assertEqual((entries, warning), ([], "query_too_long_for_backend"))
            entries, warning = client.query(self.source, "漢" * 1366, candidates="variants")
            self.assertEqual((entries, warning), ([], "query_too_long_for_backend"))

            entries, warning = client.query(self.source, "a" * (MAX_SDCV_QUERY_BYTES - 1), candidates="variants")
            self.assertEqual((entries, warning), ([], None))
            entries, warning = client.query(self.source, "漢" * 1365, candidates="variants")
            self.assertEqual((entries, warning), ([], None))

            # B23-B25: combining marks and polytonic Greek preserved without NFKC.
            for word, expected_def in (
                ("e\u0301", "def-e-nfd"),
                ("\u00e9", "def-e-nfc"),
                ("\u1f04\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "def-anthropos-nfc"),
                ("\u03b1\u0313\u0301\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "def-anthropos-nfd"),
                ("\u1fbe", "def-prosgegrammeni"),
            ):
                entries, warning = client.query(self.source, word, candidates="variants")
                self.assertIsNone(warning, msg=repr(word))
                self.assertEqual([e["word"] for e in entries], [word], msg=repr(word))
                self.assertEqual(entries[0]["definition"].strip(), expected_def, msg=repr(word))

            # B26: homograph returns both entries; fuzzy candidates with unsafe headwords are silently skipped.
            entries, warning = client.query(self.source, "dup", candidates="variants")
            self.assertIsNone(warning)
            self.assertEqual(sorted(e["definition"].strip() for e in entries), ["def-dup-one", "def-dup-two"])

            entries, warning = client.query(self.source_related, "axb", candidates="all")
            self.assertIsNone(warning)
            returned_words = {e["word"] for e in entries}
            self.assertIn("axb", returned_words)
            self.assertNotIn("a*b", returned_words)
            self.assertNotIn("a?b", returned_words)
            skipped_words = {item["word"] for item in client.skipped_candidates}
            self.assertTrue(skipped_words & {"a*b", "a?b", "/x", "|x"})
        finally:
            self.assertIsNone(client.close())

    def test_same_session_interference_s1_to_s6(self):
        # S1: Linux -> rejected syntax -> Linux (1 process)
        c1 = self._client()
        try:
            e1, w1 = c1.query(self.source, "Linux", candidates="variants")
            self.assertIsNone(w1)
            self.assertEqual([e["word"] for e in e1], ["Linux"])
            for bad in ("*", "?", "/x", "|x"):
                self.assertEqual(c1.query(self.source, bad, candidates="variants"), ([], "unsupported_query_syntax"))
            e2, w2 = c1.query(self.source, "Linux", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["Linux"])
        finally:
            self.assertIsNone(c1.close())
        self.assertEqual(len(c1.session_log), 1)
        self.assertEqual(c1.session_log[0]["session_starts"], 1)

        # S2: Linux -> Ctrl-D (\x04) -> Linux (process does not exit)
        c2 = self._client()
        try:
            c2.query(self.source, "Linux", candidates="variants")
            self.assertEqual(c2.query(self.source, "\x04", candidates="variants"), ([], "control_character"))
            e2, w2 = c2.query(self.source, "Linux", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["Linux"])
        finally:
            self.assertIsNone(c2.close())
        self.assertEqual(c2.session_log[0]["session_starts"], 1)

        # S3: Linux -> Up arrow (\x1b[A) -> run (no readline history replay)
        c3 = self._client()
        try:
            c3.query(self.source, "Linux", candidates="variants")
            self.assertEqual(c3.query(self.source, "\x1b[A", candidates="variants"), ([], "control_character"))
            e2, w2 = c3.query(self.source, "run", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["run"])
        finally:
            self.assertIsNone(c3.close())
        self.assertEqual(c3.session_log[0]["session_starts"], 1)

        # S4: Linux -> multiline folded "a\nb" -> run (no frame desync)
        c4 = self._client()
        try:
            c4.query(self.source, "Linux", candidates="variants")
            em, wm = c4.query(self.source, "a\nb", candidates="variants")
            self.assertIsNone(wm)
            self.assertEqual([e["word"] for e in em], ["a b"])
            e2, w2 = c4.query(self.source, "run", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["run"])
        finally:
            self.assertIsNone(c4.close())
        self.assertEqual(c4.session_log[0]["session_starts"], 1)

        # S5: Linux -> 4095B query (4096B fuzzy frame) -> rejected 4097B query -> run (no scroll corruption)
        c5 = self._client()
        try:
            c5.query(self.source, "Linux", candidates="variants")
            self.assertEqual(c5.query(self.source, "b" * (MAX_SDCV_QUERY_BYTES - 1), candidates="variants"), ([], None))
            self.assertEqual(
                c5.query(self.source, "b" * (MAX_SDCV_QUERY_BYTES + 1), candidates="variants"),
                ([], "query_too_long_for_backend"),
            )
            e2, w2 = c5.query(self.source, "run", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["run"])
        finally:
            self.assertIsNone(c5.close())
        self.assertEqual(c5.session_log[0]["session_starts"], 1)

        # S6: Linux -> fuzzy with unsafe candidates skipped silently -> run (1 process, no warning)
        c6 = self._client()
        try:
            c6.query(self.source_related, "Linux", candidates="variants")
            ef, wf = c6.query(self.source_related, "axb", candidates="all")
            self.assertIsNone(wf)
            self.assertIn("axb", {e["word"] for e in ef})
            self.assertTrue(c6.skipped_candidates)
            e2, w2 = c6.query(self.source_related, "run", candidates="variants")
            self.assertIsNone(w2)
            self.assertEqual([e["word"] for e in e2], ["run"])
        finally:
            self.assertIsNone(c6.close())
        self.assertEqual(c6.session_log[0]["session_starts"], 1)


class SdcvSessionTests(unittest.TestCase):
    """One sdcv process answers several stdin frames (plan A batch session)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.directory.name)
        self.fake = write_shell(self.root / "session-sdcv", FAKE_SESSION_SDCV)
        self.call_log = self.root / "calls"
        self.environment = dict(os.environ, FAKE_CALL_LOG=str(self.call_log))

    def tearDown(self):
        self.directory.cleanup()

    def _processes(self):
        if not self.call_log.exists():
            return []
        return [line.split(" ", 1)[1] for line in self.call_log.read_text(encoding="utf-8").splitlines()]

    def test_session_serves_exact_choice_and_abort_frames_in_one_process(self):
        session = SdcvSession(name="sdcv", argv=[str(self.fake)], environment=self.environment)
        run, frame = session.ask("Linux", timeout_seconds=2.0)
        self.assertIsNone(run["termination_reason"])
        self.assertTrue(run["session_alive"])
        self.assertEqual(parse_frame(frame, query="Linux")["entries"][0]["definition"], "os")

        run, frame = session.ask("/Linux", choice=0, timeout_seconds=2.0)
        self.assertEqual(run["choice_prompt_count"], 1)
        parsed = parse_frame(frame, query="/Linux", choice=0)
        self.assertEqual([item["word"] for item in parsed["options"]][:2], ["Linux0", "Linux1"])
        self.assertEqual(parsed["entries"][0]["word"], "Linux0")

        run, frame = session.ask("為", timeout_seconds=2.0)
        self.assertTrue(run["choice_aborted"])
        parsed = parse_frame(frame, query="為", choice=-1)
        self.assertEqual(parsed["entries"], [])
        self.assertEqual(len(parsed["options"]), 2)

        run, frame = session.ask("為", choice=1, timeout_seconds=2.0)
        self.assertEqual(parse_frame(frame, query="為", choice=1)["entries"][0]["definition"], "wai1")

        closed = session.close()
        self.assertEqual(closed["returncode"], 0)
        self.assertIsNone(closed["termination_reason"])
        self.assertEqual(closed["session_frames"], 4)
        self.assertEqual(closed["session_starts"], 1)
        self.assertEqual(len(self._processes()), 1)

    def test_session_frame_timeout_kills_process_and_next_ask_restarts(self):
        session = SdcvSession(name="sdcv", argv=[str(self.fake)], environment=self.environment)
        started = time.monotonic()
        run, _frame = session.ask("slow", timeout_seconds=0.2)
        # 0.2 s frame timeout plus at most 1 s of process-group reap polling.
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(run["termination_reason"], "timeout")
        self.assertFalse(run["session_alive"])
        with self.assertRaises(ProcessLookupError):
            os.kill(run["pid"], 0)

        run, frame = session.ask("Linux", timeout_seconds=2.0)
        self.assertIsNone(run["termination_reason"])
        self.assertTrue(run["session_restarted"])
        self.assertEqual(parse_frame(frame, query="Linux")["entries"][0]["word"], "Linux")
        session.close()
        self.assertEqual(len(self._processes()), 2)

    def test_session_frame_stdout_cap_is_reported(self):
        session = SdcvSession(name="sdcv", argv=[str(self.fake)], environment=self.environment)
        run, _frame = session.ask("/Linux", choice=0, timeout_seconds=2.0, stdout_cap_bytes=16)
        self.assertEqual(run["termination_reason"], "stdout_cap")
        session.close()

    def test_client_runs_one_process_per_source_and_search_kind(self):
        # exact + ten fuzzy candidates + their exact re-queries used to cost
        # 12 processes per source; split sessions cost one per search kind.
        client = SdcvClient(executable=str(self.fake), timeout=2.0, fuzzy_in_exact_session=False)
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        entries, warning = client.query({"name": "Gcide", "exact_only": False}, "Linux", candidates="all")
        self.assertIsNone(warning)
        self.assertEqual([entry["word"] for entry in entries], ["Linux"] + [f"Linux{i}" for i in range(10)])
        self.assertEqual(
            self._processes(),
            [
                "--json --utf8-input --utf8-output --exact-search --use-dict Gcide",
                "--json --utf8-input --utf8-output --use-dict Gcide",
            ],
        )
        self.assertIsNone(client.close())
        self.assertEqual(client._sessions, {})
        self.assertEqual([log["session_frames"] for log in client.session_log], [11, 1])

    def test_client_shares_one_session_for_exact_and_fuzzy_frames_by_default(self):
        client = SdcvClient(executable=str(self.fake), timeout=2.0)
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        entries, warning = client.query({"name": "Gcide", "exact_only": False}, "Linux", candidates="all")
        client.close()
        self.assertIsNone(warning)
        self.assertEqual(len(entries), 11)
        self.assertEqual(self._processes(), ["--json --utf8-input --utf8-output --exact-search --use-dict Gcide"])

    def test_client_homographs_are_fetched_within_the_session(self):
        client = SdcvClient(executable=str(self.fake), timeout=2.0)
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        entries, warning = client.query({"name": "Gcide", "exact_only": True}, "為", candidates="variants")
        client.close()
        self.assertIsNone(warning)
        self.assertEqual([entry["definition"] for entry in entries], ["wai0", "wai1"])
        self.assertEqual(len(self._processes()), 1)

    def test_lookup_counts_processes_per_source_not_per_candidate(self):
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "label": "EN",
                    "default_for": ["latin"],
                    "sources": [
                        {"name": "Gcide", "when": "any", "exact_only": False},
                        {"name": "WordNet", "when": "any", "exact_only": False},
                    ],
                }
            },
        }
        path = self.root / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        client = SdcvClient(executable=str(self.fake), timeout=2.0)
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        result, _vault = lookup("Linux", config_path=path, client=client)
        self.assertIsNone(result["error"])
        self.assertEqual(result["available_modes"], ["en"])
        self.assertIn("Linux0", result["related_by_mode"]["en"]["body"])
        # One --exact-search session per source serves exact and fuzzy frames.
        self.assertEqual(
            self._processes(),
            [
                "--json --utf8-input --utf8-output --exact-search --use-dict Gcide",
                "--json --utf8-input --utf8-output --exact-search --use-dict WordNet",
            ],
        )
        self.assertEqual(client._sessions, {})

    def test_sessions_survive_across_queries_until_close(self):
        # Every token of a segmented lookup reuses the source's session.
        client = SdcvClient(executable=str(self.fake), timeout=2.0, fuzzy_in_exact_session=False)
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        for query in ("Linux", "Linux", "nothing"):
            client.query({"name": "Gcide", "exact_only": False}, query, candidates="all")
        self.assertEqual(len(client._sessions), 2)
        self.assertIsNone(client.close())
        self.assertEqual(len(self._processes()), 2)
        self.assertEqual(client._sessions, {})

        client = SdcvClient(
            executable=str(self.fake), timeout=2.0, session_scope="query", fuzzy_in_exact_session=False
        )
        client.environment["FAKE_CALL_LOG"] = str(self.call_log)
        client.query({"name": "Gcide", "exact_only": True}, "Linux", candidates="variants")
        self.assertEqual(client._sessions, {})
        self.assertEqual(len(self._processes()), 4)


class SdcvStdinProbeParserTests(unittest.TestCase):
    def test_exact_json_frame_has_unique_terminal_state(self):
        stdout = (
            b"Enter word or phrase: word\n"
            b'[{"dict":"Fixture","word":"word","definition":"exact"}]\n'
            b"Enter word or phrase: \n"
        )
        parsed = parse_protocol_stdout(stdout, query="word")
        self.assertEqual(parsed["entries"][0]["definition"], "exact")
        self.assertEqual(
            parsed["decisions"],
            [
                "main_prompt",
                "query_echo",
                "json_result",
                "terminal_main_prompt",
                "stdin_eof",
            ],
        )

    def test_fuzzy_option_frame_requires_explicit_choice_echo(self):
        stdout = (
            b"Enter word or phrase: /wrod\n"
            b"[0)Fixture-->word\n"
            b"1)Fixture-->world\n"
            b"Your choice[-1 to abort]: 0\n"
            b'{"dict":"Fixture","word":"word","definition":"exact"}]\n'
            b"Enter word or phrase: \n"
        )
        parsed = parse_protocol_stdout(stdout, query="/wrod", choice=0)
        self.assertEqual([item["word"] for item in parsed["options"]], ["word", "world"])
        self.assertEqual(parsed["entries"][0]["word"], "word")

    def test_incomplete_or_ambiguous_frames_are_rejected(self):
        with self.assertRaises(SdcvProtocolError):
            parse_protocol_stdout(
                b"Enter word or phrase: /wrod\n[0)Fixture-->word\n",
                query="/wrod",
                choice=0,
            )
        with self.assertRaises(SdcvProtocolError):
            parse_empty_eof(b"Enter word or phrase: ")

    def test_protocol_argv_contains_only_metadata(self):
        argv = protocol_argv(
            "sdcv",
            data_dir="/private/data",
            dictionaries=["Fixture"],
            exact=True,
        )
        self.assertNotIn("private-query", argv)
        self.assertEqual(argv[-2:], ["--use-dict", "Fixture"])


class RenderingTests(unittest.TestCase):
    def test_inline_full_limit_always_fits_open_text_utf8_budget(self):
        _entry, _body, inline = _preview_limits(
            {"preview": {"max_inline_full_chars": 99 * 1024 * 1024}}
        )
        self.assertEqual(inline, MAX_INLINE_FULL_CHARS)
        self.assertLessEqual(inline * 4, 8 * 1024 * 1024)

    def test_conservative_markup_cleanup(self):
        value = "<b>head</b><br>line &amp; sense\x00\n\n\nexample"
        cleaned = clean_definition("Example", value, definition_format="html")
        self.assertIn("head\nline & sense", cleaned)
        self.assertIn("\n\nexample", cleaned)
        self.assertNotIn("<b>", cleaned)
        self.assertNotIn("\x00", cleaned)

    def test_plain_cleanup_preserves_angle_bracketed_prose(self):
        value = "Use vector<T> & keep <not-markup> literally.\x00"
        cleaned = clean_definition("Example", value, definition_format="plain")
        self.assertEqual(cleaned, "Use vector<T> & keep <not-markup> literally.")

    def test_long_entry_preview_is_explicit_and_full_text_is_single_copy(self):
        tail = "UNIQUE-COMPLETE-TAIL"
        definition = "sense " * 20_000 + tail
        rendered, vault = render_entries(
            [{"dict": "LongDict", "word": "long", "definition": definition}],
            max_entry_chars=200,
            max_body_chars=400,
            max_inline_full_chars=len(definition) + 100,
            retain_entry_vault=True,
        )
        self.assertTrue(rendered["truncated"])
        self.assertIn(TRUNCATION_MARKER, rendered["body"])
        self.assertTrue(rendered["full_body"].endswith(tail))
        self.assertNotIn("full_body", rendered["entries"][0])
        encoded = json.dumps(rendered, ensure_ascii=False)
        self.assertEqual(encoded.count(tail), 1)
        self.assertLess(len(encoded), len(definition) + 10_000)
        identifier = rendered["entries"][0]["raw_ref"]
        self.assertTrue(vault["entries"][identifier]["full_body"].endswith(tail))
        self.assertNotIn("raw_definition", vault["entries"][identifier])

    def test_nine_mib_entry_uses_bounded_json_and_complete_full_reference(self):
        tail = "NINE-MIB-COMPLETE-TAIL"
        definition = "x" * (9 * 1024 * 1024) + tail
        rendered, vault = render_entries(
            [{"dict": "GiantDict", "word": "giant", "definition": definition}],
            max_entry_chars=200,
            max_body_chars=400,
            max_inline_full_chars=256 * 1024,
            retain_full_blobs=True,
        )
        self.assertIsNone(rendered["full_body"])
        self.assertIsNotNone(rendered["full_ref"])
        self.assertEqual(rendered["full_chars"], len(rendered["full_body"] or vault["full_blobs"][rendered["full_ref"]]))
        self.assertTrue(vault["full_blobs"][rendered["full_ref"]].endswith(tail))
        self.assertLess(len(json.dumps(rendered)), 100_000)

    def test_normal_render_does_not_build_private_retention(self):
        rendered, vault = render_entries(
            [{"dict": "Plain", "word": "word", "definition": "definition"}]
        )
        self.assertEqual(rendered["full_body"], "[Plain]\nword\ndefinition")
        self.assertEqual(vault, {"entries": {}, "full_blobs": {}})


class DefinitionFormatTests(unittest.TestCase):
    @staticmethod
    def _ifo(
        directory: pathlib.Path,
        filename: str,
        bookname: str,
        sequence: str | None,
    ) -> None:
        lines = ["StarDict's dict ifo file", "version=2.4.2", f"bookname={bookname}"]
        if sequence is not None:
            lines.append(f"sametypesequence={sequence}")
        (directory / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_explicit_override_has_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self._ifo(root, "fixture.ifo", "Fixture", "m")
            config = {"stardict_data_dir": [str(root)]}
            self.assertEqual(
                resolve_definition_format(
                    {"name": "Fixture", "definition_format": "html"}, config
                ),
                "html",
            )
            self.assertEqual(
                resolve_definition_format(
                    {"name": "Fixture", "definition_format": "plain"}, config
                ),
                "plain",
            )
            self.assertEqual(
                resolve_definition_format(
                    {"name": "Fixture", "definition_format": "invalid"}, config
                ),
                "plain",
            )

    def test_ifo_exact_bookname_and_sametype_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self._ifo(root, "html.ifo", "HTML Fixture", "h")
            self._ifo(root, "plain.ifo", "Plain Fixture", "m")
            self._ifo(root, "other.ifo", "Other Fixture", "h")
            config = {"stardict_data_dir": [str(root)]}
            self.assertEqual(
                resolve_definition_format({"name": "HTML Fixture"}, config), "html"
            )
            self.assertEqual(
                resolve_definition_format({"name": "Plain Fixture"}, config), "plain"
            )
            self.assertEqual(
                resolve_definition_format({"name": "html fixture"}, config), "plain"
            )

    def test_ifo_in_nested_subdirectories_is_detected_like_sdcv(self):
        # sdcv 0.5.5 loads dictionaries from subdirectories at any depth (the
        # user's dic/wangli/wangli.ifo, dic/cc-cedict/cc-cedict.ifo …).
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "wangli").mkdir()
            (root / "a/b/c").mkdir(parents=True)
            self._ifo(root / "wangli", "wangli.ifo", "Nested HTML", "h")
            self._ifo(root / "a/b/c", "deep.ifo", "Deep HTML", "h")
            self._ifo(root / "a", "plain.ifo", "Nested Plain", "m")
            config = {"stardict_data_dir": [str(root)]}
            self.assertEqual(resolve_definition_format({"name": "Nested HTML"}, config), "html")
            self.assertEqual(resolve_definition_format({"name": "Deep HTML"}, config), "html")
            self.assertEqual(resolve_definition_format({"name": "Nested Plain"}, config), "plain")
            self.assertEqual(
                resolve_definition_format({"name": "Nested HTML", "data_dir": str(root)}, {}),
                "html",
            )

    def test_symlinked_directories_are_followed_once(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as other:
            root = pathlib.Path(directory)
            linked = pathlib.Path(other)
            self._ifo(linked, "linked.ifo", "Linked HTML", "h")
            (root / "dictionaries").mkdir()
            (root / "dictionaries/link").symlink_to(linked, target_is_directory=True)
            # A loop back to the data dir must neither hang nor count twice.
            (root / "dictionaries/loop").symlink_to(root, target_is_directory=True)
            self._ifo(root, "top.ifo", "Top HTML", "h")
            config = {"stardict_data_dir": [str(root)]}
            self.assertEqual(resolve_definition_format({"name": "Linked HTML"}, config), "html")
            self.assertEqual(resolve_definition_format({"name": "Top HTML"}, config), "html")
            # The same .ifo reached through two paths is one source, not a
            # conflict with itself.
            (root / "again").symlink_to(linked, target_is_directory=True)
            self.assertEqual(resolve_definition_format({"name": "Linked HTML"}, config), "html")

    def test_nested_conflicting_ifo_still_falls_back_plain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "one").mkdir()
            (root / "two").mkdir()
            self._ifo(root / "one", "x.ifo", "Twin", "h")
            self._ifo(root / "two", "x.ifo", "Twin", "m")
            self.assertEqual(
                resolve_definition_format({"name": "Twin"}, {"stardict_data_dir": [str(root)]}),
                "plain",
            )

    def test_conflict_mixed_missing_and_no_sametype_fall_back_plain(self):
        cases = {
            "conflict": [("a.ifo", "h"), ("b.ifo", "m")],
            "mixed": [("a.ifo", "mh")],
            "missing_sequence": [("a.ifo", None)],
            "unknown": [("a.ifo", "x")],
            "missing_ifo": [],
        }
        for label, fixtures in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                for filename, sequence in fixtures:
                    self._ifo(root, filename, "Fixture", sequence)
                self.assertEqual(
                    resolve_definition_format(
                        {"name": "Fixture"}, {"stardict_data_dir": [str(root)]}
                    ),
                    "plain",
                )

    def test_lookup_applies_resolved_source_format(self):
        cfg = config_for_tests()
        query = "word"
        client = FakeClient(
            installed={"EnDict"},
            responses={
                ("EnDict", query): [
                    {
                        "dict": "EnDict",
                        "word": query,
                        "definition": "<b>head</b><br>vector<T>",
                    }
                ]
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self._ifo(root, "en.ifo", "EnDict", "h")
            cfg["stardict_data_dir"] = [str(root)]
            config_path = root / "config.json"
            config_path.write_text(json.dumps(cfg), encoding="utf-8")
            result, _vault = lookup(query, config_path=config_path, client=client)
        body = result["results_by_mode"]["en"]["body"]
        self.assertIn("head\nvector", body)
        self.assertNotIn("<b>", body)

    def test_timing_and_request_identity_are_monotonic_contract_fields(self):
        cfg = config_for_tests()
        client = FakeClient(
            installed={"EnDict"},
            responses={("EnDict", "word"): [{"dict": "EnDict", "word": "word", "definition": "definition"}]},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            result, _ = lookup("word", config_path=path, request_id="req-1", sequence=42, client=client)
        self.assertEqual(result["request_id"], "req-1")
        self.assertEqual(result["sequence"], 42)
        self.assertGreater(result["timing"]["started_monotonic_ns"], 0)
        self.assertGreaterEqual(result["timing"]["total_ms"], 0)
        self.assertGreaterEqual(result["timing"]["backend_ms"], 0)


class GiantEntryStyleTests(unittest.TestCase):
    """A giant entry keeps flags only for its preview, with the same result."""

    SAMPLES = {
        "Example": ("set\n     adj 1: on the point of or\n            strongly disposed; "
                    "\"fit to\n            drop\" [syn: {fit(p)},\n             {set(p)}]\n"
                    "     2: fixed; \"a set stare\"\n     [also: {setting}]\n"
                    "例：如：「影片中血腥火爆的畫面」\nvt. to make solid\n2. to unite\n"),
        "dictd_www.dict.org_gcide": (
            "Set \\Set\\ (s[e^]t), v. t. [imp. & p. p. {Set}; p. pr. & vb. n.\n"
            "   {Setting}.] [OE. setten, AS. settan.]\n"
            "   1. To cause to sit; to make to assume a specified position or\n"
            "      attitude; to place.\n\n"
            "            I do set my bow in the cloud.         --Gen. ix. 13.\n\n"),
        "org.edrdg.jmdict-jpn-eng": (
            "見る\n█ みる\n\n1  ▶ v. ichidan → to see ¦ to look ¦\n"
            "to observe ‖ 2 ▶ v. ichidan → to examine ¦ to un-\npolished ¦ [see 看\n"
            "る] ‖\n3 ▶ n. → cash\n\n"),
        "wikt-en-en-2025-10-05": (
            "n.\n1 (lb en countable) A part (of some items) here.\n"
            "(senseid en Q1) 2 (&amp;lit en look up) &lt;of items&gt;\n"
            "anagr.\n(noun form of et rebane  gen s)\n"),
        "words.hk 粵語詞典": "名詞\n例：佢好鍾意食嘢。 (keoi5 hou2 zung1 ji3 sik6 je5)\n",
    }

    def render(self, core, name, body, *, whole, limit=4000):
        entry = {"dict": name, "word": "w", "definition": body,
                 "_definition_format": "plain"}
        if not whole:
            return core.render_entries([entry], max_entry_chars=limit)[0]
        real = core.style_flags

        def unclipped(raw, plain, **kwargs):
            kwargs.pop("keep", None)
            return real(raw, plain, **kwargs)

        with mock.patch.object(core, "style_flags", unclipped):
            return core.render_entries([entry], max_entry_chars=limit)[0]

    def assert_same(self, core, name, body, limit=4000):
        self.assertEqual(self.render(core, name, body, whole=False, limit=limit),
                         self.render(core, name, body, whole=True, limit=limit))

    def test_kept_flags_match_whole_entry_flags_at_every_cut(self):
        import dank_lookup_core as core

        for name, sample in self.SAMPLES.items():
            body = sample * (3000 // len(sample) + 2)
            # Every cut through two repetitions: inside spans, inside
            # wrapped lines, at line starts and inside blocks.
            for limit in range(len(sample) // 2, len(sample) * 2 + 40):
                with self.subTest(name=name, limit=limit):
                    self.assert_same(core, name, body, limit=limit)

    def test_every_formatter_has_a_sample(self):
        # The every-cut comparison only guards a formatter it exercises: a
        # new formatter must come with a sample here.
        import dank_lookup_core as core

        for pattern, _formatter, _skip in core._FORMATTERS:
            with self.subTest(formatter=pattern.pattern):
                self.assertTrue(any(pattern.search(name) for name in self.SAMPLES))

    def test_span_crossing_the_cut_keeps_its_style(self):
        import dank_lookup_core as core

        cases = [
            ("dictd_www.dict.org_gcide",
             "[Etym.: imp. & p. p. {Set}; and a long tail "
             + "of inflection notes " * 12 + "]"),
            ("WordNet", "[syn: " + "{fit(p)}, {set(p)}, " * 25 + "{last}]"),
        ]
        limit = 4000
        filler = "   1. To cause to sit; to place.\n"
        for name, span in cases:
            with self.subTest(name=name):
                head = filler * ((limit - 60) // len(filler))
                head += " " * (limit - 60 - len(head))
                body = head + span + "\n" + filler * 4000
                self.assert_same(core, name, body, limit)
                runs = self.render(core, name, body, whole=False)["entries"][0]["runs"]
                self.assertTrue(any(span[:12] in text and "d" in flags
                                    for text, flags in runs), runs[-3:])

    def test_block_decided_far_past_the_cut_keeps_its_style(self):
        import dank_lookup_core as core

        limit = 4000
        far = "x" * 50000
        cases = [
            # The English label that keeps this block undimmed comes long
            # after the cut.
            ("wikt-en-en-2025-10-05",
             "n.\n1 (lb fr rare) " + "word " * 1000 + far + " (lb en rare) end\n"),
            # The arrow that makes this a sense block, not a headword block.
            ("org.edrdg.jmdict-jpn-eng",
             "見る\n" + "みる " * 2000 + far + " → to see\n"),
            # A words.hk example whose reading closes the line far away.
            ("words.hk 粵語詞典",
             "名詞\n例：" + "佢好鍾意食嘢" * 1000 + far + " (keoi5 hou2)\n"),
        ]
        for name, body in cases:
            with self.subTest(name=name):
                self.assertGreater(len(body), limit + 40000)
                self.assert_same(core, name, body, limit)

    def test_giant_entry_keeps_flags_for_the_preview_only(self):
        import dank_lookup_core as core

        body = "x" * (4 * 1024 * 1024)
        kept = []
        real = core.style_flags

        def spy(raw, plain, **kwargs):
            flags = real(raw, plain, **kwargs)
            kept.append(len(flags))
            return flags

        with mock.patch.object(core, "style_flags", spy):
            rendered, _ = core.render_entries(
                [{"dict": "GiantDict", "word": "giant", "definition": body,
                  "_definition_format": "plain"}],
                max_entry_chars=256,
            )
        self.assertTrue(rendered["truncated"])
        self.assertEqual(kept, [256])


class StyleRunTests(unittest.TestCase):
    """Display styling never changes text and only marks reliable patterns."""

    def styled(self, raw, definition_format="plain", name="Example"):
        import dank_lookup_core as core

        plain = core.clean_definition(name, raw, definition_format=definition_format)
        flags = core.style_flags(
            raw, plain, definition_format=definition_format, dictionary_name=name
        )
        runs = core.runs_from_flags(plain, flags)
        if runs is not None:
            self.assertEqual("".join(text for text, _ in runs), plain)
        return plain, runs or []

    def flags_of(self, runs, text):
        for run_text, flags in runs:
            if text in run_text:
                return flags
        self.fail(f"{text!r} not found in {runs!r}")

    def test_html_bold_and_gray_spans_become_flags(self):
        raw = ("<b>好</b>\n<br><span color='gray'>音讀：ㄏㄠˇ hǎo</span>"
               "<ol><li><span color='gray'>[形]</span> 美、善。<br>例：如：「好東西」。</li></ol>")
        plain, runs = self.styled(raw, "html")
        self.assertEqual(self.flags_of(runs, "好\n"[0]), "b")
        self.assertEqual(self.flags_of(runs, "音讀"), "d")
        self.assertEqual(self.flags_of(runs, " 美、善。"), "")
        self.assertEqual(self.flags_of(runs, "例：如"), "d")

    def test_html_grammar_class_is_italic_but_cjk_italic_is_dimmed(self):
        _, runs = self.styled('<font class="grammar" color="green">verb</font> x <i>説文</i>', "html")
        self.assertEqual(self.flags_of(runs, "verb"), "di")
        self.assertEqual(self.flags_of(runs, "説文"), "d")

    def test_plain_rules_mark_pronunciation_separators_and_pos(self):
        _, runs = self.styled("[hao3] good | proper")
        self.assertEqual(self.flags_of(runs, "[hao3]"), "d")
        self.assertEqual(self.flags_of(runs, " | "), "d")
        _, runs = self.styled("vt. to make solid\n2. to unite")
        self.assertEqual(self.flags_of(runs, "vt."), "di")
        self.assertEqual(self.flags_of(runs, "2."), "bd")

    def test_bracketed_han_tag_is_not_a_pronunciation_but_still_dimmed(self):
        _, runs = self.styled("[動詞]\n喜歡")
        self.assertEqual(self.flags_of(runs, "[動詞]"), "d")
        self.assertEqual(self.flags_of(runs, "喜歡"), "")

    def test_unstyled_text_returns_no_runs(self):
        plain, runs = self.styled("love\nfondle")
        self.assertEqual(runs, [])

    def test_render_entries_attaches_runs_and_keeps_body(self):
        import dank_lookup_core as core

        rendered, _ = core.render_entries(
            [{"dict": "CC", "word": "好", "definition": "[hao3] good | proper"}]
        )
        entry = rendered["entries"][0]
        self.assertEqual(entry["body"], "[hao3] good | proper")
        self.assertEqual("".join(text for text, _ in entry["runs"]), entry["body"])

    def test_wangli_attribute_text_is_kept(self):
        raw = ('<link href="王力.css" rel="stylesheet"><tou><hw>春</hw>'
               '<a pg href="bword://WL0429">429</a><a rs="5" href="bword://⽇">⽇</a></tou>'
               '<yin><py><a href="bword://chun#1">chūn</a></py><gu w="春0"><MC><Mi>tsyh</Mi>'
               '<Mf>win</Mf></MC>昌脣切。</gu></yin>'
               '<p n="❶">春季。<z><i>荀子</i>：“<w w="春"></w>耕，夏耘。”</z>'
               '<ci>春秋</ci>指史書。</p><div t="備考">通“蠢”。</div>')
        plain, runs = self.styled(raw, "html", name="王力古漢語字典 Mastameta")
        self.assertIn("“春耕，夏耘。”", plain)
        self.assertIn("春 429 ⽇\n", plain)
        self.assertIn("chūn tsyhwin昌脣切。", plain)
        self.assertIn("❶ 春季。", plain)
        self.assertIn("備考 通“蠢”。", plain)
        self.assertEqual(self.flags_of(runs, "❶"), "bd")
        self.assertEqual(self.flags_of(runs, "429"), "d")
        self.assertEqual(self.flags_of(runs, "春秋"), "b")
        quote = [run for run in runs if run[0].endswith("：“")][0]
        self.assertEqual(runs[runs.index(quote) + 1], ["春", "b"])

    def test_attribute_word_does_not_duplicate_element_text(self):
        plain, _ = self.styled('<w w="春">春</w>耕', "html")
        self.assertEqual(plain, "春耕")

    def test_ordered_lists_are_numbered_without_blank_lines(self):
        plain, runs = self.styled("<ol><li>甲</li><li>乙</li></ol><ul><li>丙</li></ul>"
                                  '<ol style="list-style-type:lower-alpha"><li>丁</li></ol>', "html")
        self.assertEqual(plain, "1. 甲\n2. 乙\n• 丙\na. 丁")
        self.assertEqual(self.flags_of(runs, "2. "), "bd")
        self.assertEqual(self.flags_of(runs, "• "), "d")

    def test_slash_rule_dims_ipa_but_not_and_or_prose(self):
        _, runs = self.styled("unintended, and/or unexpected, but discovery and/or learning")
        self.assertEqual(runs, [])
        _, runs = self.styled("serendipity /ˌsɛɹ.ənˈdɪp.ɪ.ti/, look up /lʊk ʌp/")
        self.assertEqual(self.flags_of(runs, "/ˌsɛɹ.ənˈdɪp.ɪ.ti/"), "d")
        self.assertEqual(self.flags_of(runs, "/lʊk ʌp/"), "d")

    def shown(self, runs):
        import html

        out = []
        for text, flags in runs:
            if "w" in flags:
                text = " "
            elif "j" in flags:
                text = ""
            elif "l" in flags:
                text = "\n"
            elif "e" in flags:
                text = html.unescape(text)
            out.append(text)
        return "".join(out)

    def test_hanging_indent_is_reflowed_for_display_only(self):
        raw = ("Set \\Set\\ (s[e^]t), v. t. [imp. & p. p. {Set}; p. pr. & vb. n.\n"
               "   {Setting}.]\n"
               "   1. To cause to sit; to make to assume a specified position or\n"
               "      attitude; to place.\n"
               "\n"
               "            I do set my bow in the cloud.         --Gen. ix. 13.\n"
               "\n"
               "            Men in their loose, unguarded hours they take;\n"
               "            Not that themselves are wise, but others weak.\n"
               "                                                  --Pope.\n"
               "   2. Hence, to attach.")
        plain, runs = self.styled(raw)
        self.assertEqual(plain, raw)
        self.assertEqual(self.shown(runs), (
            "Set \\Set\\ (s[e^]t), v. t. [imp. & p. p. {Set}; p. pr. & vb. n. {Setting}.]\n"
            "   1. To cause to sit; to make to assume a specified position or attitude; to place.\n"
            "\n"
            "            I do set my bow in the cloud.         --Gen. ix. 13.\n"
            "\n"
            "            Men in their loose, unguarded hours they take;\n"
            "            Not that themselves are wise, but others weak.\n"
            "                                                  --Pope.\n"
            "   2. Hence, to attach."))
        # The inflection bracket is dimmed across the wrapped line.
        self.assertEqual(self.flags_of(runs, "{Setting}.]"), "d")

    def test_wordnet_senses_reflow_and_style(self):
        raw = ("set\n"
               "     adj 1: on the point of or\n"
               "            strongly disposed; \"fit to\n"
               "            drop\" [syn: {fit(p)},\n"
               "             {set(p)}]\n"
               "     2: fixed; \"a set stare\"\n"
               "     [also: {setting}]")
        plain, runs = self.styled(raw)
        self.assertEqual(self.shown(runs), (
            "set\n"
            "     adj 1: on the point of or strongly disposed; \"fit to drop\" "
            "[syn: {fit(p)}, {set(p)}]\n"
            "     2: fixed; \"a set stare\"\n"
            "     [also: {setting}]"))
        self.assertEqual(self.flags_of(runs, "adj"), "di")
        self.assertEqual(self.flags_of(runs, "1"), "bd")
        self.assertEqual(self.flags_of(runs, "2"), "bd")
        self.assertEqual(self.flags_of(runs, "{set(p)}]"), "d")
        self.assertEqual(self.flags_of(runs, '"a set stare"'), "d")

    def test_jmdict_senses_break_at_double_bar(self):
        raw = ("見る\n█ みる\n\n"
               "1  ▶ v. ichidan → to see ¦ to look ¦\n"
               "to observe ‖ 2 ▶ v. ichidan → to examine ¦ to un-\n"
               "polished ¦ [see 看\n"
               "る] ‖\n"
               "3 ▶ n. → cash")
        plain, runs = self.styled(raw)
        self.assertEqual(self.shown(runs), (
            "見る\n█ みる\n\n"
            "1  ▶ v. ichidan → to see ¦ to look ¦ to observe\n"
            "‖ 2 ▶ v. ichidan → to examine ¦ to un-polished ¦ [see 看る]\n"
            "‖ 3 ▶ n. → cash"))
        self.assertEqual(self.flags_of(runs, "2"), "bd")
        # A separator at the end of a wrapped line is dimmed too.
        self.assertEqual(self.flags_of(runs, " ¦\n"[:2]), "d")

    def test_html_sources_are_not_reflowed(self):
        _, runs = self.styled("<p>a</p>\n   b", "html")
        self.assertFalse(any(set(flags) & set("wjl") for _, flags in runs))

    def test_plain_entities_are_decoded_for_display(self):
        plain, runs = self.styled("1 (&amp;lit en look up) &lt;of items&gt;")
        self.assertEqual(plain, "1 (&amp;lit en look up) &lt;of items&gt;")
        self.assertEqual(self.shown(runs), "1 (&lit en look up) <of items>")

    def test_more_pos_and_han_variant_readings_are_styled(self):
        _, runs = self.styled("a. 朝生暮死\nvb. to set\nanagr.")
        self.assertEqual(self.flags_of(runs, "a."), "di")
        self.assertEqual(self.flags_of(runs, "vb."), "di")
        self.assertEqual(self.flags_of(runs, "anagr."), "di")
        _, runs = self.styled("[hang4,衡:hang4,恆:hang4]\n[king1 gai2,傾計:king1 gai2]")
        self.assertEqual(self.flags_of(runs, "[hang4,衡:hang4,恆:hang4]"), "d")
        self.assertEqual(self.flags_of(runs, "[king1 gai2,傾計:king1 gai2]"), "d")

    # Per-dictionary formatters. Samples are cut from real entries of the
    # installed dictionaries (2026-11-07 rendering audit).
    WIKT = "wikt-en-en-2025-10-05"
    GCIDE = "dictd_www.dict.org_gcide"
    JMDICT = "org.edrdg.jmdict-jpn-eng"

    def test_wiktionary_templates_are_greyed_not_removed(self):
        raw = ("n.\n"
               "1 (senseid en Q14579) (lb en computing strictly) The kernel created by"
               " (w: Linus Torvalds) in 1991.\n"
               "vb.\n"
               "4 # (lb en transitive cricket) To catch the ball; ''especially'' as a keeper.\n"
               "24 # {{lb|en|transitive|of a path, road(,) etc.}} To lead.\n"
               "47 (lb en transitive) To come upon.&lt;!--take him by surprise?--&gt;")
        plain, runs = self.styled(raw, name=self.WIKT)
        self.assertEqual(plain, raw)
        self.assertEqual(self.flags_of(runs, "(senseid en Q14579)"), "di")
        self.assertEqual(self.flags_of(runs, "(lb en computing strictly)"), "di")
        self.assertEqual(self.flags_of(runs, "(w: "), "d")
        self.assertEqual(self.flags_of(runs, "Linus Torvalds"), "")
        self.assertEqual(self.flags_of(runs, "especially"), "i")
        self.assertEqual(self.flags_of(runs, "{{lb|en|transitive"), "d")
        self.assertEqual(self.flags_of(runs, "#"), "d")
        self.assertEqual(self.flags_of(runs, "vb."), "di")
        self.assertEqual(self.flags_of(runs, "To lead."), "")
        self.assertEqual(self.flags_of(runs, "&lt;"), "de")
        self.assertEqual(self.flags_of(runs, "--take him"), "d")
        # Without the formatter (another dictionary) the templates stay as text.
        _, generic = self.styled(raw)
        self.assertEqual(self.flags_of(generic, "(senseid en Q14579) (lb"), "")

    def test_wiktionary_other_language_entries_are_greyed(self):
        raw = ("n.\n"
               "(lb en Egyptian god) An ancient Egyptian god.\n"
               "n.\n"
               "1 n place mat, setting\n"
               "3 n # (lb de sport esp. Switzerland) set, match\n"
               "n.\n"
               "(senseid pl Egypt) (lb pl Egyptian god) (l en Set) (gl: god of chaos)\n"
               "vb.\n"
               "(alternative form of nn taka)\n"
               "n.\n"
               "a turkey")
        _, runs = self.styled(raw, name=self.WIKT)
        self.assertEqual(self.flags_of(runs, " An ancient Egyptian god."), "")
        self.assertEqual(self.flags_of(runs, " n place mat, setting"), "d")
        self.assertEqual(self.flags_of(runs, " set, match"), "d")
        # A link to the English word does not make the Polish entry English.
        self.assertIn("d", self.flags_of(runs, "(l en "))
        self.assertIn("d", self.flags_of(runs, "Set)"))
        self.assertEqual(self.flags_of(runs, "(alternative form of nn taka)"), "di")
        # No language label: left as it is.
        self.assertEqual(self.flags_of(runs, "a turkey"), "")

    def test_wiktionary_form_of_templates_are_labels(self):
        raw = ("anagr.\n(noun form of et rebane  gen s)\n"
               "vb.\n1 (lb en dentistry) To replace the base of a denture.\n"
               "n.\n1 (plural of en rebase) More bases.")
        _, runs = self.styled(raw, name=self.WIKT)
        # Estonian block: greyed as another language's entry.
        self.assertEqual(self.flags_of(runs, "(noun form of et rebane  gen s)"), "di")
        self.assertEqual(self.flags_of(runs, " To replace the base of a denture."), "")
        self.assertEqual(self.flags_of(runs, "(plural of en rebase)"), "di")
        self.assertEqual(self.flags_of(runs, " More bases."), "")
        # Prose with "of" stays plain.
        _, runs = self.styled("1 A part (of some items) here.", name=self.WIKT)
        self.assertEqual(runs[1:], [[" A part (of some items) here.", ""]])

    def test_gcide_head_brackets_cross_references_and_quotations(self):
        raw = ("Ligula \\Lig\"u*la\\ (l[i^]g\"[-u]*l[.a]), n.; pl. L. {Ligul[ae]}\n"
               "   (-l[=e]). [L., a little tongue. See\n"
               "   {Ligule}.]\n"
               "   1. (Bot.) See {Ligule}.\n"
               "\n"
               "   2. (Zo[\"o]l.)\n"
               "      (a) The central process of the labium of insects. [See\n"
               "          Illust. under {Labium}.] It is a tongue. [Slang]\n"
               "\n"
               "            I do set my bow in the cloud.         --Gen. ix. 13.\n"
               "\n"
               "   {Ephemeral fly} (Zo[\"o]l.), one of a group of insects; -- called\n"
               "      also {day\n"
               "      fly} and the larv[ae] are aquatic. ``Ephemeral popularity.'' --V. Knox.\n"
               "      n. {Running}")
        plain, runs = self.styled(raw, name=self.GCIDE)
        self.assertEqual(plain, raw)
        self.assertEqual(runs[0], ["Ligula", "b"])
        self.assertEqual(self.flags_of(runs, "(l[i^]g"), "d")
        self.assertEqual(self.flags_of(runs, "n."), "di")
        self.assertEqual(self.flags_of(runs, "[L., a little tongue."), "d")
        # Accent escapes are neither brackets nor removed.
        self.assertEqual(self.flags_of(runs, "larv[ae] are aquatic"), "")
        self.assertEqual(self.flags_of(runs, "(Bot.)"), "di")
        self.assertEqual(self.flags_of(runs, "(a)"), "bd")
        self.assertEqual(self.flags_of(runs, "Labium"), "di")
        self.assertEqual(self.flags_of(runs, "[Slang]"), "d")
        self.assertEqual(self.flags_of(runs, "I do set my bow"), "di")
        self.assertEqual(self.flags_of(runs, "Ephemeral fly"), "b")
        self.assertEqual(self.flags_of(runs, "Ligul[ae]"), "i")
        self.assertEqual(self.flags_of(runs, "Ephemeral popularity."), "di")
        self.assertEqual(self.flags_of(runs, "--V. Knox."), "di")
        # A wrapped continuation that starts with "n." is not a POS tag.
        self.assertIn(["n. ", ""], runs)

    def test_gcide_cross_reference_inside_etymology_is_not_a_subentry(self):
        raw = ("Set \\Set\\ (s[e^]t), v. t. [imp. & p. p. {Set}; p. pr. & vb. n.\n"
               "   {Setting}.]\n"
               "   1. To cause to sit.")
        _, runs = self.styled(raw, name=self.GCIDE)
        self.assertEqual(self.flags_of(runs, "Setting"), "di")
        self.assertEqual(self.flags_of(runs, "v. t."), "di")

    def test_jmdict_headwords_readings_pos_and_footnotes(self):
        raw = ("行₁\n█ ぎょう\n\n"
               "1  ▶  n. →   line (of  text) ¦ row ‖ 2 ▶ n. [Buddhism] →\n"
               "carya ‖ 3 ▶ n. → samskara\n\n"
               "　行₂\n　こう\n\n"
               "1 ▶ n. → going ¦ trip ‖ 2\n▶  n. → act ¦ [see 行書]\n\n"
               "　打₂\n　だ\n\n"
               "n., count.  [sports] → hitting a ball\n\n"
               "━━━━\n   * From Eng. 'doz'.")
        plain, runs = self.styled(raw, name=self.JMDICT)
        self.assertEqual(plain, raw)
        self.assertEqual(runs[0], ["行", "b"])
        self.assertEqual(self.flags_of(runs, "₁"), "bd")
        self.assertEqual(self.flags_of(runs, "ぎょう"), "d")
        self.assertEqual(self.flags_of(runs, "　行"), "b")
        self.assertEqual(self.flags_of(runs, "こう"), "d")
        self.assertEqual(self.flags_of(runs, " n. [Buddhism] "), "di")
        self.assertEqual(self.flags_of(runs, " line (of  text)"), "")
        self.assertEqual(self.flags_of(runs, "[see 行書]"), "d")
        self.assertEqual(self.flags_of(runs, "n., count.  "), "di")
        self.assertEqual(self.flags_of(runs, " hitting a ball"), "")
        self.assertEqual(self.flags_of(runs, "From Eng."), "d")
        # The sense number wrapped away from its arrow is still a number.
        two = [run for run in runs if run[0] == "2"]
        self.assertTrue(two and all(run[1] == "bd" for run in two))

    def test_formatters_apply_through_render_entries(self):
        import dank_lookup_core as core

        rendered, _ = core.render_entries(
            [{"dict": self.WIKT, "word": "x", "definition": "1 (lb en rare) A thing."}]
        )
        entry = rendered["entries"][0]
        self.assertEqual(entry["body"], "1 (lb en rare) A thing.")
        self.assertIn(["(lb en rare)", "di"], entry["runs"])

    def test_later_source_gets_a_shorter_preview_instead_of_none(self):
        import dank_lookup_core as core

        rendered, _ = core.render_entries(
            [{"dict": name, "word": "x", "definition": "w " * 3000} for name in "ABC"]
        )
        entries = rendered["entries"]
        self.assertEqual([entry["source"] for entry in entries], ["A", "B", "C"])
        self.assertTrue(entries[2]["truncated"])
        self.assertLessEqual(len(rendered["body"]), 12000)
        for entry in entries:
            self.assertEqual("".join(text for text, _ in entry["runs"]), entry["body"])

    def test_truncated_preview_runs_match_preview_text(self):
        import dank_lookup_core as core

        rendered, _ = core.render_entries(
            [{"dict": "CC", "word": "x", "definition": "[x1] " + "a | " * 400}],
            max_entry_chars=100,
        )
        entry = rendered["entries"][0]
        self.assertTrue(entry["truncated"])
        self.assertEqual("".join(text for text, _ in entry["runs"]), entry["body"])
        self.assertEqual(entry["runs"][-1][1], "d")


if __name__ == "__main__":
    unittest.main()

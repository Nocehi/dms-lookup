#!/usr/bin/env python3
"""Contract tests for DictionaryBackend implementations and BackendRouter."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, Callable, Mapping


ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from dank_lookup_backend import (  # noqa: E402
    BackendRouter,
    DictionaryBackend,
    Entry,
    make_backend,
)
from dank_lookup_core import (  # noqa: E402
    CANDIDATES_ALL,
    CANDIDATES_VARIANTS,
    SdcvClient,
    _lookup_modes,
    detect_features,
    lookup,
)


class StubBackend:
    """Minimal in-memory DictionaryBackend for contract and router tests."""

    def __init__(
        self,
        *,
        backend_id: str = "stub",
        available: bool = True,
        installed: Mapping[str, bool | None] | None = None,
        entries: Mapping[tuple[str, str], list[Entry]] | None = None,
        incomplete_warnings: frozenset[str] = frozenset(
            {"lookup_budget_exhausted", "stub_source_timeout"}
        ),
        close_warning: str | None = None,
        clock_ns: Callable[[], int] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.backend_id = backend_id
        self.available = available
        self._installed = dict(installed or {})
        self._entries = {k: [dict(item) for item in v] for k, v in (entries or {}).items()}
        self.incomplete_warnings = incomplete_warnings
        self._close_warning = close_warning
        self.backend_ns = 0
        self.deadline_ns: int | None = None
        self.budget_exhausted = False
        self.cancel_event: threading.Event | None = cancel_event
        self.clock_ns: Callable[[], int] = clock_ns or time.monotonic_ns
        self.calls: list[tuple[Mapping[str, Any], str, str]] = []
        self.close_calls = 0

    def source_installed(self, source: Mapping[str, Any]) -> bool | None:
        name = str(source.get("name", ""))
        if name in self._installed:
            return self._installed[name]
        return False

    def query(
        self,
        source: Mapping[str, Any],
        query: str,
        *,
        candidates: str = CANDIDATES_ALL,
    ) -> tuple[list[Entry], str | None]:
        started = self.clock_ns()
        try:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return [], "lookup_cancelled"
            if self.deadline_ns is not None and started >= self.deadline_ns:
                self.budget_exhausted = True
                return [], "lookup_budget_exhausted"
            self.calls.append((dict(source), query, candidates))
            name = str(source.get("name", ""))
            raw = [dict(item) for item in self._entries.get((name, query), [])]
            if candidates == CANDIDATES_VARIANTS:
                folded = query.strip().casefold()
                raw = [
                    item
                    for item in raw
                    if item.get("exact_match") is True
                    or str(item.get("word", "")).strip().casefold() == folded
                ]
            return raw, None
        finally:
            self.backend_ns += max(0, self.clock_ns() - started)

    def close(self) -> str | None:
        self.close_calls += 1
        return self._close_warning


def _make_fake_sdcv_client(
    *,
    installed: Mapping[str, bool | None],
    entries: Mapping[tuple[str, str], list[dict[str, Any]]],
    clock_ns: Callable[[], int] | None = None,
    cancel_event: threading.Event | None = None,
) -> SdcvClient:
    """Build an SdcvClient backed by fake runner + fake protocol_runner."""

    def fake_runner(argv, **kwargs):
        if "--list-dicts" in argv:
            data_dir = None
            if "--data-dir" in argv:
                data_dir = argv[argv.index("--data-dir") + 1]
            # Use data_dir to trigger the None (discovery failure) branch in tests.
            if data_dir and data_dir.endswith("fail-list"):
                return subprocess.CompletedProcess(argv, 1, "", "list failed")
            lines = ["Dictionary's name   Word count"]
            for name, state in installed.items():
                if state is True:
                    lines.append(f"{name}    10")
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def fake_protocol_runner(**kwargs):
        query = kwargs["query"]
        argv = kwargs["argv"]
        dictionary = argv[argv.index("--use-dict") + 1]
        choice = kwargs.get("choice")
        if query.startswith("/"):
            term = query[1:]
            pool = entries.get((dictionary, term), [])
            if not pool:
                stdout = f"Enter word or phrase: {query}\n[]\nEnter word or phrase: \n".encode("utf-8")
            else:
                options = "".join(
                    f"{idx}){dictionary}-->{item['word']}\n"
                    for idx, item in enumerate(pool)
                )
                chosen = 0 if choice is None else choice
                selected = pool[chosen] if 0 <= chosen < len(pool) else pool[0]
                payload_tail = json.dumps([selected], ensure_ascii=False)[1:]
                stdout = (
                    f"Enter word or phrase: {query}\n"
                    f"[{options}Your choice[-1 to abort]: {chosen}\n"
                    f"{payload_tail}\nEnter word or phrase: \n"
                ).encode("utf-8")
            return (
                {
                    "returncode": 0,
                    "termination_reason": None,
                    "stdout_bytes": len(stdout),
                    "choice_prompt_count": 1 if pool else 0,
                    "process_group_reaped": True,
                },
                stdout,
            )

        # Exact query: match by exact word across entries for this dictionary.
        exact_hits = [
            item
            for (dict_name, _q), items in entries.items()
            if dict_name == dictionary
            for item in items
            if item["word"] == query
        ]
        # Deduplicate exact hits preserving order.
        seen: set[tuple[str, str, str]] = set()
        unique_hits: list[dict[str, Any]] = []
        for item in exact_hits:
            key = (item["dict"], item["word"], item["definition"])
            if key not in seen:
                seen.add(key)
                unique_hits.append(item)
        payload = json.dumps(unique_hits, ensure_ascii=False)
        stdout = f"Enter word or phrase: {query}\n{payload}\nEnter word or phrase: \n".encode("utf-8")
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

    return SdcvClient(
        executable="/bin/true",
        timeout=1.0,
        runner=fake_runner,
        protocol_runner=fake_protocol_runner,
        clock_ns=clock_ns,
        cancel_event=cancel_event,
    )


class _BackendContractMixin:
    """Shared contract assertions run against SdcvClient and StubBackend."""

    def make_client(
        self,
        *,
        installed: Mapping[str, bool | None] | None = None,
        entries: Mapping[tuple[str, str], list[dict[str, Any]]] | None = None,
        clock_ns: Callable[[], int] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DictionaryBackend:
        raise NotImplementedError

    def make_unknown_installed_source(self, name: str) -> dict[str, Any]:
        return {"name": name}

    def test_satisfies_protocol_and_return_types(self):
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "word"): [
                    {"dict": "TestDict", "word": "word", "definition": "a unit of language"}
                ]
            },
        )
        self.assertIsInstance(client, DictionaryBackend)
        self.assertIsInstance(client.backend_id, str)
        self.assertTrue(client.backend_id)
        self.assertIsInstance(client.available, bool)
        self.assertIsInstance(client.backend_ns, int)
        self.assertIsInstance(client.incomplete_warnings, frozenset)

        entries, warning = client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_ALL)
        self.assertIsInstance(entries, list)
        self.assertIsNone(warning)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsInstance(entry["dict"], str)
        self.assertIsInstance(entry["word"], str)
        self.assertIsInstance(entry["definition"], str)

    def test_source_installed_tristate(self):
        client = self.make_client(
            installed={"Present": True, "Absent": False, "Unknown": None},
        )
        self.assertIs(client.source_installed({"name": "Present"}), True)
        self.assertIs(client.source_installed({"name": "Absent"}), False)
        self.assertIs(
            client.source_installed(self.make_unknown_installed_source("Unknown")),
            None,
        )

    def test_expired_deadline_ns_exhausts_budget(self):
        now = 5_000_000_000
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "word"): [
                    {"dict": "TestDict", "word": "word", "definition": "def"}
                ]
            },
            clock_ns=lambda: now,
        )
        client.deadline_ns = now
        entries, warning = client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_ALL)
        self.assertEqual(entries, [])
        self.assertEqual(warning, "lookup_budget_exhausted")
        self.assertTrue(client.budget_exhausted)
        self.assertIn(warning, client.incomplete_warnings)

    def test_cancel_event_stops_query(self):
        cancel = threading.Event()
        cancel.set()
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "word"): [
                    {"dict": "TestDict", "word": "word", "definition": "def"}
                ]
            },
            cancel_event=cancel,
        )
        entries, warning = client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_ALL)
        self.assertEqual(entries, [])
        self.assertEqual(warning, "lookup_cancelled")

    def test_close_is_idempotent(self):
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "word"): [
                    {"dict": "TestDict", "word": "word", "definition": "def"}
                ]
            },
        )
        client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_ALL)
        self.assertIsNone(client.close())
        self.assertIsNone(client.close())

    def test_variants_is_subset_of_all(self):
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "word"): [
                    {"dict": "TestDict", "word": "word", "definition": "exact"},
                    {"dict": "TestDict", "word": "Word", "definition": "capitalised"},
                    {"dict": "TestDict", "word": "words", "definition": "related"},
                ]
            },
        )
        all_entries, warn_all = client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_ALL)
        var_entries, warn_var = client.query({"name": "TestDict"}, "word", candidates=CANDIDATES_VARIANTS)
        self.assertIsNone(warn_all)
        self.assertIsNone(warn_var)
        all_keys = {(e["dict"], e["word"], e["definition"]) for e in all_entries}
        var_keys = {(e["dict"], e["word"], e["definition"]) for e in var_entries}
        self.assertTrue(var_keys <= all_keys)
        self.assertIn(("TestDict", "word", "exact"), var_keys)
        self.assertNotIn(("TestDict", "words", "related"), var_keys)

    def test_no_state_leak_between_queries(self):
        client = self.make_client(
            installed={"TestDict": True},
            entries={
                ("TestDict", "alpha"): [
                    {"dict": "TestDict", "word": "alpha", "definition": "first"}
                ],
                ("TestDict", "beta"): [
                    {"dict": "TestDict", "word": "beta", "definition": "second"}
                ],
            },
        )
        first, _ = client.query({"name": "TestDict"}, "alpha", candidates=CANDIDATES_VARIANTS)
        second, _ = client.query({"name": "TestDict"}, "beta", candidates=CANDIDATES_VARIANTS)
        self.assertEqual([e["word"] for e in first], ["alpha"])
        self.assertEqual([e["word"] for e in second], ["beta"])

    def test_incomplete_warnings_consistency(self):
        client = self.make_client(installed={"TestDict": True})
        self.assertIsInstance(client.incomplete_warnings, frozenset)
        self.assertIn("lookup_budget_exhausted", client.incomplete_warnings)
        self.assertTrue(all(isinstance(w, str) and w for w in client.incomplete_warnings))


class SdcvClientContractTests(_BackendContractMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._fail_dir = pathlib.Path(self._tmp.name) / "fail-list"
        self._fail_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def make_client(
        self,
        *,
        installed=None,
        entries=None,
        clock_ns=None,
        cancel_event=None,
    ) -> DictionaryBackend:
        return _make_fake_sdcv_client(
            installed=installed or {},
            entries=entries or {},
            clock_ns=clock_ns,
            cancel_event=cancel_event,
        )

    def make_unknown_installed_source(self, name: str) -> dict[str, Any]:
        return {"name": name, "data_dir": str(self._fail_dir)}


class StubBackendContractTests(_BackendContractMixin, unittest.TestCase):
    def make_client(
        self,
        *,
        installed=None,
        entries=None,
        clock_ns=None,
        cancel_event=None,
    ) -> DictionaryBackend:
        return StubBackend(
            installed=installed,
            entries=entries,
            clock_ns=clock_ns,
            cancel_event=cancel_event,
        )


class ExactMatchAndRouterTests(unittest.TestCase):
    def test_exact_match_true_survives_exact_only_in_lookup_modes(self):
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "label": "English",
                    "enabled": True,
                    "default_for": ["latin"],
                    "sources": [
                        {"name": "LemmaDict", "when": "latin", "exact_only": True}
                    ],
                }
            },
        }
        client = StubBackend(
            installed={"LemmaDict": True},
            entries={
                ("LemmaDict", "running"): [
                    {
                        "dict": "LemmaDict",
                        "word": "run",
                        "definition": "to move swiftly",
                        "exact_match": True,
                    },
                    {
                        "dict": "LemmaDict",
                        "word": "runner",
                        "definition": "one who runs",
                    },
                ]
            },
        )
        features = detect_features("running")
        mode_data, _vault = _lookup_modes("running", config, client, features)
        self.assertEqual(mode_data["available_modes"], ["en"])
        body = mode_data["results_by_mode"]["en"]["body"]
        self.assertIn("to move swiftly", body)
        self.assertNotIn("one who runs", body)
        self.assertEqual(mode_data["related_by_mode"], {})

    def test_router_resolve_precedence(self):
        source_explicit = {"name": "S1", "backend": "custom_src"}
        source_inherit_mode = {"name": "S2"}
        source_inherit_default = {"name": "S3"}
        config = {
            "version": 2,
            "default_backend": "cfg_default",
            "modes": {
                "m1": {
                    "enabled": True,
                    "backend": "mode_be",
                    "sources": [source_explicit, source_inherit_mode],
                },
                "m2": {
                    "enabled": True,
                    "sources": [source_inherit_default],
                },
            },
        }
        router = BackendRouter(config, factories={})
        self.assertEqual(router.resolve(source_explicit, mode_backend="mode_be"), "custom_src")
        self.assertEqual(router.resolve(source_inherit_mode), "mode_be")
        self.assertEqual(router.resolve(source_inherit_mode, mode_backend="override"), "override")
        self.assertEqual(router.resolve(source_inherit_default), "cfg_default")

        router_fallback = BackendRouter({"version": 2, "modes": {}}, factories={})
        self.assertEqual(router_fallback.resolve({"name": "Plain"}), "sdcv")

    def test_router_resolve_mode_backend_with_shallow_copy_source(self):
        source_inherit_mode = {
            "name": "LSJ",
            "when": ["greek", "latin"],
            "exact_only": True,
            "dict_name": "lsj",
        }
        shared_a = {"name": "Shared", "data_dir": "/dic/a"}
        shared_b = {"name": "Shared", "data_dir": "/dic/b"}
        config = {
            "version": 2,
            "default_backend": "sdcv",
            "modes": {
                "grc": {
                    "enabled": True,
                    "backend": "sqlite",
                    "sources": [source_inherit_mode, shared_a],
                },
                "alt": {
                    "enabled": True,
                    "backend": "other",
                    "sources": [shared_b],
                },
            },
        }
        sqlite_stub = StubBackend(
            backend_id="sqlite",
            installed={"LSJ": True, "Shared": True},
            entries={
                ("LSJ", "λόγος"): [{"dict": "LSJ", "word": "λόγος", "definition": "word"}]
            },
        )
        other_stub = StubBackend(backend_id="other", installed={"Shared": True})
        router = BackendRouter(
            config,
            factories={"sqlite": lambda: sqlite_stub, "other": lambda: other_stub},
        )
        copied = dict(source_inherit_mode)
        self.assertIsNot(copied, source_inherit_mode)
        self.assertEqual(router.resolve(copied), "sqlite")
        self.assertTrue(router.source_installed(copied))
        entries, warning = router.query(copied, "λόγος", candidates=CANDIDATES_VARIANTS)
        self.assertIsNone(warning)
        self.assertEqual([item["word"] for item in entries], ["λόγος"])
        self.assertEqual(len(sqlite_stub.calls), 1)
        # Disambiguates sources with the same name but distinct config fields.
        self.assertEqual(router.resolve(dict(shared_a)), "sqlite")
        self.assertEqual(router.resolve(dict(shared_b)), "other")
        self.assertEqual(router.resolve({"name": "Shared"}), "sdcv")

    def test_router_lazy_creation_for_pure_sdcv_config(self):
        created: list[str] = []

        def make_sdcv():
            created.append("sdcv")
            return StubBackend(backend_id="sdcv", installed={"EnDict": True})

        def make_other():
            created.append("other")
            return StubBackend(backend_id="other", installed={"OtherDict": True})

        config = {
            "version": 2,
            "modes": {
                "en": {
                    "enabled": True,
                    "sources": [{"name": "EnDict", "when": "latin", "exact_only": True}],
                }
            },
        }
        router = BackendRouter(config, factories={"sdcv": make_sdcv, "other": make_other})
        self.assertEqual(created, [])
        self.assertTrue(router.available)
        self.assertTrue(router.source_installed({"name": "EnDict"}))
        self.assertEqual(created, ["sdcv"])

    def test_router_lazy_creation_on_early_exit_and_default_backend_short_circuit(self):
        created: list[str] = []

        def make_alpha():
            created.append("alpha")
            return StubBackend(backend_id="alpha", installed={"AlphaDict": True})

        def make_sdcv():
            created.append("sdcv")
            return StubBackend(backend_id="sdcv", installed={"EnDict": True})

        config = {
            "version": 2,
            "default_backend": "sdcv",
            "modes": {
                "en": {
                    "enabled": True,
                    "sources": [{"name": "EnDict", "when": "latin", "exact_only": True}],
                },
                "alpha_mode": {
                    "enabled": True,
                    "backend": "alpha",
                    "sources": [{"name": "AlphaDict", "when": "greek", "exact_only": True}],
                },
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")

            router_empty = BackendRouter(config, factories={"alpha": make_alpha, "sdcv": make_sdcv})
            res_empty, _ = lookup("   ", config_path=cfg_path, client=router_empty)
            self.assertEqual(res_empty["error"]["code"], "empty_query")
            self.assertEqual(created, [])

            router_long = BackendRouter(config, factories={"alpha": make_alpha, "sdcv": make_sdcv})
            res_long, _ = lookup("a" * 5000, config_path=cfg_path, client=router_long)
            self.assertEqual(res_long["error"]["code"], "query_too_long")
            self.assertEqual(created, [])

            router_avail = BackendRouter(config, factories={"alpha": make_alpha, "sdcv": make_sdcv})
            self.assertTrue(router_avail.available)
            self.assertEqual(router_avail.backend_id, "sdcv")
            self.assertEqual(created, ["sdcv"])

    def test_router_unknown_backend_warning_and_config_meta_unchanged(self):
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "label": "English",
                    "enabled": True,
                    "default_for": ["latin"],
                    "sources": [
                        {"name": "EnDict", "when": "latin", "exact_only": True, "backend": "stub"},
                        {"name": "Ghost", "when": "latin", "exact_only": True, "backend": "nosuch"},
                    ],
                }
            },
        }
        stub = StubBackend(
            backend_id="stub",
            installed={"EnDict": True},
            entries={("EnDict", "word"): [{"dict": "EnDict", "word": "word", "definition": "ok"}]},
        )
        router = BackendRouter(config, factories={"stub": lambda: stub})
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router)
        self.assertIn("unknown_backend", result["warnings"])
        self.assertIsNone(result["config"]["warning"])
        self.assertEqual(result["available_modes"], ["en"])
        self.assertEqual(result["backend"], "stub")

    def test_router_fanout_and_aggregation(self):
        now = 1_000_000_000
        be_a = StubBackend(
            backend_id="a",
            installed={"DictA": True},
            entries={("DictA", "x"): [{"dict": "DictA", "word": "x", "definition": "A"}]},
            incomplete_warnings=frozenset({"lookup_budget_exhausted", "a_timeout"}),
            close_warning="a_close_warn",
        )
        be_b = StubBackend(
            backend_id="b",
            installed={"DictB": True},
            entries={("DictB", "x"): [{"dict": "DictB", "word": "x", "definition": "B"}]},
            incomplete_warnings=frozenset({"lookup_budget_exhausted", "b_timeout"}),
            close_warning="b_close_warn",
        )
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "enabled": True,
                    "sources": [
                        {"name": "DictA", "backend": "a", "when": "latin"},
                        {"name": "DictB", "backend": "b", "when": "latin"},
                    ],
                }
            },
        }
        router = BackendRouter(config, factories={"a": lambda: be_a, "b": lambda: be_b})

        # Instantiate only backend 'a' first, then mutate fan-out attributes.
        self.assertTrue(router.source_installed({"name": "DictA", "backend": "a"}))
        cancel = threading.Event()
        custom_clock = lambda: now  # noqa: E731
        router.deadline_ns = now + 500_000_000
        router.cancel_event = cancel
        router.clock_ns = custom_clock

        # Now instantiate backend 'b' lazily: it must inherit the remembered settings.
        self.assertTrue(router.source_installed({"name": "DictB", "backend": "b"}))
        for backend in (be_a, be_b):
            self.assertEqual(backend.deadline_ns, now + 500_000_000)
            self.assertIs(backend.cancel_event, cancel)
            self.assertIs(backend.clock_ns, custom_clock)

        be_a.backend_ns = 123
        be_b.backend_ns = 456
        self.assertEqual(router.backend_ns, 579)
        self.assertEqual(
            router.incomplete_warnings,
            frozenset({"lookup_budget_exhausted", "a_timeout", "b_timeout"}),
        )
        self.assertFalse(router.budget_exhausted)
        be_b.budget_exhausted = True
        self.assertTrue(router.budget_exhausted)

        close_warn = router.close()
        self.assertEqual(close_warn, "a_close_warn")
        self.assertEqual(be_a.close_calls, 1)
        self.assertEqual(be_b.close_calls, 1)

    def test_router_backend_field_single_mixed_and_unavailable(self):
        # Mixed query: both backends queried -> backend == "mixed".
        config = {
            "version": 2,
            "modes": {
                "en": {
                    "label": "English",
                    "enabled": True,
                    "default_for": ["latin"],
                    "sources": [
                        {"name": "EnA", "backend": "a", "when": "latin", "exact_only": True},
                        {"name": "EnB", "backend": "b", "when": "latin", "exact_only": True},
                    ],
                }
            },
        }
        be_a = StubBackend(
            backend_id="a",
            installed={"EnA": True},
            entries={("EnA", "word"): [{"dict": "EnA", "word": "word", "definition": "from A"}]},
        )
        be_b = StubBackend(
            backend_id="b",
            installed={"EnB": True},
            entries={("EnB", "word"): [{"dict": "EnB", "word": "word", "definition": "from B"}]},
        )
        router = BackendRouter(config, factories={"a": lambda: be_a, "b": lambda: be_b})
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router)
        self.assertEqual(result["backend"], "mixed")
        self.assertNotIn("backends_used", result)

        # Partial availability: 'a' unavailable, 'b' available -> succeeds with backend == "b".
        be_a_down = StubBackend(backend_id="a", available=False)
        be_b_up = StubBackend(
            backend_id="b",
            available=True,
            installed={"EnB": True},
            entries={("EnB", "word"): [{"dict": "EnB", "word": "word", "definition": "from B"}]},
        )
        router_partial = BackendRouter(
            config, factories={"a": lambda: be_a_down, "b": lambda: be_b_up}
        )
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router_partial)
        self.assertIsNone(result["error"])
        self.assertEqual(result["backend"], "b")
        self.assertEqual(result["available_modes"], ["en"])

        # All unavailable (non-sdcv) -> backend == "unavailable", error == "backend_missing".
        router_none = BackendRouter(
            config,
            factories={
                "a": lambda: StubBackend(backend_id="a", available=False),
                "b": lambda: StubBackend(backend_id="b", available=False),
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router_none)
        self.assertEqual(result["backend"], "unavailable")
        self.assertEqual(result["error"]["code"], "backend_missing")

        # All unavailable (only sdcv) -> backend == "unavailable", error == "sdcv_missing".
        sdcv_only_cfg = {
            "version": 2,
            "modes": {
                "en": {
                    "enabled": True,
                    "sources": [{"name": "EnDict", "when": "latin"}],
                }
            },
        }
        router_sdcv_down = BackendRouter(
            sdcv_only_cfg,
            factories={"sdcv": lambda: StubBackend(backend_id="sdcv", available=False)},
        )
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(sdcv_only_cfg), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router_sdcv_down)
        self.assertEqual(result["backend"], "unavailable")
        self.assertEqual(result["error"]["code"], "sdcv_missing")

    def test_make_backend_passes_global_backend_config_and_source_specific_keys(self):
        observed_backend_cfg: list[Mapping[str, Any]] = []
        source_spec = {
            "name": "LSJ",
            "backend": "sqlite",
            "when": "greek",
            "exact_only": True,
            "lang": "grc",
            "dict_name": "lsj",
            "use_lemmas": True,
        }
        config = {
            "version": 2,
            "backends": {
                "sqlite": {
                    "lexica_db": "/data/games/library/lexica.sqlite",
                    "lemmas_db": "/data/games/library/lemmas.sqlite",
                }
            },
            "modes": {
                "grc": {
                    "label": "Ancient Greek",
                    "enabled": True,
                    "default_for": ["greek"],
                    "sources": [source_spec],
                }
            },
        }
        stub = StubBackend(
            backend_id="sqlite",
            installed={"LSJ": True},
            entries={
                ("LSJ", "λόγος"): [
                    {"dict": "LSJ", "word": "λόγος", "definition": "word, reason"}
                ]
            },
        )

        def sqlite_factory(backend_cfg: Mapping[str, Any]) -> DictionaryBackend:
            observed_backend_cfg.append(dict(backend_cfg))
            return stub

        router = make_backend(
            config,
            cancel_event=None,
            source_timeout=1.5,
            extra_factories={"sqlite": sqlite_factory},
        )
        self.assertTrue(router.source_installed(source_spec))
        entries, warning = router.query(source_spec, "λόγος", candidates=CANDIDATES_VARIANTS)
        self.assertIsNone(warning)
        self.assertEqual(len(entries), 1)
        self.assertEqual(
            observed_backend_cfg,
            [
                {
                    "lexica_db": "/data/games/library/lexica.sqlite",
                    "lemmas_db": "/data/games/library/lemmas.sqlite",
                }
            ],
        )
        recorded_source, _, _ = stub.calls[0]
        self.assertEqual(recorded_source["lang"], "grc")
        self.assertEqual(recorded_source["dict_name"], "lsj")
        self.assertTrue(recorded_source["use_lemmas"])
        self.assertNotIn("location", recorded_source)

    def test_router_identical_source_key_across_backends_routes_by_mode_backend(self):
        shared_source = {"name": "Shared", "when": "latin", "exact_only": True}
        config = {
            "version": 2,
            "default_backend": "sdcv",
            "modes": {
                "mode_a": {
                    "label": "Mode A",
                    "enabled": True,
                    "default_for": ["latin"],
                    "backend": "a",
                    "sources": [dict(shared_source)],
                },
                "mode_b": {
                    "label": "Mode B",
                    "enabled": True,
                    "default_for": ["latin"],
                    "backend": "b",
                    "sources": [dict(shared_source)],
                },
            },
        }
        be_a = StubBackend(
            backend_id="a",
            installed={"Shared": True},
            entries={("Shared", "word"): [{"dict": "Shared", "word": "word", "definition": "from A"}]},
        )
        be_b = StubBackend(
            backend_id="b",
            installed={"Shared": True},
            entries={("Shared", "word"): [{"dict": "Shared", "word": "word", "definition": "from B"}]},
        )
        router = BackendRouter(config, factories={"a": lambda: be_a, "b": lambda: be_b})

        # Ambiguous _source_key without mode_backend must not silently resolve to either mode backend.
        self.assertEqual(router.resolve(dict(shared_source)), "sdcv")
        self.assertEqual(router.resolve(dict(shared_source), mode_backend="a"), "a")
        self.assertEqual(router.resolve(dict(shared_source), mode_backend="b"), "b")
        self.assertTrue(router.source_installed(dict(shared_source), mode_backend="a"))
        self.assertTrue(router.source_installed(dict(shared_source), mode_backend="b"))

        entries_a, warn_a = router.query(
            dict(shared_source), "word", candidates=CANDIDATES_VARIANTS, mode_backend="a"
        )
        entries_b, warn_b = router.query(
            dict(shared_source), "word", candidates=CANDIDATES_VARIANTS, mode_backend="b"
        )
        self.assertIsNone(warn_a)
        self.assertIsNone(warn_b)
        self.assertEqual(entries_a[0]["definition"], "from A")
        self.assertEqual(entries_b[0]["definition"], "from B")

        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / "config.json"
            cfg_path.write_text(json.dumps(config), encoding="utf-8")
            result, _ = lookup("word", config_path=cfg_path, client=router)
        self.assertEqual(result["backend"], "mixed")
        self.assertIn("from A", result["results_by_mode"]["mode_a"]["body"])
        self.assertIn("from B", result["results_by_mode"]["mode_b"]["body"])


if __name__ == "__main__":
    unittest.main()

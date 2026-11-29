#!/usr/bin/env python3
"""Dictionary backend protocol, per-source router, and factory.

This module defines the boundary between ``dank_lookup_core`` and concrete
local dictionary backends (currently ``SdcvClient``, with room for future
backends such as SQLite lexica/lemmas without coupling core to them).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Mapping, NotRequired, Protocol, TypedDict, runtime_checkable


class Entry(TypedDict):
    """One raw dictionary entry returned by a backend before core rendering."""

    dict: str
    word: str
    definition: str
    exact_match: NotRequired[bool]


@runtime_checkable
class DictionaryBackend(Protocol):
    """Contract implemented by every local dictionary backend and router."""

    @property
    def backend_id(self) -> str: ...

    @property
    def incomplete_warnings(self) -> frozenset[str]: ...

    @property
    def available(self) -> bool: ...

    @property
    def backend_ns(self) -> int: ...

    deadline_ns: int | None
    budget_exhausted: bool
    cancel_event: threading.Event | None
    clock_ns: Callable[[], int]

    def source_installed(self, source: Mapping[str, Any]) -> bool | None: ...

    def query(
        self,
        source: Mapping[str, Any],
        query: str,
        *,
        candidates: str = "all",
    ) -> tuple[list[Entry], str | None]: ...

    def close(self) -> str | None: ...


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted((str(k), _freeze_value(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    if isinstance(value, bool):
        return (bool, value)
    try:
        hash(value)
    except TypeError:
        return repr(value)
    return value


def _source_key(source: Mapping[str, Any]) -> tuple[tuple[str, Any], ...]:
    """Return a stable hashable key for a source config mapping."""
    return tuple(sorted((str(k), _freeze_value(v)) for k, v in source.items()))


class BackendRouter:
    """Per-source lazy router implementing :class:`DictionaryBackend`.

    Backend resolution order for a source:
    ``source["backend"]`` -> owning ``mode["backend"]`` ->
    ``config["default_backend"]`` -> ``"sdcv"``.
    """

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        factories: Mapping[str, Callable[[], DictionaryBackend]],
        cancel_event: threading.Event | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> None:
        self._config = config
        self._factories: dict[str, Callable[[], DictionaryBackend]] = dict(factories)
        self._backends: dict[str, DictionaryBackend] = {}
        self._queried_backends: set[str] = set()
        self._pending_warnings: set[str] = set()
        self._deadline_ns: int | None = None
        self._cancel_event: threading.Event | None = cancel_event
        self._clock_ns: Callable[[], int] = clock_ns or time.monotonic_ns
        self._budget_exhausted = False
        self._default_backend = _non_empty_str(config.get("default_backend")) or "sdcv"

        self._mode_backend_by_source_key: dict[tuple[tuple[str, Any], ...], str] = {}
        self._ambiguous_source_keys: set[tuple[tuple[str, Any], ...]] = set()
        self._mode_backend_by_source_name: dict[str, str] = {}
        key_backends: dict[tuple[tuple[str, Any], ...], set[str]] = {}
        name_backends: dict[str, set[str]] = {}
        configured: set[str] = set()
        modes = config.get("modes", {})
        if isinstance(modes, Mapping):
            for raw_mode in modes.values():
                if not isinstance(raw_mode, Mapping) or not raw_mode.get("enabled", True):
                    continue
                mode_backend = _non_empty_str(raw_mode.get("backend"))
                sources = raw_mode.get("sources", [])
                if not isinstance(sources, (list, tuple)):
                    continue
                for source in sources:
                    if not isinstance(source, Mapping):
                        continue
                    source_backend = _non_empty_str(source.get("backend"))
                    effective_backend = (
                        source_backend or mode_backend or self._default_backend
                    )
                    if source_backend is None:
                        key_backends.setdefault(_source_key(source), set()).add(
                            effective_backend
                        )
                    source_name = _non_empty_str(source.get("name"))
                    if source_name is not None:
                        name_backends.setdefault(source_name, set()).add(effective_backend)
                    configured.add(effective_backend)
        for source_key, backends in key_backends.items():
            if len(backends) == 1:
                only_backend = next(iter(backends))
                if only_backend != self._default_backend:
                    self._mode_backend_by_source_key[source_key] = only_backend
            elif len(backends) > 1:
                self._ambiguous_source_keys.add(source_key)
        for source_name, backends in name_backends.items():
            if len(backends) == 1:
                only_backend = next(iter(backends))
                if only_backend != self._default_backend:
                    self._mode_backend_by_source_name[source_name] = only_backend
        if not configured:
            configured.add(self._default_backend)
        self._configured_backends: frozenset[str] = frozenset(configured)

    def resolve(
        self,
        source: Mapping[str, Any],
        mode_backend: str | None = None,
    ) -> str:
        """Resolve the backend id for ``source``."""
        source_backend = _non_empty_str(source.get("backend"))
        if source_backend is not None:
            return source_backend
        resolved_mode = _non_empty_str(mode_backend)
        if resolved_mode is not None:
            return resolved_mode
        source_key = _source_key(source)
        if source_key not in self._ambiguous_source_keys:
            resolved_mode = self._mode_backend_by_source_key.get(source_key)
            if resolved_mode is not None:
                return resolved_mode
            source_name = _non_empty_str(source.get("name"))
            if source_name is not None:
                resolved_mode = self._mode_backend_by_source_name.get(source_name)
                if resolved_mode is not None:
                    return resolved_mode
        return self._default_backend

    def _get_backend(self, backend_id: str) -> DictionaryBackend | None:
        backend = self._backends.get(backend_id)
        if backend is not None:
            return backend
        factory = self._factories.get(backend_id)
        if factory is None:
            self._pending_warnings.add("unknown_backend")
            return None
        backend = factory()
        backend.clock_ns = self._clock_ns
        backend.deadline_ns = self._deadline_ns
        backend.cancel_event = self._cancel_event
        if self._budget_exhausted:
            backend.budget_exhausted = True
        self._backends[backend_id] = backend
        return backend

    @property
    def configured_backends(self) -> frozenset[str]:
        return self._configured_backends

    @property
    def pending_warnings(self) -> frozenset[str]:
        return frozenset(self._pending_warnings)

    @property
    def backend_id(self) -> str:
        if len(self._queried_backends) == 1:
            return next(iter(self._queried_backends))
        if len(self._queried_backends) > 1:
            return "mixed"
        available_ids = [
            backend_id
            for backend_id, backend in sorted(self._backends.items())
            if backend.available
        ]
        if len(available_ids) == 1:
            return available_ids[0]
        if len(available_ids) > 1:
            return "mixed"
        unchecked = [
            backend_id
            for backend_id in self._configured_backends
            if backend_id not in self._backends and backend_id in self._factories
        ]
        if not unchecked:
            return "unavailable"
        if len(self._configured_backends) == 1:
            return next(iter(self._configured_backends))
        return "mixed"

    @property
    def available(self) -> bool:
        for backend in self._backends.values():
            if backend.available:
                return True
        ordered: list[str] = []
        if self._default_backend in self._configured_backends:
            ordered.append(self._default_backend)
        for backend_id in sorted(self._configured_backends):
            if backend_id not in ordered:
                ordered.append(backend_id)
        for backend_id in ordered:
            if backend_id in self._backends:
                continue
            backend = self._get_backend(backend_id)
            if backend is not None and backend.available:
                return True
        return False

    @property
    def backend_ns(self) -> int:
        return sum(backend.backend_ns for backend in self._backends.values())

    @property
    def incomplete_warnings(self) -> frozenset[str]:
        warnings: set[str] = set()
        for backend in self._backends.values():
            warnings.update(backend.incomplete_warnings)
        return frozenset(warnings)

    @property
    def deadline_ns(self) -> int | None:
        return self._deadline_ns

    @deadline_ns.setter
    def deadline_ns(self, value: int | None) -> None:
        self._deadline_ns = value
        for backend in self._backends.values():
            backend.deadline_ns = value

    @property
    def cancel_event(self) -> threading.Event | None:
        return self._cancel_event

    @cancel_event.setter
    def cancel_event(self, value: threading.Event | None) -> None:
        self._cancel_event = value
        for backend in self._backends.values():
            backend.cancel_event = value

    @property
    def clock_ns(self) -> Callable[[], int]:
        return self._clock_ns

    @clock_ns.setter
    def clock_ns(self, value: Callable[[], int]) -> None:
        self._clock_ns = value
        for backend in self._backends.values():
            backend.clock_ns = value

    @property
    def budget_exhausted(self) -> bool:
        return self._budget_exhausted or any(
            backend.budget_exhausted for backend in self._backends.values()
        )

    @budget_exhausted.setter
    def budget_exhausted(self, value: bool) -> None:
        self._budget_exhausted = bool(value)
        for backend in self._backends.values():
            backend.budget_exhausted = bool(value)

    def source_installed(
        self,
        source: Mapping[str, Any],
        mode_backend: str | None = None,
    ) -> bool | None:
        backend_id = self.resolve(source, mode_backend=mode_backend)
        backend = self._get_backend(backend_id)
        if backend is None or not backend.available:
            return False
        return backend.source_installed(source)

    def query(
        self,
        source: Mapping[str, Any],
        query: str,
        *,
        candidates: str = "all",
        mode_backend: str | None = None,
    ) -> tuple[list[Entry], str | None]:
        backend_id = self.resolve(source, mode_backend=mode_backend)
        backend = self._get_backend(backend_id)
        if backend is None:
            return [], "unknown_backend"
        if not backend.available:
            return [], "sdcv_missing" if backend_id == "sdcv" else "backend_missing"
        self._queried_backends.add(backend_id)
        return backend.query(source, query, candidates=candidates)

    def close(self) -> str | None:
        first_warning: str | None = None
        for backend in self._backends.values():
            warning = backend.close()
            if warning and first_warning is None:
                first_warning = warning
        return first_warning


def make_backend(
    config: Mapping[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    source_timeout: float = 1.5,
    extra_factories: Mapping[str, Callable[[Mapping[str, Any]], DictionaryBackend]] | None = None,
) -> BackendRouter:
    """Create a :class:`BackendRouter` configured from ``config``.

    Per-backend global settings are read from ``config.get("backends", {})``
    (for example future ``sqlite`` database paths). Source dictionaries are
    passed through to their backend unchanged, preserving backend-specific
    keys such as ``lang``, ``dict_name``, or ``use_lemmas``.
    """
    raw_backends = config.get("backends")
    backends_config: Mapping[str, Any] = (
        raw_backends if isinstance(raw_backends, Mapping) else {}
    )

    def _make_sdcv() -> DictionaryBackend:
        from dank_lookup_core import SdcvClient

        raw_sdcv = backends_config.get("sdcv")
        sdcv_cfg: Mapping[str, Any] = raw_sdcv if isinstance(raw_sdcv, Mapping) else {}
        data_dirs = sdcv_cfg.get("data_dirs")
        if data_dirs is None:
            data_dirs = sdcv_cfg.get("stardict_data_dir")
        if data_dirs is None:
            data_dirs = config.get("stardict_data_dir")
        executable = _non_empty_str(sdcv_cfg.get("executable"))
        return SdcvClient(
            executable=executable,
            timeout=source_timeout,
            data_dirs=data_dirs,
            cancel_event=cancel_event,
        )

    factories: dict[str, Callable[[], DictionaryBackend]] = {
        "sdcv": _make_sdcv,
    }
    if extra_factories:
        for backend_id, factory in extra_factories.items():
            raw_cfg = backends_config.get(backend_id)
            backend_cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
            factories[backend_id] = lambda f=factory, cfg=backend_cfg: f(cfg)

    return BackendRouter(
        config,
        factories=factories,
        cancel_event=cancel_event,
    )

# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""One reader for slots whose entries are ``{"kind", "key", "handler": "module.path:Name"}``.

Each entry registers one value under (kind, key). An entry whose kind or key is not a name
(a string), that names an unknown kind,
reuses a core key, repeats a key already registered, cannot be created or fails the
slot's own check is skipped and kept in ``problems``, so the rest of its module still
loads. Every entry of a module the pack admission refuses (``celerp.modules.pack_admission``)
is skipped and the module kept in ``refused``. The registry is built once per set of slot
entries and admission verdicts. A registered value applies to
a company only while the company uses the module that registered it (``is_available``).

A ``per_module`` slot keeps every key inside the module that registers it: two modules may
fill the same (kind, key), neither drops the other, and the slot's own reader picks the
module that serves a company (``registered``). Its registry has ``owned`` only.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Registry:
    rules: dict      # kind -> {key: value}
    modules: dict    # (kind, key) -> (module name, display name), absent for core values
    owned: dict      # (kind, key) -> {module name: value}: each module's own registration
    problems: tuple  # {"module", "kind", "key", "reason"} per skipped entry
    refused: tuple   # names of the modules the pack admission refuses, sorted


def manifest_of(module: str) -> dict:
    """The loaded module's manifest, or {}."""
    from celerp.modules.loader import loaded_modules

    return next((m for m in loaded_modules() if m.get("name") == module), {})


def display_name(module: str) -> str:
    """The loaded module's display name, or its name."""
    return manifest_of(module).get("display_name") or module


class KeyedSlot:
    """``create`` turns the resolved handler into the registered value; ``problem`` says
    why a created value cannot be the kind it was registered as, or returns None."""

    def __init__(self, slot: str, kinds: Iterable[str], core: dict, *,
                 create: Callable, problem: Callable, noun: str, per_module: bool = False):
        self.slot, self.kinds, self.core, self._per_module = slot, tuple(kinds), core, per_module
        self._create, self._problem, self._noun = create, problem, noun
        self._memo: tuple = ((), None)

    def _build(self, entries: tuple, verdicts: dict) -> Registry:
        from celerp.modules.slots import resolve_handler

        rules = {kind: dict(self.core.get(kind, {})) for kind in self.kinds}
        modules, owned, problems = {}, {}, []
        for entry in entries:
            module, kind, key = entry.get("_module"), entry.get("kind"), entry.get("key")

            def skip(reason: str) -> None:
                problems.append({"module": module, "kind": kind, "key": key, "reason": reason})
                _log.warning("%s %s %r from %s skipped: %s", self._noun.capitalize(), kind, key, module, reason)

            if verdicts.get(module):
                skip(verdicts[module])
                continue
            if not (isinstance(kind, str) and isinstance(key, str)):
                skip("Its kind and key must each be a name, not a list or number.")
                continue
            if kind not in rules:
                skip(f"{kind!r} is not a kind of {self._noun}.")
                continue
            if key in self.core.get(kind, {}):
                skip(f"{key} is a core {kind.replace('_', ' ')} and cannot be replaced.")
                continue
            held = owned.get((kind, key), {})
            taken = module if module in held else None if self._per_module else next(iter(held), None)
            if taken:
                skip(f"{key} is already registered by {taken}.")
                continue
            try:
                value = self._create(resolve_handler(entry["handler"]))
            except Exception as exc:  # a module's own code: skipped and named, never fatal
                skip(f"It could not be created ({type(exc).__name__}).")
                continue
            reason = self._problem(value, kind, key)
            if reason:
                skip(reason)
                continue
            owned.setdefault((kind, key), {})[module] = value
            if not self._per_module:
                rules[kind][key] = value
                modules[(kind, key)] = (module, display_name(module))
        return Registry(rules, modules, owned, tuple(problems), tuple(sorted(m for m, v in verdicts.items() if v)))

    def registry(self) -> Registry:
        """Every registered value, built once per set of slot entries and admission verdicts."""
        from celerp.modules.pack_admission import refusal
        from celerp.modules.slots import get

        entries = tuple(get(self.slot))
        verdicts = {m: refusal(manifest_of(m)) for m in sorted({e.get("_module") for e in entries}, key=str)}
        key = (entries, tuple(verdicts.items()))
        if self._memo[1] is None or self._memo[0] != key:
            self._memo = (key, self._build(entries, verdicts))
        return self._memo[1]

    def registered(self, kind: str, key: str) -> dict:
        """``{module: value}`` of every module that registered (kind, key)."""
        return self.registry().owned.get((kind, key), {})

    def get(self, kind: str, key: str):
        """The value registered under (kind, key), or None."""
        return self.registry().rules[kind].get(key)

    def module_of(self, kind: str, key: str) -> tuple[str, str] | None:
        """The (module, display name) that registered a value; None for core values."""
        return self.registry().modules.get((kind, key))

    def is_available(self, kind: str, key: str, settings: dict | None) -> bool:
        """Whether the value is registered and the company uses the module that registered it."""
        from celerp.modules.registry import uses_module

        if key not in self.registry().rules[kind]:
            return False
        owner = self.module_of(kind, key)
        return owner is None or uses_module(settings or {}, owner[0])

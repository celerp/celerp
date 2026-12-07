# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One job, one function. Refuses a second implementation of a job that already has an owner.

    python scripts/wet_guard.py --check            # the whole source against the baseline
    python scripts/wet_guard.py --diff <base>      # what this branch adds or edits since <base>
    python scripts/wet_guard.py --file <path>      # one file's functions against the rest
    python scripts/wet_guard.py --self-hash        # this engine's hash, its header comments aside
    WET_BASELINE_ADD="<approval text>" python scripts/wet_guard.py --write-baseline [PLACE]

Exit status: 0 clean, 1 WET code found, 3 the guard could not run (the reason is on stderr).

The engine knows nothing about the repository it reads. Everything repository-specific is in
wet_guard.toml at the repository root, found by walking up from the working directory (or from
the file, with --file): the source roots ("." for all), the excluded paths, the baseline file,
the calibration, and the jobs. A repository without the file is not checked (exit 0). The
sources are the covered .py files git tracks or has staged, plus the --file target.

Two detectors read every function under the roots:

- Copies. Two functions of `min_tokens` tokens or more are copies when their shapes are nearly
  the same: the syntax with every name, literal and docstring erased, keeping node types and the
  names of what each call calls, cut into runs of `shingle` tokens; a pair whose run sets
  overlap by `threshold` (Jaccard) or more is a copy. Copies join into groups. A function whose
  body only calls another one, handing it values, is a delegate, never a copy.
- Jobs. Each [[jobs]] entry names a job, its owning function ("path.py::Qual.name", or none
  while no shared function exists) and one of the built-in PREDICATES with its parameters. A
  function that matches is a second implementation, unless it is part of the owner: the owner,
  what it holds, and the functions of its module it calls. A call to the owner covers only what
  it hands the owner; the rest of the function is still read. Filed under the first job it matches.

The baseline lists the groups and second implementations that exist today, each with the
function it collapses into and an approval. It only shrinks: --check fails on anything not in it
and on any entry that no longer matches (--write-baseline drops those freely, and renames a
member that only moved). Each added entry needs its own approval text, given in the approval
variable, one entry per run; reusing an approval already in the baseline is refused.

--diff judges what the branch wrote since its merge base with <base>: the functions it adds or
whose body (local names erased) it edits, leaving out those that only moved and those equal to
origin/main's (merged from main). It fails when such a function is a copy or a second
implementation no entry covers; when it edits a baselined copy, judged against the baseline at
the merge base, unless the edit makes it only call the function it collapses into; when the
owner of a baselined group is edited apart from its copies; when the baseline grows without a
unique approval per entry (every added entry is printed); and when wet_guard.toml loosens
detection without its own config_approval. It judges with the configuration and the engine at
the merge base whenever the branch changes them.

--file fails on a copy or second implementation in that file that the baseline does not list,
and on a baselined copy edited since HEAD (the same rule). A file that does not read or parse is
skipped with a note.

Per-file results are cached under the user cache directory (shared by every checkout), keyed on
each file's path and content, the Python version, this engine and the configuration. Standard
library only (Python 3.11+, or tomli)."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import math
import os
import pickle
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

CONFIG_NAME = "wet_guard.toml"
ENGINE_ENV = "WET_GUARD_ENGINE_FROM"  # set when the engine at the merge base judges a change
CACHE_VERSION = 2
CACHE_DAYS = 14
LISTED = 10  # partners named in one message


class GuardError(Exception):
    """The guard could not run: a configuration, git or source problem, never WET code."""


def self_hash(text: str) -> str:
    """sha256 of an engine's text from its first line that is neither a comment nor blank, so a
    copy whose license header was rewritten hashes the same."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")), len(lines))
    return hashlib.sha256("".join(lines[start:]).encode()).hexdigest()


ENGINE_HASH = self_hash(Path(__file__).read_text(encoding="utf-8"))


# --- Configuration --------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    name: str
    owner: str | None  # "path/to/module.py::Qual.name"
    predicate: str
    params: tuple = ()  # sorted (name, value) pairs handed to the predicate

    def matches(self, nodes, module) -> bool:
        return PREDICATES[self.predicate](nodes, module, **dict(self.params))

    @property
    def owner_name(self) -> str:
        return _name(self.owner)


@dataclass(frozen=True)
class Config:
    root: Path
    roots: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    baseline: str = "wet_baseline.json"
    threshold: float = 0.8
    min_tokens: int = 40
    shingle: int = 6
    approval_env: str = "WET_BASELINE_ADD"
    config_approval: str = ""
    jobs: tuple[Job, ...] = ()

    @property
    def baseline_path(self) -> Path:
        return self.root / self.baseline

    @property
    def digest(self) -> str:
        """What one file's analysis depends on: the engine, the Python version, the jobs."""
        return hashlib.sha1(repr((ENGINE_HASH, sys.version_info[:2], self.shingle, self.jobs)).encode()).hexdigest()

    def job(self, name: str) -> Job | None:
        return next((j for j in self.jobs if j.name == name), None)

    def covers(self, rel: str) -> bool:
        """A Python file under a root and outside every exclude glob (matched against "/" + the
        repository-relative path, so "*/tests/*" excludes a top-level tests/ too)."""
        if not rel.endswith(".py") or not any(r == "." or rel.startswith(f"{r}/") for r in self.roots):
            return False
        return not any(fnmatch.fnmatchcase("/" + rel, pattern) for pattern in self.exclude)


_SETTINGS = Config.__dataclass_fields__.keys() - {"root"}
_TYPES = {"threshold": (int, float), "min_tokens": int, "shingle": int, "baseline": str, "approval_env": str,
          "config_approval": str}


def find_root(start: Path) -> Path | None:
    start = start.resolve()
    for directory in (start, *start.parents):
        if (directory / CONFIG_NAME).is_file():
            return directory
    return None


def _toml():
    try:
        import tomllib
    except ModuleNotFoundError:
        try:
            import tomli as tomllib
        except ModuleNotFoundError:
            raise GuardError(f"reading {CONFIG_NAME} needs Python 3.11 or later, or the tomli package") from None
    return tomllib


def load_config(root: Path, text: str | None = None, check_dirs: bool = True) -> Config:
    """The repository's wet_guard.toml (or ``text``), validated: a missing or unknown setting, a
    wrong type, a root that is not a directory, an unknown predicate or predicate parameter is
    an error, never ignored."""
    if text is None:
        text = (root / CONFIG_NAME).read_text(encoding="utf-8")
    toml = _toml()
    try:
        data = toml.loads(text)
    except toml.TOMLDecodeError as exc:
        raise GuardError(f"{CONFIG_NAME}: {exc}") from None

    def bad(message):
        return GuardError(f"{CONFIG_NAME}: {message}")

    unknown = data.keys() - _SETTINGS
    if unknown:
        raise bad(f"unknown settings {sorted(unknown)}")
    roots = data.pop("roots", None)
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) and r.strip() for r in roots):
        raise bad('roots must be a non-empty list of directories, e.g. roots = ["src"] (or ["."])')
    roots = tuple(r.strip().strip("/") or "." for r in roots)
    missing = [r for r in roots if not (root / r).is_dir()]
    if check_dirs and missing:
        raise bad(f"roots that are not directories: {missing}")
    exclude = data.pop("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(e, str) for e in exclude):
        raise bad("exclude must be a list of glob strings")
    for key, kind in _TYPES.items():
        if key in data and (not isinstance(data[key], kind) or isinstance(data[key], bool)):
            raise bad(f"{key} must be a {kind.__name__ if isinstance(kind, type) else 'number'}")
    if not 0 < data.get("threshold", 0.8) <= 1 or data.get("min_tokens", 1) < 1 or data.get("shingle", 1) < 1:
        raise bad("threshold must be in (0, 1], min_tokens and shingle at least 1")
    jobs = []
    raw = data.pop("jobs", [])
    if not isinstance(raw, list):
        raise bad("jobs must be [[jobs]] tables")
    for entry in raw:
        entry = dict(entry)
        name, predicate, owner = entry.pop("name", None), entry.pop("predicate", None), entry.pop("owner", None)
        if not isinstance(name, str) or not isinstance(predicate, str):
            raise bad(f"every [[jobs]] entry needs a name and a predicate: {name or entry}")
        if owner is not None and (not isinstance(owner, str) or "::" not in owner):
            raise bad(f"job {name!r}: owner must be \"path.py::Qual.name\"")
        if predicate not in PREDICATES:
            raise bad(f"job {name!r}: unknown predicate {predicate!r}, one of {sorted(PREDICATES)}")
        allowed = PREDICATES[predicate].__code__.co_varnames[2:PREDICATES[predicate].__code__.co_argcount]
        if entry.keys() - set(allowed):
            raise bad(f"job {name!r}: {predicate} takes {list(allowed)}")
        if any(j.name == name for j in jobs):
            raise bad(f"job {name!r} is named twice")
        params = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in entry.items()))
        jobs.append(Job(name, owner, predicate, params))
    return Config(root=root, roots=roots, exclude=tuple(exclude), jobs=tuple(jobs), **data)


def weakened(base: Config, cfg: Config) -> list[str]:
    """How ``cfg`` detects less than ``base``: a root removed, an exclude added, the threshold or
    min_tokens raised, the shingle or baseline changed, a job removed or its predicate or
    parameters changed. A new job, a lower bar or a moved owner is not."""
    out = []
    for what, items in (("roots removed", set(base.roots) - set(cfg.roots)),
                        ("excludes added", set(cfg.exclude) - set(base.exclude))):
        if items:
            out.append(f"{what}: {sorted(items)}")
    for key in ("threshold", "min_tokens"):
        if getattr(cfg, key) > getattr(base, key):
            out.append(f"{key} raised from {getattr(base, key)} to {getattr(cfg, key)}")
    for key in ("shingle", "baseline"):
        if getattr(cfg, key) != getattr(base, key):
            out.append(f"{key} changed from {getattr(base, key)} to {getattr(cfg, key)}")
    for job in base.jobs:
        now = cfg.job(job.name)
        if now is None:
            out.append(f"job {job.name!r} removed")
        elif (now.predicate, now.params) != (job.predicate, job.params):
            out.append(f"job {job.name!r} detects differently")
    return out


# --- Reading the source ---------------------------------------------------------------------


@dataclass(frozen=True)
class Module:
    """What a predicate may know beyond one function: the names of the module's functions that
    only hand back one number divided by another (a ratio)."""
    ratio_helpers: frozenset = frozenset()


@dataclass
class Function:
    place: str  # "path/to/module.py::Class.method"
    exact: str = ""  # the body with its docstring and local names erased, hashed
    shingles: frozenset = frozenset()
    size: int = 0
    job: str | None = None  # the job it is a second implementation of
    delegate: str | None = None  # what it only calls, when its body is that one call


def _name(place: str) -> str:
    return place.split("::", 1)[-1].rsplit(".", 1)[-1]


def _lambda_function(assign):
    """``name = lambda ...: body`` at module or class level, read as ``def name(...): return body``."""
    fields = {"name": assign.targets[0].id, "args": assign.value.args, "body": [ast.Return(value=assign.value.body)],
              "decorator_list": [], "returns": None}
    if "type_params" in ast.FunctionDef._fields:
        fields["type_params"] = []
    return ast.copy_location(ast.FunctionDef(**fields), assign)


def _functions(node, prefix=""):
    """(qualified name, node) of every function, methods, nested ones and module- or class-level
    lambdas bound to a name included."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = f"{prefix}{child.name}"
            if not isinstance(child, ast.ClassDef):
                yield name, child
            yield from _functions(child, f"{name}.")
        elif isinstance(node, (ast.Module, ast.ClassDef)) and isinstance(child, ast.Assign) \
                and isinstance(child.value, ast.Lambda) and len(child.targets) == 1 \
                and isinstance(child.targets[0], ast.Name):
            yield f"{prefix}{child.targets[0].id}", _lambda_function(child)
        else:
            yield from _functions(child, prefix)


def _body(function):
    """The function's statements without its docstring."""
    body = list(function.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    return body


def _declares(body) -> bool:
    """A body that only declares the function (pass, ``...``, raise NotImplementedError, or
    nothing past the docstring): an interface, not an implementation, so never a copy."""
    def bare(statement):
        if isinstance(statement, ast.Pass):
            return True
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            return statement.value.value is Ellipsis
        if isinstance(statement, ast.Raise) and statement.exc is not None:
            exc = statement.exc.func if isinstance(statement.exc, ast.Call) else statement.exc
            return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
        return False
    return all(map(bare, body))


_COMPUTES = (ast.BinOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp,
             ast.GeneratorExp, ast.Subscript)


def _delegate(body) -> str | None:
    """The name a body only calls, handing it values (``return owner(a, b=c)``, awaited or not),
    computing nothing itself: a delegate, never a copy."""
    if len(body) != 1 or not isinstance(body[0], (ast.Return, ast.Expr)):
        return None
    value = body[0].value
    if isinstance(value, ast.Await):
        value = value.value
    if not isinstance(value, ast.Call) or not _callee(value):
        return None
    handed = [*value.args, *(k.value for k in value.keywords)]
    if any(isinstance(n, _COMPUTES) for a in handed for n in ast.walk(a)):
        return None
    return _callee(value)


def _git(root: Path, *args) -> str:
    try:
        run = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    except OSError as exc:
        raise GuardError(f"git could not run: {exc}") from None
    if run.returncode:
        raise GuardError(f"git {' '.join(args)} failed: {run.stderr.strip() or f'exit {run.returncode}'}")
    return run.stdout


def _show(root: Path, ref: str, rel: str) -> str | None:
    """``rel`` (relative to ``root``) as it is at ``ref``, or None where it is not."""
    try:
        run = subprocess.run(["git", "show", f"{ref}:./{rel}"], cwd=root, capture_output=True)
        return run.stdout.decode("utf-8") if run.returncode == 0 else None
    except (OSError, UnicodeDecodeError):
        return None


def source_files(cfg: Config, extra=()) -> list[str]:
    """The covered files git tracks or has staged, plus ``extra``; every covered file when the
    root is not in a git checkout."""
    try:
        listed = _git(cfg.root, "ls-files", "-z", "--cached", "--", *cfg.roots).split("\0")
    except GuardError:
        listed = [p.relative_to(cfg.root).as_posix() for r in cfg.roots for p in (cfg.root / r).rglob("*.py")]
    return sorted({rel for rel in (*listed, *extra) if rel and cfg.covers(rel) and (cfg.root / rel).is_file()})


_UNREADABLE = (SyntaxError, ValueError, RecursionError, MemoryError)  # UnicodeDecodeError is a ValueError


def body_hashes(rel: str, text: str | None) -> dict[str, str]:
    """{place: body hash} of every function in one module's text, to tell what a change edited:
    a docstring, comment, signature or local name edit leaves the hash as it was."""
    try:
        return {f"{rel}::{name}": exact_hash(node) for name, node in _functions(ast.parse(text or ""))}
    except _UNREADABLE:
        return {}


def moves(old: dict[str, str], new: dict[str, str]) -> dict[str, str]:
    """{new place: old place} of each function that only moved: its place is new and its body
    hash is that of an old place that is gone."""
    gone: dict[str, list[str]] = {}
    for place, digest in sorted(old.items()):
        if place not in new:
            gone.setdefault(digest, []).append(place)
    return {place: gone[digest].pop(0) for place, digest in sorted(new.items())
            if place not in old and gone.get(digest)}


# --- Copies ---------------------------------------------------------------------------------


_ATTRIBUTES = {"lineno", "col_offset", "end_lineno", "end_col_offset", "type_comment"}


def exact_hash(function) -> str:
    """The body with its docstring and local names (parameters, lambda parameters, assigned
    names) erased: module names, attributes, literals and called helpers stay."""
    body = _body(function)
    local = {arg.arg for arg in ast.walk(function.args) if isinstance(arg, ast.arg)}
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                local.add(node.id)
            elif isinstance(node, ast.arg):
                local.add(node.arg)
    out: list[str] = []

    def dump(value):
        if isinstance(value, list):
            out.append("[")
            for item in value:
                dump(item)
            out.append("]")
        elif isinstance(value, ast.Name):
            out.append(f"Name({'_' if value.id in local else value.id})")
        elif isinstance(value, ast.arg):
            out.append("arg(_)")
        elif isinstance(value, ast.AST):
            out.append(type(value).__name__ + "(")
            for name in value._fields:
                if name not in _ATTRIBUTES:
                    dump(getattr(value, name, None))
            out.append(")")
        else:
            out.append(repr(value))

    dump(body)
    return hashlib.sha1("".join(out).encode()).hexdigest()


_SKIP_NODES = (ast.expr_context,)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _callee(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def shape_tokens(function) -> list[str]:
    """The body's syntax in order: node types, and for a call the name of what it calls; every
    other name, every literal and the docstring erased."""
    out: list[str] = []

    def walk(node):
        if isinstance(node, _SKIP_NODES):
            return
        if isinstance(node, ast.Call):
            out.append("call:" + _callee(node))
        else:
            out.append(type(node).__name__)
            if isinstance(node, _SCOPES):
                return  # a nested function or class is read on its own
        for child in ast.iter_child_nodes(node):
            walk(child)

    for statement in _body(function):
        walk(statement)
    return out


def shingle_set(tokens: list[str], width: int) -> frozenset:
    """Runs of ``width`` tokens, hashed stably so a cached set compares with a fresh one."""
    return frozenset(int.from_bytes(hashlib.blake2b("\x1f".join(tokens[i:i + width]).encode(), digest_size=8).digest())
                     for i in range(len(tokens) - width + 1))


def jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


def _comparable(functions: list[Function], cfg: Config) -> list[Function]:
    return [f for f in functions if f.size >= cfg.min_tokens and not f.delegate]


def near_pairs(sets: list[frozenset], threshold: float):
    """(i, j) of every pair of distinct sets at or above the threshold, found by prefix
    filtering: sets with a Jaccard of t share a token among the first |A| - ceil(t|A|) + 1 of
    each, rarest first."""
    freq = Counter(s for a in sets for s in a)
    index: dict[int, list[int]] = {}
    for i in sorted(range(len(sets)), key=lambda i: len(sets[i])):
        a = sets[i]
        tokens = sorted(a, key=lambda s: (freq[s], s))
        seen = set()
        for s in tokens[:len(a) - math.ceil(threshold * len(a) - 1e-9) + 1]:
            for j in index.get(s, ()):
                if j not in seen:
                    seen.add(j)
                    if len(sets[j]) >= threshold * len(a) and jaccard(a, sets[j]) >= threshold:
                        yield i, j
            index.setdefault(s, []).append(i)


def copy_groups(functions: list[Function], cfg: Config) -> list[frozenset]:
    """Groups of functions joined by a near pair. Functions of one shape join at once and the
    pairing reads each shape once, so many same-shape functions cost no more than one."""
    parent: dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_shape: dict[frozenset, list[str]] = {}
    for f in _comparable(functions, cfg):
        by_shape.setdefault(f.shingles, []).append(f.place)
    shapes = list(by_shape)
    for places in by_shape.values():
        for other in places:
            parent[find(other)] = find(places[0])
    for i, j in near_pairs(shapes, cfg.threshold):
        parent[find(by_shape[shapes[i]][0])] = find(by_shape[shapes[j]][0])
    groups: dict[str, set] = {}
    for place in parent:
        groups.setdefault(find(place), set()).add(place)
    return sorted((frozenset(g) for g in groups.values() if len(g) > 1), key=sorted)


def partners(targets: list[Function], functions: list[Function], cfg: Config) -> dict[str, set[str]]:
    """{target place: places it is a copy of}, reading every other function once and each
    target shape once: what --file needs without pairing the whole repository."""
    out = {t.place: set() for t in targets}
    shapes: dict[frozenset, int] = {}
    for t in _comparable(targets, cfg):
        shapes.setdefault(t.shingles, len(shapes))
    sets = list(shapes)
    holders: dict[int, list[int]] = {}
    for i, s in enumerate(sets):
        for token in s:
            holders.setdefault(token, []).append(i)
    found: list[set] = [set() for _ in sets]
    for f in _comparable(functions, cfg):
        shared = Counter(i for token in f.shingles for i in holders.get(token, ()))
        for i, n in shared.items():
            if n / (len(sets[i]) + len(f.shingles) - n) >= cfg.threshold:
                found[i].add(f.place)
    for t in _comparable(targets, cfg):
        out[t.place] = found[shapes[t.shingles]] - {t.place}
    return out


# --- Job predicates -------------------------------------------------------------------------
# Each takes the nodes of one function's own body (nested functions and classes are read on
# their own), what the module tells (Module), and the parameters its [[jobs]] entry gives.


def own_nodes(function) -> list:
    out, stack = [], [n for n in _body(function) if not isinstance(n, _SCOPES)]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(child for child in ast.iter_child_nodes(node) if not isinstance(child, _SCOPES))
    return out


def _calls(nodes) -> set[str]:
    return {_callee(n) for n in nodes if isinstance(n, ast.Call)}


def _names(nodes) -> set[str]:
    return {n.id for n in nodes if isinstance(n, ast.Name)} | {n.attr for n in nodes if isinstance(n, ast.Attribute)}


def _strings(nodes) -> set[str]:
    return {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _bound(nodes, test) -> set[str]:
    """Local names assigned a value ``test`` accepts (``name = value``)."""
    return {n.targets[0].id for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name) and test(n.value)}


def _percent(node) -> bool:
    return any(isinstance(n, ast.Constant) and n.value in (100, "100") for n in ast.walk(node))


def _whole(divisor, conversions=()) -> bool:
    """A divisor that is a whole made of parts, never a fixed number (``/ 2`` takes a half), a
    percent (``/ 100``, ``/ (100 + rate)``) or a conversion (a name holding one of
    ``conversions``, such as a rate)."""
    if isinstance(divisor, ast.Constant) or _percent(divisor):
        return False
    return not any(word in name.lower() for name in _names(list(ast.walk(divisor))) for word in conversions)


def _divides(node, conversions=()) -> bool:
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and _whole(node.right, conversions)


def _helper_call(node, module) -> bool:
    return isinstance(node, ast.Call) and _callee(node) in module.ratio_helpers


def _ratio(node, ratios, module, conversions) -> bool:
    """``a * b / c``, or ``a * r`` where r is ``b / c``, a name bound to one, or a call to a
    module function that hands one back: a part's share of a whole."""
    if not isinstance(node, ast.BinOp):
        return False
    if isinstance(node.op, ast.Div):
        return isinstance(node.left, ast.BinOp) and isinstance(node.left.op, ast.Mult) \
            and not _percent(node.left) and _whole(node.right, conversions)
    if isinstance(node.op, ast.Mult):
        return any(_divides(side, conversions) or (isinstance(side, ast.Name) and side.id in ratios)
                   or _helper_call(side, module) for side in (node.left, node.right))
    return False


def _leftover(node, totals) -> bool:
    """``parts[i] += total - sum(parts)`` or ``parts[i] = total - sum(parts)``: the remainder
    handed to one part."""
    if isinstance(node, ast.AugAssign):
        target = node.target
    elif isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    else:
        return False
    return (isinstance(target, ast.Subscript) and isinstance(node.value, ast.BinOp) and isinstance(node.value.op, ast.Sub)
            and isinstance(node.value.right, ast.Call) and _callee(node.value.right) in totals)


def _cents(nodes, ratios) -> bool:
    """A ratio rounded to cents written out: ``round(<ratio>, 2)`` or
    ``(<ratio>).quantize(Decimal("0.01"))``."""
    inside = {id(n) for r in ratios for n in ast.walk(r)}
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if _callee(node) == "round" and len(node.args) == 2 and isinstance(node.args[1], ast.Constant) \
                and node.args[1].value == 2 and any(id(n) in inside for n in ast.walk(node.args[0])):
            return True
        if _callee(node) == "quantize" and isinstance(node.func, ast.Attribute) and "0.01" in _strings(
                list(ast.walk(node))) and any(id(n) in inside for n in ast.walk(node.func.value)):
            return True
    return False


def share_split(nodes, module, vocabulary, strings=(), remainder=True, conversions=()) -> bool:
    """An amount shared over parts by ratio (or, with ``remainder``, a remainder handed to one
    part), in a function that names one of ``vocabulary`` (the unit's helpers, so a quantity or
    display share is not one) or rounds the ratio to cents by hand, and, when given, one of the
    string literals ``strings``. A divisor or ratio name holding one of ``conversions`` (a rate,
    an hour count) converts or measures, never splits money."""
    vocabulary = set(vocabulary)
    if strings and not _strings(nodes) & set(strings):
        return False
    bound = {name for name in _bound(nodes, lambda v: _divides(v, conversions) or _helper_call(v, module))
             if not any(word in name.lower() for word in conversions)}
    ratios = [n for n in nodes if _ratio(n, bound, module, conversions)]
    if not ratios and not (remainder and any(_leftover(n, vocabulary | {"sum"}) for n in nodes)):
        return False
    return bool((_calls(nodes) | _names(nodes)) & vocabulary) or _cents(nodes, ratios)


def places_rounding(nodes, module, places, rounders=("quantize", "round")) -> bool:
    """A value rounded by one of ``rounders`` to places read from one of ``places``, directly or
    through a local name bound to one."""
    places = set(places)
    places |= _bound(nodes, lambda v: bool(_names(list(ast.walk(v))) & places))
    for node in nodes:
        if isinstance(node, ast.Call) and _callee(node) in rounders:
            for argument in [*node.args, *(k.value for k in node.keywords)]:
                if _names(list(ast.walk(argument))) & places:
                    return True
    return False


def _asks(call: ast.Call, awaited: set) -> bool:
    """A call that asks a service, not a mapping: awaited, given a literal address, or given
    keyword arguments (``widths.get(ch)`` is none of these)."""
    first = call.args[0] if call.args else None
    return id(call) in awaited or bool(call.keywords) or isinstance(first, ast.JoinedStr) \
        or (isinstance(first, ast.Constant) and isinstance(first.value, str))


def page_follow(nodes, module, words=("has_more", "next_page", "next_cursor", "cursor", "starting_after", "page",
                                      "offset", "Link"), fetch=("get", "post", "request", "fetch"),
                collect=("extend", "append")) -> bool:
    """A loop that asks again for the next page of a list until none is left: a while loop that
    names a page word, asks a service and collects what came back (``collect``, or ``+=`` into
    a list the function started)."""
    lists = _bound(nodes, lambda v: isinstance(v, (ast.List, ast.ListComp)))
    lists |= {t.id for n in nodes if isinstance(n, ast.Assign) and isinstance(n.value, ast.Tuple)
              for target in n.targets if isinstance(target, ast.Tuple)
              for t, v in zip(target.elts, n.value.elts) if isinstance(t, ast.Name) and isinstance(v, ast.List)}
    for node in nodes:
        if isinstance(node, ast.While):
            inner = list(ast.walk(node))
            seen = _strings(inner) | _names(inner) | {n.arg for n in inner if isinstance(n, ast.keyword) and n.arg}
            awaited = {id(n.value) for n in inner if isinstance(n, ast.Await)}
            asked = any(isinstance(n, ast.Call) and _callee(n) in fetch and _asks(n, awaited) for n in inner)
            collected = bool(_calls(inner) & set(collect)) or any(
                isinstance(n, ast.AugAssign) and isinstance(n.op, ast.Add) and isinstance(n.target, ast.Name)
                and n.target.id in lists for n in inner)
            if seen & set(words) and asked and collected:
                return True
    return False


def dict_shape(nodes, module, keys, handed=("detail",)) -> bool:
    """A dict holding every one of ``keys`` (a literal or ``dict(...)``) that the function hands
    out: returns it (or a name bound to it), passes it as one of the ``handed`` keywords or sets
    it as such an attribute. A dict built only to read or translate a stored one is not."""
    keys = set(keys)

    def shaped(node):
        if isinstance(node, ast.Dict):
            return keys <= {k.value for k in node.keys if isinstance(k, ast.Constant)}
        return isinstance(node, ast.Call) and _callee(node) == "dict" and keys <= {k.arg for k in node.keywords}

    returned = [n.value for n in nodes if isinstance(n, ast.Return) and n.value is not None]
    names = {r.id for r in returned if isinstance(r, ast.Name)}
    out = returned + [k.value for k in nodes if isinstance(k, ast.keyword) and k.arg in handed]
    for n in nodes:
        if isinstance(n, ast.Assign) and len(n.targets) == 1:
            target = n.targets[0]
            if (isinstance(target, ast.Name) and target.id in names) or \
                    (isinstance(target, ast.Attribute) and target.attr in handed):
                out.append(n.value)
    return any(map(shaped, out))


def returns_call(nodes, module, returns, keyword, calls) -> bool:
    """``return <returns>(<keyword>=<one of calls>(<parameter>, ...))``, or the same call bound
    to a name that is returned: a factory for whatever the caller hands it. A function that
    passes a fixed first argument is not one."""
    built = {n.targets[0].id: n.value for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1
             and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Call)}
    for node in nodes:
        if not isinstance(node, ast.Return):
            continue
        value = built.get(node.value.id) if isinstance(node.value, ast.Name) else node.value
        if isinstance(value, ast.Call) and _callee(value) == returns:
            for k in value.keywords:
                if k.arg == keyword and isinstance(k.value, ast.Call) and _callee(k.value) in calls \
                        and k.value.args and isinstance(k.value.args[0], (ast.Name, ast.Starred)):
                    return True
    return False


PREDICATES = {f.__name__: f for f in (share_split, places_rounding, page_follow, dict_shape, returns_call)}


def _outside_calls(nodes, name) -> list:
    """``nodes`` without what calls to ``name`` hold: what the function does beyond handing work
    to it."""
    inside = {id(n) for call in nodes if isinstance(call, ast.Call) and _callee(call) == name for n in ast.walk(call)}
    return [n for n in nodes if id(n) not in inside]


def owner_parts(rel: str, found: list, cfg: Config) -> dict[str, set[str]]:
    """{job name: places in this module that are part of the job's owner}: the owner and the
    module's functions it calls, directly or through each other (what they hold is covered by
    the place prefix)."""
    by_name: dict[str, list] = {}
    for name, node in found:
        by_name.setdefault(name.rsplit(".", 1)[-1], []).append((name, node))
    out = {}
    for job in cfg.jobs:
        if not job.owner or job.owner.split("::", 1)[0] != rel:
            continue
        qual = job.owner.split("::", 1)[1]
        seen, stack = set(), [(n, node) for n, node in found if n == qual]
        while stack:
            name, node = stack.pop()
            if name not in seen:
                seen.add(name)
                for callee in _calls(ast.walk(node)):
                    stack.extend(by_name.get(callee, ()))
        out[job.name] = {f"{rel}::{n}" for n in seen} | {job.owner}
    return out


def job_of(place: str, node, cfg: Config, module: Module = Module(), parts=None) -> str | None:
    """The job this function is a second implementation of, if any."""
    nodes = own_nodes(node)
    for job in cfg.jobs:
        if job.owner is None:
            if job.matches(nodes, module):
                return job.name
            continue
        mine = (parts or {}).get(job.name, {job.owner})
        if any(place == p or place.startswith(p + ".") for p in mine):
            if job.matches(nodes, module):
                return None
            continue
        if job.matches(_outside_calls(nodes, job.owner_name), module):
            return job.name
    return None


def _returns_ratio(node) -> bool:
    body = _body(node)
    return len(body) == 1 and isinstance(body[0], ast.Return) and _divides(body[0].value)


def analyse(rel: str, text: str, cfg: Config) -> tuple[list[Function], Counter]:
    """One module's functions, declarations aside, and the names its calls call."""
    tree = ast.parse(text)
    found = list(_functions(tree))
    module = Module(frozenset(name for name, node in found if "." not in name and _returns_ratio(node)))
    parts = owner_parts(rel, found, cfg)
    references = Counter(_callee(node) for node in ast.walk(tree) if isinstance(node, ast.Call))
    functions = []
    for name, node in found:
        body = _body(node)
        if _declares(body):
            continue
        place, tokens = f"{rel}::{name}", shape_tokens(node)
        functions.append(Function(place, exact_hash(node), shingle_set(tokens, cfg.shingle), len(tokens),
                                  job_of(place, node, cfg, module, parts), _delegate(body)))
    return functions, references


# --- The whole source -----------------------------------------------------------------------


@dataclass
class Scan:
    functions: list[Function]
    groups: list[frozenset]
    references: Counter

    @property
    def hits(self) -> dict[str, str]:
        """{place: job} of every second implementation."""
        return {f.place: f.job for f in self.functions if f.job}

    @property
    def by_place(self) -> dict[str, Function]:
        return {f.place: f for f in self.functions}

    def copies(self) -> dict[str, set[str]]:
        """{place: the other members of its group}."""
        return {p: set(g) - {p} for g in self.groups for p in g}


def _cache_file(cfg: Config) -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "wet_guard" / f"{cfg.digest[:24]}.pickle"


def _load_cache(path: Path) -> dict:
    try:
        data = pickle.loads(path.read_bytes())
        if isinstance(data, dict) and data.get("version") == CACHE_VERSION and isinstance(data.get("entries"), dict):
            return data["entries"]
    except Exception:  # a missing, corrupt or foreign cache is rebuilt
        pass
    return {}


def _unpack(entry) -> tuple[list[Function], Counter]:
    _, rows, called = entry
    if not all(isinstance(row, tuple) and len(row) == 6 for row in rows):
        raise TypeError("cache entry of the wrong shape")
    functions = [Function(*row) for row in rows]
    if not all(isinstance(f.place, str) and isinstance(f.shingles, frozenset) for f in functions):
        raise TypeError("cache entry of the wrong shape")
    return functions, Counter(called)


def read_sources(cfg: Config, extra=()) -> tuple[list[Function], Counter, list[tuple[str, str]]]:
    """(functions, references, unreadable) of every covered module, from the cache where a
    module's path and content were analysed before; a module that does not read or parse is
    listed in unreadable with the reason, never analysed."""
    path = _cache_file(cfg)
    entries = _load_cache(path)
    now = int(time.time())
    used, dirty = {}, False
    functions, references, unreadable = [], Counter(), []
    for rel in source_files(cfg, extra):
        try:
            data = (cfg.root / rel).read_bytes()
        except OSError as exc:
            unreadable.append((rel, f"{type(exc).__name__}: {exc.strerror or exc}"))
            continue
        key = hashlib.sha1(rel.encode() + b"\0" + data).hexdigest()
        try:
            found, called = _unpack(entries[key])
        except Exception:
            try:
                found, called = analyse(rel, data.decode("utf-8"), cfg)
            except _UNREADABLE as exc:
                unreadable.append((rel, f"{type(exc).__name__}: {exc}"))
                continue
            dirty = True
        used[key] = (now, [(f.place, f.exact, f.shingles, f.size, f.job, f.delegate) for f in found], dict(called))
        functions += found
        references.update(called)
    if dirty:
        try:
            kept = {k: v for k, v in entries.items() if k not in used and now - v[0] < CACHE_DAYS * 86400}
        except Exception:
            kept = {}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_bytes(pickle.dumps({"version": CACHE_VERSION, "entries": {**kept, **used}},
                                         protocol=pickle.HIGHEST_PROTOCOL))
            os.replace(tmp, path)
        except OSError:
            pass  # an unwritable cache only costs time
    return functions, references, unreadable


def _readable(unreadable) -> None:
    if unreadable:
        raise GuardError(f"{len(unreadable)} source file(s) do not read or parse: "
                         + "; ".join(f"{rel}: {why}" for rel, why in unreadable[:5]))


def scan(cfg: Config, sources: dict[str, str] | None = None) -> Scan:
    """Both detectors over ``sources`` ({path: text}), the repository's own when not given."""
    if sources is None:
        functions, references, unreadable = read_sources(cfg)
        _readable(unreadable)
    else:
        functions, references = [], Counter()
        for rel, text in sources.items():
            found, called = analyse(rel, text, cfg)
            functions += found
            references.update(called)
    return Scan(functions, copy_groups(functions, cfg), references)


def keep_of(group, references: Counter) -> str:
    """The member a group collapses into: the most called by name, then the shortest path."""
    return min(group, key=lambda p: (-references[_name(p)], len(p), p))


def _listing(places) -> str:
    places = sorted(places)
    more = f" and {len(places) - LISTED} more" if len(places) > LISTED else ""
    return ", ".join(places[:LISTED]) + more


# --- Baseline -------------------------------------------------------------------------------


def load_baseline(cfg: Config, text: str | None = None, where: str | None = None) -> dict:
    """{"groups": [{"members", "keep", "approval", ...}], "jobs": {job: {"owner", "copies":
    {place: approval}}}}; a file of another shape is an error."""
    if text is None:
        text = cfg.baseline_path.read_text(encoding="utf-8") if cfg.baseline_path.exists() else ""
    try:
        data = json.loads(text) if text.strip() else {}
        groups = [dict(entry, members=sorted(entry["members"])) for entry in data.get("groups", [])]
        jobs = {name: {"owner": entry.get("owner"), "copies": dict(entry["copies"])}
                for name, entry in data.get("jobs", {}).items()}
        if not all(isinstance(p, str) for e in groups for p in e["members"]) or \
                not all(isinstance(p, str) and isinstance(a, (str, type(None)))
                        for e in jobs.values() for p, a in e["copies"].items()):
            raise TypeError("places and approvals must be strings")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GuardError(f"{where or cfg.baseline}: not a baseline ({type(exc).__name__}: {exc})") from None
    return {"groups": groups, "jobs": jobs}


def _members(baseline: dict) -> set[str]:
    return {p for e in baseline["groups"] for p in e["members"]} | \
        {p for e in baseline["jobs"].values() for p in e["copies"]}


def _approvals(baseline: dict) -> set[str]:
    return {e.get("approval") for e in baseline["groups"]} | \
        {a for e in baseline["jobs"].values() for a in e["copies"].values()}


def baseline_moves(cfg: Config, functions: list[Function], baseline: dict, ref: str | None, candidates=None) -> dict:
    """{new place: baselined place} of each baselined function that only moved since ``ref``:
    gone from the source, its body at ``ref`` the same as a place the baseline does not list."""
    if ref is None:
        return {}
    present = {f.place: f.exact for f in functions}
    listed = _members(baseline)
    vanished = listed - present.keys()
    old = {}
    for rel in sorted({p.split("::", 1)[0] for p in vanished}):
        hashes = body_hashes(rel, _show(cfg.root, ref, rel))
        old.update({p: hashes[p] for p in vanished if p in hashes})
    return moves(old, {p: h for p, h in present.items() if p not in listed
                       and (candidates is None or p in candidates)})


def compare(found: Scan, baseline: dict, cfg: Config, aliases=None) -> dict:
    """What the source holds beyond the baseline (new), and what the baseline holds that the
    source no longer does (stale). ``aliases`` maps a moved place to its baselined one."""
    alias = (aliases or {}).get
    entries = [frozenset(e["members"]) for e in baseline["groups"]]
    mapped = [(g, frozenset(alias(p, p) for p in g)) for g in found.groups]
    new_groups = [g for g, m in mapped if not any(m <= e for e in entries)]
    shrunk = []
    for entry in baseline["groups"]:
        members = frozenset(entry["members"])
        live = frozenset().union(*[m for _, m in mapped if m <= members])
        if live != members:
            shrunk.append((entry, live))
    listed = {(job, place) for job, e in baseline["jobs"].items() for place in e["copies"]}
    current = {(job, alias(place, place)) for place, job in found.hits.items()}
    wrong_owner = sorted(name for name, e in baseline["jobs"].items()
                         if cfg.job(name) is None or cfg.job(name).owner != e.get("owner"))
    places = {f.place for f in found.functions}
    missing_owner = sorted(j.owner for j in cfg.jobs if j.owner is not None and j.owner not in places)
    unapproved = [e["members"] for e in baseline["groups"] if not e.get("approval")] + \
        [f"{place} ({job})" for job, e in baseline["jobs"].items() for place, a in e["copies"].items() if not a]
    return {"new_groups": new_groups, "shrunk": shrunk,
            "new_hits": sorted((job, place) for place, job in found.hits.items() if (job, alias(place, place)) not in listed),
            "stale_hits": sorted(listed - current), "wrong_owner": wrong_owner,
            "missing_owner": missing_owner, "unapproved": unapproved}


def write_baseline(found: Scan, baseline: dict, approval: str | None, cfg: Config, aliases=None,
                   only: str | None = None) -> list[str]:
    """Rewrite the baseline to what the source holds. Dropping and renaming a moved member are
    free; adding needs an approval of its own, one entry per run: the one entry there is, or the
    first one holding ``only`` (its copy group before its jobs). Other new entries stay out (and
    keep failing --check)."""
    alias = (aliases or {}).get
    result = compare(found, baseline, cfg, aliases)
    pending = [", ".join(sorted(g)) for g in result["new_groups"]] + [f"{p} ({j})" for j, p in result["new_hits"]]
    if only:
        result["new_groups"] = [g for g in result["new_groups"] if only in g][:1]
        result["new_hits"] = [(j, p) for j, p in result["new_hits"] if p == only][:0 if result["new_groups"] else 1]
    added = len(result["new_groups"]) + len(result["new_hits"])
    if only and not added:
        return [f"refused: {only} is in no new entry; new entries: {'; '.join(pending) or 'none'}"]
    if added and not approval:
        return [f"refused: {added} new entries; each needs {cfg.approval_env}=\"<approval text>\" of its own, "
                "one entry per run. Call the shared function and delete the copy instead"]
    if added > 1:
        return [f"refused: {added} new entries; name the one to add (--write-baseline PLACE), each with its own "
                "approval: " + "; ".join(pending)]
    if added and approval in _approvals(baseline):
        return ["refused: that approval text is already in the baseline; each entry needs its own"]
    groups = []
    for entry in baseline["groups"]:
        members = frozenset(entry["members"])
        for g in found.groups:
            if frozenset(alias(p, p) for p in g) <= members:
                groups.append({**entry, "members": sorted(g), "keep": keep_of(g, found.references)})
    seen = set()
    groups = [g for g in groups if not (tuple(g["members"]) in seen or seen.add(tuple(g["members"])))]
    groups += [{"members": sorted(g), "keep": keep_of(g, found.references), "approval": approval}
               for g in result["new_groups"]]
    jobs, adding = {}, set(result["new_hits"])
    for job in cfg.jobs:
        old = baseline["jobs"].get(job.name, {}).get("copies", {})
        copies = {p: old.get(alias(p, p)) or approval for p, j in sorted(found.hits.items())
                  if j == job.name and (alias(p, p) in old or (j, p) in adding)}
        if copies:
            jobs[job.name] = {"owner": job.owner, "copies": copies}
    cfg.baseline_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.baseline_path.write_text(json.dumps({"groups": sorted(groups, key=lambda g: g["members"]), "jobs": jobs},
                                            indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return []


def _second(place: str, job_name: str, cfg: Config) -> str:
    owner = cfg.job(job_name).owner
    return f"{place} is a second {job_name}: " + (f"call {owner}, delete the copy" if owner
                                                   else "build the one shared function, delete the copies")


def check_problems(result: dict, cfg: Config) -> list[str]:
    out = []
    for g in result["new_groups"]:
        out.append("copies, not in the baseline: " + ", ".join(sorted(g)))
    for job, place in result["new_hits"]:
        out.append(_second(place, job, cfg) + " (not in the baseline)")
    for entry, live in result["shrunk"]:
        gone = sorted(set(entry["members"]) - live)
        out.append("baseline entry no longer matches, rewrite it (--write-baseline): " + ", ".join(gone))
    for job, place in result["stale_hits"]:
        out.append(f"baseline copy of {job} no longer matches, rewrite it (--write-baseline): {place}")
    for job in result["wrong_owner"]:
        out.append(f"baseline owner of {job!r} differs from {CONFIG_NAME}")
    for owner in result["missing_owner"]:
        out.append(f"owner {owner} is gone: name the job's new owner in {CONFIG_NAME}")
    for entry in result["unapproved"]:
        out.append(f"baseline entry without an approval: {entry}")
    return out


# --- A change -------------------------------------------------------------------------------


def changes(cfg: Config, base: str, main: str | None = None) -> tuple[set[str], dict[str, str]]:
    """(touched, moved) since ``base``: the places of the functions the working tree adds or
    whose body it edits, leaving out those whose body is ``main``'s at the same place (merged
    from main), and {new place: old place} of those that only moved."""
    fields = _git(cfg.root, "diff", "--relative", "--name-status", "-M", "-z", base, "--").split("\0")
    olds, news = set(), set()
    i = 0
    while i < len(fields) - 1:
        status = fields[i]
        if status[:1] in "RC":
            if status[0] == "R":
                olds.add(fields[i + 1])
            news.add(fields[i + 2])
            i += 3
            continue
        if status[:1] != "A":
            olds.add(fields[i + 1])
        if status[:1] != "D":
            news.add(fields[i + 1])
        i += 2
    old, new = {}, {}
    for rel in sorted(filter(cfg.covers, olds)):
        old.update(body_hashes(rel, _show(cfg.root, base, rel)))
    for rel in sorted(filter(cfg.covers, news)):
        if (cfg.root / rel).is_file():
            new.update(body_hashes(rel, (cfg.root / rel).read_text(encoding="utf-8", errors="replace")))
    moved = moves(old, new)
    touched = {p for p, digest in new.items() if p not in moved and old.get(p) != digest}
    if main:
        at_main: dict[str, dict] = {}
        for place in sorted(touched):
            rel = place.split("::", 1)[0]
            if rel not in at_main:
                at_main[rel] = body_hashes(rel, _show(cfg.root, main, rel))
            if at_main[rel].get(place) == new[place]:
                touched.discard(place)
    return touched, moved


def edit_problems(found: Scan, edited: set[str], before: dict, cfg: Config, keep_rule: bool = True) -> list[str]:
    """Baselined copies the change edits without deleting them or making them only call what
    they collapse into, judged against ``before`` (the baseline at the base), so a copy patched
    until it no longer matches is still refused. With ``keep_rule``, also a group's keep edited
    until its copies no longer match it."""
    present = found.by_place
    out = []
    for entry in before["groups"]:
        keep, members = entry["keep"], entry["members"]
        for m in members:
            f = present.get(m)
            if m != keep and f is not None and m in edited and f.delegate not in {_name(o) for o in members if o != m}:
                out.append(f"{m} is a baselined copy of {keep}: edited, not collapsed; delete it or make it "
                           f"only call {_name(keep)}")
        if keep_rule and keep in edited and keep in present:
            rest = sorted(m for m in members if m != keep and m in present and not present[m].delegate)
            if rest and not any({keep, *rest} <= g for g in found.groups):
                out.append(f"{keep} was edited apart from its baselined copies {_listing(rest)}: make them only "
                           "call it, or delete them")
    for job_name, entry in before["jobs"].items():
        owner = entry.get("owner")
        for place in sorted(entry["copies"]):
            f = present.get(place)
            if f is None or place not in edited or (f.delegate is not None and (owner is None or f.delegate == _name(owner))):
                continue
            out.append(f"{place} is a baselined second {job_name}: edited, not collapsed; delete it or make it "
                       f"only call {owner or 'the one shared function'}")
    return out


def new_problems(copies: dict[str, set], hits: dict[str, str], judged: set[str], baseline: dict, skip: set[str],
                 aliases: dict, cfg: Config) -> list[str]:
    """Each judged function, ``skip`` aside, that is a copy or a second implementation no entry
    of ``baseline`` covers (a moved place counted at its baselined one)."""
    alias = aliases.get
    entries = [set(e["members"]) for e in baseline["groups"]]
    listed = {(job, place) for job, e in baseline["jobs"].items() for place in e["copies"]}
    out = []
    for place in sorted((judged & copies.keys()) - skip):
        new = [o for o in copies[place]
               if not any({place, o} <= e or {alias(place, place), alias(o, o)} <= e for e in entries)]
        if new:
            out.append(f"{place} is a copy of {_listing(new)}: call one shared function, delete the copy")
    for place in sorted((judged & hits.keys()) - skip):
        if not {(hits[place], place), (hits[place], alias(place, place))} & listed:
            out.append(_second(place, hits[place], cfg))
    return out


def added_entries(before: dict, now: dict, moved: dict) -> list[tuple[str, str]]:
    """(entry, approval) of each entry ``now`` holds that ``before`` does not, a moved member
    counted at its old place."""
    alias = moved.get
    old_groups = [set(e["members"]) for e in before["groups"]]
    out = [(", ".join(e["members"]), e.get("approval") or "") for e in now["groups"]
           if not any({alias(m, m) for m in e["members"]} <= g for g in old_groups)]
    for job, entry in now["jobs"].items():
        old = before["jobs"].get(job, {}).get("copies", {})
        out += [(f"{place} as a second {job}", approval or "") for place, approval in entry["copies"].items()
                if alias(place, place) not in old]
    return out


def grown_problems(before: dict, now: dict, moved: dict) -> tuple[list[str], list[str]]:
    """(problems, notes): an added entry without an approval, with one already in the base
    baseline, or with one another added entry uses; and a note naming every added entry."""
    added = added_entries(before, now, moved)
    taken, counts = _approvals(before), Counter(a for _, a in added)
    problems = []
    for what, approval in added:
        if not approval.strip():
            problems.append(f"baseline adds {what} without an approval")
        elif approval in taken:
            problems.append(f"baseline adds {what} with an approval already in the baseline: each entry needs its own")
        elif counts[approval] > 1:
            problems.append(f"baseline adds {what} with the approval of another added entry: each entry needs its own")
    return problems, [f"baseline adds {what} (approval: {approval or 'none'})" for what, approval in added]


def config_for_change(cfg: Config, base_text: str | None, taken: set[str]) -> tuple[Config, list[str], list[str]]:
    """(config to judge with, problems, notes). The branch's config when the base has none or
    it detects no less, or when its loosening carries a config_approval of its own; otherwise
    the base's (with the branch's owners and new jobs) and a problem per loosening."""
    if base_text is None:
        return cfg, [], []
    try:
        base = load_config(cfg.root, base_text, check_dirs=False)
    except GuardError as exc:
        return cfg, [], [f"the base {CONFIG_NAME} does not load, judging with this one ({exc})"]
    loosened = weakened(base, cfg)
    if not loosened:
        return cfg, [], []
    approval = cfg.config_approval.strip()
    if approval and approval != base.config_approval.strip() and approval not in taken:
        return cfg, [], [f"{CONFIG_NAME} loosens detection (approval: {approval}): {c}" for c in loosened]
    owners = {j.name: j.owner for j in cfg.jobs}
    judged = replace(base, root=cfg.root, jobs=tuple(replace(j, owner=owners.get(j.name, j.owner)) for j in base.jobs)
                     + tuple(j for j in cfg.jobs if base.job(j.name) is None))
    return judged, [f"{CONFIG_NAME} loosens detection without a config_approval of its own: {c}" for c in loosened], []


def _resolve(root: Path, ref: str) -> str | None:
    try:
        return _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip() or None
    except GuardError:
        return None


def _merge_base(root: Path, ref: str) -> str | None:
    try:
        return _git(root, "merge-base", ref, "HEAD").strip() or None if _resolve(root, ref) else None
    except GuardError:
        return None


def diff_problems(cfg: Config, merge_base: str) -> tuple[Scan, list[str], list[str]]:
    """(scan, problems, notes) of the change since ``merge_base``."""
    head = _resolve(cfg.root, "HEAD")
    main = _resolve(cfg.root, "origin/main")
    main = None if main in (head, merge_base) else main
    before = load_baseline(cfg, _show(cfg.root, merge_base, cfg.baseline) or "", f"{cfg.baseline} at the merge base")
    judged, problems, notes = config_for_change(cfg, _show(cfg.root, merge_base, CONFIG_NAME), _approvals(before))
    found = scan(judged)
    now = load_baseline(judged)
    touched, moved = changes(judged, merge_base, main)
    problems += edit_problems(found, touched, before, judged)
    problems += new_problems(found.copies(), found.hits, touched, now, _members(before), moved, judged)
    if _show(cfg.root, merge_base, CONFIG_NAME) is None:
        grown, added = [], ["the guard is new at the merge base: its first baseline is taken as written"]
    else:
        grown, added = grown_problems(before, now, moved)
    stale = check_problems({**compare(found, now, judged), "new_groups": [], "new_hits": []}, judged)
    return found, problems + grown, notes + added + [f"reminder: {line}" for line in stale]


def file_problems(cfg: Config, rel: str) -> tuple[list[Function], list[str], list[str]]:
    """(functions, problems, notes) of one file against the rest of the source."""
    functions, _, unreadable = read_sources(cfg, extra=(rel,))
    notes = [f"skipped {r}, it does not read or parse ({why})" for r, why in unreadable]
    targets = [f for f in functions if f.place.startswith(f"{rel}::")]
    baseline = load_baseline(cfg)
    head = body_hashes(rel, _show(cfg.root, "HEAD", rel))
    edited = {t.place for t in targets if t.place in head and head[t.place] != t.exact}
    aliases = baseline_moves(cfg, functions, baseline, "HEAD", {t.place for t in targets})
    found = Scan(functions, [], Counter())
    problems = edit_problems(found, edited, baseline, cfg, keep_rule=False) + new_problems(
        partners(targets, functions, cfg), {t.place: t.job for t in targets if t.job}, {t.place for t in targets},
        baseline, set(), aliases, cfg)
    return functions, problems, notes


def _base_engine(cfg: Config, merge_base: str, argv: list[str]) -> int | None:
    """The exit status of the engine at the merge base judging the change, when the branch
    changed the engine: a change to the rules is judged by the rules it changes."""
    if os.environ.get(ENGINE_ENV):
        return None
    try:
        rel = Path(__file__).resolve().relative_to(cfg.root).as_posix()
    except ValueError:
        return None
    text = _show(cfg.root, merge_base, rel)
    if text is None or self_hash(text) == ENGINE_HASH:
        return None
    if ENGINE_ENV not in text:
        print(f"wet_guard: the engine at {merge_base[:12]} predates judging a change by the engine at its merge "
              "base; judging with this one", file=sys.stderr)
        return None
    print(f"wet_guard: the branch changes the engine; judging with the engine at {merge_base[:12]}", file=sys.stderr)
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "wet_guard.py"
        script.write_text(text, encoding="utf-8")
        return subprocess.run([sys.executable, str(script), *argv], env={**os.environ, ENGINE_ENV: merge_base}).returncode


def _removed_config(base: str) -> str | None:
    """A problem when the change deletes the wet_guard.toml its merge base with ``base`` has."""
    try:
        top = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        merge_base = _git(top, "merge-base", base, "HEAD").strip()
    except GuardError:
        return None
    if _show(top, merge_base, CONFIG_NAME) is None:
        return None
    return f"{CONFIG_NAME} was removed: the guard cannot be dropped by deleting its configuration"


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--diff", metavar="BASE")
    mode.add_argument("--file", metavar="PATH")
    mode.add_argument("--write-baseline", nargs="?", const="", default=None, metavar="PLACE")
    mode.add_argument("--self-hash", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 3
    if args.self_hash:
        print(ENGINE_HASH)
        return 0
    started = time.monotonic()
    target = Path(args.file).parent.resolve() / Path(args.file).name if args.file else None
    root = find_root(target.parent if target else Path.cwd())
    if root is None:
        if args.diff:
            removed = _removed_config(args.diff)
            if removed:
                print(removed)
                return 1
        if not args.file:
            print(f"wet_guard: no {CONFIG_NAME} here or above, nothing to check", file=sys.stderr)
        return 0
    cfg = load_config(root)
    notes: list[str] = []
    if args.file:
        rel = target.relative_to(root).as_posix()
        if not cfg.covers(rel):
            return 0
        functions, problems, notes = file_problems(cfg, rel)
        summary = f"{len(functions)} functions"
    else:
        if args.diff:
            merge_base = _git(root, "merge-base", args.diff, "HEAD").strip()
            status = _base_engine(cfg, merge_base, argv)
            if status is not None:
                return status
            found, problems, notes = diff_problems(cfg, merge_base)
        else:
            found = scan(cfg)
            baseline = load_baseline(cfg)
            if args.write_baseline is not None:
                ref = _merge_base(root, "origin/main") or ("HEAD" if _resolve(root, "HEAD") else None)
                approval = os.environ.get(cfg.approval_env, "").strip() or None
                problems = write_baseline(found, baseline, approval, cfg,
                                          baseline_moves(cfg, found.functions, baseline, ref), args.write_baseline)
            else:
                problems = check_problems(compare(found, baseline, cfg), cfg)
        summary = f"{len(found.functions)} functions, {len(found.groups)} copy groups, " \
                  f"{len(found.hits)} second implementations"
    for line in problems:
        print(line)
    for line in notes:
        print(f"wet_guard: {line}", file=sys.stderr)
    print(f"wet_guard: {summary}, {len(problems)} problems, {time.monotonic() - started:.1f}s", file=sys.stderr)
    return 1 if problems else 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        return _run(argv)
    except GuardError as exc:
        print(f"wet_guard: error: {exc}", file=sys.stderr)
    except Exception as exc:  # a bug in the guard is reported as one, never as WET code
        frame = traceback.extract_tb(exc.__traceback__)[-1:]
        where = f" ({Path(frame[0].filename).name}:{frame[0].lineno})" if frame else ""
        print(f"wet_guard: internal error: {type(exc).__name__}: {exc}{where}", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())

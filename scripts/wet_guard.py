# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One job, one function. Refuses a second implementation of a job that already has an owner.

    python scripts/wet_guard.py --check            # the whole source against the baseline
    python scripts/wet_guard.py --diff <base>      # what this branch adds or edits since <base>
    python scripts/wet_guard.py --file <path>      # one file's functions against the rest
    python scripts/wet_guard.py --self-hash        # this engine's hash, its header comments aside
    WET_BASELINE_ADD="<approval text>" python scripts/wet_guard.py --write-baseline [PLACE]
    WET_BASELINE_ADD="<approval text>" python scripts/wet_guard.py --exempt PLACE

Exit status: 0 clean, 1 WET code found, 3 the guard could not run (the reason is on stderr).

The engine knows nothing about the repository it reads. Everything repository-specific is in
wet_guard.toml at the repository root, found by walking up from the working directory (or from
the file, with --file): the source roots ("." for all), the excluded paths (code that never
ships, such as tests), the baseline file, the calibration, the jobs, and where the engine lives
(for the editor hook). A repository without the file is not checked (exit 0). The sources are
the covered .py files git tracks or has staged, plus the --file target.

Two detectors read every function under the roots:

- Copies. Two functions of `min_tokens` tokens or more are copies when their shapes are nearly
  the same: the syntax with every name, literal and docstring erased, keeping node types and the
  names of what each call calls, cut into runs of `shingle` tokens; a pair whose run sets
  overlap by `threshold` (Jaccard) or more is a copy. Copies join into groups. A function whose
  body only calls another one, handing it values, is a delegate, never a copy.
- Jobs. Each [[jobs]] entry names a job, its owning function ("path.py::Qual.name", or none
  while no shared function exists), any other functions that own it too (``also``), and one of
  the built-in PREDICATES with its parameters. A function that matches is a second
  implementation, unless it is part of an owner: the owner, what it holds, and the functions of
  its module it calls. A call to an owner covers only what it hands the owner; the rest of the
  function is still read. Filed under the first job it matches. A refusal names the owner
  closest in shape first; for a job with no owner it says how to name one in this change
  (and to rewrite the baseline, which records each job's owner).

The baseline lists the groups and second implementations that exist today, each with the
function to keep and an approval, and the exemptions: functions declared not a copy, each with
its own approval. It only shrinks: --check fails on anything not in it and on any entry that no
longer matches (--write-baseline drops those freely, and renames a member that only moved).
Each added entry or exemption needs its own approval text, given in the approval variable, one
per run; reusing an approval already in the baseline is refused.

A baselined copy is never patched. An edited second implementation of a job is accepted only
when it no longer matches the job's predicate and calls one of that job's owners (its owner or
the owner's functions it may call instead; a call it already made counts, an owner of another
job does not): its job went to the primitive. Patching the job's work inline until it no longer
matches, with no such call, is refused, and so is a call that leaves the job's work beside it. For a copy group, --diff and --file refuse an edit to a member unless the edit
deletes it or makes it an adapter: a function that hands its work to one call (to the keep, an
owner, or a function it did not call before: the shared one it collapses into, whose own body
is judged as new code), with under `min_tokens` tokens of its own beside that call and the
values it hands over (argument checks, a lookup, a try or with around the call, a result
reshaped). A call it already made (an event, an exception, a page shell) is its own work. Editing a group's keep is never refused (it
may be the fix); a notice names the copies that do not get the change. Renaming a function is
not an edit of its callers.

--diff judges what the branch wrote since its merge base with <base>: the functions it adds or
whose body (local names erased) it edits, leaving out those that only moved and those equal to
origin/main's (merged from main). It fails on a copy or second implementation no entry covers
(a word-for-word copy is first told it may be a move), on an edited baselined copy (judged
against the baseline at the merge base, so patching a copy until it no longer matches is still
refused), and on an added entry without an approval of its own. Every added entry is printed.
A refusal ends with the route for a function that is not a copy (--exempt). A <base> that is
not a commit in this clone (origin/main before a fetch, a mistyped name) is skipped with a
notice quoting it.

--file applies the same rules to one file, judged as --diff judges the change since the merge
base with origin/main (HEAD without one). A file that does not read or parse is skipped with a
note.

Per-file results are cached under the user cache directory (shared by every checkout), keyed on
each file's path and content, the Python version, this engine and the jobs. Standard library
only (Python 3.11+, or tomli)."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import math
import os
import pickle
import re
import subprocess
import sys
import time
import traceback
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

CONFIG_NAME = "wet_guard.toml"
CACHE_VERSION = 4
CACHE_DAYS = 14
COLD = 50  # files to analyse at once before waiting for another run that analyses them too
LISTED = 10  # places named in one message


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
    also: tuple = ()  # other functions of the owner a copy may call instead, same form

    def matches(self, nodes, module) -> bool:
        return PREDICATES[self.predicate](nodes, module, **dict(self.params))

    @property
    def owning(self) -> tuple[str, ...]:
        """The owner and the other functions of it a copy may call instead."""
        return (self.owner, *self.also) if self.owner else ()


@dataclass(frozen=True)
class Config:
    root: Path
    roots: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    baseline: str = "wet_baseline.json"
    engine: str = "scripts/wet_guard.py"
    threshold: float = 0.8
    min_tokens: int = 40
    shingle: int = 6
    approval_env: str = "WET_BASELINE_ADD"
    jobs: tuple[Job, ...] = ()

    @property
    def baseline_path(self) -> Path:
        return self.root / self.baseline

    @property
    def digest(self) -> str:
        """What one file's analysis depends on: the engine, the Python version, the jobs."""
        return hashlib.sha1(repr((ENGINE_HASH, sys.version_info[:2], self.shingle, self.min_tokens, self.jobs))
                            .encode()).hexdigest()

    def job(self, name: str) -> Job | None:
        return next((j for j in self.jobs if j.name == name), None)

    @property
    def owners(self) -> set[str]:
        return {p for j in self.jobs for p in j.owning}

    def covers(self, rel: str) -> bool:
        """A Python file under a root and outside every exclude glob (matched against "/" + the
        repository-relative path, so "*/tests/*" excludes a top-level tests/ too)."""
        if not rel.endswith(".py") or not any(r == "." or rel.startswith(f"{r}/") for r in self.roots):
            return False
        return not any(fnmatch.fnmatchcase("/" + rel, pattern) for pattern in self.exclude)


_SETTINGS = Config.__dataclass_fields__.keys() - {"root"}
_TYPES = {"threshold": (int, float), "min_tokens": int, "shingle": int, "baseline": str, "engine": str,
          "approval_env": str}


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


def load_config(root: Path, text: str | None = None) -> Config:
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
        raise bad('roots must be a non-empty list of directories: name each source directory in it, '
                  'or a single "." for the whole repository')
    roots = tuple(r.strip().strip("/") or "." for r in roots)
    missing = [r for r in roots if not (root / r).is_dir()]
    if missing:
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
        also = entry.pop("also", [])
        if not isinstance(name, str) or not isinstance(predicate, str):
            raise bad(f"every [[jobs]] entry needs a name and a predicate: {name or entry}")
        if owner is not None and (not isinstance(owner, str) or "::" not in owner):
            raise bad(f"job {name!r}: owner must be \"path.py::Qual.name\"")
        if not isinstance(also, list) or not all(isinstance(a, str) and "::" in a for a in also) or (also and not owner):
            raise bad(f"job {name!r}: also must be a list of \"path.py::Qual.name\" beside an owner")
        if predicate not in PREDICATES:
            raise bad(f"job {name!r}: unknown predicate {predicate!r}, one of {sorted(PREDICATES)}")
        allowed = PREDICATES[predicate].__code__.co_varnames[2:PREDICATES[predicate].__code__.co_argcount]
        if entry.keys() - set(allowed):
            raise bad(f"job {name!r}: {predicate} takes {list(allowed)}")
        if any(j.name == name for j in jobs):
            raise bad(f"job {name!r} is named twice")
        params = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in entry.items()))
        jobs.append(Job(name, owner, predicate, params, tuple(also)))
    return Config(root=root, roots=roots, exclude=tuple(exclude), jobs=tuple(jobs), **data)


# --- Reading the source ---------------------------------------------------------------------


@dataclass(frozen=True)
class Module:
    """What a predicate may know beyond one function: the names of the module's functions that
    only hand back one number divided by another (a ratio), and its names bound to a cent
    (``CENT = Decimal("0.01")``)."""
    ratio_helpers: frozenset = frozenset()
    cents: frozenset = frozenset()


@dataclass
class Function:
    place: str  # "path/to/module.py::Class.method"
    exact: str = ""  # the body with its docstring and local names erased, hashed
    shingles: frozenset = frozenset()
    size: int = 0
    job: str | None = None  # the job it is a second implementation of
    delegate: str | None = None  # what it only calls, when its body is that one call
    adapters: frozenset = frozenset()  # the calls it could be an adapter onto (see _adapters)
    kinds: frozenset = frozenset()  # its distinct shape tokens, for the owner closest to it
    calls: frozenset = frozenset()  # the names it calls, to tell a call it made before


_ROW = len(Function.__dataclass_fields__)


def _name(place: str) -> str:
    return place.split("::", 1)[-1].rsplit(".", 1)[-1]


def _lambda_function(target, value):
    """``name = lambda ...: body`` at module or class level, read as ``def name(...): return body``."""
    fields = {"name": target.id, "args": value.args, "body": [ast.Return(value=value.body)],
              "decorator_list": [], "returns": None}
    if "type_params" in ast.FunctionDef._fields:
        fields["type_params"] = []
    return ast.copy_location(ast.FunctionDef(**fields), value)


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
            yield f"{prefix}{child.targets[0].id}", _lambda_function(child.targets[0], child.value)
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


def _check(statement) -> bool:
    """``assert ...``, or ``if ...:`` with no ``else`` that ends in ``raise``: an argument check."""
    return isinstance(statement, ast.Assert) or (
        isinstance(statement, ast.If) and not statement.orelse and isinstance(statement.body[-1], ast.Raise))


def _plain(value) -> bool:
    """A value handed over as it is, computing nothing (see _COMPUTES)."""
    return not any(isinstance(n, _COMPUTES) for n in ast.walk(value))


def _adapters(function, min_tokens: int) -> frozenset:
    """The names a function could hand its work to as an adapter: each call that leaves under
    ``min_tokens`` tokens of the function's own beside it and the values it hands over as they
    are (argument checks, a lookup, a try or with around the call, a result reshaped). Which of
    them make it an adapter depends on what it called before (see _hands_over)."""
    size = len(shape_tokens(function))

    def handed(call):
        values = [*call.args, *(k.value for k in call.keywords)]
        return 1 + len(_shape(call.func)) + len(call.keywords) + sum(len(_shape(v)) for v in values if _plain(v))

    return frozenset(_callee(n) for n in own_nodes(function) if isinstance(n, ast.Call) and _callee(n)
                     and size - handed(n) < min_tokens)


def _hands_over(f: Function, targets: set[str], before: frozenset) -> bool:
    """An adapter: it hands its work to one of ``targets`` (the keep, an owner) or to a function
    it did not call ``before`` (the shared function it collapses into). A call it already made,
    an event, an exception or a page shell, is its own work, not a hand-over."""
    return any(a in targets or a not in before for a in f.adapters)


def _git(root: Path, *args, data: bytes | None = None, ok=(0,)) -> str:
    try:
        run = subprocess.run(["git", *args], cwd=root, capture_output=True, input=data)
    except OSError as exc:
        raise GuardError(f"git could not run: {exc}") from None
    if run.returncode not in ok:
        message = run.stderr.decode("utf-8", "replace").strip()
        raise GuardError(f"git {' '.join(args[:3])} failed: {message or f'exit {run.returncode}'}")
    return run.stdout.decode("utf-8", "replace")


class _Objects:
    """One ``git cat-file --batch`` process for the checkout at ``root``: every object a check
    reads and every ref it looks up goes through it, one name at a time, so a check starts one
    reader however many files it reads at however many commits."""

    def __init__(self, root: Path):
        try:
            self.run = subprocess.Popen(["git", "cat-file", "--batch"], cwd=root, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise GuardError(f"git could not run: {exc}") from None

    def get(self, name: str) -> tuple[str, str, bytes] | None:
        """(id, type, content) of the object ``name`` (any revision syntax) names, or None
        where there is none."""
        if "\n" in name:
            return None
        try:
            self.run.stdin.write(f"{name}\n".encode())
            self.run.stdin.flush()
            header = self.run.stdout.readline().split()
        except OSError:
            header = []
        if not header:
            raise GuardError(f"git cat-file stopped reading at {name}")
        if len(header) != 3 or not header[2].isdigit():  # "<name> missing" or "<name> ambiguous"
            return None
        data = self.run.stdout.read(int(header[2]) + 1)[:-1]
        return header[0].decode(), header[1].decode(), data

    def close(self) -> None:
        try:
            self.run.stdin.close()
        except OSError:
            pass
        try:
            self.run.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.run.kill()
            self.run.wait()
        self.run.stdout.close()


_READERS: dict[Path, _Objects] = {}


@contextmanager
def one_reader(root: Path):
    """Shares one object reader among every git read of ``root`` made inside it (one check);
    a read outside any has its own for its length."""
    if root in _READERS:
        yield _READERS[root]
        return
    reader = _READERS[root] = _Objects(root)
    try:
        yield reader
    finally:
        del _READERS[root]
        reader.close()


def _object(root: Path, name: str) -> tuple[str, str, bytes] | None:
    with one_reader(root) as reader:
        return reader.get(name)


def _show(root: Path, ref: str, rel: str) -> str | None:
    """``rel`` (relative to ``root``) as it is at ``ref``, or None where it is not."""
    try:
        found = _object(root, f"{ref}:./{rel}")
        return found[2].decode("utf-8") if found and found[1] == "blob" else None
    except (GuardError, UnicodeDecodeError):
        return None


def blobs(root: Path, ref: str, rels) -> dict[str, bytes]:
    """{rel: content} of each of ``rels`` (relative to ``root``) that ``ref`` has."""
    out = {}
    with one_reader(root) as reader:
        for rel in sorted(set(rels)):
            found = reader.get(f"{ref}:./{rel}")
            if found and found[1] == "blob":
                out[rel] = found[2]
    return out


def source_files(cfg: Config, extra=()) -> list[str]:
    """The covered files git tracks or has staged, plus ``extra``; every covered file when the
    root is not in a git checkout."""
    try:
        listed = _git(cfg.root, "ls-files", "-z", "--cached", "--", *cfg.roots).split("\0")
    except GuardError:
        listed = [p.relative_to(cfg.root).as_posix() for r in cfg.roots for p in (cfg.root / r).rglob("*.py")]
    return sorted({rel for rel in (*listed, *extra) if rel and cfg.covers(rel) and (cfg.root / rel).is_file()})


_UNREADABLE = (SyntaxError, ValueError, RecursionError, MemoryError)  # UnicodeDecodeError is a ValueError


def body_hashes(rel: str, text: str | None, renames: dict[str, str] | None = None) -> dict[str, str]:
    """{place: body hash} of every function in one module's text, to tell what a change edited:
    a docstring, comment, signature or local name edit leaves the hash as it was. ``renames``
    ({old: new}) is applied to the names the bodies use first, so a body whose only change is
    a renamed callee hashes as it did."""
    try:
        tree = ast.parse(text or "")
    except _UNREADABLE:
        return {}
    for node in ast.walk(tree) if renames else ():
        if isinstance(node, ast.Name) and node.id in renames:
            node.id = renames[node.id]
        elif isinstance(node, ast.Attribute) and node.attr in renames:
            node.attr = renames[node.attr]
    try:
        return {f"{rel}::{name}": exact_hash(node) for name, node in _functions(tree)}
    except RecursionError:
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


def edits(old: dict[str, str], new: dict[str, str], old_text) -> tuple[set[str], dict[str, str]]:
    """(edited, moved) between two {place: body hash} maps: the places whose body is new or
    differs, and {new place: old place} of those that only moved. A body whose only change is
    a call to a function the same change renamed (its old name gone, its new name new) is not
    edited (``old_text(rel)`` gives the old module text to re-hash with the renames)."""
    moved = moves(old, new)
    edited = {p for p, digest in new.items() if p not in moved and old.get(p) != digest}
    old_names, new_names = {_name(p) for p in old}, {_name(p) for p in new}
    renames = {_name(o): _name(n) for n, o in moved.items()
               if _name(o) not in new_names and _name(n) not in old_names}
    if renames:
        word = re.compile(r"\b(" + "|".join(map(re.escape, renames)) + r")\b")
        for rel in sorted({p.split("::", 1)[0] for p in edited if p in old}):
            text = old_text(rel)
            if word.search(text):
                again = body_hashes(rel, text, renames)
                edited -= {p for p in edited if p.startswith(f"{rel}::") and again.get(p) == new[p]}
    return edited, moved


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


def _shape(node, out=None) -> list[str]:
    """One node's syntax in order: node types, and for a call the name of what it calls; every
    other name and every literal erased. A nested function or class is one token (it is read
    on its own)."""
    out = [] if out is None else out
    if isinstance(node, _SKIP_NODES):
        return out
    if isinstance(node, ast.Call):
        out.append("call:" + _callee(node))
    else:
        out.append(type(node).__name__)
        if isinstance(node, _SCOPES):
            return out
    for child in ast.iter_child_nodes(node):
        _shape(child, out)
    return out


def shape_tokens(function) -> list[str]:
    """The body's syntax (see _shape), the docstring erased."""
    out: list[str] = []
    for statement in _body(function):
        _shape(statement, out)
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


def partners(targets: list[Function], functions: list[Function], cfg: Config) -> dict[str, frozenset]:
    """{target place: the cluster it is a copy in, itself included}, reading every other function
    once and each target shape once (one cluster per shape): what --file needs without pairing
    the whole repository."""
    shapes: dict[frozenset, list[str]] = {}
    for t in _comparable(targets, cfg):
        shapes.setdefault(t.shingles, []).append(t.place)
    sets = list(shapes)
    holders: dict[int, list[int]] = {}
    for i, s in enumerate(sets):
        for token in s:
            holders.setdefault(token, []).append(i)
    found: list[set] = [set(shapes[s]) for s in sets]
    for f in _comparable(functions, cfg):
        shared = Counter(i for token in f.shingles for i in holders.get(token, ()))
        for i, n in shared.items():
            if n / (len(sets[i]) + len(f.shingles) - n) >= cfg.threshold:
                found[i].add(f.place)
    out = {}
    for s, cluster in zip(sets, found):
        if len(cluster) > 1:
            cluster = frozenset(cluster)
            out.update(dict.fromkeys(shapes[s], cluster))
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


def _words(name: str) -> list[str]:
    """The words of a name: ``unit_grams`` and ``unitGrams`` are ["unit", "grams"]."""
    return [w for w in re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()) if w]


def _converts(name: str, conversions) -> bool:
    """A name with one of ``conversions`` as a whole word, singular or plural (``days_in_month``
    holds "day", ``separate_subtotal`` holds no "rate")."""
    return any(w in conversions or (w.endswith("s") and w[:-1] in conversions) for w in _words(name))


def _whole(divisor, conversions=(), wholes=()) -> bool:
    """A divisor that is a whole made of parts, never a fixed number (``/ 2`` takes a half), a
    percent (``/ 100``, ``/ (100 + rate)``) or a conversion (a name holding one of
    ``conversions``, such as a rate, a unit weight or a day count). A sum is always a whole: a
    call to one of ``wholes`` or a name in it (``weight_sum = sum(weights)``)."""
    if isinstance(divisor, ast.Constant) or _percent(divisor):
        return False
    if (isinstance(divisor, ast.Name) and divisor.id in wholes) or \
            (isinstance(divisor, ast.Call) and _callee(divisor) in wholes):
        return True
    return not any(_converts(name, conversions) for name in _names(list(ast.walk(divisor))))


def _divides(node, conversions=(), wholes=()) -> bool:
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and _whole(node.right, conversions, wholes)


def _scaling(node) -> bool:
    """A product with a fixed number in it (``a / b * 100``, ``a * 1.0 / b``, ``x * 60``) or a
    percent: a value scaled, never a share."""
    def number(side):
        return isinstance(side, ast.Constant) and isinstance(side.value, (int, float)) and not isinstance(side.value, bool)
    return (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) and (number(node.left) or number(node.right))) \
        or _percent(node)


def _helper_call(node, module) -> bool:
    return isinstance(node, ast.Call) and _callee(node) in module.ratio_helpers


def _ratio(node, ratios, module, conversions, wholes) -> bool:
    """``a * b / c``, or ``a * r`` where r is ``b / c``, a name bound to one, or a call to a
    module function that hands one back: a part's share of a whole, unless it is scaled by a
    fixed number (see _scaling)."""
    if not isinstance(node, ast.BinOp):
        return False
    if isinstance(node.op, ast.Div):
        return isinstance(node.left, ast.BinOp) and isinstance(node.left.op, ast.Mult) \
            and not _scaling(node.left) and _whole(node.right, conversions, wholes)
    if isinstance(node.op, ast.Mult) and not _scaling(node):
        return any(_divides(side, conversions, wholes) or (isinstance(side, ast.Name) and side.id in ratios)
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


def _cent(node, module) -> bool:
    """``Decimal("0.01")``, ``"0.01"`` or a module name bound to a cent."""
    return (isinstance(node, ast.Name) and node.id in module.cents) or "0.01" in _strings(list(ast.walk(node)))


def _two_places(call, module) -> bool:
    """A call that rounds to two places written out: ``round(x, 2)`` or ``x.quantize(<cent>)``."""
    if _callee(call) == "round":
        return len(call.args) == 2 and isinstance(call.args[1], ast.Constant) and call.args[1].value == 2
    return _callee(call) == "quantize" and isinstance(call.func, ast.Attribute) and bool(call.args) \
        and _cent(call.args[0], module)


def _rounded(call):
    """What a ``round`` or ``quantize`` call rounds."""
    return call.args[0] if _callee(call) == "round" else call.func.value


def _cents(nodes, ratios, module) -> bool:
    """A ratio rounded to two places written out (see _two_places, _by_hand)."""
    inside = {id(n) for r in ratios for n in ast.walk(r)}
    return any((isinstance(node, ast.Call) and _two_places(node, module)
                and any(id(n) in inside for n in ast.walk(_rounded(node)))) or id(_by_hand(node)) in inside
               for node in nodes)


def _hundred(node) -> bool:
    return isinstance(node, ast.Constant) and node.value == 100


def _by_hand(node):
    """What ``int(x * 100) / 100`` (or round, floor, ceil) cuts to cents by hand: x, else None."""
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and _hundred(node.right)
            and isinstance(node.left, ast.Call) and _callee(node.left) in ("int", "round", "floor", "ceil")
            and len(node.left.args) == 1):
        return None
    scaled = node.left.args[0]
    if isinstance(scaled, ast.BinOp) and isinstance(scaled.op, ast.Mult):
        return scaled.left if _hundred(scaled.right) else scaled.right if _hundred(scaled.left) else None
    return None


def share_split(nodes, module, vocabulary, strings=(), remainder=True, conversions=(),
                shares=("share", "portion", "fraction", "ratio"), totals=("sum", "fsum", "money_total")) -> bool:
    """An amount shared over parts by ratio (or, with ``remainder``, a remainder handed to one
    part), in a function that names one of ``vocabulary`` (the unit's helpers, so a quantity or
    display share is not one) or rounds the ratio to two places by hand, and, when given, one of
    the string literals ``strings``. A divisor or ratio name holding one of ``conversions`` as a
    word (a rate, a unit weight, a day count) converts or measures, never splits money, unless the
    ratio name also says it is a share (one of ``shares``: ``share_rate``), or the divisor is a
    sum (a call to one of ``totals`` or a name bound to one): the whole being split."""
    vocabulary = set(vocabulary)
    if strings and not _strings(nodes) & set(strings):
        return False
    wholes = set(totals) | _bound(nodes, lambda v: isinstance(v, ast.Call) and _callee(v) in totals)
    bound = {name for name in _bound(nodes, lambda v: _divides(v, conversions, wholes) or _helper_call(v, module))
             if not _converts(name, conversions) or set(_words(name)) & set(shares)}
    ratios = [n for n in nodes if _ratio(n, bound, module, conversions, wholes)]
    if not ratios and not (remainder and any(_leftover(n, vocabulary | {"sum"}) for n in nodes)):
        return False
    return bool((_calls(nodes) | _names(nodes)) & vocabulary) or _cents(nodes, ratios, module)


def places_rounding(nodes, module, places, rounders=("quantize", "round"), cents_with=()) -> bool:
    """A value rounded by one of ``rounders`` to places read from one of ``places``, directly or
    through a local name bound to one; or a money value rounded to two places written out
    (see _two_places): the rounding names one of ``cents_with`` (the money type) or a module
    cent, and rounds no percent."""
    places = set(places)
    places |= _bound(nodes, lambda v: bool(_names(list(ast.walk(v))) & places))
    for node in nodes:
        if isinstance(node, ast.Call) and _callee(node) in rounders:
            inner = _names(list(ast.walk(node)))
            if _two_places(node, module) and inner & (set(cents_with) | module.cents) \
                    and not _percent(_rounded(node)):
                return True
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
                                      "offset", "Link", "pageToken", "nextPageToken", "next_page_token"),
                keys=("next",), fetch=("get", "post", "request", "fetch"), collect=("extend", "append")) -> bool:
    """A loop that asks again for the next page of a list until none is left: a while loop, or
    a for loop over ``count()`` or a capped ``range(100)`` (a range with a start or step walks
    data the function holds, in batches), that names a
    page word, asks a service and collects what came back (``collect``, or ``+=`` into a list
    the function started). A page word in ``keys`` counts only as a string (``data["next"]``,
    never the ``next()`` builtin)."""
    lists = _bound(nodes, lambda v: isinstance(v, (ast.List, ast.ListComp)))
    lists |= {t.id for n in nodes if isinstance(n, ast.Assign) and isinstance(n.value, ast.Tuple)
              for target in n.targets if isinstance(target, ast.Tuple)
              for t, v in zip(target.elts, n.value.elts) if isinstance(t, ast.Name) and isinstance(v, ast.List)}
    for node in nodes:
        counted = isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.iter, ast.Call) and (
            _callee(node.iter) == "count" or (_callee(node.iter) == "range" and len(node.iter.args) == 1))
        if isinstance(node, ast.While) or counted:
            inner = list(ast.walk(node))
            seen = _strings(inner) | _names(inner) | {n.arg for n in inner if isinstance(n, ast.keyword) and n.arg}
            awaited = {id(n.value) for n in inner if isinstance(n, ast.Await)}
            asked = any(isinstance(n, ast.Call) and _callee(n) in fetch and _asks(n, awaited) for n in inner)
            collected = bool(_calls(inner) & set(collect)) or any(
                isinstance(n, ast.AugAssign) and isinstance(n.op, ast.Add) and isinstance(n.target, ast.Name)
                and n.target.id in lists for n in inner) or any(
                isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                and n.targets[0].id in lists and isinstance(n.value, ast.BinOp) and isinstance(n.value.op, ast.Add)
                and isinstance(n.value.left, ast.Name) and n.value.left.id == n.targets[0].id for n in inner)
            if (seen & set(words) or _strings(inner) & set(keys)) and asked and collected:
                return True
    return False


def dict_shape(nodes, module, keys, handed=("detail", "content")) -> bool:
    """A dict holding every one of ``keys`` (a literal or ``dict(...)``) that the function hands
    out, itself or through a name bound to it: returns it, passes it as one of the ``handed``
    keywords or sets it as such an attribute. A dict built only to read or translate a stored
    one is not."""
    keys = set(keys)

    def shaped(node):
        if isinstance(node, ast.Dict):
            return keys <= {k.value for k in node.keys if isinstance(k, ast.Constant)}
        return isinstance(node, ast.Call) and _callee(node) == "dict" and keys <= {k.arg for k in node.keywords}

    named = _bound(nodes, shaped)
    out = [n.value for n in nodes if isinstance(n, ast.Return) and n.value is not None]
    out += [k.value for k in nodes if isinstance(k, ast.keyword) and k.arg in handed]
    out += [n.value for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Attribute) and n.targets[0].attr in handed]
    return any(shaped(n) or (isinstance(n, ast.Name) and n.id in named) for n in out)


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


def _outside_calls(nodes, names) -> list:
    """``nodes`` without what calls to ``names`` hold: what the function does beyond handing work
    to them."""
    inside = {id(n) for call in nodes if isinstance(call, ast.Call) and _callee(call) in names for n in ast.walk(call)}
    return [n for n in nodes if id(n) not in inside]


def owner_parts(rel: str, found: list, cfg: Config) -> dict[str, set[str]]:
    """{job name: places in this module that are part of the job's owner}: the owner (and its
    ``also``) and the module's functions they call, directly or through each other (what they
    hold is covered by the place prefix)."""
    by_name: dict[str, list] = {}
    for name, node in found:
        by_name.setdefault(name.rsplit(".", 1)[-1], []).append((name, node))
    out = {}
    for job in cfg.jobs:
        quals = {p.split("::", 1)[1] for p in job.owning if p.split("::", 1)[0] == rel}
        if not quals:
            continue
        seen, stack = set(), [(n, node) for n, node in found if n in quals]
        while stack:
            name, node = stack.pop()
            if name not in seen:
                seen.add(name)
                for callee in _calls(ast.walk(node)):
                    stack.extend(by_name.get(callee, ()))
        out[job.name] = {f"{rel}::{n}" for n in seen} | set(job.owning)
    return out


def job_of(place: str, node, cfg: Config, module: Module = Module(), parts=None) -> str | None:
    """The job this function is a second implementation of, if any."""
    nodes = own_nodes(node)
    for job in cfg.jobs:
        if job.owner is None:
            if job.matches(nodes, module):
                return job.name
            continue
        mine = (parts or {}).get(job.name, set(job.owning))
        if any(place == p or place.startswith(p + ".") for p in mine):
            if job.matches(nodes, module):
                return None
            continue
        if job.matches(_outside_calls(nodes, {_name(p) for p in job.owning}), module):
            return job.name
    return None


def _returns_ratio(node) -> bool:
    """A function that hands back one number divided by another, after checks that refuse or
    hand back a constant (``if not whole: return Decimal(0)``)."""
    *lead, last = _body(node) or [None]
    arguments = {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}

    def constant(statement):
        return isinstance(statement, ast.Return) and statement.value is not None and all(
            isinstance(n, (ast.Constant, ast.Call, ast.Name, ast.Attribute, ast.Load, ast.UnaryOp, ast.USub))
            for n in ast.walk(statement.value)) and not any(
            isinstance(n, ast.Name) and n.id in arguments for n in ast.walk(statement.value))

    return isinstance(last, ast.Return) and _divides(last.value) and all(
        _check(s) or (isinstance(s, ast.If) and not s.orelse and len(s.body) == 1 and constant(s.body[0]))
        for s in lead)


def _module(tree, found) -> Module:
    cents = {n.targets[0].id for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
             and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Call) and _cent(n.value, Module())}
    return Module(frozenset(name for name, node in found if "." not in name and _returns_ratio(node)), frozenset(cents))


def analyse(rel: str, text: str, cfg: Config) -> tuple[list[Function], Counter]:
    """One module's functions, declarations aside, and the names its calls call."""
    tree = ast.parse(text)
    found = list(_functions(tree))
    module = _module(tree, found)
    parts = owner_parts(rel, found, cfg)
    references = Counter(_callee(node) for node in ast.walk(tree) if isinstance(node, ast.Call))
    functions = []
    for name, node in found:
        body = _body(node)
        if _declares(body):
            continue
        place, tokens = f"{rel}::{name}", shape_tokens(node)
        functions.append(Function(place, exact_hash(node), shingle_set(tokens, cfg.shingle), len(tokens),
                                  job_of(place, node, cfg, module, parts), _delegate(body), _adapters(node, cfg.min_tokens),
                                  frozenset(tokens), frozenset(_calls(own_nodes(node)) - {""})))
    return functions, references


# --- The whole source -----------------------------------------------------------------------


def _unpack(entry) -> tuple[list[Function], Counter]:
    _, rows, called = entry
    if not all(isinstance(row, tuple) and len(row) == _ROW for row in rows):
        raise TypeError("cache entry of the wrong shape")
    functions = [Function(*row) for row in rows]
    if not all(isinstance(f.place, str) and isinstance(f.shingles, frozenset) for f in functions):
        raise TypeError("cache entry of the wrong shape")
    return functions, Counter(called)


class Cache:
    """Each module's analysis, keyed on its path and content, in one file per engine, Python
    version and jobs under the user cache directory. Shared by every checkout and by the base
    and main sides of a change. Files of other digests unused for CACHE_DAYS are removed."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "wet_guard" \
            / f"{cfg.digest[:24]}.pickle"
        self.now = int(time.time())
        self.used: dict = {}
        self.dirty = False
        self.reload()

    def reload(self) -> None:
        try:
            data = pickle.loads(self.path.read_bytes())
            ok = isinstance(data, dict) and data.get("version") == CACHE_VERSION and isinstance(data.get("entries"), dict)
            self.entries = data["entries"] if ok else {}
        except Exception:  # a missing, corrupt or foreign cache is rebuilt
            self.entries = {}

    @staticmethod
    def key(rel: str, data: bytes) -> str:
        return hashlib.sha1(rel.encode() + b"\0" + data).hexdigest()

    def analysis(self, rel: str, data: bytes) -> tuple[list[Function], Counter]:
        """One module's functions and references; raises what analyse raises on a module that
        does not read or parse."""
        key = self.key(rel, data)
        try:
            found, called = _unpack(self.entries[key])
        except Exception:
            found, called = analyse(rel, data.decode("utf-8"), self.cfg)
            self.dirty = True
        self.used[key] = (self.now, [tuple(getattr(f, n) for n in Function.__dataclass_fields__) for f in found],
                          dict(called))
        return found, called

    def hashes(self, rel: str, data: bytes) -> dict[str, str]:
        """{place: body hash} of one module's functions, none when it does not read or parse."""
        try:
            return {f.place: f.exact for f in self.analysis(rel, data)[0]}
        except _UNREADABLE:
            return {}

    def save(self) -> None:
        """Writes this run's analyses over what the file holds now, not what it held when this run
        loaded it, so runs saving one after another keep each other's analyses."""
        if not self.dirty:
            return
        handle = self._lock(".save.lock")
        self.reload()
        try:
            kept = {k: v for k, v in self.entries.items() if k not in self.used and self.now - v[0] < CACHE_DAYS * 86400}
        except Exception:
            kept = {}
        self.entries, self.dirty = {**kept, **self.used}, False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_bytes(pickle.dumps({"version": CACHE_VERSION, "entries": self.entries},
                                         protocol=pickle.HIGHEST_PROTOCOL))
            os.replace(tmp, self.path)
            for old in self.path.parent.iterdir():
                if old != self.path and old.suffix in (".pickle", ".tmp") and \
                        self.now - old.stat().st_mtime > (CACHE_DAYS * 86400 if old.suffix == ".pickle" else 86400):
                    old.unlink(missing_ok=True)
        except OSError:
            pass  # an unwritable cache only costs time
        finally:
            if handle is not None:
                handle.close()

    def _lock(self, suffix: str):
        """The open lock file beside the cache, held until closed; None where it cannot be taken
        (no flock, an unwritable cache directory), which only costs time."""
        try:
            import fcntl
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path.with_suffix(suffix), "w")
        except (ImportError, OSError):
            return None
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError:
            handle.close()
            return None
        return handle

    def cold(self):
        """A lock held while many modules are analysed at once, so parallel cold runs take turns
        (the later ones then find the analyses cached) instead of each holding them all. Saving
        takes its own lock, since a cold run saves while it holds this one."""
        handle = self._lock(".lock")
        if handle is not None:
            self.reload()
        return handle


def read_sources(cfg: Config, extra=()) -> tuple[list[Function], Counter, list[tuple[str, str]], Cache]:
    """(functions, references, unreadable, cache) of every covered module, from the cache where
    a module's path and content were analysed before; a module that does not read or parse is
    listed in unreadable with the reason, never analysed."""
    cache = Cache(cfg)
    contents, unreadable = {}, []
    for rel in source_files(cfg, extra):
        try:
            contents[rel] = (cfg.root / rel).read_bytes()
        except OSError as exc:
            unreadable.append((rel, f"{type(exc).__name__}: {exc.strerror or exc}"))
    lock = None
    if sum(cache.key(rel, data) not in cache.entries for rel, data in contents.items()) > COLD:
        lock = cache.cold()
    try:
        functions, references = [], Counter()
        for rel, data in contents.items():
            try:
                found, called = cache.analysis(rel, data)
            except _UNREADABLE as exc:
                unreadable.append((rel, f"{type(exc).__name__}: {exc}"))
                continue
            functions += found
            references.update(called)
        cache.save()
    finally:
        if lock is not None:
            lock.close()
    return functions, references, unreadable, cache


def _readable(unreadable) -> None:
    if unreadable:
        raise GuardError(f"{len(unreadable)} source file(s) do not read or parse: "
                         + "; ".join(f"{rel}: {why}" for rel, why in unreadable[:5]))


def _exempted(functions: list[Function], exempt) -> list[Function]:
    """An exempt function (declared not a copy in the baseline) is read as neither a copy nor a
    second implementation."""
    return [replace(f, shingles=frozenset(), size=0, job=None) if f.place in exempt else f for f in functions]


@dataclass
class Scan:
    functions: list[Function]
    groups: list[frozenset]
    references: Counter
    cache: Cache | None = None

    @property
    def hits(self) -> dict[str, str]:
        """{place: job} of every second implementation."""
        return {f.place: f.job for f in self.functions if f.job}

    @property
    def by_place(self) -> dict[str, Function]:
        return {f.place: f for f in self.functions}

    def copies(self) -> dict[str, frozenset]:
        """{place: its group, itself included}."""
        return {p: g for g in self.groups for p in g}


def scan(cfg: Config, sources: dict[str, str] | None = None, exempt=()) -> Scan:
    """Both detectors over ``sources`` ({path: text}), the repository's own when not given,
    ``exempt`` places aside."""
    cache = None
    if sources is None:
        functions, references, unreadable, cache = read_sources(cfg)
        _readable(unreadable)
    else:
        functions, references = [], Counter()
        for rel, text in sources.items():
            found, called = analyse(rel, text, cfg)
            functions += found
            references.update(called)
    functions = _exempted(functions, set(exempt))
    return Scan(functions, copy_groups(functions, cfg), references, cache)


def keep_of(group, references: Counter, owners=()) -> str:
    """The member a group collapses into: a job's owner, then the most called by name, then the
    shortest path."""
    return min(group, key=lambda p: (p not in owners, -references[_name(p)], len(p), p))


def _listing(places) -> str:
    places = sorted(places)
    more = f" and {len(places) - LISTED} more" if len(places) > LISTED else ""
    return ", ".join(places[:LISTED]) + more


# --- Baseline -------------------------------------------------------------------------------


def load_baseline(cfg: Config, text: str | None = None, where: str | None = None) -> dict:
    """{"groups": [{"members", "keep", "approval", ...}], "jobs": {job: {"owner", "copies":
    {place: approval}}}, "exemptions": {place: approval}}; a file of another shape is an error."""
    if text is None:
        text = cfg.baseline_path.read_text(encoding="utf-8") if cfg.baseline_path.exists() else ""
    try:
        data = json.loads(text) if text.strip() else {}
        groups = [dict(entry, members=sorted(entry["members"])) for entry in data.get("groups", [])]
        jobs = {name: {"owner": entry.get("owner"), "copies": dict(entry["copies"])}
                for name, entry in data.get("jobs", {}).items()}
        exemptions = dict(data.get("exemptions", {}))
        if not all(isinstance(p, str) for e in groups for p in e["members"]) or \
                not all(isinstance(p, str) and isinstance(a, (str, type(None)))
                        for copies in [*(e["copies"] for e in jobs.values()), exemptions] for p, a in copies.items()):
            raise TypeError("places and approvals must be strings")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GuardError(f"{where or cfg.baseline}: not a baseline ({type(exc).__name__}: {exc})") from None
    return {"groups": groups, "jobs": jobs, "exemptions": exemptions}


def _members(baseline: dict) -> set[str]:
    return {p for e in baseline["groups"] for p in e["members"]} | \
        {p for e in baseline["jobs"].values() for p in e["copies"]}


def _approvals(baseline: dict) -> set[str]:
    return {e.get("approval") for e in baseline["groups"]} | \
        {a for e in baseline["jobs"].values() for a in e["copies"].values()} | set(baseline["exemptions"].values())


def baseline_moves(cfg: Config, found: Scan, baseline: dict, ref: str | None, candidates=None) -> dict:
    """{new place: baselined place} of each baselined function that only moved since ``ref``:
    gone from the source, its body at ``ref`` the same as a place the baseline does not list."""
    if ref is None:
        return {}
    present = {f.place: f.exact for f in found.functions}
    listed = _members(baseline)
    vanished = listed - present.keys()
    old = {}
    for rel, data in blobs(cfg.root, ref, {p.split("::", 1)[0] for p in vanished}).items():
        hashes = found.cache.hashes(rel, data)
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
    missing_owner = sorted(p for j in cfg.jobs for p in j.owning if p not in places)
    unapproved = [e["members"] for e in baseline["groups"] if not e.get("approval")] + \
        [f"{place} ({job})" for job, e in baseline["jobs"].items() for place, a in e["copies"].items() if not a] + \
        [f"{place} (exempt)" for place, a in baseline["exemptions"].items() if not a]
    return {"new_groups": new_groups, "keeps": {g: keep_of(g, found.references, cfg.owners) for g in new_groups},
            "shrunk": shrunk,
            "new_hits": sorted((job, place) for place, job in found.hits.items() if (job, alias(place, place)) not in listed),
            "stale_hits": sorted(listed - current), "stale_exempt": sorted(baseline["exemptions"].keys() - places),
            "wrong_owner": wrong_owner, "missing_owner": missing_owner, "unapproved": unapproved}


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
                groups.append({**entry, "members": sorted(g), "keep": keep_of(g, found.references, cfg.owners)})
    seen = set()
    groups = [g for g in groups if not (tuple(g["members"]) in seen or seen.add(tuple(g["members"])))]
    groups += [{"members": sorted(g), "keep": keep_of(g, found.references, cfg.owners), "approval": approval}
               for g in result["new_groups"]]
    jobs, adding = {}, set(result["new_hits"])
    for job in cfg.jobs:
        old = baseline["jobs"].get(job.name, {}).get("copies", {})
        copies = {p: old.get(alias(p, p)) or approval for p, j in sorted(found.hits.items())
                  if j == job.name and (alias(p, p) in old or (j, p) in adding)}
        if copies:
            jobs[job.name] = {"owner": job.owner, "copies": copies}
    places = {f.place for f in found.functions}
    exemptions = {p: a for p, a in sorted(baseline["exemptions"].items()) if p in places}
    cfg.baseline_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.baseline_path.write_text(json.dumps({"groups": sorted(groups, key=lambda g: g["members"]), "jobs": jobs,
                                             "exemptions": exemptions}, indent=1, ensure_ascii=False) + "\n",
                                 encoding="utf-8")
    return []


def exempt(found: Scan, baseline: dict, place: str, approval: str | None, cfg: Config, aliases=None) -> list[str]:
    """Declare ``place`` not a copy: listed in the baseline's exemptions with an approval of its
    own, then the baseline rewritten without it in any entry."""
    if not approval:
        return [f"refused: declaring {place} not a copy needs {cfg.approval_env}=\"<why it is not a copy>\" of its own"]
    if approval in _approvals(baseline):
        return ["refused: that approval text is already in the baseline; each entry needs its own"]
    if place not in found.hits and place not in found.copies():
        return [f"refused: {place} is neither a copy nor a second implementation, nothing to exempt"]
    baseline = {**baseline, "exemptions": {**baseline["exemptions"], place: approval}}
    functions = _exempted(found.functions, {place})
    return write_baseline(Scan(functions, copy_groups(functions, cfg), found.references), baseline, None, cfg, aliases)


def _owning(job: Job, place: str, by_place=None) -> str:
    """The owner to call, and the others of it (``also``) in brackets; the one closest in shape
    to ``place`` first when the functions are known."""
    f = (by_place or {}).get(place)
    ranked = sorted(job.owning, key=lambda o: -jaccard(f.kinds, by_place[o].kinds)
                    if f is not None and o in by_place else 0)
    return ranked[0] + (f" (or {', '.join(ranked[1:])})" if ranked[1:] else "")


def _naming(job_name: str, owner: str, baseline: dict | None, place: str) -> str:
    """How an ownerless job gets its owner: named in the configuration in the same change, the
    known copies collapsed into it."""
    known = sorted((baseline or {}).get("jobs", {}).get(job_name, {}).get("copies", {}).keys() - {place})
    copies = f"the known copies {_listing(known)}" if known else "the other copies"
    return f'name it in {CONFIG_NAME} (owner = "{owner}" under the job "{job_name}") in this change, make {copies} ' \
        "call it, then run python scripts/wet_guard.py --write-baseline (no approval needed)"


def _second(place: str, job_name: str, cfg: Config, baseline: dict | None = None, by_place=None) -> str:
    job = cfg.job(job_name)
    if job.owner:
        return f"{place} is a second {job_name}: call {_owning(job, place, by_place)}, delete the copy"
    return f"{place} is a second {job_name}: no function owns this job yet; if {place} is the shared one, " \
        + _naming(job_name, place, baseline, place)


def check_problems(result: dict, cfg: Config) -> list[str]:
    out = []
    for g in result["new_groups"]:
        out.append(f"copies, not in the baseline: {_listing(g)}: keep {result['keeps'][g]}, make the others "
                   "only call it")
    for job, place in result["new_hits"]:
        out.append(_second(place, job, cfg) + " (not in the baseline)")
    for entry, live in result["shrunk"]:
        gone = sorted(set(entry["members"]) - live)
        out.append("baseline entry no longer matches, rewrite it (--write-baseline): " + ", ".join(gone))
    for job, place in result["stale_hits"]:
        out.append(f"baseline copy of {job} no longer matches, rewrite it (--write-baseline): {place}")
    for place in result["stale_exempt"]:
        out.append(f"baseline exemption names a function that is gone, rewrite it (--write-baseline): {place}")
    for job in result["wrong_owner"]:
        out.append(f"baseline owner of {job!r} differs from {CONFIG_NAME}, rewrite it (--write-baseline)")
    for owner in result["missing_owner"]:
        out.append(f"owner {owner} is gone: name the job's new owner in {CONFIG_NAME}")
    for entry in result["unapproved"]:
        out.append(f"baseline entry without an approval: {entry}")
    return out


def exemption_notes(baseline: dict) -> list[str]:
    return [f"exempt, declared not a copy: {p} (approval: {a})" for p, a in sorted(baseline["exemptions"].items())]


# --- A change -------------------------------------------------------------------------------


def _named(data: bytes) -> set[bytes]:
    """The names a module defines or calls, read from its text."""
    return set(re.findall(rb"\b([A-Za-z_]\w*)\s*(?:\(|=\s*lambda\b)", data))


def _defining(root: Path, ref: str, rels: set[str], names: set[str]) -> set[str]:
    """Those of ``rels`` that define one of ``names`` at ``ref``, by git grep."""
    alt = "|".join(sorted(map(re.escape, names)))
    found, rels = set(), sorted(rels)
    for i in range(0, len(rels), 500):
        out = _git(root, "grep", "-l", "-z", "-E", rf"\bdef\s+({alt})\s*\(|\b({alt})\s*=\s*lambda\b", ref, "--",
                   *rels[i:i + 500], ok=(0, 1))
        found |= {line.split(":", 1)[1] for line in out.split("\0") if line}
    return found


def changes(cfg: Config, found: Scan, base: str, main: str | None = None, focus: str | None = None) \
        -> tuple[set[str], dict[str, str]]:
    """(touched, moved) since ``base``: the places of the functions the working tree adds or
    whose body it edits (see edits), leaving out those whose body is ``main``'s at the same
    place (merged from main), and {new place: old place} of those that only moved. The working
    tree side comes from ``found``, the base and main sides through its cache. With a ``focus``
    file (compared even when not yet added to git), only the functions named as the focus file
    gained or lost a definition or a call are compared beside it: the only way other files bear
    on its edits (a function moved in, a callee renamed)."""
    fields = _git(cfg.root, "diff", "--relative", "--name-status", "-M", "-z", base, "--").split("\0")
    olds, news = {focus} - {None}, {focus} - {None}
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
    olds = set(filter(cfg.covers, olds))
    new = {f.place: f.exact for f in found.functions if f.place.split("::", 1)[0] in news}
    if focus:
        try:
            now = (cfg.root / focus).read_bytes()
        except OSError:  # unreadable (a broken link): read_sources has said so
            now = b""
        texts = blobs(cfg.root, base, {focus})
        names = {n.decode() for n in _named(texts.get(focus, b"")) ^ _named(now)}
        olds = {focus} | (_defining(cfg.root, base, olds - {focus}, names) if names else set())
        new = {p: h for p, h in new.items() if p.startswith(f"{focus}::") or _name(p) in names}
    texts = blobs(cfg.root, base, olds)
    old = {}
    for rel, data in texts.items():
        old.update(found.cache.hashes(rel, data))
    touched, moved = edits(old, new, lambda rel: texts.get(rel, b"").decode("utf-8", "replace"))
    if main and touched:
        at_main = {}
        for rel, data in blobs(cfg.root, main, {p.split("::", 1)[0] for p in touched}).items():
            at_main.update(found.cache.hashes(rel, data))
        touched = {p for p in touched if at_main.get(p) != new[p]}
    return touched, moved


def edit_problems(found: Scan, edited: set[str], before: dict, cfg: Config, then: dict[str, frozenset],
                  exempt=()) -> tuple[list[str], list[str]]:
    """(problems, notices). Problems: baselined copies the change patches instead of deleting
    them or making them adapters (see _hands_over; ``then`` holds the calls each edited place
    made at the base), and baselined second implementations of a job edited while they still
    match it or without handing the job to a primitive (they call none of that job's owners),
    judged against ``before`` (the baseline at the base),
    so a copy patched until it no longer matches is still refused. Notices: a group's keep edited while its
    copies do not get the change (never refused: the keep may be the fix). ``exempt`` places
    (declared not a copy) are free to edit."""
    present = found.by_place
    owners = {_name(o) for o in cfg.owners}

    def adapter(place, targets):
        f = present[place]
        return _hands_over(f, targets | owners, then.get(place, f.calls) if place in edited else f.calls)

    small = f"keeping under {cfg.min_tokens} tokens of its own (argument checks, a lookup, a try or with around the call)"
    out, notices = [], []
    for entry in before["groups"]:
        keep, members = entry["keep"], entry["members"]
        for m in members:
            f = present.get(m)
            if m != keep and f is not None and m in edited and not adapter(m, {_name(keep)}) and m not in exempt:
                out.append(f"{m} is a baselined copy of {keep}: patching a copy is refused; delete it, or make it "
                           f"hand its work to {_name(keep)} (or a new shared function both call), {small}")
        rest = [m for m in members if m != keep and m in present and not adapter(m, {_name(keep)}) and m not in exempt]
        if keep in edited and keep in present and rest:
            notices.append(f"{keep} changed; its baselined copies {_listing(rest)} do not get the change: make them "
                           f"hand their work to {_name(keep)} (or a new shared function both call), or delete them")
    def handed_to_owner(place, keeps):
        """The work went to a primitive: it calls one of its own job's owners (another job's is no hand-over)."""
        return bool(present[place].calls & keeps)

    for job_name, entry in before["jobs"].items():
        job = cfg.job(job_name)
        for place in sorted(entry["copies"]):
            f = present.get(place)
            if f is None or place not in edited or place in exempt or (
                    not f.job and handed_to_owner(place, {_name(o) for o in (job.owning if job else ())})):
                continue
            if job is not None and job.owner:
                to = f"hand its work to {_owning(job, place, present)}, no {job_name} of its own"
            else:
                to = "hand its work to the shared function, no function owns this job yet: write it, " \
                    + _naming(job_name, "path.py::name", before, place)
            out.append(f"{place} is a baselined second {job_name}: patching it is refused; delete it, or make it {to}")
    return out, notices


def _copy_line(cluster: frozenset, bad: list[str], references: Counter, owners, by_place=None) -> str:
    """One refusal for the judged places ``bad`` of one copy cluster, naming the one to keep; a
    place whose body is another's, word for word, is first told it may be a move."""
    others = cluster - set(bad)
    keep = keep_of([p for p in cluster if p in owners] or others or cluster, references, owners)
    body = {p: f.exact for p, f in (by_place or {}).items() if p in cluster}
    twin = next((o for o in sorted(others) if len(bad) == 1 and body.get(o) and body.get(o) == body.get(bad[0])), None)
    if twin:
        return f"{bad[0]} has the body of {twin}: if it moved, delete the old definition; if not, call {keep}, " \
            "delete the copy"
    if keep in bad:
        also = f" and of {_listing(others)}" if others else ""
        return f"{_listing(bad)} are copies of each other{also}: keep {keep}, make the others only call it"
    verb = "is a copy" if len(bad) == 1 else "are copies"
    line = f"{_listing(bad)} {verb} of {_listing(others)}: call {keep}, delete the copy"
    if len(bad) == 1:
        line += f"; if {_name(bad[0])} is the shared function they collapse into, make {_listing(others)} only call it"
    return line


def new_problems(copies: dict[str, frozenset], hits: dict[str, str], judged: set[str], baseline: dict,
                 skip: set[str], aliases: dict, cfg: Config, references: Counter = Counter(),
                 by_place=None) -> list[str]:
    """Each judged function, ``skip`` aside, that is a copy or a second implementation no entry
    of ``baseline`` covers (a moved place counted at its baselined one): one line per copy
    cluster, naming the function to keep. ``by_place`` ({place: Function}) tells a move and the
    owner closest in shape."""
    alias = aliases.get
    entries: dict[str, set[int]] = {}
    for i, e in enumerate(baseline["groups"]):
        for m in e["members"]:
            entries.setdefault(m, set()).add(i)

    def listed(place):
        return entries.get(place, set()) | entries.get(alias(place, place), set())

    bad: dict[frozenset, list[str]] = {}
    for place in sorted((judged & copies.keys()) - skip):
        cluster = copies[place]
        # A baselined place answers only for baselined partners outside its entry; a new
        # partner is refused on its own line.
        if listed(place) and all(listed(place) & listed(o) or not listed(o) for o in cluster - {place}):
            continue
        bad.setdefault(cluster, []).append(place)
    out = [_copy_line(cluster, places, references, cfg.owners, by_place) for cluster, places in bad.items()]
    listed = {(job, place) for job, e in baseline["jobs"].items() for place in e["copies"]}
    for place in sorted((judged & hits.keys()) - skip):
        if not {(hits[place], place), (hits[place], alias(place, place))} & listed:
            out.append(_second(place, hits[place], cfg, baseline, by_place))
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
    out += [(f"the exemption of {place} (not a copy)", approval or "")
            for place, approval in now["exemptions"].items() if place not in before["exemptions"]]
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


def _resolve(root: Path, ref: str) -> str | None:
    try:
        found = _object(root, f"{ref}^{{commit}}")
    except GuardError:
        return None
    return found[0] if found and found[1] == "commit" else None


def _merge_base(root: Path, ref: str) -> str | None:
    try:
        return _git(root, "merge-base", ref, "HEAD").strip() or None if _resolve(root, ref) else None
    except GuardError:
        return None


def _main_ref(cfg: Config, base: str) -> str | None:
    """origin/main when it holds work the change may have merged (not the base, not HEAD)."""
    main = _resolve(cfg.root, "origin/main")
    return None if main in (_resolve(cfg.root, "HEAD"), base) else main


def _before(cfg: Config, base: str | None) -> dict:
    """The baseline at ``base`` (empty where the base has none)."""
    text = (_show(cfg.root, base, cfg.baseline) if base else None) or ""
    return load_baseline(cfg, text, f"{cfg.baseline} at the merge base")


def _calls_at(cfg: Config, found: Scan, base: str | None, edited: set[str], before: dict) -> dict[str, frozenset]:
    """{place: the calls it made at ``base``} of the edited places ``before`` (the baseline at
    the base) lists, read through the cache."""
    places = edited & _members(before)
    out = {}
    for rel, data in (blobs(cfg.root, base, {p.split("::", 1)[0] for p in places}) if base and places else {}).items():
        try:
            out.update({f.place: f.calls for f in found.cache.analysis(rel, data)[0] if f.place in places})
        except _UNREADABLE:
            pass
    return out


def _judged(problems: list[str], edited: list[str], notices: list[str]) -> list[str]:
    """The notes ending a judgement: each notice; after a refusal, the route for a function
    that is not a copy; after a refused edit, the fetch hint last."""
    notes = [f"notice: {line}" for line in notices]
    if problems:
        notes.append('not a copy? WET_BASELINE_ADD="<why it is not a copy>" '
                     "python scripts/wet_guard.py --exempt PLACE (printed for review)")
    if edited:
        notes.append("if main made an edit refused here, run git fetch origin and check again")
    return notes


def diff_problems(cfg: Config, merge_base: str) -> tuple[Scan, list[str], list[str]]:
    """(scan, problems, notes) of the change since ``merge_base``."""
    with one_reader(cfg.root):
        main = _main_ref(cfg, merge_base)
        before = _before(cfg, merge_base)
        now = load_baseline(cfg)
        found = scan(cfg, exempt=now["exemptions"])
        touched, moved = changes(cfg, found, merge_base, main)
        then = _calls_at(cfg, found, merge_base, touched, before)
        edited, notices = edit_problems(found, touched, before, cfg, then, now["exemptions"])
        problems = edited + new_problems(found.copies(), found.hits, touched, now, _members(before), moved, cfg,
                                         found.references, found.by_place)
        notes = []
        if _show(cfg.root, merge_base, CONFIG_NAME) is None:
            grown = []
            size = len(_members(now)) + len(now["exemptions"])
            notes.append(f"the guard is new at the merge base: its first baseline ({size} known copies) is taken "
                         "as written")
        else:
            grown, added = grown_problems(before, now, moved)
            notes += added
        notes += exemption_notes(now)
        if not problems + grown:
            stale = check_problems({**compare(found, now, cfg), "new_groups": [], "new_hits": []}, cfg)
            notes += [f"reminder: {line}" for line in stale]
        return found, problems + grown, notes + _judged(problems + grown, edited, notices)


def file_problems(cfg: Config, rel: str) -> tuple[Scan, list[str], list[str]]:
    """(scan, problems, notes) of one file against the rest of the source, judged as --diff
    judges the change since the merge base with origin/main (HEAD without one)."""
    with one_reader(cfg.root):
        base = _merge_base(cfg.root, "origin/main") or _resolve(cfg.root, "HEAD")
        before, now = _before(cfg, base), load_baseline(cfg)
        functions, references, unreadable, cache = read_sources(cfg, extra=(rel,))
        notes = [f"skipped {r}, it does not read or parse ({why})" for r, why in unreadable]
        found = Scan(_exempted(functions, set(now["exemptions"])), [], references, cache)
        targets = [f for f in found.functions if f.place.startswith(f"{rel}::")]
        places = {t.place for t in targets}
        touched = changes(cfg, found, base, _main_ref(cfg, base), rel)[0] & places if base else places
        moved = baseline_moves(cfg, found, before, base, places)
        edited, notices = edit_problems(found, touched, before, cfg, _calls_at(cfg, found, base, touched, before),
                                        now["exemptions"])
        problems = edited + new_problems(
            partners(targets, found.functions, cfg), {t.place: t.job for t in targets if t.job}, touched,
            now, _members(before), moved, cfg, references, found.by_place)
        return found, problems, notes + _judged(problems, edited, notices)


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--diff", metavar="BASE")
    mode.add_argument("--file", metavar="PATH")
    mode.add_argument("--write-baseline", nargs="?", const="", default=None, metavar="PLACE")
    mode.add_argument("--exempt", metavar="PLACE")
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
    cfg = load_config(root) if root else None
    rel = target.relative_to(root).as_posix() if cfg and target else None
    if cfg is None or (rel and not cfg.covers(rel)):
        print(f"wet_guard: {args.file or 'this directory'} is not covered by a {CONFIG_NAME}, nothing to check",
              file=sys.stderr)
        return 0
    with one_reader(root):
        notes: list[str] = []
        if rel:
            found, problems, notes = file_problems(cfg, rel)
        elif args.diff:
            if _resolve(root, args.diff) is None:
                print(f'wet_guard: notice: the base "{args.diff}" is not a commit in this clone, nothing to judge the '
                      "change against: fetch it, or name a base that is, and check again", file=sys.stderr)
                return 0
            found, problems, notes = diff_problems(cfg, _git(root, "merge-base", args.diff, "HEAD").strip())
        else:
            baseline = load_baseline(cfg)
            found = scan(cfg, exempt=baseline["exemptions"])
            if args.write_baseline is not None or args.exempt:
                ref = _merge_base(root, "origin/main") or ("HEAD" if _resolve(root, "HEAD") else None)
                approval = os.environ.get(cfg.approval_env, "").strip() or None
                aliases = baseline_moves(cfg, found, baseline, ref)
                problems = exempt(found, baseline, args.exempt, approval, cfg, aliases) if args.exempt else \
                    write_baseline(found, baseline, approval, cfg, aliases, args.write_baseline)
            else:
                problems = check_problems(compare(found, baseline, cfg), cfg)
                notes = exemption_notes(baseline)
    if found.cache is not None:
        found.cache.save()
    for line in problems:
        print(line)
    for line in notes:
        print(f"wet_guard: {line}", file=sys.stderr)
    summary = f"{len(found.functions)} functions" + ("" if args.file else
                                                     f", {len(found.groups)} copy groups, {len(found.hits)} second implementations")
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

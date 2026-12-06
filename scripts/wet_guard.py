# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One job, one function. Refuses a second implementation of a job that already has an owner.

    python scripts/wet_guard.py --check            # the whole source against the baseline
    python scripts/wet_guard.py --diff <base>      # functions added or changed since <base>
    python scripts/wet_guard.py --file <path>      # one file's functions against the rest
    WET_BASELINE_ADD="<approval>" python scripts/wet_guard.py --write-baseline

The engine knows nothing about the repository it reads. Everything repository-specific is in
wet_guard.toml at the repository root, found by walking up from the working directory (or from
the file, with --file): the source roots, the excluded paths, the baseline file, the
calibration, and the jobs. A repository without the file is not checked.

Two detectors read every function under the roots:

- Copies. Two functions are copies when their bodies are the same once local names are erased
  (any size), or when their shapes are nearly the same: the syntax with every name, literal and
  docstring erased, keeping node types and the names of what each call calls, cut into runs of
  `shingle` tokens; a pair whose run sets overlap by `threshold` (Jaccard) or more is a copy,
  for functions of `min_tokens` tokens or more. Copies join into groups.
- Jobs. Each [[jobs]] entry names a job, its owning function ("path.py::Qual.name", or none
  while no shared function exists) and one of the built-in PREDICATES with its parameters. A
  function that matches and is not the owner, sits inside it, or calls it, is a second
  implementation. A function is filed under the first job it matches.

The baseline lists the groups and second implementations that exist today, each with the
function it collapses into. It only shrinks: --check fails on anything not in it and on any
entry that no longer matches (--write-baseline drops those). Adding an entry needs the
approval named in the approval variable, which the entry records. --diff fails when a function
the change adds or edits is a copy or a second implementation: fix the owner, delete the copy.
--file fails on a copy or second implementation in that file that the baseline does not list.

Per-file results are cached under the user cache directory, keyed on each file's size and
modification time, the configuration and this script. Standard library only (Python 3.11+)."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import inspect
import json
import math
import os
import pickle
import subprocess
import sys
import time
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_NAME = "wet_guard.toml"


# --- Configuration --------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    name: str
    owner: str | None  # "path/to/module.py::Qual.name"
    predicate: str
    params: tuple = ()  # sorted (name, value) pairs handed to the predicate

    def matches(self, nodes) -> bool:
        return PREDICATES[self.predicate](nodes, **dict(self.params))

    @property
    def owner_name(self) -> str:
        return self.owner.split("::", 1)[1].rsplit(".", 1)[-1]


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
    jobs: tuple[Job, ...] = ()
    digest: str = ""

    @property
    def baseline_path(self) -> Path:
        return self.root / self.baseline

    def job(self, name: str) -> Job | None:
        return next((j for j in self.jobs if j.name == name), None)

    def covers(self, rel: str) -> bool:
        """A Python file under a root and outside every exclude glob (matched against "/" + the
        repository-relative path, so "*/tests/*" excludes a top-level tests/ too)."""
        if not rel.endswith(".py") or not any(rel.startswith(f"{r}/") for r in self.roots):
            return False
        return not any(fnmatch.fnmatchcase("/" + rel, pattern) for pattern in self.exclude)


_SETTINGS = Config.__dataclass_fields__.keys() - {"root", "digest"}


def find_root(start: Path) -> Path | None:
    start = start.resolve()
    for directory in (start, *start.parents):
        if (directory / CONFIG_NAME).is_file():
            return directory
    return None


def load_config(root: Path, text: str | None = None) -> Config:
    """The repository's wet_guard.toml (or ``text``), validated: an unknown setting, predicate or
    predicate parameter is an error, never ignored."""
    if text is None:
        text = (root / CONFIG_NAME).read_text(encoding="utf-8")
    data = tomllib.loads(text)
    unknown = data.keys() - _SETTINGS
    if unknown:
        raise ValueError(f"{CONFIG_NAME}: unknown settings {sorted(unknown)}")
    jobs = []
    for entry in data.pop("jobs", []):
        entry = dict(entry)
        name, predicate, owner = entry.pop("name"), entry.pop("predicate"), entry.pop("owner", None)
        if predicate not in PREDICATES:
            raise ValueError(f"{CONFIG_NAME}: job {name!r}: unknown predicate {predicate!r}, one of {sorted(PREDICATES)}")
        allowed = list(inspect.signature(PREDICATES[predicate]).parameters)[1:]
        if entry.keys() - set(allowed):
            raise ValueError(f"{CONFIG_NAME}: job {name!r}: {predicate} takes {allowed}")
        params = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in entry.items()))
        jobs.append(Job(name, owner, predicate, params))
    digest = hashlib.sha1(Path(__file__).read_bytes() + text.encode()).hexdigest()
    return Config(root=root, roots=tuple(r.strip("/") for r in data.pop("roots")), jobs=tuple(jobs), digest=digest,
                  **{k: tuple(v) if isinstance(v, list) else v for k, v in data.items()})


# --- Reading the source ---------------------------------------------------------------------


@dataclass
class Function:
    place: str  # "path/to/module.py::Class.method"
    exact: str = ""
    shingles: frozenset = field(default_factory=frozenset)
    size: int = 0
    job: str | None = None  # the job it is a second implementation of


def _functions(node, prefix=""):
    """(qualified name, node) of every function, methods and nested ones included."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = f"{prefix}{child.name}"
            if not isinstance(child, ast.ClassDef):
                yield name, child
            yield from _functions(child, f"{name}.")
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


def source_files(cfg: Config) -> list[str]:
    return [rel for r in cfg.roots for p in sorted((cfg.root / r).rglob("*.py"))
            if cfg.covers(rel := p.relative_to(cfg.root).as_posix())]


def functions_of(rel: str, text: str) -> dict[str, str]:
    """{place: source lines} of every function in one module's text, to tell what a change edited."""
    lines = text.splitlines()
    return {f"{rel}::{name}": "\n".join(lines[node.lineno - 1:node.end_lineno])
            for name, node in _functions(ast.parse(text))}


# --- Copies ---------------------------------------------------------------------------------


_ATTRIBUTES = {"lineno", "col_offset", "end_lineno", "end_col_offset", "type_comment"}


def exact_hash(function) -> str:
    """The body with its docstring and local names erased: module names, attributes and called
    helpers stay, so two bodies over different facts differ. No size floor."""
    body = _body(function)
    local = {arg.arg for arg in ast.walk(function.args) if isinstance(arg, ast.arg)}
    local |= {node.id for statement in body for node in ast.walk(statement)
              if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))}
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


def near_pairs(functions: list[Function], cfg: Config):
    """Every pair of functions at or above the threshold, found by prefix filtering: sets with
    a Jaccard of t share a token among the first |A| - ceil(t|A|) + 1 of each, rarest first."""
    threshold = cfg.threshold
    big = [f for f in functions if f.size >= cfg.min_tokens]
    freq = Counter(s for f in big for s in f.shingles)
    order = sorted(range(len(big)), key=lambda i: len(big[i].shingles))
    index: dict[int, list[int]] = {}
    for i in order:
        a = big[i].shingles
        tokens = sorted(a, key=lambda s: (freq[s], s))
        need = math.ceil(threshold * len(a) - 1e-9)
        seen = set()
        for s in tokens[:len(a) - need + 1]:
            for j in index.get(s, ()):
                if j in seen:
                    continue
                seen.add(j)
                b = big[j].shingles
                if len(b) >= threshold * len(a) and jaccard(a, b) >= threshold:
                    yield big[i], big[j]
            index.setdefault(s, []).append(i)


def partners(targets: list[Function], functions: list[Function], cfg: Config) -> dict[str, set[str]]:
    """{target place: places it is a copy of}, reading every other function once: what --file
    needs without pairing the whole repository."""
    out = {t.place: set() for t in targets}
    by_exact: dict[str, list[str]] = {}
    for t in targets:
        by_exact.setdefault(t.exact, []).append(t.place)
    big = [t for t in targets if t.size >= cfg.min_tokens]
    holders: dict[int, list[int]] = {}
    for i, t in enumerate(big):
        for s in t.shingles:
            holders.setdefault(s, []).append(i)
    for f in functions:
        for place in by_exact.get(f.exact, ()):
            if place != f.place:
                out[place].add(f.place)
        if f.size < cfg.min_tokens:
            continue
        shared = Counter(i for s in f.shingles for i in holders.get(s, ()))
        for i, n in shared.items():
            t = big[i]
            if t.place != f.place and n / (len(t.shingles) + len(f.shingles) - n) >= cfg.threshold:
                out[t.place].add(f.place)
    return out


def copy_groups(functions: list[Function], cfg: Config) -> list[frozenset]:
    """Groups of functions joined by an exact or a near pair."""
    parent: dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a, b):
        parent[find(a)] = find(b)

    by_hash: dict[str, list[str]] = {}
    for f in functions:
        by_hash.setdefault(f.exact, []).append(f.place)
    for places in by_hash.values():
        for other in places[1:]:
            join(places[0], other)
    for a, b in near_pairs(functions, cfg):
        join(a.place, b.place)
    groups: dict[str, set] = {}
    for place in parent:
        groups.setdefault(find(place), set()).add(place)
    return sorted((frozenset(g) for g in groups.values() if len(g) > 1), key=sorted)


# --- Job predicates -------------------------------------------------------------------------
# Each takes the nodes of one function's own body (nested functions and classes are read on
# their own) and the parameters its [[jobs]] entry gives.


def own_nodes(function) -> list:
    out, stack = [], list(_body(function))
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


def _percent(node) -> bool:
    return any(isinstance(n, ast.Constant) and n.value in (100, "100") for n in ast.walk(node))


def _whole(divisor) -> bool:
    """A divisor that is a whole made of parts, never a fixed number (``/ 2`` takes a half) or
    a percent (``/ 100``, ``/ (100 + rate)``)."""
    return not isinstance(divisor, ast.Constant) and not _percent(divisor)


def _ratio(node) -> bool:
    """``a * b / c`` or ``a * (b / c)``: a part's share of a whole."""
    if not isinstance(node, ast.BinOp):
        return False
    if isinstance(node.op, ast.Div):
        return isinstance(node.left, ast.BinOp) and isinstance(node.left.op, ast.Mult) \
            and not _percent(node.left) and _whole(node.right)
    if isinstance(node.op, ast.Mult):
        return any(isinstance(side, ast.BinOp) and isinstance(side.op, ast.Div) and _whole(side.right)
                   for side in (node.left, node.right))
    return False


def _leftover(node, totals) -> bool:
    """``parts[i] += total - sum(parts)``: the remainder handed to one part."""
    return (isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Subscript)
            and isinstance(node.value, ast.BinOp) and isinstance(node.value.op, ast.Sub)
            and isinstance(node.value.right, ast.Call) and _callee(node.value.right) in totals)


def share_split(nodes, vocabulary, strings=(), remainder=True) -> bool:
    """An amount shared over parts by ratio (or, with ``remainder``, a remainder handed to one
    part), in a function that names one of ``vocabulary`` (the unit's helpers, so a quantity
    or display share is not one) and, when given, one of the string literals ``strings``."""
    vocabulary = set(vocabulary)
    if strings and not _strings(nodes) & set(strings):
        return False
    shared = any(map(_ratio, nodes)) or (remainder and any(_leftover(n, vocabulary | {"sum"}) for n in nodes))
    return shared and bool((_calls(nodes) | _names(nodes)) & vocabulary)


def places_rounding(nodes, places, rounders=("quantize", "round")) -> bool:
    """A value rounded by one of ``rounders`` to places read from one of ``places``."""
    places = set(places)
    for node in nodes:
        if isinstance(node, ast.Call) and _callee(node) in rounders:
            for argument in [*node.args, *(k.value for k in node.keywords)]:
                if _names(list(ast.walk(argument))) & places:
                    return True
    return False


def page_follow(nodes, words=("has_more", "next_page", "next_cursor", "cursor", "starting_after", "page", "offset",
                              "Link"), fetch=("get", "post", "request", "fetch"), collect=("extend", "append")) -> bool:
    """A loop that asks again for the next page of a list until none is left: a while loop that
    names a page word, calls a fetch and collects what came back."""
    for node in nodes:
        if isinstance(node, ast.While):
            inner = list(ast.walk(node))
            seen = _strings(inner) | _names(inner) | {n.arg for n in inner if isinstance(n, ast.keyword) and n.arg}
            called = _calls(inner)
            if seen & set(words) and called & set(collect) and called & set(fetch):
                return True
    return False


def dict_shape(nodes, keys) -> bool:
    """A dict literal holding every one of ``keys``: a shape written out by hand."""
    for node in nodes:
        if isinstance(node, ast.Dict) and set(keys) <= {k.value for k in node.keys if isinstance(k, ast.Constant)}:
            return True
    return False


def returns_call(nodes, returns, keyword, calls) -> bool:
    """``return <returns>(<keyword>=<one of calls>(<parameter>, ...))``: a factory for whatever
    the caller hands it. A function that passes a fixed first argument is not one."""
    for node in nodes:
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Call) and _callee(node.value) == returns:
            for k in node.value.keywords:
                if k.arg == keyword and isinstance(k.value, ast.Call) and _callee(k.value) in calls \
                        and k.value.args and isinstance(k.value.args[0], ast.Name):
                    return True
    return False


PREDICATES = {f.__name__: f for f in (share_split, places_rounding, page_follow, dict_shape, returns_call)}


def job_of(place: str, node, cfg: Config) -> str | None:
    """The job this function is a second implementation of, if any."""
    nodes = own_nodes(node)
    called = None
    for job in cfg.jobs:
        if not job.matches(nodes):
            continue
        if job.owner is not None:
            called = _calls(ast.walk(node)) if called is None else called
            if place == job.owner or place.startswith(job.owner + ".") or job.owner_name in called:
                return None
        return job.name
    return None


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


def analyse(rel: str, text: str, cfg: Config) -> tuple[list[Function], Counter]:
    """One module's functions, declarations aside, and the names its calls call."""
    tree = ast.parse(text)
    references = Counter(_callee(node) for node in ast.walk(tree) if isinstance(node, ast.Call))
    functions = []
    for name, node in _functions(tree):
        if _declares(_body(node)):
            continue
        place, tokens = f"{rel}::{name}", shape_tokens(node)
        functions.append(Function(place, exact_hash(node), shingle_set(tokens, cfg.shingle), len(tokens),
                                  job_of(place, node, cfg)))
    return functions, references


def _cache_path(cfg: Config) -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "wet_guard" / (hashlib.sha1(str(cfg.root).encode()).hexdigest()[:16] + ".pickle")


def read_sources(cfg: Config) -> tuple[list[Function], Counter]:
    """Every covered module's analysis, from the cache where a file is unchanged."""
    path = _cache_path(cfg)
    try:
        cache = pickle.loads(path.read_bytes())
        files = cache["files"] if cache.get("digest") == cfg.digest else {}
    except Exception:  # a missing or unreadable cache is rebuilt
        files = {}
    fresh, dirty = {}, False
    functions, references = [], Counter()
    for rel in source_files(cfg):
        stat = (cfg.root / rel).stat()
        key = (stat.st_size, stat.st_mtime_ns)
        entry = files.get(rel)
        if entry is None or entry[0] != key:
            entry, dirty = (key, *analyse(rel, (cfg.root / rel).read_text(encoding="utf-8"), cfg)), True
        fresh[rel] = entry
        functions += entry[1]
        references.update(entry[2])
    if dirty or fresh.keys() != files.keys():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_bytes(pickle.dumps({"digest": cfg.digest, "files": fresh}, protocol=pickle.HIGHEST_PROTOCOL))
            os.replace(tmp, path)
        except OSError:
            pass  # an unwritable cache only costs time
    return functions, references


def scan(cfg: Config, sources: dict[str, str] | None = None) -> Scan:
    """Both detectors over ``sources`` ({path: text}), the repository's own when not given."""
    if sources is None:
        functions, references = read_sources(cfg)
    else:
        functions, references = [], Counter()
        for rel, text in sources.items():
            found, called = analyse(rel, text, cfg)
            functions += found
            references.update(called)
    return Scan(functions, copy_groups(functions, cfg), references)


def keep_of(group, references: Counter) -> str:
    """The member a group collapses into: the most called by name, then the shortest path."""
    return min(group, key=lambda p: (-references[p.rsplit("::", 1)[1].rsplit(".", 1)[-1]], len(p), p))


# --- Baseline -------------------------------------------------------------------------------


def load_baseline(cfg: Config, text: str | None = None) -> dict:
    if text is None:
        text = cfg.baseline_path.read_text(encoding="utf-8") if cfg.baseline_path.exists() else ""
    data = json.loads(text) if text.strip() else {}
    return {"groups": data.get("groups", []), "jobs": data.get("jobs", {})}


def compare(found: Scan, baseline: dict, cfg: Config) -> dict:
    """What the source holds beyond the baseline (new), and what the baseline holds that the
    source no longer does (stale)."""
    entries = [frozenset(e["members"]) for e in baseline["groups"]]
    new_groups = [g for g in found.groups if not any(g <= e for e in entries)]
    shrunk = []
    for entry in baseline["groups"]:
        members = frozenset(entry["members"])
        live = frozenset().union(*[g for g in found.groups if g <= members])
        if live != members:
            shrunk.append((entry, live))
    listed = {(job, place) for job, e in baseline["jobs"].items() for place in e["copies"]}
    current = {(job, place) for place, job in found.hits.items()}
    wrong_owner = sorted(name for name, e in baseline["jobs"].items()
                         if cfg.job(name) is None or cfg.job(name).owner != e.get("owner"))
    places = {f.place for f in found.functions}
    missing_owner = sorted(j.owner for j in cfg.jobs if j.owner is not None and j.owner not in places)
    unapproved = [e for e in baseline["groups"] if not e.get("approval")] + \
        [job for job, e in baseline["jobs"].items() if not e.get("approval")]
    return {"new_groups": new_groups, "shrunk": shrunk, "new_hits": sorted(current - listed),
            "stale_hits": sorted(listed - current), "wrong_owner": wrong_owner,
            "missing_owner": missing_owner, "unapproved": unapproved}


def write_baseline(found: Scan, baseline: dict, approval: str | None, cfg: Config) -> list[str]:
    """Rewrite the baseline to what the source holds. Dropping is free; adding needs approval."""
    result = compare(found, baseline, cfg)
    if (result["new_groups"] or result["new_hits"]) and not approval:
        return [f"refused: {len(result['new_groups'])} new groups and {len(result['new_hits'])} new copies "
                f"need {cfg.approval_env}=\"<owner approval>\"; fix the owner and delete the copy instead"]
    groups = []
    for entry in baseline["groups"]:
        members = frozenset(entry["members"])
        for g in found.groups:
            if g <= members:
                groups.append({**entry, "members": sorted(g), "keep": keep_of(g, found.references)})
    seen = set()
    groups = [g for g in groups if not (tuple(g["members"]) in seen or seen.add(tuple(g["members"])))]
    groups += [{"members": sorted(g), "keep": keep_of(g, found.references), "approval": approval}
               for g in result["new_groups"]]
    jobs = {}
    for job in cfg.jobs:
        copies = sorted(p for p, j in found.hits.items() if j == job.name)
        if copies:
            old = baseline["jobs"].get(job.name, {})
            added = set(copies) - set(old.get("copies", []))
            jobs[job.name] = {"owner": job.owner, "approval": approval if added else old.get("approval"),
                              "copies": copies}
    cfg.baseline_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.baseline_path.write_text(json.dumps({"groups": sorted(groups, key=lambda g: g["members"]), "jobs": jobs},
                                            indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return []


def _second(place: str, job_name: str, cfg: Config) -> str:
    owner = cfg.job(job_name).owner
    return f"{place} is a second {job_name}: " + (f"fix {owner}, delete the copy" if owner
                                                   else "build the one shared function, delete the copies")


def check_problems(result: dict, cfg: Config) -> list[str]:
    out = []
    for g in result["new_groups"]:
        out.append("copies, not in the baseline: " + ", ".join(sorted(g)))
    for job, place in result["new_hits"]:
        out.append(_second(place, job, cfg) + " (not in the baseline)")
    for entry, live in result["shrunk"]:
        gone = sorted(set(entry["members"]) - live)
        out.append("baseline entry no longer matches, delete it (--write-baseline): " + ", ".join(gone))
    for job, place in result["stale_hits"]:
        out.append(f"baseline copy of {job} no longer matches, delete it (--write-baseline): {place}")
    for job in result["wrong_owner"]:
        out.append(f"baseline owner of {job!r} differs from {CONFIG_NAME}")
    for owner in result["missing_owner"]:
        out.append(f"owner {owner} is gone: name the job's new owner in {CONFIG_NAME}")
    for entry in result["unapproved"]:
        out.append(f"baseline entry without an approval: {entry if isinstance(entry, str) else entry['members']}")
    return out


# --- A change -------------------------------------------------------------------------------


def _git(cfg: Config, *args) -> str:
    return subprocess.run(["git", *args], cwd=cfg.root, check=True, capture_output=True, text=True).stdout


def changed_functions(base: str, cfg: Config) -> set[str]:
    """Places of the functions the working tree adds or edits since ``base``."""
    out = set()
    for rel in _git(cfg, "diff", "--name-only", "--diff-filter=AMR", base, "--", *cfg.roots).split():
        if not cfg.covers(rel) or not (cfg.root / rel).exists():
            continue
        try:
            before = functions_of(rel, _git(cfg, "show", f"{base}:{rel}"))
        except subprocess.CalledProcessError:
            before = {}
        after = functions_of(rel, (cfg.root / rel).read_text(encoding="utf-8"))
        out |= {place for place, dump in after.items() if before.get(place) != dump}
    return out


def touched_problems(found: Scan, touched: set[str], cfg: Config) -> list[str]:
    """Each touched function that is a copy or a second implementation."""
    out = []
    for g in found.groups:
        for place in sorted(g & touched):
            out.append(f"{place} is a copy of {', '.join(sorted(g - {place}))}: fix the owner "
                       f"({keep_of(g, found.references)}), delete the copy")
    for place in sorted(touched & found.hits.keys()):
        out.append(_second(place, found.hits[place], cfg))
    return out


def grown_problems(before: dict, now: dict) -> list[str]:
    """Baseline entries the change added without an approval."""
    old_groups = [frozenset(e["members"]) for e in before["groups"]]
    out = [f"baseline grew without an approval: {e['members']}" for e in now["groups"]
           if not any(frozenset(e["members"]) <= g for g in old_groups) and not e.get("approval")]
    for job, entry in now["jobs"].items():
        added = set(entry["copies"]) - set(before["jobs"].get(job, {}).get("copies", []))
        if added and not entry.get("approval"):
            out.append(f"baseline grew without an approval: {job}: {sorted(added)}")
    return out


def diff_problems(found: Scan, base: str, cfg: Config) -> list[str]:
    merge_base = _git(cfg, "merge-base", base, "HEAD").strip()
    try:
        before = load_baseline(cfg, _git(cfg, "show", f"{merge_base}:{cfg.baseline}"))
    except subprocess.CalledProcessError:
        before = load_baseline(cfg, "")
    return touched_problems(found, changed_functions(merge_base, cfg), cfg) + grown_problems(before, load_baseline(cfg))


def file_problems(rel: str, functions: list[Function], baseline: dict, cfg: Config) -> list[str]:
    """Copies and second implementations in one file that the baseline does not list."""
    targets = [f for f in functions if f.place.startswith(f"{rel}::")]
    entries = [set(e["members"]) for e in baseline["groups"]]
    listed = {(job, place) for job, e in baseline["jobs"].items() for place in e["copies"]}
    out = []
    for place, others in sorted(partners(targets, functions, cfg).items()):
        new = sorted(o for o in others if not any({place, o} <= e for e in entries))
        if new:
            out.append(f"{place} is a copy of {', '.join(new)}: call one shared function, delete the copy")
    out += [_second(t.place, t.job, cfg) for t in targets if t.job and (t.job, t.place) not in listed]
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--diff", metavar="BASE")
    mode.add_argument("--file", metavar="PATH")
    mode.add_argument("--write-baseline", action="store_true")
    args = parser.parse_args(argv)
    started = time.monotonic()
    root = find_root(Path(args.file).parent if args.file else Path.cwd())
    if root is None:
        if args.file:
            return 0  # the file's repository does not use the guard
        print(f"wet_guard: no {CONFIG_NAME} here or above", file=sys.stderr)
        return 2
    cfg = load_config(root)
    if args.file:
        rel = Path(args.file).resolve().relative_to(root).as_posix()
        if not cfg.covers(rel):
            return 0
        functions, _ = read_sources(cfg)
        problems = file_problems(rel, functions, load_baseline(cfg), cfg)
        summary = f"{len(functions)} functions"
    else:
        found = scan(cfg)
        if args.write_baseline:
            approval = os.environ.get(cfg.approval_env, "").strip() or None
            problems = write_baseline(found, load_baseline(cfg), approval, cfg)
        elif args.check:
            problems = check_problems(compare(found, load_baseline(cfg), cfg), cfg)
        else:
            problems = diff_problems(found, args.diff, cfg)
        summary = f"{len(found.functions)} functions, {len(found.groups)} copy groups, " \
                  f"{len(found.hits)} second implementations"
    for line in problems:
        print(line)
    print(f"wet_guard: {summary}, {len(problems)} problems, {time.monotonic() - started:.1f}s", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

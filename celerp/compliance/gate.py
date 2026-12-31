# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The fiscal check: a compliance module's ``fiscal_fixtures`` (an invoice, journal, book and
return record with the digest the tax authority expects) give the regulated outputs Celerp
compares.

- At every start, ``startup_check`` compares each running module's fixture outputs with the
  digests it expects; any difference blocks governed issue (``STARTUP``).
- Before an app update migrates, ``check_release`` runs the staged release's own code on the
  fixtures in a separate process with no database and compares the outputs with every approved
  taxpayer's baseline (``celerp.compliance.records``); any difference, or a check that cannot
  compare, holds the update.
- A newer compliance module stored as a candidate is checked the same way
  (``candidate_evidence``) before a person classifies it.

Every comparison against a taxpayer's baseline is kept as an ``evidence`` record.

A fixture's ``record`` holds a ``document`` as it is written (currency, lines with their
taxes, discount, shipping). The regulated output is the record with the ``money`` this release
computes for that document by the document rule, so a release whose tax or total calculation
changed differs from the digest the authority expects, whatever the module says.

Run as ``python -m celerp.compliance.gate [module folder ...]``, it prints the fixtures of each
module folder given (or of every installed module) with the outputs this code computes, as
JSON.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

COULD_NOT_COMPARE = "could not compare"
# Differences the start-up check found, set when the API starts; governed issue is refused
# while it is not empty.
STARTUP: list[str] = []


def output_digest(record: dict) -> str:
    """The digest of a fixture record's regulated output, as this release produces it: the
    record with the ``money`` (subtotal, discount, tax, withheld, total) the document rule
    computes for its ``document``."""
    from celerp_docs.doc_money import document_money

    document = record["document"]
    money = document_money(document, [dict(line) for line in document["line_items"]], document["currency"],
                           keep_unrated_tax=False)
    return hashlib.sha256(json.dumps({**record, "money": money}, sort_keys=True).encode()).hexdigest()


def compare(fixtures, baseline: dict | None = None) -> list[str]:
    """The fixture names whose output differs, sorted: the output this release computes
    differs from the digest the module expects, or the expected digest differs from
    ``baseline`` ({name: digest}), or a name is missing on either side. ``[COULD_NOT_COMPARE]``
    when the fixtures are an error or not in the contract's shape."""
    from celerp.compliance.answers import InvalidAnswer, validate_answer

    if isinstance(fixtures, BaseException) or not isinstance(fixtures, list):
        return [COULD_NOT_COMPARE]
    try:
        validate_answer("fiscal_fixtures", [{k: f.get(k) for k in ("name", "record", "expected_digest")} for f in fixtures])
    except (InvalidAnswer, AttributeError):
        return [COULD_NOT_COMPARE]
    try:
        differ = {f["name"] for f in fixtures
                  if (f.get("output_digest") or output_digest(f["record"])) != f["expected_digest"]
                  or (baseline is not None and baseline.get(f["name"]) != f["expected_digest"])}
    except Exception:  # a document the document rule refuses
        return [COULD_NOT_COMPARE]
    if baseline is not None:
        differ |= set(baseline) - {f["name"] for f in fixtures}
    return sorted(differ)


def running_fixtures() -> dict:
    """``{module: fixtures list | the exception}`` of every running module that fills
    ``fiscal_fixtures``."""
    from celerp.compliance.entries import SLOT

    out: dict = {}
    for (kind, _key), held in SLOT.registry().owned.items():
        for module, handler in held.items() if kind == "fiscal_fixtures" else ():
            try:
                out[module] = handler()
            except Exception as exc:  # a module's own code: compared as "could not compare"
                out[module] = exc
    return out


def startup_check() -> list[str]:
    """``"<module>: <fixture>"`` for every fixture of a running module whose output differs
    from the digest it expects."""
    return [f"{module}: {name}" for module, fixtures in sorted(running_fixtures().items())
            for name in compare(fixtures)]


async def evaluate(session, answers: dict, packages: dict | None = None, taxpayer=None) -> dict:
    """Compare ``answers`` ({module: fixtures list | exception}) with the baseline of every
    approved taxpayer whose approval names the module, appending one ``evidence`` record per
    taxpayer, naming the package in ``packages`` ({module: (version, content digest)}; else
    the approved package, by the approval's version and digest), for ``taxpayer`` alone when one is given. Held when any
    taxpayer's outputs differ or could not be compared; ``differences`` lists the differing
    fixture names, or ``[COULD_NOT_COMPARE]``."""
    from celerp.compliance import records
    from celerp.models.company import Company
    from celerp.services.company_lock import lock_company

    named = {c: a for c, a in (await records.approvals(session)).items()
             if a.module in answers and taxpayer in (None, c)}
    # Each record is written under its company's lock, as every compliance record is.
    await lock_company(session, *named)
    taxpayers, differences = [], set()
    for company_id, approval in named.items():
        diff = compare(answers[approval.module], json.loads(approval.body).get("baseline_digests") or {})
        body = {"differences": diff, "approval": str(approval.id)}
        version, body["module_digest"] = (packages or {}).get(
            approval.module, (approval.module_version, json.loads(approval.body).get("module_digest") or ""))
        await records.append(session, company_id, kind="evidence", module=approval.module, module_version=version,
                             body=body)
        if diff:
            taxpayers.append((await session.get(Company, company_id)).name)
            differences |= set(diff)
    held = bool(taxpayers)
    return {"held": held, "taxpayers": sorted(taxpayers),
            "differences": [COULD_NOT_COMPARE] if COULD_NOT_COMPARE in differences else sorted(differences),
            "reason": "fiscal_held" if held else ""}


def run_fixtures(folders: list[Path] | None, env: dict | None = None, timeout: float = 600) -> dict:
    """Run this module as a separate process (with ``env``, the release it runs) on
    ``folders`` and return ``{module: {"version", "fixtures"} | {"version", "error"}}``.
    Raises when the process fails or does not end within ``timeout`` seconds."""
    result = subprocess.run([sys.executable, "-m", "celerp.compliance.gate", *map(str, folders or [])],
                            env={**(os.environ if env is None else env), "PYTHONIOENCODING": "utf-8"},
                            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"the fiscal check stopped with code {result.returncode}: {result.stderr[-2000:]}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def _answers(found: dict) -> tuple[dict, dict]:
    answers = {m: v["fixtures"] if "fixtures" in v else RuntimeError(v.get("error") or "no fixtures")
               for m, v in found.items()}
    return answers, {m: v.get("version") for m, v in found.items()}


async def check_release(session, env: dict, timeout: float) -> dict | None:
    """The fiscal check of the release ``env`` runs, against every approved taxpayer; None
    when no taxpayer has an approval."""
    from celerp.compliance import records

    approved = {r.module for r in (await records.approvals(session)).values()}
    if not approved:
        return None
    try:
        answers, _ = _answers(await asyncio.to_thread(run_fixtures, None, env, timeout))
    except Exception as exc:  # crashed or timed out: every approved module could not be compared
        answers = {}
        failure = exc
    else:
        failure = RuntimeError("the module answered no fixtures")
    return await evaluate(session, {m: answers.get(m, failure) for m in approved})


async def candidate_evidence(session, module: str, taxpayer=None) -> tuple[str, str]:
    """Check the stored candidate of ``module`` against every approved taxpayer whose approval
    names it, once per package, and answer the package checked as ``(version, content
    digest)``. A request made under one company's lock names it as ``taxpayer`` and checks
    for that company alone, so it never waits on another company's lock. The fixtures run with no install in between, so the evidence is of exactly the
    contents it names."""
    from celerp.compliance import records
    from celerp.modules import importer

    def run(folder: Path) -> dict:
        try:
            return _answers(run_fixtures([folder]))[0]
        except Exception as exc:
            return {module: exc}

    pinned = [c for c in await records.approvals(session, module) if taxpayer in (None, c)]
    version, digest, _ = await asyncio.to_thread(importer.checked_candidate, module)
    if all([records.has_evidence(records.of_package(await records.rows(session, c, module), version, digest), version)
            for c in pinned]):
        return version, digest
    version, digest, answers = await asyncio.to_thread(importer.checked_candidate, module, run)
    await evaluate(session, {module: answers.get(module, RuntimeError("no fixtures"))}, {module: (version, digest)}, taxpayer)
    return version, digest


async def install(session, install_fn, *args, **kwargs) -> dict:
    """Run a module importer ``install_fn`` with the pinned-module set read just before, so a
    newer version of a module an approval names is stored as a candidate; such a candidate is
    then checked against every approved taxpayer and the evidence committed."""
    from celerp.compliance import records
    from celerp.modules import importer

    await records.refresh_pins(session)
    info = await asyncio.to_thread(install_fn, *args, **kwargs)
    if info.get("activated") is False:
        await candidate_evidence(session, info["name"])
        await session.commit()
    return info


def _installed_folders() -> list[Path]:
    from celerp.modules.loader import split_module_dirs

    dirs = split_module_dirs(os.environ.get("MODULE_DIR", ""))
    return sorted(p for d in dirs if d.is_dir() for p in d.iterdir()
                  if (p / "__init__.py").is_file() and not p.name.startswith("."))


def _folder_fixtures(folder: Path) -> dict | None:
    """The fixtures the module in ``folder`` answers, with the output this code computes."""
    import importlib

    from celerp.compliance.obligation import KEY
    from celerp.modules.loader import read_manifest

    manifest = read_manifest(folder)
    handlers = [e["handler"] for e in (manifest.get("slots") or {}).get(KEY) or []
                if e.get("kind") == "fiscal_fixtures"]
    if not handlers:
        return None
    version = str(manifest.get("version", ""))
    sys.path.insert(0, str(folder.parent))
    try:
        target, _, attr = handlers[0].partition(":")
        fixtures = getattr(importlib.import_module(target), attr)()
        if compare(fixtures) == [COULD_NOT_COMPARE]:
            return {"version": version, "error": "the fixtures are not in the contract's shape"}
        return {"version": version, "fixtures": [{**f, "output_digest": output_digest(f["record"])} for f in fixtures]}
    except Exception as exc:  # a module's own code
        return {"version": version, "error": type(exc).__name__}


def _import_roots() -> list[str]:
    """Where the packages of every installed module import from (a module's folder and the
    directory holding it), as the running app has them: the document rule the outputs are
    computed by lives in a bundled module."""
    from celerp.modules.loader import module_search_path, split_module_dirs

    dirs = [d for d in split_module_dirs(module_search_path()) if d.is_dir()]
    return [str(p) for d in dirs for p in (d, *sorted(c for c in d.iterdir() if c.is_dir() and not c.name.startswith(".")))]


def main(argv: list[str]) -> None:
    from celerp.modules.loader import read_manifest

    # After the release's own paths: an installed module never shadows the code that runs it.
    sys.path.extend(r for r in _import_roots() if r not in sys.path)
    found = {}
    for folder in [Path(a) for a in argv] or _installed_folders():
        answer = _folder_fixtures(folder)
        if answer is not None:
            found[read_manifest(folder).get("name") or folder.name] = answer
    print(json.dumps(found, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1:])

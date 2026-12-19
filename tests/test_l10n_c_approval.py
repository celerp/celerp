# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The approved baseline and the fiscal check: approval records pin the running module per
taxpayer; an app update whose regulated outputs differ, or whose check cannot compare, is held
before the database changes; a newer compliance module is stored as a candidate until every
approved taxpayer authorizes it; a fixture digest changed at start blocks governed issue."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timezone

import pytest

from l10n_b_support import ui, zz_company
from l10n_c_support import (  # noqa: F401 (fixtures)
    _mock_get_modules_default, data_dir, governed, module_dir, module_zip, obliged, record,
)
from l10n_compliance_support import MODULES, admit, zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import doc, finalized, line, ok, post
from test_update_service import FakeSteps, _staged, cfg_dir  # noqa: F401 (fixture)

from celerp.services import update

HELD = "Held by the fiscal check"
WAITING = "Installed, waiting for approval"


def _digests(fixtures: list[dict]) -> dict:
    return {f["name"]: f["expected_digest"] for f in fixtures}


class GateSteps(FakeSteps):
    """Fake update steps whose fiscal check answers ``answer``, or raises it when it is an
    exception."""

    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    def fiscal_gate(self, target):
        self._do("fiscal_gate")
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


async def test_approval_records(client, session, monkeypatch, data_dir):
    """[S9] [V7] [X16] Register approved baseline writes an approval row equal to the running
    install's build, module, version and digests and pins that module at once; other kinds
    append (a submission through the page's form), newest first, read back only under their own module; a later
    approval supersedes; each V7 case is refused naming its key; a raising submission_kinds
    shows the S9 message and records no classification."""
    from celerp.compliance import records

    for _ in admit(monkeypatch, "celerp_l10n_zzph"):
        import celerp_l10n_zzph.compliance as zzph  # importable once admitted

        auth = await zz_company(client, session, "zzPH")
        await obliged(client, auth)
        empty = await ui(auth, "GET", "/settings/tax-compliance/approval")
        assert empty.status_code == 200 and "No module version has been checked yet" in empty.text
        assert ok(await client.get("/compliance/records", headers=auth["headers"])) == []

        records._PINNED.discard("celerp_l10n_zzph")
        first = ok(await record(client, auth, "approval", reference="AUTH-1"))
        assert records.pinned("celerp_l10n_zzph")
        running = await records.baseline(session, auth["company_id"])
        assert first["body"] == running
        assert running["module"] == "celerp_l10n_zzph" and running["module_version"] == "0.1.0"
        assert running["baseline_digests"] == _digests(zzph.fixtures())
        assert running["app_build"] == update.installed_version()
        assert set(running) == {"app_build", "module", "module_version", "module_digest", "config_digest",
                                "dependency_digests", "baseline_digests"}

        added = await ui(auth, "POST", "/settings/tax-compliance/approval", data={
            "kind": "submission", "module_version": "0.1.0", "key": "cas_notification", "state": "required"})
        assert added.status_code == 200 and "AUTH-1" in added.text, added.text
        ok(await record(client, auth, "approval", reference="AUTH-2"))
        rows = ok(await client.get("/compliance/records", headers=auth["headers"]))
        assert [r["kind"] for r in rows] == ["approval", "submission", "approval"]
        assert len(await records.rows(session, auth["company_id"], "celerp_l10n_zzph")) == 3
        assert await records.rows(session, auth["company_id"], "celerp_l10n_zzet") == []
        assert (await records.approved(session, auth["company_id"]))["reference"] == "AUTH-2"
        page = await ui(auth, "GET", "/settings/tax-compliance/approval")
        assert page.text.index("AUTH-2") < page.text.index("AUTH-1")

        for fields, key in (
            ({"kind": "promotion"}, "kind"),
            ({"kind": "approval"}, "reference"),
            ({"kind": "approval", "reference": "AUTH-3", "body": {"module_version": "9.9.9"}}, "body"),
            ({"kind": "classification", "module_version": "0.1.0", "body": {"classification": "minor"}}, "classification"),
            ({"kind": "classification", "module_version": "0.1.0"}, "classification"),
            ({"kind": "submission", "module_version": "0.1.0", "body": ["cas_notification"]}, "key"),
            ({"kind": "classification", "module_version": "0.1.0", "body": {"classification": "reapproved"}}, "reference"),
            ({"kind": "classification", "module_version": "0.1.0", "body": {"classification": "non_material"}}, "module_version"),
            ({"kind": "submission", "module_version": "0.1.0", "body": {"key": "cas_notification", "state": "done"}}, "state"),
            ({"kind": "authorization", "module_version": "0.2.0", "reference": "AUTH-4"}, "module_version"),
        ):
            kind = fields.pop("kind")
            r = await record(client, auth, kind, **fields)
            assert r.status_code == 422, (key, r.text)
            assert r.json()["detail"]["params"]["field"] == key

        monkeypatch.setattr(zzph, "DIGEST_SALT", "changed at start")
        from celerp.compliance import gate
        monkeypatch.setattr(gate, "STARTUP", gate.startup_check())
        refused = await record(client, auth, "approval", reference="AUTH-5")
        assert refused.status_code == 409, refused.text

    for _ in admit(monkeypatch, "celerp_l10n_zzph",
                   handlers={("submission_kinds", "zzPH"): "broken_handlers:raising"}):
        page = await ui(auth, "GET", "/settings/tax-compliance/approval")
        assert "The compliance module celerp_l10n_zzph could not list its submissions" in page.text
        r = await record(client, auth, "classification", module_version="0.1.0", reference="AUTH-6",
                         body={"classification": "reapproved"})
        assert r.status_code == 409
        assert not [x for x in await records.rows(session, auth["company_id"]) if x.kind == "classification"]


def test_package_path_of_a_module():
    """An importable package's folder is found; a module name with no importable package,
    including one whose parent package is missing (the lookup itself raises), has no folder."""
    from pathlib import Path

    import celerp.compliance
    from celerp.compliance import records

    assert records.package_path("celerp.compliance") == Path(celerp.compliance.__file__).parent
    assert records.package_path("celerp_l10n_no_such_module") is None
    assert records.package_path("celerp_l10n_no_such_module.compliance") is None


async def test_update_held_when_regulated_outputs_differ(client, session, zz_modules, data_dir, cfg_dir, monkeypatch):
    """[S8] [X11] A candidate with a differing output digest, or a check that crashes or times
    out, ends FAILED fiscal_held before migrate; the old install runs on; the card names the
    taxpayer, the differences and the next step; the database is untouched; a patch release is
    held the same way."""
    from celerp.compliance import gate, records

    import celerp_l10n_zzph.compliance as zzph

    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    name = ok(await client.get("/companies/me", headers=auth["headers"]))["name"]
    monkeypatch.setattr(zzph, "DIGEST_SALT", "second build")
    held = await gate.evaluate(session, {"celerp_l10n_zzph": zzph.fixtures()})
    assert held["held"] is True and held["taxpayers"] == [name]
    assert held["differences"] == ["book", "invoice", "journal", "return"]
    evidence = [r for r in await records.rows(session, auth["company_id"]) if r.kind == "evidence"]
    assert len(evidence) == 1 and json.loads(evidence[0].body)["differences"] == held["differences"]
    unknown = await gate.evaluate(session, {"celerp_l10n_zzph": RuntimeError("fixtures crashed")})
    assert unknown["held"] is True and unknown["differences"] == ["could not compare"]

    assert "fiscal_held" in update.REASON_CODES
    assert update.GATE_TIMEOUT_SECONDS == 600
    for target, answer in (("1.1.0", held),
                           ("1.1.1", RuntimeError("gate crashed")),
                           ("1.0.1", subprocess.TimeoutExpired("gate", 600))):
        steps = GateSteps(answer)
        result, children = update.run_update(target, steps)
        assert steps.calls == ["dump", "stage", "fiscal_gate"], target
        assert children == () and _staged() == []
        assert result["outcome"] == update.FAILED and result["reason"] == "fiscal_held"
        card = update.status(owner=True)["last_result"]
        assert card["reason"] == "fiscal_held" and card["next_step"]
        if answer is held:
            assert card["taxpayers"] == [name] and card["differences"] == held["differences"]
        else:
            assert card["differences"] == ["could not compare"]
    assert update.installed_version() == "1.0.0"
    assert HELD.lower() in update.reason_text("fiscal_held").lower()


async def test_update_activates_when_outputs_identical(client, session, zz_modules, data_dir, cfg_dir):
    """[S8] Identical outputs let the update through and record the evidence row; no
    classification is recorded by that."""
    from celerp.compliance import gate, records

    import celerp_l10n_zzph.compliance as zzph

    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    answer = await gate.evaluate(session, {"celerp_l10n_zzph": zzph.fixtures()})
    assert answer["held"] is False and answer["differences"] == []
    kinds = [r.kind for r in await records.rows(session, auth["company_id"])]
    assert kinds.count("evidence") == 1 and "classification" not in kinds

    steps = GateSteps(answer)
    result, children = update.run_update("1.1.0", steps)
    assert steps.calls == ["dump", "stage", "fiscal_gate", "migrate", "verify"]
    assert result["outcome"] == update.OK and children == ("api", "ui")


async def test_auto_update_refused_with_approval(client, session, zz_modules, data_dir, cfg_dir, monkeypatch):
    """[S8] auto_update_tick skips while any approval exists: never applied automatically."""
    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH", authorize=False)
    monkeypatch.setattr(update, "auto_enabled", lambda: True)
    monkeypatch.setattr(update, "in_install_window", lambda now, tz: True)
    monkeypatch.setattr(update, "request_available", lambda automatic=False: "1.1.0")
    restarts: list = []
    target = await update.auto_update_tick(session, datetime.now(timezone.utc), lambda: restarts.append(1))
    assert target is None and restarts == []


def _installed_version(path) -> str:
    from celerp.modules.loader import read_manifest
    return str(read_manifest(path)["version"])


async def test_module_update_staged_until_approved(client, session, monkeypatch, module_dir, data_dir):
    """[S7] [S9] [V7] [X17] Each install path lands a newer version as a candidate kept past a
    restart and 15 minutes; the same or an older version is refused; with no approval it
    activates at once with the restart badge. With an approval a newer zzPH is stored, not
    running; Modules names the taxpayers not yet authorized; the pinned version keeps issuing
    until the last authorization activates it; a fault in the second rename restores the
    previous copy."""
    from celerp.compliance import gate
    from celerp.modules import importer, marketplace_stage
    from celerp.modules.importer import ModuleImportError, install_from_folder, install_from_zip

    own = module_dir / "zzph_compliance"
    candidates = data_dir / "module_candidates"
    assert install_from_zip(module_zip(version="0.1.0"))["version"] == "0.1.0"
    for version in ("0.1.0", "0.0.9"):
        with pytest.raises(ModuleImportError):
            install_from_zip(module_zip(version=version))
        src = data_dir / f"src-{version}"
        zipfile.ZipFile(io.BytesIO(module_zip(version=version))).extractall(src)
        with pytest.raises(ModuleImportError):
            install_from_folder(src / "zzph_compliance")
        assert _installed_version(own) == "0.1.0"
    info = install_from_zip(module_zip(version="0.2.0"))
    assert info["activated"] is True and info["restart"] is True
    assert _installed_version(own) == "0.2.0" and not (candidates / "zzph_compliance").exists()

    # A fault in the second rename puts the installed copy back.
    real_replace = importer.os.replace

    def failing(src, dst):
        if str(src).startswith(str(candidates)):
            raise OSError("disk went away")
        return real_replace(src, dst)

    monkeypatch.setattr(importer.os, "replace", failing)
    with pytest.raises(ModuleImportError) as fault:
        install_from_zip(module_zip(version="0.3.0"))
    assert str(module_dir) in str(fault.value) or str(candidates) in str(fault.value)
    monkeypatch.setattr(importer.os, "replace", real_replace)
    assert _installed_version(own) == "0.2.0" and not (module_dir / ".zzph_compliance.previous").exists()
    # A start finding the previous copy and no installed one restores it.
    real_replace(own, module_dir / ".zzph_compliance.previous")
    importer.recover_candidates()
    assert _installed_version(own) == "0.2.0"

    # With an approval the official zzPH module waits as a candidate.
    shutil.copytree(MODULES / "celerp_l10n_zzph", module_dir / "celerp_l10n_zzph",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for _ in admit(monkeypatch, "celerp_l10n_zzph", "celerp_l10n_zzes"):
        auth = await zz_company(client, session, "zzPH")
        await governed(client, auth, "zzPH")
        name = ok(await client.get("/companies/me", headers=auth["headers"]))["name"]
        # The fixture keeps its importable name, which the Marketplace name rule refuses for
        # any install; that rule is not what is checked here.
        monkeypatch.setattr(importer, "_validate_name", lambda name, official=False: None)
        info = install_from_zip(module_zip(version="0.2.0", name="celerp_l10n_zzph"))
        assert info["activated"] is False
        assert _installed_version(module_dir / "celerp_l10n_zzph") == "0.1.0"
        assert _installed_version(candidates / "celerp_l10n_zzph") == "0.2.0"
        # Kept past a restart and past the stage expiry.
        now = time.time()
        monkeypatch.setattr(marketplace_stage.time, "time", lambda: now + marketplace_stage.TTL_SECONDS + 60)
        marketplace_stage._sweep_expired()
        importer.recover_candidates()
        assert importer.candidates() == {"celerp_l10n_zzph": "0.2.0"}
        page = await ui(auth, "GET", "/modules")
        assert WAITING in page.text and name in page.text and "/settings/tax-compliance/approval" in page.text
        # The pinned version keeps issuing.
        es = await zz_company(client, session, "zzES")
        es_doc = await doc(client, es, "invoice", [line(50.0)])
        assert (await finalized(client, es, es_doc))["status"] == "final"

        # A newer candidate stored while the evidence of 0.2.0 is read refuses the record of 0.2.0.
        package = await _package(client, auth)

        with monkeypatch.context() as m:
            async def replaced(*args):
                return "0.3.0", "another package"

            m.setattr(gate, "candidate_evidence", replaced)
            moved = await record(client, auth, "classification", module_version="0.2.0", module_digest=package,
                                 body={"classification": "non_material"})
        assert moved.status_code == 422 and moved.json()["detail"]["params"]["field"] == "module_digest", moved.text
        early = await record(client, auth, "authorization", module_version="0.2.0", module_digest=package,
                             reference="AUTH-7")
        assert early.status_code == 422 and early.json()["detail"]["params"]["field"] == "classification"
        ok(await record(client, auth, "classification", module_version="0.2.0", module_digest=package,
                        body={"classification": "non_material"}))
        for kind in ("cas_notification", "pti_amendment", "eis_retesting"):
            ok(await record(client, auth, "submission", module_version="0.2.0", module_digest=package,
                            body={"key": kind, "state": "not_required"}))
        # A submission whose newest state is required again holds the authorized version back.
        ok(await record(client, auth, "submission", module_version="0.2.0", module_digest=package,
                        body={"key": "cas_notification", "state": "required"}))
        ok(await record(client, auth, "authorization", module_version="0.2.0", module_digest=package,
                        reference="AUTH-7"))
        assert importer.candidates() == {"celerp_l10n_zzph": "0.2.0"}
        # The version swaps in only once the record completing its authorization is committed,
        # and by the version authorized.
        from sqlalchemy.ext.asyncio import AsyncSession
        steps, commit, activate = [], AsyncSession.commit, importer.activate_candidate

        async def committed(self):
            steps.append("commit")
            await commit(self)

        def activated(*args):
            steps.append(("activate", *args))
            activate(*args)

        monkeypatch.setattr(AsyncSession, "commit", committed)
        monkeypatch.setattr(importer, "activate_candidate", activated)
        ok(await record(client, auth, "submission", module_version="0.2.0", module_digest=package,
                        body={"key": "cas_notification", "state": "approved"}))
        swapped = ("activate", "celerp_l10n_zzph", "0.2.0", package)
        assert swapped in steps and "commit" in steps[:steps.index(swapped)], steps
        assert _installed_version(module_dir / "celerp_l10n_zzph") == "0.2.0"
        assert importer.candidates() == {}


async def test_release_check_runs_fixtures_in_a_process(client, session, zz_modules, data_dir):
    """The update's fiscal check runs the release's fixture modules as a separate process. With
    no approved taxpayer it answers nothing; with one, unchanged fixtures pass, and a process that
    fails or does not end in time holds the update as could not compare."""
    import os
    from pathlib import Path

    from celerp.compliance import gate

    env = {**os.environ, "MODULE_DIR": str(Path(__file__).parent / "fixtures" / "l10n" / "modules")}
    assert await gate.check_release(session, env, 120) is None
    with pytest.raises(RuntimeError, match="the fiscal check stopped with code 1"):
        gate.run_fixtures(None, {**env, "PYTHONHOME": str(data_dir)})  # the interpreter cannot start

    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    passed = await gate.check_release(session, env, 120)
    assert passed["held"] is False and passed["differences"] == []
    stopped = await gate.check_release(session, env, 0.001)
    assert stopped["held"] is True and stopped["differences"] == [gate.COULD_NOT_COMPARE]


def test_update_fiscal_gate_checks_on_this_database_with_the_release_environment(monkeypatch, cfg_dir):
    """The update's fiscal gate opens a session on the configured database and hands the check
    the environment of the staged release and the gate's time limit, returning its answer."""
    import os
    from urllib.parse import urlsplit

    from sqlalchemy import text

    from celerp import runtime
    from celerp.compliance import gate

    async def check(session, env, timeout):
        name = (await session.execute(text("SELECT current_database()"))).scalar()
        return {"database": name, "release": env["RELEASE"], "timeout": timeout}

    monkeypatch.setattr(gate, "check_release", check)
    url = os.environ["DATABASE_URL"]
    steps = update.SupervisorSteps(
        {"server": {"api_port": 1, "ui_port": 2}, "database": {"url": url}, "backup": {}},
        lambda root: {"RELEASE": str(root)}, spawn_api=None, spawn_ui=None, wait_ready=None)
    assert steps.fiscal_gate("1.1.0") == {
        "database": urlsplit(url).path.lstrip("/"),
        "release": str(runtime.release_dir("1.1.0")),
        "timeout": update.GATE_TIMEOUT_SECONDS,
    }


def test_fiscal_check_process_answers_per_module_folder(tmp_path):
    """The fiscal check process leaves out a module with no fixtures, and answers an error for
    fixtures that are not in the contract's shape and for a fixtures handler that raises."""
    from celerp.compliance import gate

    bodies = {"zzplain": ("{}", ""),
              "zzshape": (None, "def fixtures():\n    return 42\n"),
              "zzraise": (None, "def fixtures():\n    raise ValueError('no fixtures today')\n")}
    folders = []
    for name, (slots, code) in bodies.items():
        slots = slots or '{"tax_compliance": [{"kind": "fiscal_fixtures", "key": "zz", "handler": "%s:fixtures"}]}' % name
        folder = tmp_path / name
        folder.mkdir()
        (folder / "__init__.py").write_text(
            f'PLUGIN_MANIFEST = {{"name": "{name}", "version": "0.3.0", "slots": {slots}}}\n{code}')
        folders.append(folder)
    assert gate.run_fixtures(folders) == {
        "zzshape": {"version": "0.3.0", "error": "the fixtures are not in the contract's shape"},
        "zzraise": {"version": "0.3.0", "error": "ValueError"},
    }


async def test_install_checks_candidate_against_approvals(client, session, monkeypatch, module_dir, data_dir):
    """Each install route (an uploaded package, a downloaded marketplace package, a folder on
    this computer) stores a newer version of an approved taxpayer's module as a candidate and
    keeps one evidence record for that version; checking the same version again adds none; a
    check that cannot run is kept as could not compare."""
    from sqlalchemy import update as update_

    from celerp.compliance import gate, records
    from celerp.models.company import User
    from celerp.compliance import gate
    from celerp.modules import importer, marketplace_stage

    module = "celerp_l10n_zzph"
    shutil.copytree(MODULES / module, module_dir / module, ignore=shutil.ignore_patterns("__pycache__"))
    for _ in admit(monkeypatch, module):
        auth = await zz_company(client, session, "zzPH")
        await governed(client, auth, "zzPH")
        monkeypatch.setattr(importer, "_validate_name", lambda name, official=False: None)
        (company_id,) = await records.approvals(session, module)
        # The installs are installation-wide: the company's admin is the installation owner here.
        await session.execute(update_(User).where(User.id == auth["user_id"]).values(is_install_owner=True))
        await session.commit()

        async def evidence() -> list:
            return [(r.module_version, json.loads(r.body)["differences"])
                    for r in await records.rows(session, company_id, module) if r.kind == "evidence"]

        r = await client.post("/companies/me/modules/import", headers=auth["headers"],
                              files={"file": ("module.zip", module_zip(version="0.2.0", name=module))})
        assert r.status_code == 200, r.text
        assert r.json()["activated"] is False and r.json()["version"] == "0.2.0"
        assert await evidence() == [("0.2.0", [])]
        assert (await gate.candidate_evidence(session, module))[0] == "0.2.0"
        assert await evidence() == [("0.2.0", [])]

        package = module_zip(version="0.2.1", name=module)
        ref = marketplace_stage.write_stage(package, slug=module, version="0.2.1", is_official=True,
                                            is_paid=False, sha256=hashlib.sha256(package).hexdigest())
        r = await client.post("/companies/me/modules/marketplace-install", headers=auth["headers"],
                              json={"ref": ref})
        assert r.status_code == 200, r.text
        assert r.json()["activated"] is False
        assert ("0.2.1", []) in await evidence()

        src = data_dir / "src-0.2.2"
        zipfile.ZipFile(io.BytesIO(module_zip(version="0.2.2", name=module))).extractall(src)
        r = await client.post("/companies/me/modules/import-path", headers=auth["headers"],
                              json={"path": str(src / module)})
        assert r.status_code == 200, r.text
        assert r.json()["activated"] is False
        assert ("0.2.2", []) in await evidence()

        def stopped(*args, **kwargs):
            raise RuntimeError("the fiscal check stopped")

        monkeypatch.setattr(gate, "run_fixtures", stopped)
        r = await client.post("/companies/me/modules/import", headers=auth["headers"],
                              files={"file": ("module.zip", module_zip(version="0.2.3", name=module))})
        assert r.status_code == 200, r.text
        assert ("0.2.3", [gate.COULD_NOT_COMPARE]) in await evidence()


def test_candidate_activates_only_as_the_version_authorized(module_dir, data_dir):
    """A candidate replaced by a newer version after a version was authorized is not swapped in
    by that authorization: the running copy and the newer candidate both stay as they are."""
    from celerp.modules import importer

    for root, version in ((module_dir, "0.1.0"), (importer.candidates_dir(), "0.3.0")):
        (root / "zzmod").mkdir(parents=True)
        (root / "zzmod" / "__init__.py").write_text(f'PLUGIN_MANIFEST = {{"name": "zzmod", "version": "{version}"}}\n')
    assert importer.candidates() == {"zzmod": "0.3.0"}
    package = importer.candidate_digest("zzmod")
    assert importer.activate_candidate("zzmod", "0.2.0", package) is False
    assert _installed_version(module_dir / "zzmod") == "0.1.0" and importer.candidates() == {"zzmod": "0.3.0"}
    assert importer.activate_candidate("zzmod", "0.3.0", package) is True
    assert _installed_version(module_dir / "zzmod") == "0.3.0" and importer.candidates() == {}


def test_candidate_swap_refusals(module_dir, data_dir, monkeypatch):
    """A stored folder with no readable version lists as an empty version; activating a module
    with no candidate is refused as not installed; an installed copy that cannot move aside is
    refused naming it and the candidate stays stored; a candidate that cannot move in is refused
    naming it and the installed copy is put back."""
    import os

    from celerp.modules import importer

    hand = importer.candidates_dir() / "zzhand"
    hand.mkdir(parents=True)
    assert importer.candidates() == {"zzhand": ""}
    shutil.rmtree(hand)

    (module_dir / "zzmod").mkdir()
    (module_dir / "zzmod" / "__init__.py").write_text("")
    with pytest.raises(importer.ModuleImportError) as refused:
        importer._activate("zzmod")
    assert refused.value.args[0] == importer.t("module_import.not_installed", name="zzmod")

    (importer.candidates_dir() / "zzmod").mkdir()
    real = os.replace

    def stuck(src, dst):
        if str(src) == str(module_dir / "zzmod"):
            raise OSError("busy")
        real(src, dst)

    monkeypatch.setattr(importer.os, "replace", stuck)
    with pytest.raises(importer.ModuleImportError) as refused:
        importer._activate("zzmod")
    assert f"{module_dir / 'zzmod'}: busy" in refused.value.args[0]
    assert (importer.candidates_dir() / "zzmod").is_dir() and (module_dir / "zzmod" / "__init__.py").exists()

    candidate = importer.candidates_dir() / "zzmod"

    def stuck_candidate(src, dst):
        if str(src) == str(candidate):
            raise OSError("busy")
        real(src, dst)

    monkeypatch.setattr(importer.os, "replace", stuck_candidate)
    with pytest.raises(importer.ModuleImportError) as refused:
        importer._activate("zzmod")
    assert f"{candidate}: busy" in refused.value.args[0]
    assert (module_dir / "zzmod" / "__init__.py").exists() and not (module_dir / ".zzmod.previous").exists()


async def test_a_changed_core_tax_calculation_is_held_by_the_fiscal_check(client, session, zz_modules, data_dir,
                                                                          monkeypatch):
    """The fiscal check compares what this release's own tax calculation produces with what the
    authority expects. A release whose tax rounding changed (down, where it was half up) differs
    on every fixture document whose tax the rounding moves and on none it does not: governed
    issue is refused at start and the update check holds for the approved taxpayer."""
    from decimal import ROUND_DOWN, Decimal

    import celerp_docs.taxes as taxes
    from celerp.compliance import gate
    from celerp.services.money import currency_dp, to_decimal

    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    assert gate.startup_check() == []
    passed = await gate.evaluate(session, gate.running_fixtures())
    assert passed["held"] is False and passed["differences"] == []

    monkeypatch.setattr(taxes, "round_money", lambda v, currency: to_decimal(v).quantize(
        Decimal(10) ** -currency_dp(currency), rounding=ROUND_DOWN))
    changed = gate.startup_check()
    assert changed == [f"celerp_l10n_zzph: {name}" for name in ("book", "invoice", "journal")]
    held = await gate.evaluate(session, gate.running_fixtures())
    assert held["held"] is True and held["differences"] == ["book", "invoice", "journal"]

    monkeypatch.setattr(gate, "STARTUP", changed)
    doc_id = await doc(client, auth, "invoice", [line(100.0)])
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"], json={})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["params"]["reason"] == "startup_check"

    # A record with no document gives the release nothing to compute, so it compares with nothing.
    written_out = {"name": "invoice", "record": {"total": "1121.11"}, "expected_digest": "0" * 64}
    assert gate.compare([written_out]) == [gate.COULD_NOT_COMPARE]
    # Nor does a document the document rule cannot compute (it has no lines).
    no_lines = {"name": "invoice", "record": {"document": {"currency": "PHP"}}, "expected_digest": "0" * 64}
    assert gate.compare([no_lines]) == [gate.COULD_NOT_COMPARE]


async def test_startup_fixture_mismatch_blocks_governed_issue(client, session, zz_modules, data_dir, monkeypatch):
    """[S1] [X11] A changed fixture digest at start refuses governed issue with S1's next step;
    ungoverned issue continues. A fixtures handler that raises is listed as could not compare."""
    from celerp.compliance import gate

    import celerp_l10n_zzph.compliance as zzph

    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    plain = await zz_company(client, session, "zzPH")
    monkeypatch.setattr(zzph, "DIGEST_SALT", None)
    assert f"celerp_l10n_zzph: {gate.COULD_NOT_COMPARE}" in gate.startup_check()
    monkeypatch.setattr(zzph, "DIGEST_SALT", "changed at start")
    monkeypatch.setattr(gate, "STARTUP", gate.startup_check())
    assert gate.STARTUP

    doc_id = await doc(client, auth, "invoice", [line(100.0)])
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"], json={})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["params"]["reason"] == "startup_check" and "/settings/tax-compliance" in detail["params"]["next_step"]
    s1 = await ui(auth, "GET", "/settings/tax-compliance")
    assert detail["params"]["next_step"] in s1.text or "fiscal check" in s1.text.lower()

    other = await doc(client, plain, "invoice", [line(100.0)])
    assert (await finalized(client, plain, other))["status"] == "final"



# -- One package, one approval --------------------------------------------------------------------

ZZPH = "celerp_l10n_zzph"
SUBMISSIONS = ("cas_notification", "pti_amendment", "eis_retesting")


def _rebuilt(package: bytes) -> bytes:
    """``package`` with one more source file: other contents under the same version."""
    buf = io.BytesIO(package)
    with zipfile.ZipFile(buf, "a") as zf:
        zf.writestr(f"{ZZPH}/rebuilt.py", "# another build of the same version\n")
    return buf.getvalue()


def _waits(client, session, monkeypatch, module_dir, handlers=None):
    """Runs the caller's block once with zzPH 0.1.0 installed and admitted (with ``handlers``
    swapped as ``admit`` does); ``taxpayer()`` in it answers a new company whose approved
    baseline names that module."""
    from celerp.modules import importer

    shutil.copytree(MODULES / ZZPH, module_dir / ZZPH, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(importer, "_validate_name", lambda name, official=False: None)

    async def taxpayer() -> dict:
        auth = await zz_company(client, session, "zzPH")
        await governed(client, auth, "zzPH")
        return auth

    for _ in admit(monkeypatch, ZZPH, handlers=handlers, root=module_dir):
        yield taxpayer


async def _package(client, auth) -> str | None:
    """The content digest of the package waiting, as the approval page reads it."""
    return ok(await client.get("/compliance/approval", headers=auth["headers"])).get("candidate_digest")


async def _cleared(client, auth, package: str | None, version: str = "0.2.0") -> None:
    """Classify the package waiting and resolve its submissions for the taxpayer."""
    ok(await record(client, auth, "classification", module_version=version, module_digest=package,
                    body={"classification": "non_material"}))
    for key in SUBMISSIONS:
        ok(await record(client, auth, "submission", module_version=version, module_digest=package,
                        body={"key": key, "state": "not_required"}))


async def _authorize(client, auth, package: str | None, version: str = "0.2.0"):
    return await record(client, auth, "authorization", module_version=version, module_digest=package,
                        reference="AUTH-1")


async def test_an_approval_holds_only_for_the_package_it_was_given_to(client, session, monkeypatch, module_dir,
                                                                       data_dir):
    """[V7] Evidence, classification, authorization and activation name the content of the
    package, not its version alone. One taxpayer approves package P of 0.2.0; another package
    of 0.2.0 then replaces it. The second taxpayer's approval of the new package does not
    activate it, because the first approved other contents; a record naming the package that
    was replaced, or none, is refused; the new package has its own evidence; an activation by
    the replaced package's identity swaps nothing in. Once the first taxpayer approves the new
    package too, that package, and no other, runs."""
    from celerp.compliance import records
    from celerp.modules import importer
    from celerp.modules.importer import install_from_zip
    from celerp.modules.loader import module_content_digest

    first_package = module_zip(version="0.2.0", name=ZZPH)
    for taxpayer in _waits(client, session, monkeypatch, module_dir):
        a, b = await taxpayer(), await taxpayer()
        assert install_from_zip(first_package)["activated"] is False
        p = await _package(client, a)
        await _cleared(client, a, p)
        ok(await _authorize(client, a, p))
        assert importer.candidates() == {ZZPH: "0.2.0"} and _installed_version(module_dir / ZZPH) == "0.1.0"

        assert install_from_zip(_rebuilt(first_package))["activated"] is False
        other = await _package(client, b)
        await _cleared(client, b, other)
        ok(await _authorize(client, b, other))
        # The first taxpayer approved other contents, so the package waits for its approval.
        assert _installed_version(module_dir / ZZPH) == "0.1.0" and importer.candidates() == {ZZPH: "0.2.0"}
        assert p and other and p != other == module_content_digest(importer.candidates_dir() / ZZPH)
        name = ok(await client.get("/companies/me", headers=a["headers"]))["name"]
        assert await records.waiting(session, ZZPH, "0.2.0", other) == [name]
        assert importer.activate_candidate(ZZPH, "0.2.0", p) is False
        assert _installed_version(module_dir / ZZPH) == "0.1.0"

        # A record names the package on the page it was sent from.
        for stale in (p, None):
            refused = await _authorize(client, a, stale)
            assert refused.status_code == 422 and refused.json()["detail"]["params"]["field"] == "module_digest"
        # The first taxpayer's classification was of the replaced package.
        early = await _authorize(client, a, other)
        assert early.status_code == 422 and early.json()["detail"]["params"]["field"] == "classification"

        await _cleared(client, a, other)
        ok(await _authorize(client, a, other))
        assert importer.candidates() == {} and module_content_digest(module_dir / ZZPH) == other
        # Each package has its own evidence, and every record of a package names it.
        named = [(r.kind, json.loads(r.body).get("module_digest"))
                 for r in await records.rows(session, a["company_id"], ZZPH) if r.module_version == "0.2.0"]
        assert {d for k, d in named if k == "evidence"} == {p, other}
        assert all(d in (p, other) for _, d in named), named


def _zipped(root) -> bytes:
    """The installed package at ``root`` as a zip, file for file."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, f"{ZZPH}/{path.relative_to(root)}")
    return buf.getvalue()


@pytest.mark.parametrize("swap", ["other_content", "changed_in_place", "identical"])
async def test_issue_refuses_a_package_other_than_the_approved_content(client, session, monkeypatch, module_dir,
                                                                       data_dir, swap):
    """An approval and its authorization cover the package's content, not its version text. After
    the approved module is deleted and another package of the same version imported, or its files
    are changed in place, governed issue is refused with the way out (record a new approval) and
    the checklist reads the approval as not ready; the same contents imported again still issue."""
    from celerp.compliance import checklist, records
    from celerp.modules.importer import install_from_zip, remove_module_dir
    from celerp.modules.loader import module_content_digest, read_manifest

    for taxpayer in _waits(client, session, monkeypatch, module_dir):
        a = await taxpayer()
        version = str(read_manifest(module_dir / ZZPH)["version"])
        approved = module_content_digest(module_dir / ZZPH)
        if swap == "changed_in_place":
            with open(module_dir / ZZPH / "__init__.py", "a") as f:
                f.write("\n# changed in place\n")
        else:
            package = _zipped(module_dir / ZZPH)
            remove_module_dir(ZZPH)
            install_from_zip(_rebuilt(package) if swap == "other_content" else package)
        assert (module_content_digest(module_dir / ZZPH) == approved) is (swap == "identical")
        await records.refresh_pins(session)
        doc_id = await doc(client, a, "invoice", [line(100.0)])
        r = await client.post(f"/docs/{doc_id}/finalize", headers=a["headers"], json={})
        ready = (await checklist._approval(session, a["company_id"], ZZPH, version))["ready"]
        if swap == "identical":
            assert r.status_code == 200 and r.json().get("issuing"), r.text
            assert ready is True
        else:
            assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_approved_package", r.text
            assert ready is False


def _swapped(monkeypatch, module_dir, swap: str) -> None:
    """Replace the running zzPH package as ``swap`` names: ``identical`` (the same files
    imported again), ``other_content`` (another package of the same version), ``changed_in_place``
    (a file edited where it runs) or ``later_uncleared`` (version 0.2.0 running with no
    clearance for the taxpayer)."""
    from celerp.modules import loader
    from celerp.modules.importer import install_from_zip, remove_module_dir

    root = module_dir / ZZPH
    if swap == "changed_in_place":
        with open(root / "__init__.py", "a") as f:
            f.write("\n# changed in place\n")
    elif swap == "later_uncleared":
        init = root / "__init__.py"
        init.write_text(init.read_text().replace('"version": "0.1.0"', '"version": "0.2.0"', 1))
        monkeypatch.setattr(loader, "_loaded", [{**m, "version": "0.2.0"} if m.get("name") == ZZPH else m
                                                for m in loader._loaded])
    else:
        package = _zipped(root)
        remove_module_dir(ZZPH)
        install_from_zip(_rebuilt(package) if swap == "other_content" else package)


@pytest.mark.parametrize("swap", ["other_content", "changed_in_place", "later_uncleared", "identical"])
@pytest.mark.parametrize("door", ["file", "amend", "void", "cancel", "delivery"])
async def test_authority_doors_refuse_a_package_issue_refuses(client, session, monkeypatch, module_dir, data_dir,
                                                              door, swap):
    """Filing or amending a return, and voiding, cancelling or delivering (through the
    e-invoice network) an issued document, open an operation for the authority under the running package as issue does: after the approved
    package is replaced (other contents, files changed in place, a later version not cleared)
    each is refused with the key and way out issue is refused with, before any operation is
    opened, and a return's readiness reads the same refusal; the identical package goes
    through."""
    from celerp.compliance import operations, records
    from test_l10n_c_issuance import _run
    from test_l10n_tax_returns import _path, period

    handlers = {("authority_transport", "invoice"): "test_l10n_c_issuance:NoCancel",
                ("authority_transport", "void"): "test_l10n_c_issuance:NoCancel"} if door == "void" else None
    for taxpayer in _waits(client, session, monkeypatch, module_dir, handlers):
        a = await taxpayer()
        per = period("zzPH")
        if door in ("void", "cancel", "delivery"):
            subject = await doc(client, a, "invoice", [line(100.0)])
            ok(await post(client, a, f"/docs/{subject}/finalize"))
            await _run()
            document = subject
        else:
            document = f"tax_return:2550Q:{per}"
            if door == "amend":
                prepared = ok(await post(client, a, _path("2550Q", per, "prepare")))
                ok(await post(client, a, _path("2550Q", per, "file"), {"idempotency_key": "f-" + door,
                                                                        "digest": prepared["digest"]}))
        _swapped(monkeypatch, module_dir, swap)
        await records.refresh_pins(session)

        draft = await doc(client, a, "invoice", [line(100.0)])
        issue = await post(client, a, f"/docs/{draft}/finalize")
        session.expire_all()
        opened = await operations.for_document(session, a["company_id"], document)
        if door in ("void", "cancel"):
            r = await post(client, a, f"/docs/{document}/void", {"reason": "Wrong buyer", "idempotency_key": "v-1"})
        elif door == "delivery":
            r = await post(client, a, f"/docs/{document}/send", {"sent_via": "einvoice", "idempotency_key": "s-1"})
        else:
            prepared = ok(await post(client, a, _path("2550Q", per, "prepare")))
            r = await post(client, a, _path("2550Q", per, door), {"idempotency_key": "d-" + door, "reason": "Box",
                                                                  "digest": prepared["digest"]})
            assert prepared["amendable" if door == "amend" else "fileable"] is (r.status_code == 200), r.text
        if swap == "identical":
            assert issue.status_code == 200 and r.status_code == 200, (issue.text, r.text)
            continue
        assert issue.status_code == 409, issue.text
        assert r.status_code == 409, r.text
        refused, expected = r.json()["detail"], issue.json()["detail"]
        assert refused["message_key"] == expected["message_key"] and refused.get("fix") == expected.get("fix"), refused
        session.expire_all()
        assert await operations.for_document(session, a["company_id"], document) == opened


async def test_an_opened_issue_waits_unsent_until_its_package_is_approved_again(client, session, monkeypatch,
                                                                                module_dir, data_dir):
    """An issue opened under the approved package is not sent while the running package is
    another one (its files changed in place): it waits, unsent and not abandoned, and is sent
    once a new approval and authorization of the running package are recorded."""
    from celerp.compliance import records
    from test_l10n_c_issuance import _op_state, _run

    for taxpayer in _waits(client, session, monkeypatch, module_dir):
        a = await taxpayer()
        draft = await doc(client, a, "invoice", [line(100.0)])
        operation = ok(await post(client, a, f"/docs/{draft}/finalize"))["issuing"]
        _swapped(monkeypatch, module_dir, "changed_in_place")
        await records.refresh_pins(session)
        assert await _run() == 0 and await _op_state(session, operation) == "pending"

        ok(await record(client, a, "approval", reference="AUTH-REF-2"))
        ok(await record(client, a, "authorization", reference="AUTH-REF-2", module_version="0.1.0"))
        assert await _run() == 1 and await _op_state(session, operation) == "accepted"


async def test_a_failed_activation_keeps_the_running_module_and_is_tried_again(client, session, monkeypatch,
                                                                                module_dir, data_dir):
    """The record completing the approval is kept when the package cannot be swapped in: the
    answer says why, the module that ran keeps running with the package still waiting, and
    recording the authorization again swaps it in."""
    from celerp.modules import importer
    from celerp.modules.importer import install_from_zip

    for taxpayer in _waits(client, session, monkeypatch, module_dir):
        auth = await taxpayer()
        assert install_from_zip(module_zip(version="0.2.0", name=ZZPH))["activated"] is False
        package = await _package(client, auth)
        await _cleared(client, auth, package)
        real = importer.os.replace

        def stuck(src, dst):
            if str(src) == str(importer.candidates_dir() / ZZPH):
                raise OSError("busy")
            return real(src, dst)

        with monkeypatch.context() as m:
            m.setattr(importer.os, "replace", stuck)
            failed = await _authorize(client, auth, package)
        assert failed.status_code == 503 and "busy" in json.dumps(failed.json()), failed.text
        assert _installed_version(module_dir / ZZPH) == "0.1.0" and not (module_dir / f".{ZZPH}.previous").exists()
        assert importer.candidates() == {ZZPH: "0.2.0"}
        kept = ok(await client.get("/compliance/records", headers=auth["headers"]))
        assert [r["module_version"] for r in kept if r["kind"] == "authorization"][0] == "0.2.0"
        ok(await _authorize(client, auth, package))
        assert _installed_version(module_dir / ZZPH) == "0.2.0" and importer.candidates() == {}


async def test_two_taxpayers_authorizing_at_once_activate_the_package_pg(real_client, real_engine, monkeypatch,
                                                                         module_dir, data_dir):
    """Two taxpayers record the last authorizations of one package at the same moment, each
    request on its own connection and neither seeing the other's until both are committed:
    the package is swapped in, once."""
    import asyncio

    from celerp.compliance import records
    from celerp.modules import importer
    from celerp.modules.importer import install_from_zip

    async with maker(real_engine)() as s:
        for taxpayer in _waits(real_client, s, monkeypatch, module_dir):
            a, b = await taxpayer(), await taxpayer()
            assert install_from_zip(module_zip(version="0.2.0", name=ZZPH))["activated"] is False
            package = await _package(real_client, a)
            await _cleared(real_client, a, package)
            await _cleared(real_client, b, package)
            both, submit, swaps, activate = asyncio.Barrier(2), records.submit, [], importer.activate_candidate

            async def together(*args):
                stored = await submit(*args)
                await asyncio.wait_for(both.wait(), 30)
                return stored

            def swapped(*args):
                swaps.append(activate(*args))
                return swaps[-1]

            monkeypatch.setattr(records, "submit", together)
            monkeypatch.setattr(importer, "activate_candidate", swapped)
            for answer in await asyncio.gather(_authorize(real_client, a, package),
                                               _authorize(real_client, b, package)):
                ok(answer)
            assert _installed_version(module_dir / ZZPH) == "0.2.0" and importer.candidates() == {}
            assert swaps.count(True) == 1

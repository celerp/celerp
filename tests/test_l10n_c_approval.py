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
from tax_money_support import doc, finalized, line, ok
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
        evidence = gate.candidate_evidence

        with monkeypatch.context() as m:
            async def replaced(*args):
                await evidence(*args)
                m.setattr(importer, "candidates", lambda: {"celerp_l10n_zzph": "0.3.0"})

            m.setattr(gate, "candidate_evidence", replaced)
            moved = await record(client, auth, "classification", module_version="0.2.0",
                                 body={"classification": "non_material"})
        assert moved.status_code == 422 and moved.json()["detail"]["params"]["field"] == "module_version", moved.text
        early = await record(client, auth, "authorization", module_version="0.2.0", reference="AUTH-7")
        assert early.status_code == 422 and early.json()["detail"]["params"]["field"] == "classification"
        ok(await record(client, auth, "classification", module_version="0.2.0",
                        body={"classification": "non_material"}))
        for kind in ("cas_notification", "pti_amendment", "eis_retesting"):
            ok(await record(client, auth, "submission", module_version="0.2.0",
                            body={"key": kind, "state": "not_required"}))
        # A submission whose newest state is required again holds the authorized version back.
        ok(await record(client, auth, "submission", module_version="0.2.0",
                        body={"key": "cas_notification", "state": "required"}))
        ok(await record(client, auth, "authorization", module_version="0.2.0", reference="AUTH-7"))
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
        ok(await record(client, auth, "submission", module_version="0.2.0",
                        body={"key": "cas_notification", "state": "approved"}))
        swapped = ("activate", "celerp_l10n_zzph", "0.2.0")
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
        folder = importer.candidates_dir() / module
        await gate.candidate_evidence(session, module, folder, "0.2.0")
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
        await gate.candidate_evidence(session, module, folder, "0.2.3")
        assert ("0.2.3", [gate.COULD_NOT_COMPARE]) in await evidence()


def test_candidate_activates_only_as_the_version_authorized(module_dir, data_dir):
    """A candidate replaced by a newer version after a version was authorized is not swapped in
    by that authorization: the running copy and the newer candidate both stay as they are."""
    from celerp.modules import importer

    for root, version in ((module_dir, "0.1.0"), (importer.candidates_dir(), "0.3.0")):
        (root / "zzmod").mkdir(parents=True)
        (root / "zzmod" / "__init__.py").write_text(f'PLUGIN_MANIFEST = {{"name": "zzmod", "version": "{version}"}}\n')
    assert importer.candidates() == {"zzmod": "0.3.0"}
    assert importer.activate_candidate("zzmod", "0.2.0") is False
    assert _installed_version(module_dir / "zzmod") == "0.1.0" and importer.candidates() == {"zzmod": "0.3.0"}
    assert importer.activate_candidate("zzmod", "0.3.0") is True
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


def test_update_card_text_for_a_held_update():
    """[S8] The update card's failure text, run in the browser with the shell's English strings,
    names the version, the reason, the held taxpayers, the differences and the next step."""
    sync_api = pytest.importorskip("playwright.sync_api")
    from ui.components.shell import _NOTIFICATION_JS, _shell_js_i18n

    start = _NOTIFICATION_JS.index("function resultText(r) {")
    depth, end = 0, start
    for end in range(_NOTIFICATION_JS.index("{", start), len(_NOTIFICATION_JS)):
        depth += {"{": 1, "}": -1}.get(_NOTIFICATION_JS[end], 0)
        if depth == 0:
            break
    i18n = _shell_js_i18n("en")
    held = {"ok": False, "outcome": "failed", "to": "9.8.7", "reason": "fiscal_held", "detail": "",
            "taxpayers": ["Taxpayer One"], "differences": ["invoice", "return"]}
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            text = browser.new_page().evaluate(
                "([src, i18n, r]) => { window.__shellI18n = i18n; return new Function('i18n', 'r', src"
                " + '; return resultText(r);')(i18n, r); }",
                [_NOTIFICATION_JS[start:end + 1], i18n, held])
        finally:
            browser.close()
    assert text.startswith(i18n["updateResultFailed"].split("{")[0]), text
    for part in ("9.8.7", i18n["updateReasons"]["fiscal_held"], "Taxpayer One", "invoice, return",
                 i18n["updateHeldNext"]):
        assert part in text, (part, text)

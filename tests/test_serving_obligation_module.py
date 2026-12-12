"""serving() answers a company with the module its obligation names when several modules it
uses fill the same (kind, key), with the only one when a single module does, and with none
when several do and the obligation names none of them."""
from celerp.compliance import entries


def test_serving_prefers_the_obligation_module_among_several(monkeypatch):
    filled = {"mod_a": object(), "mod_b": object()}
    monkeypatch.setattr(entries.SLOT, "registered", lambda kind, key: filled)
    settings = {"tax_compliance": {"obligation": {"module": "mod_b", "from": "2026-01-01", "to": None}}}
    assert entries.serving("fiscal_fixtures", "zz", settings) == "mod_b"
    assert entries.serving("fiscal_fixtures", "zz", {}) is None  # several, none named: no pick
    del filled["mod_b"]
    assert entries.serving("fiscal_fixtures", "zz", {}) == "mod_a"  # the only one that fills it

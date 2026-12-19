"""Every app call that puts an id read from a page or a form into an API path sends it as one
path segment: slashes, query marks and lone dots escaped, so no id reaches another record."""
import ast
import inspect

import httpx
import pytest

import ui.api_client as api

WRAPPERS = sorted(name for name, fn in vars(api).items()
                  if inspect.iscoroutinefunction(fn) and fn.__module__ == api.__name__
                  and "_segment(" in inspect.getsource(fn))


def test_every_id_path_wrapper_is_covered():
    assert len(WRAPPERS) >= 20 and {"get_item", "update_fund", "help_image", "compliance_outcome",
                                    "download_doc_einvoice"} <= set(WRAPPERS)


# The route families of the tax and compliance pages, and the e-invoice download beside them:
# every variable in their paths goes through _segment, so each is walked above.
PREFIXES = ("/compliance/", "/tax-returns/", "/settings/taxes/")
FUNCTIONS = {"download_doc_einvoice", "_tax_return_path"}


def test_every_tax_and_compliance_path_variable_is_one_escaped_segment():
    raw, seen = [], set()
    for fn in ast.walk(ast.parse(inspect.getsource(api))):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            head = node.values[0] if isinstance(node, ast.JoinedStr) and node.values else None
            text = head.value if isinstance(head, ast.Constant) and isinstance(head.value, str) else ""
            if text.startswith("/") and (text.startswith(PREFIXES) or fn.name in FUNCTIONS):
                seen.add(fn.name)
                if any(isinstance(v, ast.FormattedValue) and not ast.unparse(v.value).startswith("_segment(")
                       for v in node.values):
                    raw.append((fn.name, ast.unparse(node)))
    assert {"compliance_outcome", "download_doc_einvoice", "_tax_return_path"} <= seen
    assert raw == []
    assert api._tax_return_path("vat", "2026-Q1", "..") == "/tax-returns/vat/2026-Q1/%2E%2E"


def _args(fn, hostile: str) -> list:
    out = []
    for p in list(inspect.signature(fn).parameters.values())[1:]:
        ann = str(p.annotation)
        out.append({} if "dict" in ann else True if ann in ("bool", "<class 'bool'>") else None if "None" in ann else hostile)
    return out


@pytest.mark.parametrize("hostile, segment", [("..", "%2E%2E"), (".", "%2E"), ("../companies/me", "..%2Fcompanies%2Fme"),
                                              ("a?b#c", "a%3Fb%23c")])
@pytest.mark.parametrize("name", WRAPPERS)
async def test_id_is_sent_as_one_path_segment(name, hostile, segment, monkeypatch):
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(api, "_get_transport", lambda: httpx.MockTransport(answer))
    monkeypatch.setattr(api, "_get_bulk_transport", lambda: httpx.MockTransport(answer))
    fn = getattr(api, name)
    await fn("token", *_args(fn, hostile))
    assert len(seen) == 1, name
    parts = seen[0].url.raw_path.decode().split("?")[0].split("/")
    assert segment in parts and not {".", ".."} & set(parts), (name, parts)

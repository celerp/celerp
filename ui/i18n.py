# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from pathlib import Path
from functools import lru_cache

from celerp.services.pricing import PRICE_LISTS_FALLBACK, price_key

_log = logging.getLogger(__name__)

_LOCALES_DIR = Path(__file__).parent / "locales"
_DEBUG = os.getenv("CELERP_DEBUG_I18N") == "1"

# Language codes with a central catalog file on disk, frozen once at import
# (no per-request glob). Module-contributed languages are held in _registry.
_DISK_LANGS = frozenset(p.stem for p in _LOCALES_DIR.glob("*.json"))

# Module-contributed catalogs, keyed by language code:
#   {lang: {"catalog": {key: value}, "rtl": bool}}
# Modules push into this via register_catalog(); central files still win for an
# existing language, so a module can only ADD keys or a new language.
_registry: dict[str, dict] = {}

# Context variable holds the active language for the current request
_current_lang: ContextVar[str] = ContextVar("celerp_lang", default="en")
# The signed-in reader's role (their session cookie's claim), or None when the request has no
# signed-in reader (the API answering a client): which way out of a refusal they may take.
_reader_role: ContextVar[str | None] = ContextVar("celerp_reader_role", default=None)

# RTL languages (central set; a module may additionally declare its own RTL)
RTL_LANGS = frozenset({"ar", "he", "fa", "ur"})


def _load(lang: str) -> dict:
    """Merged catalog for *lang*: module contributions overlaid by the central
    file, so the central copy wins for an existing language. A language with no
    central file (a wholly module-owned language) returns the module catalog."""
    path = _LOCALES_DIR / f"{lang}.json"
    central = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    mod = _registry.get(lang, {}).get("catalog", {})
    return {**mod, **central}


_cached_load = lru_cache(maxsize=32)(_load) if not _DEBUG else _load


def _invalidate_cache() -> None:
    """Drop the memoized catalogs. In CELERP_DEBUG_I18N mode _cached_load is the
    raw function with no cache_clear, so the call is guarded."""
    getattr(_cached_load, "cache_clear", lambda: None)()
    category_label_everywhere.cache_clear()
    _field_label_keys.cache_clear()
    getattr(try_again_pattern, "cache_clear", lambda: None)()


def register_catalog(lang: str, mapping, *, rtl: bool = False) -> None:
    """Register a module's UI catalog for *lang*.

    Validates that *mapping* is a dict of string values: a non-dict mapping is
    logged and ignored; individual non-str values are dropped and logged, so a
    bad value degrades honestly instead of failing later in t().format(). On a
    module-vs-module clash for the same language and key, the FIRST registration
    wins. The load cache is invalidated so the new catalog is visible at once.
    """
    if not isinstance(lang, str) or not lang.strip():
        _log.warning(
            "register_catalog: ignoring catalog with invalid language code %r", lang,
        )
        return
    # Language tags are case-insensitive (BCP-47); normalize to lower case so a
    # module registering "pt-BR" and a browser sending "pt-BR" resolve to the
    # same key, and the code matches the lower-case central files on disk.
    lang = lang.strip().lower()
    if not isinstance(mapping, dict):
        _log.warning(
            "register_catalog: ignoring non-dict catalog for %r (%s)",
            lang, type(mapping).__name__,
        )
        return
    clean: dict[str, str] = {}
    for key, value in mapping.items():
        if isinstance(value, str):
            clean[key] = value
        else:
            _log.warning(
                "register_catalog: dropping non-str value for key %r in %r (%s)",
                key, lang, type(value).__name__,
            )
    is_new = lang not in _registry
    entry = _registry.setdefault(lang, {"catalog": {}, "rtl": rtl is True})
    # First-registered wins for both keys and direction: existing keys overlay the
    # incoming ones, and direction is fixed by the first registration (a language's
    # reading direction is intrinsic, not something a later module may OR on).
    entry["catalog"] = {**clean, **entry["catalog"]}
    if not is_new and (rtl is True) != entry["rtl"]:
        _log.warning(
            "register_catalog: language %r already registered rtl=%s; ignoring "
            "conflicting rtl=%s (first registration wins)",
            lang, entry["rtl"], rtl is True,
        )
    _invalidate_cache()


def clear_registry() -> None:
    """Clear all module-contributed catalogs and drop the load cache. Called by
    the module loader at the start of every load_all() pass so the registry is
    rebuilt from scratch (no stale/orphaned catalogs across re-scans), and by
    tests for isolation."""
    _registry.clear()
    _invalidate_cache()


def available_langs() -> list[str]:
    """Sorted language codes available in the UI: central files plus every
    module-contributed language. The single source for language discovery."""
    return sorted(_DISK_LANGS | _registry.keys())


class Text(str):
    """What t() reads a catalog key as: the text, carrying the ``key`` and ``params`` it was
    read from. It is a str, equal, hashed and written as JSON as its text; a refusal that
    is one is answered as that key's refusal (celerp.error_body.error_response), so it
    reads in each reader's language whatever path raised it."""

    key: str
    params: dict


def t(key: str, /, lang: str | None = None, **kwargs) -> str:
    """Translate *key*. Uses context language when *lang* is not passed.

    Falls back: locale -> English -> key itself.
    Supports ``{param}`` interpolation via **kwargs.
    A key a catalog has reads as a Text carrying the key and *kwargs*.
    """
    if lang is None:
        lang = _current_lang.get()
    locale = _cached_load(lang)
    en = _cached_load("en")
    text = locale.get(key, en.get(key))
    if text is None:
        return key
    out = Text(text.format(**kwargs) if kwargs else text)
    out.key, out.params = key, kwargs
    return out


def date_text(day: date, lang: str | None = None) -> str:
    """A day as people read it in running text, in the locale's own order and month names
    ("31 Mar 2026")."""
    month = t("date.months_short", lang).split()[day.month - 1]
    return t("date.text", lang, day=day.day, month=month, year=day.year)


def _day_param(value):
    """An ISO day param as running text reads it (date_text); anything else as written,
    a value shaped like a day but not one (2026-13-40) included."""
    if not (isinstance(value, str) and _ISO_DAY.fullmatch(value)):
        return value
    try:
        return date_text(date.fromisoformat(value))
    except ValueError:
        return value


def sentence(key: str, lang: str | None = None, **params) -> str:
    """t() for a sentence that names days: each ISO day param reads as a date, as it does in
    a refusal, so every message on a page reads its days one way."""
    return t(key, lang, **{k: _day_param(v) for k, v in params.items()})


def list_text(items, lang: str | None = None, *, conjunction: str = "and") -> str:
    """Names listed in running text with the locale's own separator and *conjunction*
    (``"and"``: "A, B and C"; ``"or"``: "A, B or C"), never a hardcoded English word."""
    items = list(items)
    if len(items) < 2:
        return "".join(items)
    return t(f"list.{conjunction}", lang, items=t("list.separator", lang).join(items[:-1]), last=items[-1])


_JS_SPECIAL = re.compile(r"[.*+?^${}()|[\]\\/]")
_PARAM = re.compile(r"\{\w+\}")


def _message_literals(text: str) -> list[str]:
    """The words of *text* between its {params}, each escaped for a regular expression. A param
    at either end is left out: in a search it changes nothing. Empty when the message has no
    words of its own."""
    literals = [_JS_SPECIAL.sub(r"\\\g<0>", part) for part in _PARAM.split(text)]
    while literals and not literals[0]:
        literals.pop(0)
    while literals and not literals[-1]:
        literals.pop()
    return literals


def _try_again_pattern(lang: str) -> str:
    """A regular expression (valid in Python and JavaScript) that matches the messages which
    tell the user to select Try again, as *lang* words them. The messages are the catalog keys
    whose English says "Select Try again", so a sentence that only means "do it again" never
    matches, whatever words it uses.

    Each message is looked for from the start of the text, its words in order, each at its first
    place after the one before: if the message is there at all, it is there that way. Every step
    is a lookahead the match cannot go back into (its text captured and taken again with a
    backreference), so a long notice is read once per message, never backtracked over."""
    en = _cached_load("en")
    keys = sorted(k for k, v in en.items() if re.search(r"[Ss]elect Try again", v))
    texts = sorted({t(k, lang) for k in keys}, key=len, reverse=True)
    alternatives, group = [], 0
    for literals in filter(None, map(_message_literals, texts)):
        steps = []
        for literal in literals[:-1]:
            group += 1
            steps.append(rf"(?=([\s\S]*?{literal}))\{group}")
        steps.append(rf"(?=[\s\S]*?{literals[-1]})")
        alternatives.append("".join(steps))
    return f"^(?:{'|'.join(alternatives)})" if alternatives else ""


try_again_pattern = lru_cache(maxsize=32)(_try_again_pattern) if not _DEBUG else _try_again_pattern


# The system price lists every company starts with (they cannot be deleted) are UI
# labels and translate; any other price list name is user data. One source: the
# names come from PRICE_LISTS_FALLBACK, each keyed chip.<name>.
_SYSTEM_PRICE_LIST_KEYS: dict[str, str] = {pl["name"]: f"chip.{pl['name'].lower()}" for pl in PRICE_LISTS_FALLBACK}
# Item-schema price columns of the system lists, keyed by field key: the label the
# column carries when nobody renamed it, and the price list name it shows.
_SYSTEM_PRICE_COLUMNS: dict[str, tuple[str, str]] = {
    **{price_key(n): (n, n) for n in _SYSTEM_PRICE_LIST_KEYS},
    **{f"{price_key(n)}_total": (f"{n} (Total)", n) for n in _SYSTEM_PRICE_LIST_KEYS},
}


def price_list_label(name: str, lang: str | None = None) -> str:
    """Display name for a price list: a system list (Retail, Wholesale, Cost) in the
    user's language, any other list exactly as the user named it."""
    key = _SYSTEM_PRICE_LIST_KEYS.get(name)
    return t(key, lang) if key else name


def category_label(key: str, stored: str | None = None, lang: str | None = None) -> str:
    """Display name for an item category: a library category in the user's language
    while it keeps its library name, a renamed or company-made one exactly as named.
    The English catalog mirrors the library's display names (tests hold them in
    lockstep). Falls back to the key so a category never renders blank."""
    tkey = f"category.{key}"
    default = _cached_load("en").get(tkey)
    if default is not None and (not stored or stored == default):
        return t(tkey, lang)
    return stored or key


@lru_cache(maxsize=4096)
def category_label_everywhere(key: str, stored: str | None = None) -> frozenset[str]:
    """``category_label`` in every UI language: each name the category is shown as,
    so a file written in any language can name it (a renamed category has one)."""
    return frozenset(category_label(key, stored, lang) for lang in available_langs())


def category_labels(names: dict) -> dict:
    """``category_label`` for every library category and every category in a company's
    stored {key: name} map, so a library category with no stored name still reads in
    the user's language rather than as its key."""
    names = names or {}
    library = (k.removeprefix("category.") for k in _cached_load("en") if k.startswith("category."))
    return {k: category_label(k, names.get(k)) for k in {*library, *names}}


def item_status_label(status: str, lang: str | None = None) -> str:
    """Display name for an item status in the user's language; a status with no
    catalog entry shows as stored, so a message never names a translation key."""
    tkey = f"enum.item_status.{status}"
    return t(tkey, lang) if tkey in _cached_load("en") else status


@lru_cache(maxsize=1)
def _field_label_keys() -> dict[str, str]:
    """English text -> translation key of every item field label in the catalog: the
    built-in fields (``field.label.*``) and the category library's fields (``attr.*``),
    a built-in winning where both read the same."""
    en = _cached_load("en")
    keys = {v: k for k, v in en.items() if k.startswith("attr.")}
    keys.update({v: k for k, v in en.items() if k.startswith("field.label.")})
    return keys


def field_label_key(label: str) -> str | None:
    """The translation key of an item field label still reading as a library label, so
    a library category's field shows in the user's language; ``None`` for a label the
    user typed, which shows as typed."""
    return _field_label_keys().get(label)


def kept(text: str) -> dict:
    """A text kept to be read later by someone else: the catalog key and params t() read it
    from, and the text as written for a reader whose catalogs lack the key."""
    return {"key": getattr(text, "key", None), "params": dict(getattr(text, "params", {}) or {}), "text": str(text)}


def read_kept(value, lang: str | None = None) -> str:
    """A text ``kept`` wrote, in ``lang`` (the reader's language by default); plain text as written."""
    if not isinstance(value, dict):
        return str(value or "")
    key, text = value.get("key"), str(value.get("text") or "")
    if lang is None:
        lang = _current_lang.get()
    found = isinstance(key, str) and (_cached_load(lang).get(key) or _cached_load("en").get(key))
    if not found:
        return text
    try:
        return found.format(**(value.get("params") or {}))
    except (KeyError, IndexError, ValueError):
        return text


def t_or(key: str, fallback: str, /, lang: str | None = None, **kwargs) -> str:
    """Translate *key* (in *lang*, else the context language) when a catalog has it, else
    return *fallback* (text the server already wrote in English). A translation missing one
    of *kwargs* falls back too."""
    lang = lang or _current_lang.get()
    text = _cached_load(lang).get(key) or _cached_load("en").get(key)
    if text is None:
        return fallback
    try:
        return text.format(**kwargs) if kwargs else text
    except (KeyError, IndexError, ValueError):
        return fallback


def role_label(role: str, fallback: str) -> str:
    """Display label of a posting role (``posting.role.<role>``)."""
    return t_or(f"posting.role.{role}", fallback)


# Doc-type display labels: the raw doc_type stays canonical everywhere (persistence,
# URLs, comparisons); only the shown label is translated.
_DOC_TYPE_LABEL_KEYS = {
    "invoice": "settings.doc_type_invoice",
    "purchase_order": "settings.doc_type_purchase_order",
    "quotation": "enum.doc_type.quotation",
    "credit_note": "settings.doc_type_credit_note",
    "debit_note": "settings.doc_type_debit_note",
    "bill": "settings.doc_type_bill",
    "memo": "th.memo",
    "shipping_doc": "settings_sales.doc_type_shipping_doc",
    "transfer": "enum.list_type.transfer",
    "audit": "enum.list_type.audit",
    "writeoff": "enum.list_type.writeoff",
    "list": "enum.doc_type.list",
    "consignment_in": "settings.doc_type_consignment_in",
    "receipt": "settings.doc_type_receipt",
    "production_order": "documents.page_stock_orders",
    "subscription_invoice": "subscriptions.type_sales",
    "subscription_po": "subscriptions.type_purchasing",
}


def doc_type_label(dt: str, lang: str | None = None) -> str:
    """Human label for a doc_type, in ``lang`` (the request language when None); unknown
    types fall back to a title-cased form of the raw value."""
    key = _DOC_TYPE_LABEL_KEYS.get(dt)
    return t(key, lang=lang) if key else dt.replace("_", " ").title()


def doc_ref_label(doc: dict | None, doc_id: str | None = None) -> str:
    """What a document is called to a reader: its number, or, while it has none, its type and
    whether it is a draft ("Invoice (Draft)"); never its internal id while it exists. A document
    that cannot be found (``doc`` None) has no state to show, so it reads as its id ``doc_id``,
    or plainly as a document."""
    if doc is None:
        return str(doc_id) if doc_id else t("contacts.doc_ref_fallback")
    if number := doc.get("doc_number") or doc.get("ref_id"):
        return str(number)
    kind = doc_type_label(doc["doc_type"]) if doc.get("doc_type") else t("contacts.doc_ref_fallback")
    state = t("status.draft") if (doc.get("status") or "draft") == "draft" else t("documents.unnumbered")
    return f"{kind} ({state})"


# Why a run needs reconciling, as the server records it, in the user's language.
_RECONCILE_REASONS = {
    "books disagree": "manufacturing.reconcile_reason_books_disagree",
    "received before tracking": "manufacturing.reconcile_reason_received",
    "component without an inventory account": "manufacturing.reconcile_reason_no_account",
    "books from elsewhere": "manufacturing.reconcile_reason_elsewhere",
}


def reconcile_reason(reason: str) -> str:
    """Why a production run waits for reconciling, in the user's language."""
    key = _RECONCILE_REASONS.get(reason)
    return t(key) if key else reason


def refusal_text(detail) -> str:
    """An API refusal in the user's language, as plain sentences.

    A structured refusal carries ``message`` (English), ``message_key`` and ``params``;
    its ``message_key`` is translated with those params, and wins over an ``errors``
    list beside it (the list is the detail behind a keyed summary). A refusal of several
    kinds is followed by each refusal in its ``also`` list. A body's
    ``errors`` (a list wins over a joined English ``message`` beside it) and lists
    render every entry in turn, a body's ``detail`` renders what it holds, and plain text is shown as the
    server wrote it. Internal record ids never reach the user. Anything
    else renders as "", so callers fall back to their own plain message."""
    if isinstance(detail, str):
        return _without_ids(detail)
    if isinstance(detail, list):
        return " ".join(text for text in (refusal_text(d) for d in detail) if text)
    if not isinstance(detail, dict):
        return ""
    errors = detail.get("errors")
    if errors and ((isinstance(errors, list) and not detail.get("message_key")) or "message" not in detail):
        return refusal_text(errors)
    if "message" not in detail:
        return refusal_text(detail.get("detail"))
    message = _without_ids(str(detail.get("message") or ""))
    key = detail.get("message_key")
    if key:
        params = {name: _refusal_param(name, value) for name, value in (detail.get("params") or {}).items()}
        message = _without_ids(t_or(str(key), message, **params))
    fix = detail.get("fix")
    ask = (t("error.fix_ask_roles", place=t(fix["label_key"]),
             roles=", ".join(t(f"settings.{r}") for r in fix.get("roles") or []))
           if isinstance(fix, dict) and not may_take(fix) else "")
    return " ".join(text for text in (message, ask, refusal_text(detail.get("also") or [])) if text)


# A record id the user never sees: a bare UUID, or a prefixed id such as item:<uuid>. A UUID
# that is a segment of a path or address (attachments/<uuid>/photo.png) is part of what the
# user reads, so it stays.
_INTERNAL_ID = re.compile(
    r"(?<!/)\b(?:[a-z_]+:)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b(?!/)", re.I)


def _without_ids(text: str) -> str:
    """``text`` with internal record ids removed: ``item:<uuid> (RAW-2): reason`` reads
    ``RAW-2: reason``."""
    if not _INTERNAL_ID.search(text):
        return text
    text = _INTERNAL_ID.sub("", text)
    text = re.sub(r"^\s*\(([^()]*)\)", r"\1", text)  # "(RAW-2): x" once its id is gone
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip().lstrip(":;,").strip()


_ICON = re.compile(r"^\W+")
# The marks that end a sentence in the site languages; a list of reasons that all end with
# one reads as sentences, never as "Sold.; ...".
_SENTENCE_END = (".", "!", "?", "\u3002", "\uff01", "\uff1f", "\u1362", "\u061f")
# The full stop a language closes a sentence with; Thai closes one with the space after it.
_FULL_STOP = {"ja": "\u3002", "am": "\u1362", "th": ""}


def as_sentence(text: str, lang: str | None = None) -> str:
    """``text`` read as a whole sentence: kept as it is when it ends with a sentence mark,
    else closed by the reader's full stop, so a reason set before the next sentence never
    runs into it and never reads with two stops."""
    if not text or text.endswith(_SENTENCE_END):
        return text
    return text + _FULL_STOP.get(lang or _current_lang.get(), ".")


def _refusal_param(name: str, value):
    """A refusal param as the user reads it: a nested refusal (a sidebar item's ``nav.``
    label without its icon), or a list of them (``steps`` and ``reasons`` joined by
    semicolons unless every one is a whole sentence, ``reasons`` closed by a full stop, others
    as sentences), in the user's language; ``lines`` (names, each a string or a nested refusal)
    joined by commas; a
    ``role`` as its label and ``roles`` as their labels; ``type``/``types`` as account types;
    ``status`` as an item status, ``lot_status`` as one read mid-sentence and
    ``doc_status`` as a document status, each only when the value is an enum slug (a
    file type such as ".pdf" or a name reads as written); ``reason``
    as why a production run waits for reconciling; ``doc_type`` as its label; ``countries``
    (a list of codes) as their names; ``currencies`` (a list of codes) as one choice, each
    once; any ISO day
    as a date (date_text)."""
    from ui.components.table import display_enum

    if isinstance(value, dict) and "message" in value:
        text = refusal_text(value)
        # A sidebar item named in a sentence reads as its label, without its icon.
        return _ICON.sub("", text) if str(value.get("message_key") or "").startswith("nav.") else text
    if name == "lines" and isinstance(value, list):
        return ", ".join(refusal_text(v) if isinstance(v, dict) else str(v) for v in value)
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        texts = [refusal_text(v) for v in value]
        if name not in ("steps", "reasons") or all(t.endswith(_SENTENCE_END) for t in texts):
            return " ".join(texts)
        # Reasons that are not whole sentences read as one, closed by a full stop, so the
        # sentence after them ("And 3 more.") starts a new one; a step list sits mid-sentence.
        joined = "; ".join(texts)
        return as_sentence(joined) if name == "reasons" else joined
    if name == "role":
        return role_label(str(value), str(value).replace("_", " "))
    if name == "roles" and isinstance(value, list):
        return ", ".join(role_label(str(r), str(r).replace("_", " ")) for r in value)
    if name == "reason":
        return reconcile_reason(str(value))
    if name == "currencies" and isinstance(value, list):
        return list_text(dict.fromkeys(str(v).upper() for v in value), conjunction="or")
    if name == "countries" and isinstance(value, list):
        from celerp.tax_regimes import country_names
        return country_names(value)
    if name == "doc_type":
        return doc_type_label(str(value))
    if name == "types" and isinstance(value, list):
        return t("posting.type_or").join(_refusal_param("type", v) for v in value)
    if isinstance(value, str) and _ISO_DAY.fullmatch(value):
        return _day_param(value)
    if not (isinstance(value, str) and _ENUM_SLUG.fullmatch(value)):
        return value  # text such as a file type (".pdf") or a name reads as written
    if name == "status":
        return display_enum(value, "item_status")
    if name == "lot_status":
        # Read mid-sentence: lowercase, except in German, where the label is a noun.
        label = display_enum(value, "item_status")
        return label if current_lang() == "de" else label.lower()
    if name == "doc_status":
        return display_enum(value, "doc_status")
    if name == "type":
        return display_enum(value, "account_type")
    return value


# An enum value as stored: a lowercase slug. A param holding anything else is already text.
_ENUM_SLUG = re.compile(r"[a-z][a-z0-9_]*")
# A day as the API carries it (celerp.accounting_roles.refusal turns a date into this).
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def field_label(f: dict) -> str:
    """Display label for an item-schema field, resolved through t() at render time.

    Built-in fields carry a ``label_key`` (mirroring ``tooltip_key``); a request
    in another language renders the translated label. Stored custom fields and
    dynamic price columns have no ``label_key`` and render their raw ``label`` -
    a user-defined label is data, never translated - except the columns of the
    system price lists, which translate while they keep their default label. Falls back to the field key
    so a malformed field never renders blank."""
    key = f.get("label_key")
    if key:
        return t(key)
    label = f.get("label", f.get("key", ""))
    system = _SYSTEM_PRICE_COLUMNS.get(f.get("key", ""))
    if system and label == system[0]:
        name = price_list_label(system[1])
        return t("inventory.import_col_total", name=name) if label != system[1] else name
    return label


def tier_label(tier: str) -> str:
    """Display name for a paid-tier key. Keys are wire/Stripe identifiers and
    never change; this is the one client-side map from key to product name."""
    return {"cloud": "Connect", "ai": "Connect + AI", "team": "Team"}.get(tier, tier.title())


def get_lang(request) -> str:
    """Extract language from cookie, falling back to Accept-Language header, then 'en'."""
    if request is None:
        return "en"
    lang = request.cookies.get("celerp_lang", "").strip().lower()
    if lang and (lang in _DISK_LANGS or lang in _registry):
        return lang
    accept = request.headers.get("accept-language", "")
    for part in accept.split(","):
        # Try the full regional tag first (pt-br), then its base language (pt),
        # so a module contributing a regional catalog is reachable while plain
        # base-language negotiation still works.
        tag = part.split(";")[0].strip().lower()
        for code in (tag, tag.split("-")[0]):
            if code and (code in _DISK_LANGS or code in _registry):
                return code
    return "en"


def set_lang(lang: str) -> None:
    """Set the context language for the current request."""
    _current_lang.set(lang)


@contextmanager
def language(lang: str | None):
    """Read text in ``lang`` inside the block (the context language when None)."""
    token = _current_lang.set(lang or _current_lang.get())
    try:
        yield
    finally:
        _current_lang.reset(token)


def english():
    """Read text in English inside the block, whatever the request's language."""
    return language("en")


def current_lang() -> str:
    """Return the current context language."""
    return _current_lang.get()


# Each language's name in itself and in English, per language code. The switcher shows the
# native name and finds a language by either; the AI prompt names the reader's language
# natively. Which languages exist is decided by available_langs() (disk catalogs plus any a
# module contributes); this map only supplies the human-readable names.
_LANG_NAMES: dict[str, tuple[str, str]] = {
    "en": ("English", "English"), "am": ("አማርኛ", "Amharic"), "th": ("ไทย", "Thai"),
    "zh": ("中文", "Chinese"), "ja": ("日本語", "Japanese"), "ko": ("한국어", "Korean"),
    "es": ("Español", "Spanish"), "fr": ("Français", "French"), "de": ("Deutsch", "German"),
    "pt": ("Português", "Portuguese"), "it": ("Italiano", "Italian"), "nl": ("Nederlands", "Dutch"),
    "ru": ("Русский", "Russian"), "ar": ("العربية", "Arabic"), "hi": ("हिन्दी", "Hindi"),
    "vi": ("Tiếng Việt", "Vietnamese"), "id": ("Bahasa Indonesia", "Indonesian"),
    "ms": ("Bahasa Melayu", "Malay"), "tr": ("Türkçe", "Turkish"), "pl": ("Polski", "Polish"),
    "sv": ("Svenska", "Swedish"),
}


def lang_label(code: str) -> str:
    """The language's name in itself, or the uppercased code for a language with no entry
    here (e.g. one contributed by a module)."""
    return _LANG_NAMES.get(code, (code.upper(),))[0]


def lang_search(code: str) -> str:
    """What the switcher finds a language by, lower-cased: its native name, its English name
    and its code, so "Thai", "ไทย" and "th" all find Thai."""
    return " ".join(dict.fromkeys((*_LANG_NAMES.get(code, ()), code))).lower()


def language_options() -> list[tuple[str, str]]:
    """Every available language as (code, its name in itself), for a language picker."""
    return [(code, lang_label(code)) for code in available_langs()]


class I18nMiddleware:
    """Pure ASGI middleware: sets the context language for each request, so t()
    reads in the language the request asks for (the celerp_lang cookie, else
    Accept-Language). Both apps use it: the UI for its pages, the API for the
    messages it returns, which the UI client asks for in the reader's language."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        from starlette.requests import HTTPConnection
        # Restored afterwards, so an app called in-process by another (the API
        # under the UI) never leaves its language behind in the caller's context.
        connection = HTTPConnection(scope)
        token = _current_lang.set(get_lang(connection))
        reader = _reader_role.set(_signed_in_role(connection))
        try:
            await self._app(scope, receive, send)
        finally:
            _reader_role.reset(reader)
            _current_lang.reset(token)


def _signed_in_role(connection) -> str | None:
    """The role the request's session cookie names, or None without a signed-in reader."""
    from ui.config import get_claims, get_role

    return get_role(connection) if get_claims(connection) else None


def may_take(fix: dict) -> bool:
    """Whether the reader may take a refusal's way out (celerp.accounting_roles.refusal_fix):
    their role is among the roles its page allows, or there is no signed-in reader to judge."""
    role = _reader_role.get()
    return role is None or role in (fix.get("roles") or [])


def is_rtl(lang: str | None = None) -> bool:
    """Check if the given (or current) language is RTL, consulting the central
    RTL set and any module-declared RTL flag."""
    code = lang or _current_lang.get()
    if code in RTL_LANGS:
        return True
    if code in _DISK_LANGS:
        # A central language's direction is owned centrally: a module contributing
        # extra keys for it (central wins for text) cannot flip its direction either.
        return False
    entry = _registry.get(code)
    return bool(entry and entry.get("rtl"))

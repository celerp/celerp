# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Shared files section component.

Used by contacts, documents, and any other entity that supports file attachments.
Single source for document tag slugs via _DOCUMENT_TAGS.
"""
from __future__ import annotations
from celerp.services.attachments import is_missing_file
from ui.components.cards import section_header

from ui.components.icons import icon
from fasthtml.common import *

from ui.components.attrs import hx_vals
from ui.components.table import searchable_select
from ui.i18n import t
from ui.components.encode import call, html_response, js_value, safe_url, THIS

# Single source of truth for tag slugs - drives both UI and i18n keys
_DOCUMENT_TAGS: tuple[str, ...] = (
    "bills",
    "contracts",
    "correspondence",
    "receipts",
    "registrations",
    "certificates",
    "photos",
    "shipping",
    "legal",
    "other",
    # inventory product tags (harmless in contacts/docs - unused in practice)
    "product_images",
    "spec_sheets",
    "safety_docs",
    "view_360",
)

# Tags shown for inventory items - product-focused, excludes business-doc tags
_ITEM_TAGS: tuple[str, ...] = (
    "product_images",
    "spec_sheets",
    "safety_docs",
    "view_360",
    "certificates",
    "photos",
    "other",
)

# Page size for file list pagination
FILES_PAGE_SIZE = 20


# Shared by every files section on a page; defined once. A write that is refused (an error status)
# is not swapped over the section: its reply is shown in the section's notice, whose list and
# upload controls stay as they were. An htmx write that errors is shown the same way.
FILES_JS = """
if(!window.celerpFilesFetch){
  window.celerpFilesNotice=function(sid,type,body,notice){
    var n=notice||document.getElementById('files-notice-'+sid);
    if(!n) return;
    n.textContent='';
    if((type||'').indexOf('text/html')===0) n.replaceChildren(celerpFragment(body));
    else n.textContent=body.trim().length&&body.length<=300?body.trim():window.__shellI18n.requestFailed;
  };
  window.celerpFilesFetch=function(sid,url,opts,refresh,notice){
    var sec=document.getElementById('files-section-'+sid);
    var scope=sec&&sec.closest('[hx-headers]');
    // Carry the headers the page sets for its htmx requests; celerpFetch makes it an htmx request.
    var headers=scope?JSON.parse(scope.getAttribute('hx-headers')):{};
    opts.headers=headers;
    return celerpFetch(url,opts)
      .then(function(r){return !(r.ok&&refresh)?r:celerpFetch(refresh,{headers:headers});})
      .then(function(r){return r.text().then(function(body){
        if(!r.ok){window.celerpFilesNotice(sid,r.headers.get('Content-Type'),body,notice);return false;}
        var cur=document.getElementById('files-section-'+sid);
        if(!cur){location.reload();return;}
        cur.replaceWith(celerpFragment(body));
        var ns=document.getElementById('files-section-'+sid);
        if(ns&&window.htmx) htmx.process(ns);
        if(window._celerpDZ&&window._celerpDZ.has(sid)) window._celerpDZ.get(sid)();
        return true;
      });});
  };
  // A file's tag or description, from the field el, sent as a file write.
  window.celerpFilesWrite=function(el,sid,url,method,field,refresh){
    var fd=new FormData();fd.append(field,el.value);
    return window.celerpFilesFetch(sid,url,{method:method,body:fd},refresh);
  };
  // Double-click a description to edit it in place: Enter or leaving saves, Escape puts it back.
  window.celerpFilesDescEdit=function(el,sid,url,refresh){
    var inp=document.createElement('input');
    inp.type='text';
    var cur=el.textContent.trim();inp.value=cur==='--'?'':cur;
    inp.className='form-input form-input--sm';inp.style='width:100%';
    var cancelled=false;
    inp.onblur=function(){if(!cancelled)window.celerpFilesWrite(inp,sid,url,'POST','description',refresh);};
    inp.onkeydown=function(e){
      if(e.key==='Enter')inp.blur();
      if(e.key==='Escape'){cancelled=true;el.textContent=el.dataset.orig;inp.replaceWith(el);}
    };
    el.dataset.orig=el.textContent;el.replaceWith(inp);inp.focus();
  };
  document.addEventListener('htmx:responseError',function(e){
    var target=e.detail&&e.detail.target, xhr=e.detail&&e.detail.xhr;
    if(target&&xhr&&(target.id||'').indexOf('files-section-')===0)
      window.celerpFilesNotice(target.id.slice(14),xhr.getResponseHeader('Content-Type'),xhr.responseText);
  });
}
"""


def files_error_block(body, status: int = 400) -> FT:
    """The red notice for a refused Files or Documents read; a 401 says the session ended, with the
    way to sign in again."""
    if status == 401:
        body = (t("error.session_expired"), " ", A(t("btn.sign_in"), href="/login?reason=expired"))
    return Div(body, cls="flash flash--error")


def files_error(body, status: int = 400) -> Response:
    """A refused Files-section request: an error status, so the client leaves the section as it is
    and shows ``body`` in its notice. Every Files route answers a refusal this way, never with a
    200 fragment that would be swapped over the section."""
    return html_response(files_error_block(body, status), status_code=max(status, 400))


def files_session_expired() -> Response:
    """The sign-in notice for a Files-section request made without a session."""
    return files_error("", 401)


def fmt_size(size: int) -> str:
    if size < 1_048_576:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1_048_576:.1f} MB"


def _tag_label(slug: str) -> str:
    return t(f"file_tag.{slug}") if slug else ""


def _safe_id(entity_id: str) -> str:
    """Return a colon-free DOM id fragment (colons are invalid in CSS selectors)."""
    return entity_id.replace(":", "-")


def _fmt_date(iso: str | None) -> str:
    """Format ISO datetime to YYYY-MM-DD for display; return '--' if absent."""
    if not iso:
        return "--"
    return iso[:10]


def linked_files(own: list[dict], docs: list[dict]) -> list[dict]:
    """An entity's own files followed by the files on its related documents.

    Own files have no linked_ref (shown as '--'). Document files carry linked_ref (the
    document number), linked_url (/docs/{id}) and download and action URLs under the
    document, and cannot be deleted from here. File ids are unique across the list."""
    seen: set[str] = set()
    result: list[dict] = []

    for f in own:
        fid = f.get("id", "")
        if fid not in seen:
            seen.add(fid)
            result.append({**f, "linked_ref": "", "linked_url": ""})

    for doc in docs:
        doc_id = doc.get("entity_id") or doc.get("id") or ""
        ref = doc.get("ref_id") or doc.get("doc_number") or ""
        url = f"/docs/{doc_id}" if doc_id else ""
        for f in doc.get("files", []):
            fid = f.get("id", "")
            if fid not in seen:
                seen.add(fid)
                # The file lives under the document, so its download and changes go there.
                download_url = f"/docs/{doc_id}/files/{fid}/download" if doc_id else ""
                action_base = f"/docs/{doc_id}/files" if doc_id else ""
                result.append({**f, "linked_ref": ref, "linked_url": url,
                               "_download_url": download_url,
                               "_action_base_url": action_base,
                               "_no_delete": True})

    return result


_UPLOAD_ZONE_JS = """
(function(){
  var CFG=JSON.parse(document.currentScript.dataset.cfg);
  if(!window._celerpDZ) window._celerpDZ=new Map();
  function init(){
    var zone=document.getElementById(CFG.id);
    if(!zone||zone._dzInited) return;
    zone._dzInited=true;
    var input=zone.querySelector('[data-upload-input]');
    var camera=zone.querySelector('[data-camera-input]');
    var text=zone.querySelector('.file-drop-text');
    var notice=zone.querySelector('[role=status]');
    var busy=false;
    async function upload(file){
      if(!file||busy) return;
      busy=true;
      if(notice) notice.textContent='';
      text.textContent=zone.dataset.uploadingText;
      var fd=new FormData();
      fd.append('file',file);
      try {
        var uploaded=await celerpFilesFetch(CFG.sid,CFG.url,{method:'POST',body:fd},null,notice);
        if(uploaded&&notice) notice.textContent=zone.dataset.uploadedText;
      } catch(error) {
        celerpFilesNotice(CFG.sid,'text/plain',zone.dataset.uploadFailedText,notice);
      } finally {
        busy=false;
        input.value='';
        camera.value='';
        text.textContent=zone.dataset.dropText;
      }
    }
    zone.addEventListener('click',function(e){
      if(busy) return;
      if(e.target.closest('.file-camera-btn')) camera.click();
      else if(e.target===zone||e.target.closest('.file-drop-text,.file-drop-icon,.file-drop-hint')) input.click();
    });
    [input,camera].forEach(function(picker){
      picker.addEventListener('change',function(){upload(picker.files[0]);});
    });
    zone.addEventListener('dragover',function(e){e.preventDefault();zone.classList.add(CFG.active);});
    zone.addEventListener('dragleave',function(){zone.classList.remove(CFG.active);});
    zone.addEventListener('drop',function(e){
      e.preventDefault();
      zone.classList.remove(CFG.active);
      upload(e.dataTransfer.files[0]);
    });
  }
  if(!CFG.localNotice) {
    window._celerpDZ.set(CFG.sid,init);
    document.addEventListener('htmx:afterSettle',function(e){
      if(e.detail.target.id==='files-section-'+CFG.sid) init();
    });
  }
  init();
})();
"""


def file_upload_zone(entity_id: str, base_url: str, *, ai: bool = False) -> FT:
    """Use the same upload, validation response and camera controls in both drop zones."""
    sid = _safe_id(entity_id)
    zone_id = f"ai-dropzone-{sid}" if ai else f"file-drop-zone-{sid}"
    label = t("documents.ai_dropzone_text") if ai else t("msg.drop_files_here")
    return Div(
        Div(icon("sparkles" if ai else "folder"), cls="file-drop-icon" + (" ai-dropzone__icon" if ai else "")),
        Div(label, cls="file-drop-text" + (" ai-dropzone__text" if ai else "")),
        Div(t("doc.powered_by_celerp_ai_operator"), cls="ai-dropzone__sub file-drop-hint") if ai else None,
        Input(type="file", id=f"ai-upload-input-{sid}" if ai else f"file-drop-input-{sid}",
              data_upload_input="1", accept=".pdf,image/*" if ai else
              "image/*,video/*,.pdf,.doc,.docx,.txt", style="display:none"),
        Button(t("msg.take_photo"), type="button", cls="btn btn--sm btn--secondary file-camera-btn"),
        Input(type="file", id=f"ai-camera-input-{sid}" if ai else f"file-camera-input-{sid}",
              data_camera_input="1", accept="image/*", capture="environment", style="display:none"),
        Div(role="status", cls="files-notice") if ai else None,
        Script(_UPLOAD_ZONE_JS, data_cfg=js_value({
            "sid": sid, "url": base_url, "id": zone_id, "localNotice": ai,
            "active": "ai-dropzone--over" if ai else "file-drop-zone--active",
        })),
        cls="ai-dropzone" if ai else "file-drop-zone",
        id=zone_id,
        title=t("documents.ai_dropzone_tip") if ai else None,
        data_drop_text=label,
        data_uploading_text=t("msg.uploading"),
        data_uploaded_text=t("msg.file_uploaded"),
        data_upload_failed_text=t("msg.upload_failed"),
    )


def upload_control(entity_id: str, base_url: str) -> FT:
    """The upload zone on its own, for a record that lists its files itself: a refusal shows in
    the notice above it, and the route answers a stored file with where to go next."""
    sid = _safe_id(entity_id)
    return Div(Div(id=f"files-notice-{sid}", role="status", cls="files-notice"),
               file_upload_zone(entity_id, base_url), Script(FILES_JS), id=f"files-section-{sid}")


def files_section(
    entity_type: str,
    entity_id: str,
    files: list[dict],
    *,
    can_tag: bool = True,
    can_describe: bool = True,
    can_set_hero: bool = False,
    can_upload: bool = True,
    hide_product_images: bool = False,
    show_linked: bool = True,
    page: int = 1,
    sort_dir: str = "desc",
    tag_filter: str = "",
    date_from: str = "",
    date_to: str = "",
    search: str = "",
    title: str | None = None,
    show_preview: bool = True,
    compact: bool = False,
    base_url: str | None = None,
    tags: tuple[str, ...] | None = None,
) -> FT:
    """Render the files section for any entity.

    Args:
        entity_type:  e.g. "contact", "doc", "item"
        entity_id:    the entity's id
        files:        list of file dicts from the projection
        can_tag:      whether to show tag editing controls
        can_set_hero: whether to show hero star toggle (items only)
        can_describe: whether to show description editing controls
        show_linked:  whether to show the "Linked To" column (False for items)
        page:         current page (1-indexed)
        sort_dir:     "desc" (newest first) or "asc"
        tag_filter:   filter to this tag slug
        date_from:    filter uploaded_at >= this date (YYYY-MM-DD)
        date_to:      filter uploaded_at <= this date (YYYY-MM-DD)
        search:       filter by filename, description, or linked_ref (case-insensitive substring)
        tags:         the tag slugs offered, for an entity type whose module owns its own list
    """
    # Default derives the per-entity REST base; an aggregated/virtual view (e.g. all company files)
    # passes its own base_url so the sort + pagination links target a real _section route.
    base_url = base_url or f"/{entity_type}s/{entity_id}/files"
    sid = _safe_id(entity_id)  # safe DOM id fragment (no colons)
    _tags = tags or (_ITEM_TAGS if entity_type == "item" else _DOCUMENT_TAGS)

    # Product images are excluded BEFORE sort/filter/pagination where they would
    # clutter business documents (the aggregated Company Files view) - never on
    # an item's own page, where the product images are the point. Excluding them
    # any later (e.g. a client-side column filter) leaves the pager counting
    # rows the table never shows.
    if hide_product_images:
        files = [f for f in files if (f.get("document_tag") or "") != "product_images"]

    # ── Sort ─────────────────────────────────────────────────────────────────
    def _uploaded_at_key(f: dict) -> str:
        return f.get("uploaded_at") or ""

    sorted_files = sorted(files, key=_uploaded_at_key, reverse=(sort_dir == "desc"))
    # Hero always at top regardless of date sort
    sorted_files = sorted(sorted_files, key=lambda f: 0 if f.get("is_hero") else 1)

    # ── Filter ───────────────────────────────────────────────────────────────
    if tag_filter:
        sorted_files = [f for f in sorted_files if f.get("document_tag", "") == tag_filter]
    if date_from:
        sorted_files = [f for f in sorted_files if (f.get("uploaded_at") or "") >= date_from]
    if date_to:
        # date_to is inclusive: compare against date_to + "T23:59:59Z"
        sorted_files = [f for f in sorted_files if (f.get("uploaded_at") or "")[:10] <= date_to]
    if search:
        q = search.lower()
        sorted_files = [
            f for f in sorted_files
            if q in (f.get("filename") or "").lower()
            or q in (f.get("description") or "").lower()
            or q in (f.get("linked_ref") or "").lower()
        ]

    # ── Pagination ────────────────────────────────────────────────────────────
    total = len(sorted_files)
    total_pages = max(1, (total + FILES_PAGE_SIZE - 1) // FILES_PAGE_SIZE)
    page = max(1, min(page, total_pages))
    page_files = sorted_files[(page - 1) * FILES_PAGE_SIZE: page * FILES_PAGE_SIZE]

    # ── Filter bar ───────────────────────────────────────────────────────────
    tag_opts = [("", t("label.all_tags"))] + [(slug, _tag_label(slug)) for slug in _tags]

    next_sort = "asc" if sort_dir == "desc" else "desc"
    sort_arrow = "▼" if sort_dir == "desc" else "▲"

    # Hidden fields carry all filter state so every individual control can
    # include the form and get a complete refresh URL.
    _hx = {"hx_get": f"{base_url}/_section", "hx_target": f"#files-section-{sid}",
           "hx_swap": "outerHTML", "hx_include": f"#files-filter-form-{sid}"}
    # Compact (narrow column, e.g. the Manufacturing tab): tag + search only, narrower; the date
    # range stays as hidden state so it survives refreshes but doesn't wrap the bar to two rows.
    if compact:
        date_controls = [Input(type="hidden", name="date_from", value=date_from),
                         Input(type="hidden", name="date_to", value=date_to)]
    else:
        date_controls = [
            Input(type="text", name="date_from", value=date_from, placeholder="YYYY-MM-DD",
                  cls="form-input form-input--sm", style="width:130px;", **_hx, hx_trigger="change"),
            Input(type="text", name="date_to", value=date_to, placeholder="YYYY-MM-DD",
                  cls="form-input form-input--sm", style="width:130px;", **_hx, hx_trigger="change"),
        ]
    filter_bar = Form(
        # Searchable (rule i): the tag list can pass ten.
        Div(searchable_select("tag_filter", tag_opts, value=tag_filter, placeholder=t("label.all_tags"),
                              cls_extra="form-input--sm", aria_label=t("label.all_tags"), **_hx, hx_trigger="change"),
            style=f"width:{'120px' if compact else '160px'};"),
        *date_controls,
        Input(type="search", name="search", value=search, placeholder=t("label.search"),
              cls="form-input form-input--sm", style=f"width:{'130px' if compact else '180px'};",
              **_hx, hx_trigger="keyup changed delay:400ms, blur"),
        # Hidden state fields - keep current values across partial refreshes
        Input(type="hidden", name="sort_dir", value=sort_dir),
        Input(type="hidden", name="page", value=str(page)),
        id=f"files-filter-form-{sid}",
        cls="files-filter-bar",
        style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px;",
    )

    # ── "Linked To" column ───────────────────────────────────────────────────
    has_linked = show_linked

    # ── Column resize JS ─────────────────────────────────────────────────────
    # Vanilla JS: drag resize handles between <th> elements.
    # Injected once per section render; keyed by sid so multiple sections
    # on the same page don't collide.
    resize_js = """
(function(){var CFG=JSON.parse(document.currentScript.dataset.cfg);
  var table=document.getElementById(CFG.table);
  if(!table) return;
  var ths=table.querySelectorAll('thead th');
  ths.forEach(function(th,i){
    // Skip last column (delete button - fixed narrow)
    if(i===ths.length-1) return;
    var handle=document.createElement('div');
    handle.className='col-resize-handle';
    handle.style='position:absolute;right:0;top:0;bottom:0;width:5px;cursor:col-resize;z-index:1;';
    th.style.position='relative';
    th.appendChild(handle);
    var startX,startW;
    handle.addEventListener('mousedown',function(e){
      startX=e.pageX; startW=th.offsetWidth;
      document.addEventListener('mousemove',onMove);
      document.addEventListener('mouseup',onUp);
      e.preventDefault();
    });
    function onMove(e){ th.style.width=(startW+e.pageX-startX)+'px'; }
    function onUp(){ document.removeEventListener('mousemove',onMove); document.removeEventListener('mouseup',onUp); }
  });
})();
"""

    # ── Table rows ────────────────────────────────────────────────────────────
    file_rows = []
    for f in page_files:
        fid = f.get("id", "")
        fname = f.get("filename", "file")
        size = f.get("size", 0) or 0
        doc_tag = f.get("document_tag") or ""
        desc = f.get("description") or ""
        uploaded_at = _fmt_date(f.get("uploaded_at"))
        linked_ref = f.get("linked_ref") or ""
        linked_url = f.get("linked_url") or ""
        # Files from a foreign entity carry their own URL overrides.
        file_download_url = f.get("_download_url") or f"{base_url}/{fid}/download"
        # Action base: tag/describe/hero/delete target (defaults to this entity's base_url)
        file_action_base = f.get("_action_base_url") or base_url
        no_delete = bool(f.get("_no_delete"))
        # When actions target a different entity, refresh via base_url/_section after mutation
        cross_entity = file_action_base != base_url

        # A write shows the section it answers with, or (cross-entity) the section re-read here.
        refresh = f"{base_url}/_section" if cross_entity else None

        # The Excel funnel reads this explicit value (the tag's display label) rather than the cell's
        # textContent, which for the editable <select> would be every option concatenated.
        _tag_fv = _tag_label(doc_tag) if doc_tag else ""
        if can_tag:
            tag_opts_row = [Option(t("label.no_tag"), value="")] + [
                Option(_tag_label(slug), value=slug, selected=(slug == doc_tag))
                for slug in _tags
            ]
            if cross_entity:
                tag_cell = Td(
                    Select(
                        *tag_opts_row,
                        name="document_tag",
                        cls="form-input form-input--xs file-tag-select",
                        onchange=call("celerpFilesWrite", THIS, sid, f"{file_action_base}/{fid}/tag",
                                      "PATCH", "document_tag", refresh),
                    ),
                    data_filter_value=_tag_fv,
                )
            else:
                tag_cell = Td(
                    Select(
                        *tag_opts_row,
                        name="document_tag",
                        cls="form-input form-input--xs file-tag-select",
                        hx_post=f"{file_action_base}/{fid}/tag",
                        hx_target=f"#files-section-{sid}",
                        hx_swap="outerHTML",
                        hx_trigger="change",
                    ),
                    data_filter_value=_tag_fv,
                )
        else:
            tag_cell = Td(Span(_tag_label(doc_tag), cls="badge badge--muted") if doc_tag else Span(),
                          data_filter_value=_tag_fv)

        if can_describe:
            desc_cell = Td(
                Span(
                    desc if desc else "--",
                    cls="file-desc muted",
                    title=t("label.dblclick_to_edit"),
                    ondblclick=call("celerpFilesDescEdit", THIS, sid, f"{file_action_base}/{fid}/description",
                                    refresh),
                ),
            )
        else:
            desc_cell = Td(Span(desc, cls="muted"))

        # "Linked to" cell - show only when column is visible
        if has_linked:
            if linked_ref:
                linked_content = (
                    A(linked_ref, href=safe_url(linked_url), cls="doc-ref-link")
                    if linked_url else
                    Span(linked_ref, cls="badge badge--muted")
                )
            else:
                linked_content = Span("--", cls="muted")
            linked_cell = Td(linked_content)

        row_cells = [
            Td(Span(uploaded_at, cls="muted")),
            Td(
                Img(src=safe_url(file_download_url), style="height:48px;width:auto;border-radius:3px;margin-right:6px;vertical-align:middle;object-fit:cover;")
                if (show_preview and f.get("mime", "").startswith("image/")) else "",
                A(fname, href=safe_url(file_download_url), target="_blank", rel="noopener",
                  cls="file-link file-link--clip", title=fname),
                Span(t("files.missing"), cls="badge badge--warning") if is_missing_file(f.get("url")) else "",
                cls="files-name-cell",
            ),
            tag_cell,
            desc_cell,
        ]
        if has_linked:
            row_cells.append(linked_cell)
        if can_set_hero:
            is_hero = f.get("is_hero", False)
            is_image = (f.get("mime", "").startswith("image/"))
            if is_image:
                hero_cell = Td(
                    Button(
                        Span(icon("star"), cls="file-hero-star file-hero-star--on" if is_hero else "file-hero-star"),
                        hx_post=f"{file_action_base}/{fid}/hero",
                        hx_target=f"#files-section-{sid}",
                        hx_swap="outerHTML",
                        cls=f"btn btn--ghost btn--xs{'  btn--hero-active' if is_hero else ''}",
                        title=t("label.hero_image") if is_hero else t("action.set_hero_image"),
                    ),
                )
            else:
                hero_cell = Td()
            row_cells.append(hero_cell)
        row_cells += [
            Td(Span(fmt_size(size), cls="muted")),
            Td(
                Button(
                    "×",
                    hx_delete=f"{file_action_base}/{fid}",
                    hx_target=f"#files-section-{sid}",
                    hx_swap="outerHTML",
                    hx_confirm=t("files.confirm_delete", name=fname),
                    cls="btn btn--ghost btn--xs",
                    title=t("action.delete_file"),
                ) if not no_delete else Span(),
            ),
        ]
        # data-row is required for the Excel column funnels (COLUMN_FILTER_JS filters tr.data-row).
        row_cls = ("data-row files-row--hero" if f.get("is_hero") else "data-row")
        file_rows.append(Tr(*row_cells, cls=row_cls))

    # Date column header with sort arrow (clickable)
    col_count = 6 + (1 if has_linked else 0) + (1 if can_set_hero else 0)
    date_th = Th(
        A(
            f"{t('label.upload_date')} {sort_arrow}",
            href="#",
            hx_get=f"{base_url}/_section",
            hx_target=f"#files-section-{sid}",
            hx_swap="outerHTML",
            hx_vals=hx_vals({"sort_dir": next_sort, "page": "1", "tag_filter": tag_filter, "date_from": date_from, "date_to": date_to, "search": search}),
            cls="sort-link",
            style="white-space:nowrap;",
        ),
    )

    # Description column gets extra width via inline style (not in compact/narrow columns).
    desc_th = Th(t("label.file_description") if can_describe else "",
                 cls=None if compact else "files-description-heading")

    # Excel-style funnels: filter by Tag and, when present, by what each file is Linked To. Client-side,
    # additive over the server filter bar. (Product images are excluded server-side
    # above, so no default funnel exclusion is needed.)
    from ui.components.table import filter_th, COLUMN_FILTER_JS
    header_cells = [
        date_th,
        Th(t("th.filename")),
        filter_th(t("label.tag"), 2),
        desc_th,
    ]
    if has_linked:
        header_cells.append(filter_th(t("label.linked_to"), 4))
    if can_set_hero:
        header_cells.append(Th(t("th.hero"), style="text-align:center;width:48px;"))
    header_cells += [Th(t("th.size")), Th()]

    table = Table(
        Thead(Tr(*header_cells)),
        Tbody(*file_rows) if file_rows else Tbody(
            Tr(Td(P(t("label.no_files_yet"), cls="empty-state-msg"), colspan=str(col_count)))
        ),
        id=f"files-table-{sid}",
        cls="data-table data-table--compact",
    )

    # ── Pagination ────────────────────────────────────────────────────────────
    pagination = None
    if total_pages > 1:
        pager_items = []
        for pg in range(1, total_pages + 1):
            pager_items.append(
                A(
                    str(pg),
                    href="#",
                    cls=f"page-link{'  page-link--active' if pg == page else ''}",
                    hx_get=f"{base_url}/_section",
                    hx_target=f"#files-section-{sid}",
                    hx_swap="outerHTML",
                    hx_vals=hx_vals({"page": str(pg), "sort_dir": sort_dir, "tag_filter": tag_filter, "date_from": date_from, "date_to": date_to, "search": search}),
                )
            )
        pagination = Div(*pager_items, cls="pagination", style="margin-top:8px;display:flex;gap:4px;")

    children = [
        section_header(title or t("label.files"), icon_name="paperclip"),
        filter_bar,
        Div(table, cls="table-scroll-wrap"),
        Script(resize_js, data_cfg=js_value({"table": f"files-table-{sid}"})),
        Script(COLUMN_FILTER_JS),
        Script("window.celerpRefreshFilters&&window.celerpRefreshFilters("
               "document.getElementById(JSON.parse(document.currentScript.dataset.cfg)));",
               data_cfg=js_value(f"files-section-{sid}")),
    ]
    if pagination:
        children.append(pagination)
    if can_upload:
        children.append(file_upload_zone(entity_id, base_url))

    # A refused write leaves the section as it is and says why in the notice (celerpFilesFetch, and
    # the htmx error handler in FILES_JS); data-quiet-error stops the shell's general error toast.
    return Div(
        children[0],
        Div(id=f"files-notice-{sid}", cls="files-notice"),
        *children[1:],
        Script(FILES_JS),
        id=f"files-section-{sid}",
        cls="doc-section",
        data_quiet_error="1",
    )

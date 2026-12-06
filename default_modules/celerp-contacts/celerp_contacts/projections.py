# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

from copy import deepcopy


def _compose_address(addr: dict) -> str:
    """Build a single-line address string from address dict fields."""
    parts = [
        addr.get("line1", ""),
        addr.get("line2", ""),
        addr.get("city", ""),
        addr.get("state", ""),
        addr.get("postal_code", ""),
        addr.get("country", ""),
    ]
    return ", ".join(p for p in parts if p)


def _sync_primary_address_fields(state: dict) -> None:
    """Keep exactly one primary (is_default) address per type and mirror it onto the top-level
    billing_address / shipping_address fields. Whenever a type has addresses but none is marked primary
    (the first one was just added, or a merge/removal dropped the previous primary), the first of that
    type is promoted - so any contact that has addresses always has a primary, which the UI then refuses
    to delete. Manually-entered top-level values are preserved when a type has no addresses at all."""
    addresses = state.get("addresses") or []
    for addr_type, field in (("billing", "billing_address"), ("shipping", "shipping_address")):
        of_type = [a for a in addresses if a.get("address_type") == addr_type]
        if of_type and not any(a.get("is_default") for a in of_type):
            of_type[0]["is_default"] = True  # a type with addresses always keeps exactly one primary
        default = next((a for a in of_type if a.get("is_default")), None)
        if default:
            state[field] = _compose_address(default)


def apply_contact_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)

    if event_type == "crm.contact.created":
        current.update({"entity_type": "contact", **data})
    elif event_type == "crm.contact.updated":
        for field, change in data["fields_changed"].items():
            if change.get("removed"):
                current.pop(field, None)
            else:
                current[field] = change.get("new")
    elif event_type == "crm.contact.merged":
        current.setdefault("merged_from", [])
        current["merged_from"] = sorted(set(current["merged_from"]) | set(data["source_contact_ids"]))
        if data.get("merged_people") is not None:
            current["people"] = data["merged_people"]
        if data.get("merged_addresses") is not None:
            current["addresses"] = data["merged_addresses"]
        if data.get("merged_tags") is not None:
            current["tags"] = data["merged_tags"]
    elif event_type == "crm.contact.tagged":
        current.setdefault("tags", [])
        current["tags"] = sorted(set(current["tags"]) | set(data["tags"]))
    elif event_type == "crm.contact.note_added":
        current.update({
            "entity_type": "contact_note",
            "note_id": data.get("note_id"),
            "contact_id": data.get("contact_id"),
            "note": data.get("note"),
            "author_id": data.get("author_id"),
            "author_name": data.get("author_name"),
            "created_at": data.get("created_at"),
            "updated_at": None,
        })
    elif event_type == "crm.contact.note_updated":
        current["note"] = data.get("note")
        current["updated_at"] = data.get("updated_at")
    elif event_type == "crm.contact.note_removed":
        current["deleted"] = True

    elif event_type == "crm.contact.person_added":
        current.setdefault("people", [])
        current["people"].append(data)
        if data.get("is_primary") and data.get("name"):
            current["name"] = data["name"]
    elif event_type == "crm.contact.person_updated":
        people = current.get("people", [])
        for i, p in enumerate(people):
            if p.get("person_id") == data.get("person_id"):
                people[i] = {**p, **data}
                break
        current["people"] = people
        if data.get("is_primary") and data.get("name"):
            current["name"] = data["name"]
    elif event_type == "crm.contact.person_removed":
        current["people"] = [p for p in current.get("people", []) if p.get("person_id") != data.get("person_id")]

    elif event_type == "crm.contact.address_added":
        current.setdefault("addresses", [])
        new_addr = dict(data)
        if new_addr.get("is_default"):
            # Unmark any existing default of the same type
            addr_type = new_addr.get("address_type", "billing")
            for a in current["addresses"]:
                if a.get("address_type") == addr_type:
                    a["is_default"] = False
        current["addresses"].append(new_addr)
        _sync_primary_address_fields(current)
    elif event_type == "crm.contact.address_updated":
        addrs = current.get("addresses", [])
        updated_data = dict(data)
        for i, a in enumerate(addrs):
            if a.get("address_id") == updated_data.get("address_id"):
                merged = {**a, **{k: v for k, v in updated_data.items() if v is not None}}
                # If setting is_default=True, unmark others of same type
                if updated_data.get("is_default"):
                    addr_type = merged.get("address_type", "billing")
                    for j, other in enumerate(addrs):
                        if j != i and other.get("address_type") == addr_type:
                            addrs[j] = {**other, "is_default": False}
                addrs[i] = merged
                break
        current["addresses"] = addrs
        _sync_primary_address_fields(current)
    elif event_type == "crm.contact.address_removed":
        current["addresses"] = [a for a in current.get("addresses", []) if a.get("address_id") != data.get("address_id")]
        _sync_primary_address_fields(current)

    elif event_type == "crm.contact.file_attached":
        current.setdefault("files", [])
        current["files"].append({
            "id": data["file_id"],
            "filename": data["filename"],
            "mime": data.get("mime"),
            "size": data.get("size"),
            "url": data.get("url", ""),
            "description": data.get("description") or "",
            "document_tag": data.get("document_tag") or "",
            "uploaded_at": data.get("uploaded_at") or "",
        })
    elif event_type == "crm.contact.file_tagged":
        for f in current.get("files", []):
            if f.get("id") == data.get("file_id"):
                f["document_tag"] = data.get("document_tag", "")
                break
    elif event_type == "crm.contact.file_description_updated":
        for f in current.get("files", []):
            if f.get("id") == data.get("file_id"):
                f["description"] = data.get("description", "")
                break
    elif event_type in ("crm.contact.file_deleted", "crm.contact.file_removed"):
        current["files"] = [f for f in current.get("files", []) if f.get("id") != data["file_id"]]
    elif event_type == "crm.contact.statement_sent":
        pass  # a record of the email on the contact's history; the contact itself is unchanged
    elif event_type == "crm.contact.collection_binding":
        current["collection_binding"] = dict(data)

    else:
        raise ValueError(f"Unsupported contact event: {event_type}")

    return current

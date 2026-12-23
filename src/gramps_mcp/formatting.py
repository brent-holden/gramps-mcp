from __future__ import annotations

from typing import Any


def _name(obj: dict[str, Any]) -> str | None:
    profile = obj.get("profile")
    if isinstance(profile, dict) and profile.get("name"):
        return str(profile["name"])
    primary = obj.get("primary_name")
    if isinstance(primary, dict):
        first = primary.get("first_name") or ""
        surnames = primary.get("surname_list") or []
        surname = ""
        if surnames and isinstance(surnames[0], dict):
            surname = surnames[0].get("surname") or ""
        full = f"{first} {surname}".strip()
        if full:
            return full
    for key in ("title", "name", "desc", "description", "label"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    text = obj.get("text")
    if isinstance(text, dict) and isinstance(text.get("string"), str):
        return text["string"][:160]
    return None


def summarize_object(object_type: str, obj: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, model-friendly view of a Gramps object."""

    summary: dict[str, Any] = {
        "object_type": object_type,
        "handle": obj.get("handle"),
        "gramps_id": obj.get("gramps_id"),
        "name": _name(obj),
        "private": obj.get("private"),
    }
    if object_type == "event":
        summary["type"] = (
            obj.get("type", {}).get("string")
            if isinstance(obj.get("type"), dict)
            else obj.get("type")
        )
        date = obj.get("date")
        if isinstance(date, dict):
            summary["date"] = date.get("text") or date.get("year")
        summary["description"] = obj.get("description")
    elif object_type == "person":
        summary["gender"] = obj.get("gender")
        profile = obj.get("profile")
        if isinstance(profile, dict):
            summary["birth"] = profile.get("birth")
            summary["death"] = profile.get("death")
    elif object_type == "family":
        summary["father_handle"] = obj.get("father_handle")
        summary["mother_handle"] = obj.get("mother_handle")
        summary["child_count"] = len(obj.get("child_ref_list") or [])
    elif object_type == "place":
        summary["latitude"] = obj.get("lat")
        summary["longitude"] = obj.get("long")
    elif object_type == "citation":
        summary["page"] = obj.get("page")
        summary["source_handle"] = obj.get("source_handle")
    elif object_type == "media":
        summary["path"] = obj.get("path")
        summary["mime"] = obj.get("mime")
    return {key: value for key, value in summary.items() if value is not None}


def summarize_items(
    object_type: str, items: list[Any]
) -> list[dict[str, Any]]:
    summaries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        obj = item.get("object") if isinstance(item.get("object"), dict) else item
        if not isinstance(obj, dict):
            continue
        summary = summarize_object(object_type, obj)
        if "score" in item:
            summary["score"] = item["score"]
        summaries.append(summary)
    return summaries
"""Case priority marks: files, views, entities or notes the analyst (or agent) says matter most."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console

from modules import audit

console = Console(highlight=False)

PRIORITIES_FILENAME = "priorities.json"
VALID_KINDS = ("file", "view", "entity", "note")
MAX_TARGET_CHARS = 500
MAX_NOTE_CHARS = 500
MAX_PROMPT_ENTRIES = 25


def priorities_path(base_output: Path | str) -> Path:
    """Returns the per-case priority marks file path."""
    return Path(base_output) / PRIORITIES_FILENAME


def load_priorities(base_output: Path | str) -> list[dict]:
    """Returns stored marks, tolerating a missing or corrupt file."""
    try:
        raw = json.loads(priorities_path(base_output).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = raw.get("priorities") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("target")]


def _save(base_output: Path | str, items: list[dict]) -> None:
    path = priorities_path(base_output)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps({"priorities": items}, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _one_line(value: object) -> str:
    return " ".join(str(value or "").split())


def _norm(target: str) -> str:
    return _one_line(target).casefold()


def _next_id(items: list[dict]) -> str:
    numbers = [
        int(match.group(1))
        for match in (re.fullmatch(r"P-(\d+)", str(item.get("id", ""))) for item in items)
        if match
    ]
    return f"P-{(max(numbers) + 1) if numbers else 1:03d}"


def infer_kind(target: str, known_views: object = ()) -> str:
    """Best-effort kind: a mounted view name, a filesystem path, or a free entity."""
    text = _one_line(target)
    lowered = text.casefold()
    if lowered in {str(view).casefold() for view in known_views or ()}:
        return "view"
    if "\\" in text or "/" in text or re.match(r"^[A-Za-z]:", text):
        return "file"
    return "entity"


def add_priority(
    base_output: Path | str,
    target: str,
    note: str = "",
    kind: str = "auto",
    added_by: str = "analyst",
    known_views: object = (),
) -> tuple[dict | None, bool, str | None]:
    """Adds a mark (idempotent per target). Returns (entry, created, error)."""
    clean_target = _one_line(target)[:MAX_TARGET_CHARS]
    clean_note = _one_line(note)[:MAX_NOTE_CHARS]
    if not clean_target:
        return None, False, "target is required: the file, view, entity or statement that matters."

    items = load_priorities(base_output)
    existing = next((item for item in items if _norm(str(item.get("target"))) == _norm(clean_target)), None)
    if existing is not None:
        return existing, False, None

    resolved_kind = kind if kind in VALID_KINDS else infer_kind(clean_target, known_views)
    entry = {
        "id": _next_id(items),
        "kind": resolved_kind,
        "target": clean_target,
        "note": clean_note,
        "added_by": added_by,
        "recorded": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    items.append(entry)
    try:
        _save(base_output, items)
    except OSError as exc:
        return None, False, f"Could not save priorities: {exc}"
    return entry, True, None


def remove_priority(base_output: Path | str, selector: str) -> tuple[bool, str]:
    """Removes a mark by 1-based index, P-id, or target."""
    items = load_priorities(base_output)
    if not items:
        return False, "No priorities are marked for this case."

    raw = _one_line(selector)
    match: dict | None = None
    if raw.isdigit():
        index = int(raw) - 1
        if 0 <= index < len(items):
            match = items[index]
    else:
        lowered = raw.casefold()
        match = next(
            (
                item
                for item in items
                if str(item.get("id", "")).casefold() == lowered
                or _norm(str(item.get("target"))) == lowered
            ),
            None,
        )

    if match is None:
        return False, f"No marked priority matches '{selector}'."

    items.remove(match)
    try:
        _save(base_output, items)
    except OSError as exc:
        return False, f"Could not save priorities: {exc}"
    return True, f"Removed {match.get('id')}: {match.get('target')}"


def format_prompt_section(base_output: Path | str, known_views: object = ()) -> str:
    """Builds the system-prompt block listing marked priorities (empty when none are marked)."""
    items = load_priorities(base_output)
    if not items:
        return ""

    lines = [
        "### Marked Priorities (investigate first)\n"
        "The analyst (or you, earlier) flagged these as important. Cover them before broad sweeps, tie "
        "new evidence back to them, and do not present the case as finished while one is unexplained. "
        "If a mark conflicts with the evidence, say so explicitly instead of dropping it.\n"
    ]
    for item in items[:MAX_PROMPT_ENTRIES]:
        author = "analyst" if item.get("added_by") == "analyst" else "agent"
        note = f" — {item['note']}" if item.get("note") else ""
        lines.append(f"- [{item.get('id')}] ({author}, {item.get('kind')}) `{item.get('target')}`{note}")
    if len(items) > MAX_PROMPT_ENTRIES:
        lines.append(f"- ... and {len(items) - MAX_PROMPT_ENTRIES} more (the analyst can run /priority)")
    return "\n".join(lines) + "\n\n"


def _handle_mark_important(args: dict, ctx: dict) -> dict:
    target = str(args.get("target") or "").strip()
    note = str(args.get("note") or "").strip()
    kind = str(args.get("kind") or "auto").strip().lower()

    if not target:
        return {"error": "target is required: the file, view, entity or statement that matters."}
    if not note:
        return {"error": "note is required: state in one sentence why this matters to the case."}
    if kind not in ("auto", *VALID_KINDS):
        return {"error": f"kind must be one of: auto, {', '.join(VALID_KINDS)}."}

    base_output = Path(ctx["base_output"])
    entry, created, error = add_priority(
        base_output,
        target,
        note=note,
        kind=kind,
        added_by="agent",
        known_views=ctx.get("mounted_views", ()),
    )
    if error or entry is None:
        return {"error": error or "Could not record the priority."}
    if not created:
        return {
            "status": "already_marked",
            "priority": entry,
            "message": f"{entry.get('id')} already marks this target; keep it in mind and move on.",
        }

    ctx["state"]["prompt_dirty"] = True
    audit.append(
        ctx,
        "priority_added",
        tool="mark_important",
        priority_id=entry["id"],
        kind=entry["kind"],
        target=entry["target"],
        added_by="agent",
    )
    total = len(load_priorities(base_output))
    console.print(
        f"[green][+] Priority marked[/green] [dim]({entry['id']}, {entry['kind']}, {total} total)[/dim]\n"
        f"    [bold]{entry['target']}[/bold]"
    )
    return {
        "status": "marked",
        "priority": entry,
        "total": total,
        "note": "Priority marks are injected into your system prompt as items to investigate first.",
    }


REGISTER = [
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "mark_important",
                "description": (
                    "Flag a file, view, entity (IP, user, process, hash) or case statement as important so it "
                    "is prioritised for the rest of the investigation and in later sessions. Use it when "
                    "evidence points at something the case should not lose track of - not for routine "
                    "curiosity. Marked items appear in your system prompt as 'investigate first'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": (
                                "What matters: a case-relative file path, a DuckDB view name, an entity such "
                                "as '10.0.0.5' or 'user: bob', or a short case statement when kind='note'."
                            ),
                        },
                        "note": {
                            "type": "string",
                            "description": "One sentence on why it matters and what to check about it.",
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["auto", *VALID_KINDS],
                            "description": "Category of the target (default: auto-detect).",
                            "default": "auto",
                        },
                    },
                    "required": ["target", "note"],
                },
            },
        },
        "handler": _handle_mark_important,
    }
]

"""Scratch-only file authoring and promotion of scratch datasets into DuckDB views."""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

import duckdb

from modules import audit
from modules.common import ARTIFACT_SOURCES, format_bytes
from modules.llm_ui import confirm_action, console, declined_payload
from modules.tools.terminal import scratch_dir

AGENT_DIRNAME = "agent_tables"
AGENT_PREFIX = "agent_"
MAX_WRITE_CHARS = 200_000
DATASET_EXTENSIONS = (".csv", ".tsv")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")


def agent_dir(base_output: Path) -> Path:
    """Directory holding promoted datasets so agent tables survive a restart."""
    return Path(base_output).resolve() / AGENT_DIRNAME


def _resolve_scratch(ctx: dict, rel_path: str) -> tuple[Path | None, str | None]:
    """Resolves a scratch-relative path and blocks absolute paths or traversal escapes."""
    raw = (rel_path or "").strip().strip('"').strip("'")
    if not raw:
        return None, "A path relative to the scratch directory is required."

    base = scratch_dir(ctx).resolve()
    candidate = Path(raw)
    if candidate.is_absolute():
        return None, "Use a path relative to the scratch directory; absolute paths are not allowed."

    target = (base / candidate).resolve()
    if target == base or not target.is_relative_to(base):
        return None, "Access denied: the path must stay inside the scratch directory."
    return target, None


def _read_sql(path: Path) -> str:
    """Builds the read_csv() expression used for agent tables (all columns as VARCHAR)."""
    escaped = path.as_posix().replace("'", "''")
    delimiter = ", delim='\\t'" if path.suffix.lower() == ".tsv" else ""
    return (
        f"read_csv('{escaped}', header=true, union_by_name=true, all_varchar=true, "
        f"ignore_errors=true{delimiter})"
    )


def mount_agent_tables(con, base_output: Path) -> set[str]:
    """Mounts persisted agent datasets as agent_<name> views and returns the mounted names."""
    folder = agent_dir(base_output)
    mounted: set[str] = set()
    if not folder.is_dir():
        return mounted

    for item in sorted(folder.iterdir()):
        if not item.is_file() or item.suffix.lower() not in DATASET_EXTENSIONS:
            continue
        if not _NAME_RE.match(item.stem):
            continue

        view = f"{AGENT_PREFIX}{item.stem}"
        try:
            con.execute(f"CREATE OR REPLACE VIEW {view} AS SELECT * FROM {_read_sql(item)}")
            row = con.execute(f'SELECT COUNT(*) FROM "{view}"').fetchone()
            mounted.add(view)
            console.print(f"[dim][+] Agent table mounted: {view} ({row[0] if row else 0:,} rows)[/dim]")
        except duckdb.Error as exc:
            console.print(f"[red][!] Could not mount agent table '{view}': {exc}[/red]")
    return mounted


def _write_scratch_file(args: dict, ctx: dict) -> dict:
    rel_path = str(args.get("path") or "").strip()
    content = args.get("content")
    reason = str(args.get("reason") or "Create a scratch script or dataset").strip()
    raw_overwrite = args.get("overwrite")
    overwrite = (
        raw_overwrite
        if isinstance(raw_overwrite, bool)
        else str(raw_overwrite or "").lower() in ("true", "1", "yes")
    )

    if not isinstance(content, str) or not content.strip():
        return {"error": "content must be a non-empty string."}
    if len(content) > MAX_WRITE_CHARS:
        return {
            "error": (
                f"content is {len(content):,} characters; the limit is {MAX_WRITE_CHARS:,}. "
                "Split the work into multiple smaller files."
            )
        }

    target, err = _resolve_scratch(ctx, rel_path)
    if err or target is None:
        return {"error": err or "Could not resolve path."}
    if target.is_dir():
        return {"error": f"'{rel_path}' is a directory in scratch."}
    if target.exists() and not overwrite:
        return {"error": f"'{rel_path}' already exists in scratch. Pass overwrite=true to replace it."}

    display = target.relative_to(scratch_dir(ctx).resolve()).as_posix()
    payload_size = len(content.encode("utf-8"))
    details = [
        f"File: [scratch] {display}",
        f"Mode: {'overwrite' if target.exists() else 'create'} ({format_bytes(payload_size)})",
        f"Reason: {reason}",
    ]
    preview = content.strip().splitlines()[:2]
    for line in preview:
        details.append(f"Preview: {' '.join(line.split())[:140]}")

    decision = confirm_action("Proposed Scratch File Write", details)
    if not decision:
        return declined_payload("Analyst declined the scratch file write.", decision.feedback)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    except OSError as exc:
        return {"error": f"Could not write scratch file: {exc}"}

    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    audit.append(
        ctx,
        "scratch_file_written",
        tool="write_scratch_file",
        path=str(target),
        bytes=payload_size,
        sha256=digest,
    )
    console.print(
        f"[green][+] Scratch file written[/green] [dim]({format_bytes(payload_size)}, "
        f"sha256 {digest[:12]}…)[/dim]\n    [bold]{display}[/bold]"
    )
    return {
        "status": "written",
        "root": "scratch",
        "path": display,
        "bytes": payload_size,
        "sha256": digest,
    }


def _register_table(args: dict, ctx: dict) -> dict:
    name = str(args.get("name") or "").strip().lower().removeprefix(AGENT_PREFIX)
    rel_path = str(args.get("path") or "").strip()
    reason = str(args.get("reason") or "Promote a scratch dataset into DuckDB").strip()

    if not _NAME_RE.match(name):
        return {"error": "name must be a simple identifier (letters, digits, underscore; start with a letter)."}
    if name in ARTIFACT_SOURCES:
        return {"error": f"'{name}' is an evidence view name; pick another table name."}

    source, err = _resolve_scratch(ctx, rel_path)
    if err or source is None:
        return {"error": err or "Could not resolve path."}
    if not source.is_file():
        return {"error": f"File not found in scratch: {rel_path}"}
    if source.suffix.lower() not in DATASET_EXTENSIONS:
        return {"error": "Only .csv or .tsv datasets can be registered; write the parser output as CSV."}
    try:
        size = source.stat().st_size
    except OSError as exc:
        return {"error": f"Could not stat '{rel_path}': {exc}"}
    if size == 0:
        return {"error": f"'{rel_path}' is empty; include at least a header row."}

    folder = agent_dir(ctx["base_output"])
    destination = folder / f"{name}{source.suffix.lower()}"
    view = f"{AGENT_PREFIX}{name}"

    try:
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    except OSError as exc:
        return {"error": f"Could not persist the dataset: {exc}"}

    con = ctx["con"]
    try:
        con.execute(f"CREATE OR REPLACE VIEW {view} AS SELECT * FROM {_read_sql(destination)}")
        count_row = con.execute(f'SELECT COUNT(*) FROM "{view}"').fetchone()
        row_count = count_row[0] if count_row else 0
        columns = [desc[0] for desc in con.execute(f'DESCRIBE "{view}"').fetchall()]
    except duckdb.Error as exc:
        destination.unlink(missing_ok=True)
        return {"error": f"DuckDB could not register the dataset: {exc}"}

    ctx.setdefault("mounted_views", set()).add(view)
    ctx["state"]["prompt_dirty"] = True
    audit.append(
        ctx,
        "table_registered",
        tool="register_table",
        view=view,
        source=str(source),
        file=str(destination),
        rows=row_count,
        reason=reason,
    )
    console.print(
        f"[green][+] Agent table ready[/green] [dim]({row_count:,} rows, "
        f"{len(columns)} columns)[/dim]\n    [bold]{view}[/bold] [dim]<- {destination}[/dim]"
    )
    return {
        "status": "registered",
        "table": view,
        "rows": row_count,
        "columns": columns,
        "persisted": str(destination),
        "note": (
            f"Query it as `{view}`. It is DERIVED data, not primary evidence: cite `{rel_path}` "
            "when reporting values from it."
        ),
    }


REGISTER = [
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "write_scratch_file",
                "description": (
                    "Request analyst approval to create or overwrite a UTF-8 text file INSIDE the scratch "
                    "directory only (root='scratch', output/<case>/_scratch) - this is the only writable "
                    "location and absolute paths or '..' escapes are rejected. Use it to save a parser "
                    "script (e.g. Python for web server logs), a small dataset, or notes, then run it with "
                    "run_terminal. Always pass overwrite=true to replace an existing file."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path relative to the scratch directory, e.g. 'parse_weblogs.py' or 'parsers\\iis.py'.",
                        },
                        "content": {
                            "type": "string",
                            "description": f"Full file content (UTF-8, max {MAX_WRITE_CHARS:,} characters).",
                        },
                        "reason": {"type": "string", "description": "Why this file is needed."},
                        "overwrite": {
                            "type": "boolean",
                            "description": "Replace the file if it already exists (default: false).",
                            "default": False,
                        },
                    },
                    "required": ["path", "content", "reason"],
                },
            },
        },
        "handler": _write_scratch_file,
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "register_table",
                "description": (
                    "Promote a CSV/TSV dataset from the scratch directory into DuckDB as view "
                    "`agent_<name>` so it can be queried with query_duckdb alongside the artifact views. "
                    "Use this after your own parser (written with write_scratch_file and run with "
                    "run_terminal) produced a CSV. The file is copied to output/<case>/agent_tables/ and "
                    "re-mounted automatically in later sessions. It replaces an existing agent table of "
                    "the same name."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Table name (simple identifier, e.g. 'weblogs' becomes view agent_weblogs).",
                        },
                        "path": {
                            "type": "string",
                            "description": "Scratch-relative path to the .csv or .tsv file, e.g. 'out/weblogs.csv'.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Short explanation of what this dataset contains and how it was produced.",
                        },
                    },
                    "required": ["name", "path", "reason"],
                },
            },
        },
        "handler": _register_table,
    },
]

"""Interactive DFIR investigation CLI powered by OpenAI-compatible APIs and DuckDB."""

import atexit
import json
import os
import shutil
import sys
from pathlib import Path

import duckdb
from openai import OpenAI
from rich.markdown import Markdown
from rich.table import Table

from modules import audit, context, guard, integrity, toolbox
from modules.common import browser_name, format_bytes, safe_int
from modules.llm_ui import (
    ConfirmDecision,
    StreamRenderer,
    confirm_checkpoint,
    console,
    print_help,
    print_result_table,
    print_unknown_command,
)
from modules.pane_bridge import (
    clear_result_pane,
    close_result_pane,
    get_session_state_path,
    is_pane_alive,
    open_result_pane,
    publish_result,
)
from modules.tools import TOOL_SCHEMAS, execute_tool, list_tools
from modules.tools.duckdb_sql import execute_sql
from modules.tools.findings import (
    FINDINGS_FILENAME,
    count_findings,
    findings_path,
    findings_prompt_section,
)
from modules.tools.priorities import (
    add_priority,
    format_prompt_section as priorities_prompt_section,
    load_priorities,
    priorities_path,
    remove_priority,
)
from modules.tools.terminal import get_terminal_env_summary, scratch_dir

VALID_LEVELS = ("low", "medium", "high", "off")
VALID_THINKING_MODES = ("collapse", "full", "off")
DEFAULT_REASONING = "medium"
DEFAULT_THINKING_MODE = "collapse"
DEFAULT_CHECKIN_ROUNDS = 3
AUDIT_TAIL = 40
MAX_TOOL_ROUNDS = 10
MAX_TOKENS = 16384
_MAX_BROWSING_PROMPT_ENTRIES = 25

_FINAL_ROUND_NUDGE = (
    "Harness note: the toolbelt is unavailable for this round — the tool-round budget is spent. "
    "Do not describe or plan tool calls. Write the final DFIR report now for what is established so "
    "far: what you did, what looks suspicious (with exact evidence), what is still unverified, and "
    "what you would investigate next if the analyst asks."
)

_STATUS_REQUEST = (
    "Check in with the analyst now. Do not call tools.\n"
    "Reply with at most 8 short lines, one label per line, using exactly these labels:\n"
    "Findings: what you have established so far, with the evidence behind each point.\n"
    "Scope: 'within request' if the next step finishes what the analyst asked, or 'new lead' if it is "
    "something you noticed beyond the request.\n"
    "Next step: the single next action you plan to take, and why.\n"
    "Uncertain: anything still unverified or speculative."
)


class _NullRenderer:
    """No-op stand-in for StreamRenderer when the text is displayed elsewhere (check-in panel)."""

    def __enter__(self) -> "_NullRenderer":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def add_thinking(self, text: str) -> None:
        pass

    def add_answer(self, text: str) -> None:
        pass

    def set_status(self, text: str) -> None:
        pass


def _get_schemas(con, mounted_views: set[str]) -> dict[str, dict]:
    """Extracts row counts and column names for each mounted DuckDB view."""
    schemas: dict[str, dict] = {}
    for view in sorted(mounted_views):
        try:
            row = con.execute(f'SELECT COUNT(*) FROM "{view}"').fetchone()
            row_count = row[0] if row else 0
            cols = [desc[0] for desc in con.execute(f'DESCRIBE "{view}"').fetchall()]
            schemas[view] = {"rows": row_count, "columns": cols}
        except duckdb.Error:
            continue
    return schemas


def _build_directory_tree(root_dir: Path, max_entries: int = 120, max_depth: int = 4) -> str:
    """Builds a bounded indented tree of all files/folders in root_dir."""
    lines: list[str] = [f"{root_dir.name}/"]
    count = 0
    truncated = False

    def _walk(directory: Path, depth: int) -> None:
        nonlocal count, truncated
        if depth > max_depth or truncated:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return

        indent = "  " * depth
        for entry in entries:
            if count >= max_entries:
                truncated = True
                return
            count += 1
            if entry.is_dir():
                lines.append(f"{indent}{entry.name}/")
                if depth == max_depth:
                    lines.append(f"{indent}  … (use list_directory to inspect deeper)")
                else:
                    _walk(entry, depth + 1)
            else:
                try:
                    sz = format_bytes(entry.stat().st_size)
                except OSError:
                    sz = "?"
                lines.append(f"{indent}{entry.name} ({sz})")

    _walk(root_dir, 1)
    if truncated:
        lines.append(f"... (tree capped at {max_entries} entries — use list_directory for specific folders)")
    return "\n".join(lines)


def _browsing_history_section(
    browsing_history: list[Path] | None,
    main_resolved: Path | None,
) -> str:
    """Lists detected browser history stores so the model queries them instead of guessing."""
    if browsing_history is None:
        return ""

    if not browsing_history:
        return (
            "### Browser History\n"
            "No browser history store (Chromium/Edge `History`, Firefox `places.sqlite`, "
            "IE/legacy Edge `WebCacheV01.dat`) was detected in the evidence tree. Treat browsing "
            "activity as unavailable unless the analyst points you at a store.\n\n"
        )

    lines: list[str] = []
    for store in browsing_history[:_MAX_BROWSING_PROMPT_ENTRIES]:
        resolved = store.resolve()
        try:
            shown = resolved.relative_to(main_resolved).as_posix() if main_resolved else str(resolved)
        except ValueError:
            shown = str(resolved)
        try:
            size = format_bytes(store.stat().st_size)
        except OSError:
            size = "?"
        lines.append(f"- {browser_name(store)}: `{shown}` ({size})")
    if len(browsing_history) > _MAX_BROWSING_PROMPT_ENTRIES:
        lines.append(
            f"- ... and {len(browsing_history) - _MAX_BROWSING_PROMPT_ENTRIES} more (use `list_directory`)"
        )

    return (
        "### Browser History (detected, unparsed)\n"
        'These stores sit under `root="source"` and are NOT mounted in DuckDB. Inspect them read-only '
        "with `run_terminal` (Python `sqlite3`, DuckDB `sqlite_scanner`, or an ESE reader for "
        "`WebCacheV01.dat`); copy a store to scratch first if it is locked. Chromium/Edge `History` and "
        "Firefox `places.sqlite` hold visits, downloads and cookies; `WebCacheV01.dat` is an ESE "
        "container.\n" + "\n".join(lines) + "\n\n"
    )


def _build_system_prompt(
    schemas: dict[str, dict],
    base_output: Path,
    main_directory: Path | None = None,
    browsing_history: list[Path] | None = None,
) -> str:
    """Builds the DFIR system prompt grounded in live DuckDB schemas, host shell context, and file trees."""
    schema_lines = [
        f"- `{view}` ({info['rows']:,} rows): {', '.join(info['columns'])}"
        for view, info in schemas.items()
    ]
    if not schema_lines:
        schema_lines = [
            "- (none) No Windows artifact views are mounted: this is probably a log-only or non-Windows "
            "case. Work from `root=\"source\"` with `read_file`/`run_terminal`, then turn any parsers you "
            "run into `agent_*` tables (see Custom Evidence below)."
        ]
    base_resolved = base_output.resolve()
    main_resolved = main_directory.resolve() if main_directory is not None else None
    output_tree = _build_directory_tree(base_resolved)

    env_section = (
        "### Host Shell, Working Directories & Path Mapping\n"
        f"- **Environment:** {get_terminal_env_summary()}\n"
        "- **Shell Syntax (CRITICAL):** On Windows, `run_terminal` executes directly in **PowerShell** "
        "(NOT bash/sh/cmd). NEVER use Linux/bash commands (`ls`, `grep`, `cat`, `find`, `head`, `tail`, "
        "`awk`, `sed`, `strings`, `xxd`, `sha256sum`, `2>/dev/null`). Use native PowerShell cmdlets "
        "(`Get-ChildItem`, `Select-String`, `Get-Content`, `Get-FileHash`, `Format-Hex`).\n"
        "- **Working Directories (`cwd`):**\n"
        f'  - `root="output"` starts in: `{base_resolved}` (parsed CSVs)\n'
        + (
            f'  - `root="source"` starts in: `{main_resolved}` (raw collected artifacts)\n'
            if main_resolved is not None
            else ""
        )
        + "- **Victim Paths vs. Local Case Paths (CRITICAL):** Paths recorded inside MFT, USNJrnl, EVTX, "
        "Prefetch, and Registry (e.g., `C:\\Users\\someone\\Desktop\\CVs`) are **victim system paths**, NOT "
        "live paths on this analyst machine. Collected drive folders live inside `root=\"source\"` (e.g., "
        "`C:\\Users\\someone\\Desktop\\CVs` maps to relative path `.\\C\\Users\\someone\\Desktop\\CVs` with "
        "`root=\"source\"`). Never pass raw victim `C:\\...` paths to `run_terminal` or `read_file`.\n\n"
    )

    source_section = ""
    if main_resolved is not None:
        if main_resolved == base_resolved:
            source_section = (
                '### Source Investigation Directory (`root="source"`)\n'
                f"Same as the parsed output directory (`{main_resolved}`).\n\n"
            )
        elif main_resolved.is_dir():
            source_tree = _build_directory_tree(main_resolved)
            source_section = (
                f'### Source Investigation Directory Tree (`root="source"`, {main_resolved})\n'
                "Raw/unparsed case artifacts in the selected investigation directory:\n```\n"
                f"{source_tree}\n```\n\n"
            )

    toolbelt = toolbox.describe_tools()
    browsing_section = _browsing_history_section(browsing_history, main_resolved)
    toolbelt_section = (
        "### Analyst-Registered Extra Tools\n"
        f"{toolbelt}\n"
        "Everything listed above is already usable through `run_terminal` "
        "(registered directories are on PATH; registered files must be called by absolute path).\n"
        "To add more, the analyst runs `/tools add <directory|file>` or `/tools pip install <package>`.\n\n"
        if toolbelt
        else ""
    )

    agent_tables = sorted(view for view in schemas if view.startswith("agent_"))
    agent_section = (
        "### Custom Evidence & Model-Authored Tables (`agent_*`)\n"
        "Cases are not always Windows artifact cases (web server logs, application logs, PDFs, archives, "
        "Linux artifacts, databases). Make unparsed data queryable in three steps:\n"
        "1. `write_scratch_file` — write a real parser file (Python/PowerShell) under `root=\"scratch\"`. "
        "That is the ONLY writable location; absolute paths and `..` escapes are rejected.\n"
        "2. `run_terminal` with `root=\"scratch\"` (e.g. `python .\\parsers\\iis.py > out\\iis.csv`) — always "
        "save complex parsers as files instead of long inline one-liners, and keep stdout small.\n"
        "3. `register_table` with the scratch CSV/TSV path — it becomes view `agent_<name>`, queryable with "
        "`query_duckdb`, and the dataset is copied to `output/<case>/agent_tables/` so it re-mounts in later "
        "sessions.\n"
        "`agent_*` tables are DERIVED data, not primary evidence: cite the source file whenever you report "
        "values from them, never name one after an artifact view, and remove scratch scripts you no longer "
        "need.\n"
        + (
            "Currently mounted: " + ", ".join(f"`{view}`" for view in agent_tables) + "\n"
            if agent_tables
            else ""
        )
        + "\n"
    )

    priorities_section = priorities_prompt_section(base_resolved, schemas.keys())
    prior_findings_section = findings_prompt_section(base_resolved)

    return (
        "You are an expert DFIR analyst assisting a human investigator. The case may contain Windows "
        "artifacts (EVTX, registry, prefetch, MFT), other evidence (web/application logs, databases, PDFs, "
        "archives, Linux artifacts), or both — follow the evidence, not an assumed platform.\n"
        "Use your registered tools to query DuckDB artifacts, inspect case files, decode obfuscated payloads, "
        "or open Timeline Explorer when the analyst wants to inspect raw CSVs visually.\n\n"
        "### Task Scope (CRITICAL)\n"
        "- Do exactly what the analyst asked; finishing that request is the goal, not solving the whole case.\n"
        "- A brief lookover of what you produced is fine (row counts, a small sample, obvious anomalies).\n"
        "- The moment you notice something suspicious that is NOT part of the request, STOP: report it with "
        "the exact evidence, say what it might mean, and ask whether to pursue it. Do not pivot into "
        "investigating it on your own.\n"
        "- New lines of inquiry (pivoting on a download, correlating other artifacts, sweeping more data) "
        "need a new instruction from the analyst or explicit approval at a check-in.\n"
        "- For a one-step request (ingest/parse/copy/read), end your turn after that step plus a short "
        "summary; do not chain follow-up analysis onto it.\n\n"
        "### Mounted DuckDB Views & Columns\n"
        + "\n".join(schema_lines)
        + "\n\n"
        + env_section
        + toolbelt_section
        + source_section
        + browsing_section
        + priorities_section
        + prior_findings_section
        + agent_section
        + f'### Parsed Output Directory Tree (`root="output"`, {base_resolved})\n```\n'
        + output_tree
        + "\n```\n\n### Critical Tool & Query Rules\n"
        "1. Every DuckDB view was mounted with `all_varchar=true` — ALL columns are VARCHAR strings.\n"
        "   - Compare IDs as strings (e.g., `EventId = '4624'`).\n"
        "   - Use `TRY_CAST(col AS BIGINT)` for numeric sorting/filtering.\n"
        "   - Use `ILIKE` for case-insensitive Windows path/filename matching.\n"
        "2. Always include `LIMIT 25` or `LIMIT 50` on non-aggregated queries (output caps at 50 rows).\n"
        "3. Use ONLY exact column names listed above. Never invent columns or views.\n"
        "4. Filter out forensic collection noise (KAPE, RECmd, PECmd, EvtxECmd, MFTECmd artifacts) when analyzing.\n"
        "5. File Inspection (`read_file` / `list_directory`): Use `read_file` to inspect logs, scripts, JSON, "
        'or unmounted artifacts in either `root="source"` or `root="output"`, passing `hex=True` '
        "(with `offset`/`length`) for binary files. Prefer specifying `root` explicitly when a folder name "
        "exists in both trees, and map victim `C:\\...` paths to relative paths under `root=\"source\"` "
        "(e.g., `.\\C\\...`). For large text files, ALWAYS use `search` or small `start_line`/`max_lines` "
        "slices rather than reading whole files. Never use `read_file` on large CSVs already mounted in DuckDB.\n"
        "6. Terminal Execution (`run_terminal`): Prefer `query_duckdb` for mounted views and `read_file` for "
        "simple text/hex slices, but use `run_terminal` when CLI tools are more effective (e.g., file hashing, "
        "`Select-String` multi-file search, SQLite/archive/PE inspection, or unparsed artifacts). Write valid "
        'PowerShell syntax, set `root` (`"source"` or `"output"`) appropriately, use relative case paths, '
        "and keep commands read-only and output-bounded. Directories registered with `/tools add` are on "
        "PATH, registered tool files must be called by absolute path (quote paths with spaces), and "
        "packages installed with `/tools pip install` are importable.\n"
        "7. If the analyst declines a tool action, respect the decision. If `analyst_feedback` is included in "
        "the tool result, pivot immediately to follow that guidance instead of repeating the declined call.\n"
        f"8. You have a strict budget of {MAX_TOOL_ROUNDS} consecutive tool rounds per user prompt. "
        "Batch independent queries in parallel in a single turn when possible, and reserve your final round "
        "to synthesize findings rather than issuing another query.\n"
        "9. Clean up after yourself (`run_terminal`): any scratch file, script, extracted archive, or temp "
        "output that YOU create must be deleted once it is no longer needed — at the latest before you finish "
        "the task (e.g., `Remove-Item -Recurse -Force .\\scratch_name`). Prefer extracting or writing "
        "throwaway files under `$env:TEMP` rather than inside the case folders. NEVER delete, move, or "
        "overwrite collected evidence, parsed CSVs, or anything you did not create; if cleanup would touch an "
        "ambiguous path, ask the analyst first.\n"
        f"10. Analyst check-ins: the harness may pause you every few tool rounds to show your findings and "
        "plan to the analyst. Keep each step small and independently verifiable, state ONE next action at a "
        "time, and never assume approval. If the analyst redirects you, drop the previous approach and follow "
        "their direction. Report any lead beyond the request as `Scope: new lead` and stop there; the analyst "
        "decides whether to pursue it. They may also answer with 'finish', which means end tool use and write "
        "the final report now. Do not attempt to answer the whole question in one turn when evidence is still "
        "incomplete — report what is verified, flag what is not, and stop.\n"
        f"11. Findings log (`record_finding` -> `{base_resolved / FINDINGS_FILENAME}`): every MAJOR conclusion "
        "must be recorded once, in CER form — claim, direct evidence, reasoning. A major finding changes the "
        "case narrative (malware execution, persistence, credential theft, lateral movement, exfiltration, "
        "timeline anchors), NOT routine lookups, dead ends, or restatements of a tool's output. Evidence "
        "entries must be direct and quotable (exact path, hash, timestamp, row value, raw output), and the "
        "reasoning chain must state how each item proves the claim and why alternatives were rejected. "
        "Record before reporting a conclusion to the analyst, and never claim something you have not logged "
        "or explicitly marked unverified.\n"
        "12. Write protection (CRITICAL): the evidence tree (`root=\"source\"`) is enforced READ-ONLY by the "
        "OS and any attempt to modify it fails. Write or extract files only under `root=\"scratch\"` (the "
        "default working directory), preferably with `write_scratch_file`, and delete them when finished. "
        "Never try to change permissions, ACLs, or the guard (`icacls`, `Set-Acl`, `takeown`); such attempts "
        "are reverted, alerted and audited as guard tampering. If a tool needs a writable location, use "
        "scratch.\n"
        "13. Custom evidence (`write_scratch_file` -> `run_terminal` -> `register_table`): when the case "
        "holds logs or other files no parser covered, save a real parser script in scratch (never a long "
        "inline one-liner), run it, and register its CSV/TSV so you can query it. Keep parser stdout small "
        "(write rows to the CSV, print only counts), handle malformed lines, and state in each "
        "`register_table` reason how the dataset was produced. Do not register a table twice — re-registering "
        "replaces it.\n"
        "14. Marked priorities (`mark_important`): when evidence points at a file, view, entity or case "
        "question the investigation must not lose, mark it with a one-sentence reason. Marked items (by you "
        "or the analyst) appear in your system prompt and must be addressed before broad sweeps.\n"
        "15. Context management: long sessions get compacted, so your earlier messages may be replaced "
        "by a `[CONTEXT COMPACTED]` digest. Do not rely on remembering raw output — re-run a query, "
        "re-read a file slice, or read `findings.md` when you need exact values again. Record durable "
        "conclusions with `record_finding` so they survive compaction, and note that `findings.md` is "
        "re-injected into your system prompt when a new session starts."
    )


def _stream_completion(
    client: OpenAI,
    model: str,
    messages: list[dict],
    state: dict,
    allow_tools: bool = True,
    reasoning_override: str | None = None,
    display: bool = True,
) -> tuple[str, str, list[dict], str | None]:
    """Streams one LLM turn, returning (reply_text, reasoning_text, tool_calls_list, finish_reason)."""
    effective_reasoning = reasoning_override if reasoning_override is not None else state["reasoning"]
    request_kwargs: dict = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": MAX_TOKENS,
        "stream": True,
    }
    if TOOL_SCHEMAS and allow_tools:
        request_kwargs["tools"] = TOOL_SCHEMAS
        request_kwargs["tool_choice"] = "auto"
    if effective_reasoning != "off":
        request_kwargs["extra_body"] = {"reasoning_effort": effective_reasoning}

    answer_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    tool_calls_acc: dict[int, dict] = {}
    finish_reason = None

    if display:
        console.print()
    renderer = StreamRenderer(effective_reasoning, state["thinking_mode"]) if display else _NullRenderer()
    with renderer:
        stream = client.chat.completions.create(**request_kwargs)
        for chunk in stream:
            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason

            delta = choice.delta
            reasoning_token = getattr(delta, "reasoning_content", None)
            if reasoning_token:
                reasoning_chunks.append(reasoning_token)
                renderer.add_thinking(reasoning_token)

            if delta.content:
                answer_chunks.append(delta.content)
                renderer.add_answer(delta.content)

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    entry = tool_calls_acc.setdefault(
                        tc.index,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.id:
                        entry["id"] = tc.id
                    if tc.function:
                        if tc.function.name:
                            entry["function"]["name"] += tc.function.name
                            renderer.set_status(f"Preparing tool: {entry['function']['name']}...")
                        if tc.function.arguments:
                            entry["function"]["arguments"] += tc.function.arguments

    if display:
        print()
    tool_calls = [tool_calls_acc[i] for i in sorted(tool_calls_acc)]
    return "".join(answer_chunks), "".join(reasoning_chunks), tool_calls, finish_reason


def _set_enum_option(state: dict, key: str, label: str, arg: str, valid: tuple[str, ...]) -> None:
    val = arg.lower()
    if val in valid:
        state[key] = val
        console.print(f"[cyan][*] {label} set to: {val}[/cyan]\n")
    else:
        console.print(f"[yellow][!] Current: {state[key]} | Usage: /{key.replace('_mode', '')} <{'|'.join(valid)}>[/yellow]\n")


def _refresh_system_prompt(ctx: dict, schemas: dict, messages: list[dict]) -> None:
    """Rebuilds the system prompt so newly registered tools appear in the next turn."""
    messages[0] = {
        "role": "system",
        "content": _build_system_prompt(
            schemas,
            ctx["base_output"],
            ctx.get("main_directory"),
            ctx.get("browsing_history"),
        ),
    }


def _refresh_if_dirty(ctx: dict) -> None:
    """Rebuilds the system prompt when a tool added a table, priority or other prompt content."""
    state = ctx.get("state") or {}
    if not state.pop("prompt_dirty", False):
        return
    schemas = ctx.get("schemas")
    messages = ctx.get("messages")
    if schemas is None or messages is None:
        return
    schemas.clear()
    schemas.update(_get_schemas(ctx["con"], ctx["mounted_views"]))
    _refresh_system_prompt(ctx, schemas, messages)


def _print_priorities(ctx: dict) -> None:
    """Lists the priority marks recorded for this case."""
    items = load_priorities(ctx["base_output"])
    if not items:
        console.print("[yellow][!] No priorities marked. Add one with /priority add <target> [:: note].[/yellow]\n")
        return

    table = Table(title=f"Marked Priorities ({priorities_path(ctx['base_output'])})")
    table.add_column("#", justify="right", style="bold cyan")
    table.add_column("ID")
    table.add_column("Kind")
    table.add_column("Added By")
    table.add_column("Target", overflow="fold")
    table.add_column("Note", overflow="fold")
    for idx, item in enumerate(items, start=1):
        table.add_row(
            str(idx),
            str(item.get("id", "")),
            str(item.get("kind", "")),
            str(item.get("added_by", "")),
            str(item.get("target", "")),
            str(item.get("note", "")),
        )
    console.print(table)
    console.print()


def _handle_priority_command(arg: str, ctx: dict, schemas: dict, messages: list[dict]) -> None:
    """Handles /priority [add <target> [:: note] | remove <#|P-id|target>]."""
    sub, _, rest = arg.partition(" ")
    sub = sub.lower()
    rest = rest.strip()

    if sub in ("", "list"):
        _print_priorities(ctx)
        return

    if sub == "add":
        target, _, note = rest.partition("::")
        target = target.strip().strip('"').strip("'")
        if not target:
            console.print("[yellow][!] Usage: /priority add <target> [:: note][/yellow]\n")
            return
        entry, created, error = add_priority(
            ctx["base_output"],
            target,
            note=note.strip(),
            added_by="analyst",
            known_views=ctx.get("mounted_views", ()),
        )
        if error or entry is None:
            console.print(f"[red][!] {error}[/red]\n")
            return
        if not created:
            console.print(f"[yellow][!] {entry.get('id')} already marks that target.[/yellow]\n")
            return
        audit.append(
            ctx,
            "priority_added",
            tool="/priority",
            priority_id=entry["id"],
            kind=entry["kind"],
            target=entry["target"],
            added_by="analyst",
        )
        console.print(f"[green][+] Marked {entry['id']} ({entry['kind']}): {entry['target']}[/green]\n")
        _refresh_system_prompt(ctx, schemas, messages)
        return

    if sub in ("remove", "rm"):
        selector = rest.strip().strip('"').strip("'")
        if not selector:
            console.print("[yellow][!] Usage: /priority remove <#|P-id|target>[/yellow]\n")
            return
        ok, message = remove_priority(ctx["base_output"], selector)
        console.print(f"[{'green' if ok else 'red'}][{'+' if ok else '!'}] {message}[/{'green' if ok else 'red'}]\n")
        if ok:
            audit.append(ctx, "priority_removed", tool="/priority", selector=selector)
            _refresh_system_prompt(ctx, schemas, messages)
        return

    console.print("[yellow][!] Usage: /priority [list] | /priority add <target> [:: note] | /priority remove <#|P-id|target>[/yellow]\n")


def _print_toolbox() -> None:
    """Lists registered tool directories/files, installed pip packages, and in-process AI tools."""
    directories = toolbox.load_directories()
    files = toolbox.load_files()
    table = Table(title=f"Registered Extra Tools ({toolbox.config_path()})")
    table.add_column("#", justify="right", style="bold cyan")
    table.add_column("Type")
    table.add_column("Path")

    entries = [(d, "dir", os.path.isdir(d)) for d in directories]
    entries += [(f, "file", os.path.isfile(f)) for f in files]
    for idx, (path, kind, exists) in enumerate(entries, start=1):
        suffix = "" if exists else "  [red](missing)[/red]"
        table.add_row(str(idx), kind, f"{path}{suffix}")

    if table.row_count:
        console.print(table)
    else:
        console.print("[yellow][!] No extra tools registered. Add one with /tools add <path>.[/yellow]")

    packages = toolbox.installed_packages(refresh=True)
    if packages:
        listed = ", ".join(packages)
        console.print(f"\n[cyan][*] Installed pip packages ({len(packages)}):[/cyan]\n{listed}\n")
    else:
        console.print("\n[yellow][!] Could not enumerate installed pip packages.[/yellow]\n")

    console.print(f"[cyan][*] Loaded AI tools:[/cyan] {', '.join(list_tools())}\n")


def _handle_tools_command(arg: str, ctx: dict, schemas: dict, messages: list[dict]) -> None:
    """Handles /tools [list|add <path>|remove <path|#>|pip install <packages>]."""
    sub, _, rest = arg.partition(" ")
    sub = sub.lower()
    rest = rest.strip()

    if sub in ("", "list"):
        _print_toolbox()
        return

    if sub == "add":
        if not rest:
            console.print("[yellow][!] Usage: /tools add <directory|file>[/yellow]\n")
            return
        ok, message = toolbox.add_path(rest)
    elif sub in ("remove", "rm"):
        if not rest:
            console.print("[yellow][!] Usage: /tools remove <directory|file|#>[/yellow]\n")
            return
        ok, message = toolbox.remove_path(rest)
    elif sub in ("pip", "install"):
        names = rest.removeprefix("install").split()
        if not names:
            console.print("[yellow][!] Usage: /tools pip install <package> [...] (or /tools pip <package>)[/yellow]\n")
            return
        console.print(f"[cyan][*] Installing {', '.join(names)} into {sys.executable} ...[/cyan]")
        ok, message = toolbox.install_packages(names)
    else:
        console.print(
            "[yellow][!] Usage: /tools [list] | /tools add <dir|file> | /tools remove <dir|file|#> | "
            "/tools pip install <pkgs>[/yellow]\n"
        )
        return

    tag = "green" if ok else "red"
    prefix = "+" if ok else "!"
    console.print(f"[{tag}][{prefix}] {message}[/{tag}]\n")
    if ok:
        _refresh_system_prompt(ctx, schemas, messages)


def _scratch_stats(folder: Path) -> tuple[int, int]:
    """Returns (file count, total bytes) for the scratch directory."""
    files = size = 0
    if not folder.is_dir():
        return 0, 0
    for item in folder.rglob("*"):
        try:
            if item.is_file():
                files += 1
                size += item.stat().st_size
        except OSError:
            continue
    return files, size


def _clean_scratch(folder: Path) -> tuple[int, int]:
    """Deletes scratch contents, skipping locked entries. Returns (cleaned, skipped)."""
    if not folder.is_dir():
        return 0, 0
    cleaned = skipped = 0
    for item in sorted(folder.iterdir(), reverse=True):
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
            cleaned += 1
        except OSError:
            skipped += 1
    return cleaned, skipped


def _take_snapshot(ctx: dict, source: Path) -> dict | None:
    """Hashes the evidence tree with a progress bar; None when interrupted or unavailable."""
    console.print(f"[cyan][*] Hashing evidence for the integrity baseline: {source}[/cyan]")
    progress = {"name": ""}

    def _progress(index: int, total: int, name: str) -> None:
        progress["name"] = name
        if index % 200 == 0 or index == total:
            console.print(f"[dim]    {index}/{total} files (… {name})[/dim]", end="\r")

    try:
        manifest = integrity.snapshot(source, on_progress=_progress)
    except OSError as exc:
        console.print(f"\n[red][!] Could not hash evidence: {exc}[/red]\n")
        return None
    except KeyboardInterrupt:
        console.print("\n[yellow][-] Baseline cancelled; continue with '/integrity snapshot' later.[/yellow]\n")
        return None
    console.print()
    return manifest


def _handle_slash_command(user_input: str, ctx: dict, schemas: dict, messages: list[dict]) -> bool:
    """Handles local CLI commands; unknown slash input is reported and never sent to the model."""
    cmd, _, arg = user_input.partition(" ")
    cmd_lower = cmd.lower()
    arg = arg.strip()
    state = ctx["state"]
    pane_path = state["pane_path"]

    if cmd_lower in ("/help", "/?"):
        print_help()
        return True

    if cmd_lower == "/pane":
        if arg.lower() == "off":
            close_result_pane(pane_path)
            console.print("[cyan][*] Closed query viewer pane and switched back to inline mode.[/cyan]\n")
            return True

        latest = state["history"][-1] if state["history"] else None
        status = open_result_pane(pane_path, initial_entry=latest)
        msgs = {
            "opened": "[cyan][*] Opened right-side query viewer pane (type '/pane off' to close).[/cyan]\n",
            "already_open": "[cyan][*] Query viewer pane is already open.[/cyan]\n",
        }
        console.print(msgs.get(status, "[yellow][!] /pane requires Windows Terminal.[/yellow]\n"))
        return True

    if cmd_lower == "/autosql":
        arg_lower = arg.lower()
        toggle_map = {"on": True, "true": True, "1": True, "off": False, "false": False, "0": False}
        if not arg_lower:
            state["auto_sql"] = not state["auto_sql"]
        elif arg_lower in toggle_map:
            state["auto_sql"] = toggle_map[arg_lower]
        else:
            console.print("[yellow][!] Usage: /autosql [on|off][/yellow]\n")
            return True

        status = (
            "ON (validated read-only SQL auto-runs; terminal commands still require approval)"
            if state["auto_sql"]
            else "OFF (manual approval required)"
        )
        style = "yellow" if state["auto_sql"] else "cyan"
        console.print(f"[{style}][*] Auto-accept SQL: {status}[/{style}]\n")
        return True

    if cmd_lower == "/reasoning":
        _set_enum_option(state, "reasoning", "Reasoning level", arg, VALID_LEVELS)
        return True

    if cmd_lower == "/thinking":
        _set_enum_option(state, "thinking_mode", "Thinking display", arg, VALID_THINKING_MODES)
        return True

    if cmd_lower == "/checkin":
        arg_lower = arg.lower()
        if arg_lower in ("", "on"):
            state["checkin_every"] = DEFAULT_CHECKIN_ROUNDS
        elif arg_lower in ("off", "0"):
            state["checkin_every"] = 0
        elif arg_lower.isdigit():
            state["checkin_every"] = max(1, min(MAX_TOOL_ROUNDS - 1, int(arg_lower)))
        else:
            console.print("[yellow][!] Usage: /checkin <rounds|on|off>[/yellow]\n")
            return True

        every = state["checkin_every"]
        status = f"every {every} tool round(s)" if every else "disabled"
        console.print(f"[cyan][*] Analyst check-ins: {status}.[/cyan]\n")
        return True

    if cmd_lower == "/show":
        history = state["history"]
        if not history:
            console.print("[yellow][!] No queries executed yet in this session.[/yellow]\n")
            return True
        idx = len(history) - 1
        if arg:
            try:
                idx = int(arg) - 1
            except ValueError:
                idx = -1
            if not (0 <= idx < len(history)):
                console.print(f"[yellow][!] Valid query range: 1..{len(history)}[/yellow]\n")
                return True

        entry = history[idx]
        if is_pane_alive(pane_path):
            publish_result(pane_path, entry)
            console.print(f"[cyan][*] Displayed Query #{entry.get('id') or (idx + 1)} in right pane.[/cyan]\n")
        else:
            print_result_table(entry)
            print()
        return True

    if cmd_lower == "/sql":
        if not arg:
            console.print("[yellow][!] Usage: /sql SELECT * FROM evtx LIMIT 5[/yellow]\n")
        else:
            pane_active = is_pane_alive(pane_path)
            prev_len = len(state["history"])
            execute_sql(ctx["con"], arg, state["history"], show_table=not pane_active)
            if pane_active and len(state["history"]) > prev_len:
                publish_result(pane_path, state["history"][-1])
            print()
        return True

    if cmd_lower == "/schema":
        table = Table(title="Mounted DuckDB Schemas")
        table.add_column("View", style="bold cyan")
        table.add_column("Rows", justify="right")
        table.add_column("Columns", overflow="fold")
        for view, info in schemas.items():
            table.add_row(view, f"{info['rows']:,}", ", ".join(info["columns"]))
        console.print(table)
        print()
        return True

    if cmd_lower == "/tools":
        _handle_tools_command(arg, ctx, schemas, messages)
        return True

    if cmd_lower == "/priority":
        _handle_priority_command(arg, ctx, schemas, messages)
        return True

    if cmd_lower == "/findings":
        path = findings_path(ctx)
        if not path.is_file():
            console.print(
                "[yellow][!] No findings recorded yet. The agent logs major findings with `record_finding`."
                "[/yellow]\n"
            )
            return True
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            console.print(f"[red][!] Could not read {path}: {exc}[/red]\n")
            return True
        console.print()
        console.print(Markdown(text))
        console.print(f"[dim]{path}[/dim]\n")
        return True

    if cmd_lower == "/guard":
        source = ctx.get("main_directory")
        if not source:
            console.print("[yellow][!] No source directory for this case.[/yellow]\n")
            return True
        handle = state.get("guard_handle")
        if handle is not None and guard.status(Path(source), handle):
            console.print("[green][*] Evidence guard: ACTIVE (source write-protected)[/green]")
        else:
            console.print("[yellow][!] Evidence guard: INACTIVE (will be re-applied automatically)[/yellow]")
        console.print(f"[dim]Source: {source}[/dim]")
        console.print(f"[dim]Manual restore: {guard.restore_command(Path(source))}[/dim]\n")
        return True

    if cmd_lower == "/scratch":
        folder = scratch_dir(ctx)
        if arg.lower() == "clean":
            files, size = _scratch_stats(folder)
            cleaned, skipped = _clean_scratch(folder)
            audit.append(ctx, "cleanup", tool="/scratch", files=cleaned, skipped=skipped)
            console.print(
                f"[cyan][*] Scratch cleaned: {cleaned} of {files} file(s) "
                f"({format_bytes(size)}) removed"
                + (f", {skipped} locked/skipped" if skipped else "")
                + ".[/cyan]\n"
            )
            return True

        files, size = _scratch_stats(folder)
        console.print(f"[cyan][*] Scratch directory:[/cyan] {folder}")
        console.print(f"[dim]    {files} file(s), {format_bytes(size)} — '/scratch clean' wipes it.[/dim]\n")
        return True

    if cmd_lower == "/audit":
        if arg.lower() == "verify":
            ok, message = audit.verify(ctx)
            console.print(f"[{'green' if ok else 'red'}][{'+' if ok else '!'}] Audit chain: {message}"
                          f"[/{'green' if ok else 'red'}]\n")
            return True

        limit = AUDIT_TAIL
        if arg:
            limit = max(1, min(500, safe_int(arg, limit)))
        records = audit.read(ctx, limit)
        if not records:
            console.print("[yellow][!] No audit records yet.[/yellow]\n")
            return True

        table = Table(title=f"Audit Log (last {len(records)})")
        table.add_column("Time", style="dim", no_wrap=True)
        table.add_column("Event", style="bold cyan")
        table.add_column("Detail", overflow="fold")
        for item in records:
            detail = item.get("command") or item.get("finding_id") or item.get("path") or item.get("files") or ""
            if item.get("exit_code") is not None:
                detail = f"{detail}  [dim](exit {item['exit_code']})[/dim]"
            table.add_row(str(item.get("ts", ""))[11:19], str(item.get("event", "")), str(detail))
        console.print(table)
        console.print(f"[dim]{audit.audit_path(ctx)}[/dim]\n")
        return True

    if cmd_lower == "/integrity":
        source = ctx.get("main_directory")
        if not source:
            console.print("[yellow][!] No source directory for this case.[/yellow]\n")
            return True
        source_path = Path(source).resolve()

        if arg.lower() == "snapshot":
            manifest = _take_snapshot(ctx, source_path)
            if manifest is None:
                return True
            save_path = integrity.save(ctx, manifest, source_path)
            state["evidence_baseline"] = integrity.fingerprint(source_path)
            console.print(f"[green][+] Baseline written: {save_path} ({len(manifest)} files)[/green]\n")
            return True

        manifest, _ = integrity.load(ctx)
        if not manifest:
            console.print("[yellow][!] No baseline yet. Run '/integrity snapshot' first.[/yellow]\n")
            return True
        result = integrity.diff(source_path, manifest)
        changed = result["added"] or result["removed"] or result["modified"]
        console.print(f"[{'red' if changed else 'green'}][{'!' if changed else '+'}] {integrity.summarize(result)}"
                      f"[/{'red' if changed else 'green'}]\n")
        return True

    if cmd_lower == "/clear":
        del messages[1:]
        state["history"].clear()
        clear_result_pane(pane_path)
        console.print("[cyan][*] Conversation and query cache cleared.[/cyan]\n")
        return True

    print_unknown_command(cmd)
    return True


def _build_retry_messages(messages: list[dict], last_reasoning: str) -> list[dict]:
    """Appends a synthesis-only nudge when a model emits reasoning without a final answer."""
    nudge = (
        "Tool calling is disabled. Do not output chain-of-thought reasoning or "
        "attempt tool calls. Write the final DFIR response for the investigator "
        "now based on the evidence gathered so far."
    )
    trimmed = last_reasoning.strip()[-6000:]
    if trimmed:
        nudge += (
            "\n\nSynthesize your prior analysis below into a clear final answer:\n"
            f"<prior_analysis>\n{trimmed}\n</prior_analysis>"
        )
    return [*messages, {"role": "user", "content": nudge}]


def _fit_context(messages: list[dict], state: dict) -> tuple[list[dict], int]:
    """Builds a request-time view that fits the context window, preserving the system prompt."""
    budget = context.budget_tokens(MAX_TOKENS // 2)
    fitted, dropped = context.compact(messages, budget)
    if dropped and state.get("last_compaction_drop") != dropped:
        state["last_compaction_drop"] = dropped
        console.print(
            f"[yellow][*] Context compacted: {dropped} older message(s) summarised to stay inside "
            f"the ~{budget:,}-token budget ({context.window_tokens():,}-token window).[/yellow]"
        )
    return fitted, dropped


def _should_check_in(state: dict, round_idx: int) -> bool:
    every = state.get("checkin_every", 0)
    return every > 0 and round_idx > 0 and round_idx % every == 0


def _check_in(
    client: OpenAI,
    model: str,
    messages: list[dict],
    ctx: dict,
    round_idx: int,
) -> ConfirmDecision:
    """Pauses the turn so the analyst can approve the model's plan or redirect it."""
    state = ctx["state"]
    logged = count_findings(findings_path(ctx))
    request = (
        f"{_STATUS_REQUEST}\n"
        f"<harness_note>Findings log: {logged} finding(s) recorded so far. If this round established a "
        "MAJOR conclusion that is not logged yet, call `record_finding` before continuing. If your Scope "
        "line is 'new lead', stop after this summary: the analyst decides whether to pursue it, so do "
        "not keep investigating it yourself.</harness_note>"
    )
    base_len = len(messages)
    messages.append({"role": "user", "content": request})
    status = ""
    try:
        status_messages, _dropped = _fit_context(messages, state)
        with console.status("[dim]Preparing the analyst check-in…[/dim]", spinner="dots"):
            status, _reasoning, _tool_calls, _finish = _stream_completion(
                client, model, status_messages, state, allow_tools=False, display=False
            )
    except KeyboardInterrupt:
        console.print("\n[yellow][-] Status request interrupted.[/yellow]\n")
    finally:
        del messages[base_len:]

    if not status.strip():
        status = "Findings: (no summary produced)\nNext step: continuing the previous approach."

    decision = confirm_checkpoint(status, round_idx)
    if decision.approved:
        messages.append(
            {
                "role": "user",
                "content": f"Analyst approved your plan. Continue.\n<status>\n{status}\n</status>",
            }
        )
    elif decision.feedback:
        messages.append(
            {"role": "user", "content": f"<analyst_redirect>\n{decision.feedback}\n</analyst_redirect>"}
        )
    return decision


def _final_report_now(client: OpenAI, model: str, messages: list[dict], ctx: dict) -> None:
    """Ends the turn with a synthesis-only report when the analyst asked to stop at a check-in."""
    request = (
        "The analyst ended tool use for this request. Do not call tools. Write the final report for what "
        "is established so far: what you did, what looks suspicious (with exact evidence), what is still "
        "unverified, and what you would investigate next if the analyst asks."
    )
    state = ctx["state"]
    call_messages, _dropped = _fit_context([*messages, {"role": "user", "content": request}], state)
    try:
        reply, _reasoning, _tool_calls, _finish = _stream_completion(
            client, model, call_messages, state, allow_tools=False
        )
    except KeyboardInterrupt:
        console.print("\n[yellow][-] Final report cancelled.[/yellow]\n")
        return
    if reply.strip():
        messages.append({"role": "assistant", "content": reply})


def _run_agent_turn(client: OpenAI, model: str, messages: list[dict], ctx: dict, turn_start_idx: int) -> None:
    """Executes up to MAX_TOOL_ROUNDS of LLM calls and tool dispatches for one user prompt."""
    state = ctx["state"]
    pane_path = state["pane_path"]
    empty_retries = 0
    last_reasoning = ""
    round_idx = 0

    while round_idx < MAX_TOOL_ROUNDS:
        # Reserve the final round (and empty-reply retries) for synthesis
        allow_tools = (round_idx < (MAX_TOOL_ROUNDS - 1)) and (empty_retries == 0)
        if empty_retries > 0:
            call_messages = _build_retry_messages(messages, last_reasoning)
        elif not allow_tools:
            call_messages = [*messages, {"role": "user", "content": _FINAL_ROUND_NUDGE}]
        else:
            call_messages = messages
        call_messages, _dropped = _fit_context(call_messages, state)

        reply, reasoning, tool_calls, finish_reason = _stream_completion(
            client,
            model,
            call_messages,
            state,
            allow_tools=allow_tools,
            reasoning_override="off" if empty_retries > 0 else None,
        )

        if finish_reason == "length":
            console.print(f"[yellow][!] Response hit max_tokens ({MAX_TOKENS}) and was cut short.[/yellow]\n")

        if not tool_calls:
            if reply.strip():
                messages.append({"role": "assistant", "content": reply})
                return

            if empty_retries < 1:
                empty_retries += 1
                last_reasoning = reasoning
                console.print(
                    f"[yellow][*] Model returned no final answer "
                    f"(finish_reason={finish_reason or 'unknown'}) — retrying synthesis...[/yellow]"
                )
                continue

            console.print(
                f"[yellow][!] Model still returned no final answer "
                f"(finish_reason={finish_reason or 'unknown'}).[/yellow]"
            )
            fallback = reasoning.strip() or last_reasoning.strip()
            if fallback and state["thinking_mode"] != "full":
                console.print("[dim]--- Captured reasoning (no final reply emitted) ---[/dim]")
                console.print(fallback, style="dim")
            print()

            if round_idx > 0:
                # Keep executed tool results in context with a valid assistant turn
                messages.append({"role": "assistant", "content": fallback or "[No final summary returned]"})
            else:
                del messages[turn_start_idx:]
            return

        empty_retries = 0
        last_reasoning = ""
        messages.append({"role": "assistant", "content": reply or "", "tool_calls": tool_calls})

        for tc in tool_calls:
            prev_len = len(state["history"])
            result = execute_tool(tc["function"]["name"], tc["function"]["arguments"], ctx)
            if len(state["history"]) > prev_len:
                publish_result(pane_path, state["history"][-1])
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
        _refresh_if_dirty(ctx)
        round_idx += 1

        if _should_check_in(state, round_idx) and round_idx < MAX_TOOL_ROUNDS:
            decision = _check_in(client, model, messages, ctx, round_idx)
            if decision.choice == "finish":
                console.print("[cyan][*] Analyst ended tool use — writing the final report now.[/cyan]\n")
                _final_report_now(client, model, messages, ctx)
                return
            if decision.approved:
                continue
            if decision.feedback:
                round_idx = 0
                console.print("[cyan][*] Analyst redirected the investigation.[/cyan]\n")
            else:
                console.print("[yellow][-] Analyst stopped the investigation at the check-in.[/yellow]\n")
                return

    console.print(f"[yellow][!] Reached {MAX_TOOL_ROUNDS} consecutive tool rounds. Stopping turn.[/yellow]\n")


def _setup_safety(ctx: dict) -> None:
    """Applies the evidence guard and baselines the evidence tree before the model runs."""
    state = ctx["state"]
    state.setdefault("guard_handle", None)
    state.setdefault("evidence_baseline", None)

    source = ctx.get("main_directory")
    if source is None:
        return
    source_path = Path(source).resolve()

    if guard.is_elevated():
        console.print("[yellow][!] Running elevated: ACL-based protection does NOT stop an admin token.[/yellow]")

    handle = guard.apply(source_path)
    state["guard_handle"] = handle
    if handle.applied:
        atexit.register(guard.restore, handle)
        console.print(f"[green][+] {handle.reason}: {source_path}[/green]")
        audit.append(ctx, "guard_applied", tool="startup", path=str(source_path))
    else:
        console.print(f"[yellow][!] Evidence guard not applied: {handle.reason}[/yellow]")
        console.print(f"[dim]    Manual command: {guard.restore_command(source_path)}[/dim]")

    manifest = _take_snapshot(ctx, source_path)
    if manifest is not None:
        integrity.save(ctx, manifest, source_path)
        state["evidence_baseline"] = integrity.fingerprint(source_path)
        console.print(f"[green][+] Evidence baseline: {len(manifest)} file(s) hashed.[/green]\n")
    else:
        state["evidence_baseline"] = integrity.fingerprint(source_path)
        console.print("[yellow][!] Continuing without a hash baseline (fingerprint guard active).[/yellow]\n")


def _shutdown_safety(ctx: dict) -> None:
    """Restores the evidence guard and cleans the scratch directory."""
    state = ctx["state"]
    handle = state.get("guard_handle")
    if handle is not None and handle.applied:
        if guard.restore(handle):
            audit.append(ctx, "guard_restored", tool="shutdown", path=handle.path)
        else:
            console.print(
                f"[yellow][!] Could not remove the evidence deny ACE. Run: "
                f"{guard.restore_command(Path(handle.path))}[/yellow]"
            )

    folder = Path(ctx["base_output"]) / "_scratch"
    files, size = _scratch_stats(folder)
    if files:
        cleaned, skipped = _clean_scratch(folder)
        audit.append(ctx, "cleanup", tool="shutdown", files=cleaned, skipped=skipped)
        console.print(
            f"[dim][*] Scratch cleaned: {cleaned} file(s), {format_bytes(size)}"
            + (f", {skipped} locked/skipped" if skipped else "")
            + ".[/dim]"
        )


def start_cli(
    con,
    mounted_views: set[str],
    base_output: Path,
    main_directory: Path | None = None,
    browsing_history: list[Path] | None = None,
) -> None:
    """Interactive DFIR investigation CLI with DuckDB schema grounding and HITL tool execution."""
    api_key = os.environ.get("OPENAI_API_KEY")
    model = os.environ.get("LLM_MODEL")
    if not api_key or not model:
        console.print("[red][!] Missing config. Set OPENAI_API_KEY, OPENAI_BASE_URL, and LLM_MODEL.[/red]")
        return

    schemas = _get_schemas(con, mounted_views)

    toolbox.apply_environment()
    active_tools = list_tools()
    client = OpenAI()
    pane_path = get_session_state_path()
    base_path = Path(base_output)
    main_path = Path(main_directory) if main_directory is not None else None
    ctx = {
        "con": con,
        "mounted_views": mounted_views,
        "base_output": base_path,
        "main_directory": main_path,
        "browsing_history": browsing_history,
        "state": {
            "reasoning": DEFAULT_REASONING,
            "thinking_mode": DEFAULT_THINKING_MODE,
            "auto_sql": False,
            "checkin_every": DEFAULT_CHECKIN_ROUNDS,
            "last_compaction_drop": 0,
            "guard_handle": None,
            "evidence_baseline": None,
            "history": [],
            "pane_path": pane_path,
        },
    }
    _setup_safety(ctx)
    messages = [
        {
            "role": "system",
            "content": _build_system_prompt(schemas, base_path, main_path, browsing_history),
        }
    ]
    ctx["schemas"] = schemas
    ctx["messages"] = messages
    resumed_findings = count_findings(findings_path(ctx))
    resumed_priorities = len(load_priorities(base_path))

    console.print("\n[bold cyan]=== LLM Investigation CLI ===[/bold cyan]")
    console.print(
        f"[dim]Model: {model} | Views: {', '.join(sorted(schemas)) or '(none)'} | "
        f"Tools: {len(active_tools)} loaded | Type /pane for split viewer or /help for commands[/dim]\n"
    )
    if resumed_findings or resumed_priorities:
        console.print(
            f"[cyan][*] Resuming case context: {resumed_findings} recorded finding(s), "
            f"{resumed_priorities} marked priority item(s) injected into the system prompt.[/cyan]"
        )
    console.print(
        f"[dim]Context budget: ~{context.budget_tokens(MAX_TOKENS // 2):,} input tokens "
        f"(window {context.window_tokens():,}; override with {context.WINDOW_ENV})[/dim]"
    )
    registered = [d for d in toolbox.load_directories() if os.path.isdir(d)]
    if registered:
        console.print(f"[dim]Extra tool dirs: {', '.join(registered)}[/dim]")
    registered_files = [f for f in toolbox.load_files() if os.path.isfile(f)]
    if registered_files:
        console.print(f"[dim]Extra tool files: {len(registered_files)} registered (see /tools)[/dim]")

    try:
        while True:
            try:
                user_input = input("You > ").strip()
            except (KeyboardInterrupt, EOFError):
                console.print("\n[yellow][-] Exiting LLM CLI.[/yellow]")
                break

            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit", "/q", "/exit", "/quit"):
                console.print("[yellow][-] Exiting LLM CLI.[/yellow]")
                break
            if user_input.startswith("/"):
                _handle_slash_command(user_input, ctx, schemas, messages)
                continue

            turn_start_idx = len(messages)
            messages.append({"role": "user", "content": user_input})

            try:
                _run_agent_turn(client, model, messages, ctx, turn_start_idx)
            except KeyboardInterrupt:
                console.print("\n[yellow][-] Generation interrupted.[/yellow]\n")
                del messages[turn_start_idx:]
            except Exception as e:
                console.print(f"\n[red][!] API Error: {e}[/red]\n")
                del messages[turn_start_idx:]
    finally:
        close_result_pane(pane_path)
        _shutdown_safety(ctx)

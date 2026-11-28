# DFIR-Harness — Copilot Instructions

## Overview

Windows DFIR (digital forensics & incident response) harness. It scans an evidence
directory, shells out to Eric Zimmerman (EZ) Tools to parse artifacts into CSVs, mounts
those CSVs as DuckDB views, and runs an interactive LLM agent ("analyst in the loop")
that queries the views and calls a small toolbelt. Every SQL/terminal/read action that
touches evidence requires analyst approval.

Pipeline (see `main.py`):

1. `modules/preflight.py` — verifies `EvtxECmd.exe`, `RECmd.exe`, `PECmd.exe`,
   `MFTECmd.exe`, `AmcacheParser.exe` and `JLECmd.exe` are on PATH; can append a
   user-supplied folder to the session PATH.
2. `modules/scanner.py` — classifies files by magic bytes (`SIGNATURES`) plus filename
   heuristics (`$J` / UsnJrnl, `Amcache*.hve`, `*Destinations-ms`) and flags browser
   history stores (`_match_browsing_history`). Categories: `evtx`, `registry`, `prefetch`,
   `mft`, `usnjrnl`, `amcache`, `jumplists`, `browsing`. Browser history is reported at
   scan time and passed to the CLI (`browsing_history`) for the system prompt, but never
   parsed by the harness.
3. `modules/parsers/*.py` — thin per-artifact wrappers that build an EZ-Tools command
   line and call the shared runner `run_ez_command` in `modules/parsers/_common.py`.
   Output goes to `output/<case>/<category>/*.csv`.
4. `modules/triage.py` — mounts each CSV folder as a DuckDB view (`ARTIFACT_SOURCES` in
   `modules/common.py` defines folder + filename pattern), mounts persisted agent datasets
   (`output/<case>/agent_tables/*.csv|tsv` as `agent_<name>`), and hands control to the CLI —
   including when nothing is mounted (log-only / non-Windows cases).
5. `modules/llm_cli.py` — REPL: system prompt grounded in live view schemas, directory
   tree, host shell context, marked priorities and the persisted CER findings log; streams
   OpenAI-compatible completions; runs up to `MAX_TOOL_ROUNDS` tool calls per turn; handles
   `/help`, `/pane`, `/autosql`, `/checkin`, `/priority`, reasoning level and thinking-mode
   slash commands. `_refresh_if_dirty` rebuilds the system prompt after a tool registers an
   `agent_*` table or marks a priority. `_check_in` is a loop-level gate:
   every `state["checkin_every"]` tool rounds (default 2) the model is asked for a
   Findings/Scope/Next step/Uncertain summary (`_STATUS_REQUEST`, tools disabled, shown with a
   status spinner while generating, rendered only inside the panel via `display=False`), which
   the analyst approves, redirects, or ends with "finish" (→ `_final_report_now`, a
   synthesis-only reply). `llm_ui` splits the status into labeled sections. Redirects reset the
   round budget; declines without feedback
   end the turn. Every request passes through `modules/context.py` first so it fits the model
   window: the system prompt and newest exchange are preserved verbatim, older exchanges are
   replaced by a `[CONTEXT COMPACTED]` digest, and the stored transcript is never mutated.
   Budget = `DFIR_CONTEXT_WINDOW` (default 32768) minus half of `MAX_TOKENS`.
6. `modules/llm_ui.py` — Rich rendering (streaming markdown/thinking), result tables, and
   the human-in-the-loop confirmation prompts (`confirm_sql`, `confirm_terminal`,
   `confirm_action`, `declined_payload`).
7. `modules/table_viewer.py` + `modules/pane_bridge.py` — optional right-hand Windows
   Terminal split pane that renders query results from a JSON state file; degrades
   gracefully when `WT_SESSION` is absent.
8. `modules/tools/` — auto-discovered tool plugins (`__init__.py` imports every module
   and reads its `REGISTER` list). Each module exports `REGISTER = [{"schema": ...,
   "handler": fn}]` where handlers take `(args, ctx)` and return a dict. Current tools:
   `query_duckdb`, `run_terminal`, `read_file`, `list_directory`, `write_scratch_file`,
   `register_table`, `mark_important`, `calculate`, `decode_base64`, `decode_hex`,
   `xor_decode`, `open_timeline_explorer`, `record_finding`.
   `modules/tools/findings.py` writes the CER findings log (`output/<case>/findings.md`), feeds
   `findings_prompt_section` into the system prompt of later sessions, and is also read by the
   `/findings` command and the check-in nudge. `modules/tools/scratch_data.py` owns the only
   model write path (`write_scratch_file`, confined to `_scratch`) plus `register_table`, which
   persists the dataset under `output/<case>/agent_tables/` and mounts it as an `agent_*` view.
   `modules/tools/priorities.py` owns `output/<case>/priorities.json` (analyst `/priority` command
   and the agent's `mark_important` tool).
9. `modules/toolbox.py` — persistent registry of analyst-supplied tool directories *and*
   individual tool files (`~/.dfir-harness/toolbox.json`, override with `DFIR_TOOLBOX_CONFIG`)
   plus pip package discovery. Registered directories are prepended to PATH (process-wide and
   per `run_terminal` subprocess); registered files are listed by absolute path only (no PATH
   change) so a shared folders like `C:\Program Files\7-Zip` exposes just the chosen exe.
   Installed packages are auto-detected via `importlib.metadata`. The CLI manages it through
   `/tools list|add|remove|pip install`, and the system prompt lists what is available.
10. `modules/guard.py`, `modules/audit.py`, `modules/integrity.py` — safety layers. The guard
    applies/restores a recursive deny ACE on the evidence root (kernel-enforced read-only) and
    is re-checked after every `run_terminal`; the audit module appends hash-chained JSONL
    (`output/<case>/audit.jsonl`) and verifies the chain; integrity hashes the evidence tree
    (`evidence_manifest.json`) and provides a cheap path/size/mtime fingerprint used after each
    command. `run_terminal` defaults to `root="scratch"` (`output/<case>/_scratch`), which is
    cleaned on exit.

`ctx` passed to handlers: `con` (DuckDB connection), `mounted_views`, `base_output`
(parsed CSV root), `main_directory` (raw evidence root), `state` (reasoning, thinking
mode, `auto_sql`, `checkin_every`, `guard_handle`, `evidence_baseline`, `history`,
`pane_path`).

Conventions worth preserving: camelCase for top-level pipeline functions
(`scanDirectory`, `testFileMagic`, `run_triage`, `mount_views`) and snake_case for
private helpers; type hints everywhere; `from __future__ import annotations` in newer
modules; Rich consoles via `Console(highlight=False)`; SQL results capped at
`MAX_SQL_ROWS = 50` and tool payloads trimmed before reaching the LLM.

## Run & test

No test suite, linter config, or dependency manifest exists yet.

```powershell
# Install runtime deps (rich, duckdb, openai are imported directly)
py -3 -m pip install rich duckdb openai

# Required environment (NVIDIA NIM, Groq, or any OpenAI-compatible endpoint)
$env:OPENAI_BASE_URL="https://integrate.api.nvidia.com/v1"
$env:OPENAI_API_KEY="nvapi-..."
$env:LLM_MODEL="mistralai/mistral-large-4-1t-a52b"

# Full pipeline: scan -> confirm parse -> DuckDB views -> LLM CLI
py -3 main.py "C:\cases\case01"

# Useful flags
py -3 main.py "C:\cases\case01" --dry-run      # skip tool checks, print commands only
py -3 main.py "C:\cases\case01" --clear        # wipe output/<case> first
py -3 main.py "C:\cases\case01" --skip-parse   # reuse existing CSVs in output/<case>

py -3 main.py --help

# Tests (stdlib unittest; guard tests skip on non-Windows)
py -3 -m unittest discover -s tests

# Inside the investigation CLI: register extra CLI tools / pip packages (persisted)
#   /tools add C:\tools\hayabusa            (directory -> added to PATH)
#   /tools add "C:\Program Files\7-Zip\7z.exe"   (single file -> absolute path only)
#   /tools pip install yara-python
#   /checkin 3                              (pause for analyst approval every 3 tool rounds)

# Syntax/import smoke check (no tests exist)
py -3 -m compileall -q main.py modules
```

EZ Tools must be on PATH (or pasted at the preflight prompt). `RECmd.exe` parsing also
needs `BatchExamples\Kroll_Batch.reb` beside it. Output always lands in
`output/<evidence-folder-name>/`.

Verification is manual: run with `--dry-run` to inspect generated EZ-Tools commands, or
exercise the CLI end-to-end against a small case directory. Never invoke real parsers
against evidence to "test" a code change.

## Coding rules (strict)

- **Keep changes minimal.** Touch only the lines needed for the requested behavior. No
  drive-by refactors, reformatting, renaming, or reordering of unrelated code.
- **No over-engineering.** Do not add config systems, plugin layers, base classes,
  dependency-injection containers, retry frameworks, caching, async, or new
  abstractions unless the task explicitly requires them. A plain function in the
  existing module is the default answer.
- **No new files or dependencies without need.** Prefer editing existing modules; do not
  add libraries when the stdlib or an already-imported package (rich, duckdb, openai)
  suffices.
- **Match local style.** Private helpers are prefixed `_`, public pipeline functions keep
  their existing camelCase names, type hints on all new signatures, `Path` over string
  paths, Rich for all user-facing output.
- **Respect the safety model.** Do not bypass or weaken the HITL confirmations, the
  read-only SQL validation in `modules/tools/duckdb_sql.py`, or the path confinement in
  `modules/tools/file_reader.py` / `_resolve_cwd` in `terminal.py` / `_resolve_scratch` in
  `scratch_data.py` (model-authored files may only ever land in `_scratch`). New tools must
  keep the `REGISTER` schema/handler contract and return a dict.
- **Preserve the safety layers.** Never weaken, bypass or "simplify" `modules/guard.py`
  (ACE apply/restore/status), the audit chain in `modules/audit.py`, or the fingerprint/manifest
  checks in `modules/integrity.py`. `run_terminal` must keep auditing every outcome, re-checking
  the guard, defaulting to the `scratch` root, and reporting `evidence_modified`.
- **Preserve the CER contract in `modules/tools/findings.py`.** A finding needs a claim, at
  least one direct evidence item (source + quotable detail), and a reasoning chain; keep
  recording idempotent, appending (`F-###` ids) and never overwrite previous entries.
- **Keep the check-in gate deterministic.** `_check_in` in `modules/llm_cli.py` enforces
  the analyst cadence from the agent loop; do not replace it with prompt-only instructions
  or let a tool decline skip it. Model output is advisory, the loop decides.
- **Never send an unbounded request.** All completions go through `_fit_context` →
  `modules/context.py`; keep the system prompt verbatim, never orphan `tool` messages, and
  never mutate the stored transcript while building a request.
- **Handle failures defensively.** Subprocess/OS/DB failures are caught and surfaced with
  a short Rich message rather than raised to the top level, matching `run_ez_command` and
  `mount_views`. The same applies to `modules/toolbox.py`: a missing or corrupt config must
  load as empty, and PATH edits must never raise.
- **Keep persisted user config backward compatible.** `modules/toolbox.py` owns
  `~/.dfir-harness/toolbox.json`; read unknown/missing keys with defaults and stay
  stdlib-only there.
- **Bounds stay bounded.** Tool output fed back to the LLM must remain truncated by the
  existing `MAX_*` constants; do not raise caps without an explicit request.
- **No speculative tests or docs.** Only add tests/docs for behavior the change
  introduces, and only if the task asks for them.

# DFIR-Harness

**Goal:** Automate artifact discovery, parsing, and structured querying while keeping the analyst strictly in control—requiring human verification and exposing clear, verifiable reasoning at every step.

Still a work in progress

Necessary Environment Variables:
```
# NVIDIA NIM (paste the exact model ID shown on the NIM page)
$env:OPENAI_BASE_URL="https://integrate.api.nvidia.com/v1"
$env:OPENAI_API_KEY="nvapi-your-key-here"
$env:LLM_MODEL="mistralai/mistral-large-4-1t-a52b"

# Or switch to Groq in the same terminal
$env:OPENAI_BASE_URL="https://api.groq.com/openai/v1"
$env:OPENAI_API_KEY="gsk_your-key-here"
$env:LLM_MODEL="llama-3.3-70b-versatile"
```

Artifact Parsing
----------------
The scan walks the evidence tree, classifies files by signature/name, and asks before parsing
each category with the matching Eric Zimmerman tool. Results land in `output/<case>/<folder>/`
and are mounted as DuckDB views.

| Artifact | Tool | Output folder / view |
|---|---|---|
| Event logs (`.evtx`) | `EvtxECmd.exe` | `evtx/` |
| Registry hives | `RECmd.exe` with `Kroll_Batch.reb` | `registry/` |
| Prefetch | `PECmd.exe` | `prefetch/` (`prefetch`, `prefetch_timeline`) |
| `$MFT` / `$UsnJrnl` | `MFTECmd.exe` | `mft/`, `usnjrnl/` |
| Amcache (`Amcache.hve`) | `AmcacheParser.exe -i` | `amcache/` |
| Jump lists (`*Destinations-ms`) | `JLECmd.exe` | `jumplists/` |

Every tool above is checked on PATH at startup (an EZ Tools folder can be pasted at the
prompt instead). Browser history is **detected but not parsed**: Chromium/Edge `History`, Firefox
`places.sqlite`, and IE/legacy Edge `WebCacheV01.dat` are reported at scan time and listed in the
agent's system prompt as `root="source"` paths, so browsing activity can be queried read-only from
the CLI (Python `sqlite3`, DuckDB `sqlite_scanner`, or an ESE reader).

Non-Windows Evidence & Agent Tables
-----------------------------------
Cases are not always Windows artifact cases. With no parsed CSVs the harness still starts the
CLI (no mounted views), and the agent can turn any raw log or other evidence into queryable data.
EZ Tools are only required when the scan actually finds Windows artifacts, so a log-only case
starts without them:

1. `write_scratch_file` — the agent saves a real parser script (Python/PowerShell) under
   `output/<case>/_scratch`. This is the only writable location: absolute paths and `..` escapes
   are rejected, each write is shown for approval, capped at 200 KB, hashed and audited.
2. `run_terminal` with `root="scratch"` runs it, e.g. `python .\parsers\iis.py > out\iis.csv`.
3. `register_table` mounts the CSV/TSV as view `agent_<name>` in the same DuckDB database, so it
   joins with the artifact views and works with `query_duckdb`, `/show` and `/sql`. The dataset is
   copied to `output/<case>/agent_tables/` and re-mounted automatically in later sessions.

Agent tables are derived data: the system prompt tells the model to cite the source file, registered
names cannot shadow artifact views, and registering the same name again replaces that table. Only
`.csv`/`.tsv` is accepted — every column is VARCHAR, like the rest of the mounted views.

Marked Priorities
-----------------
Files, DuckDB views, entities (IPs, users, hashes) or plain case statements can be flagged as
important, by the analyst or by the agent, and every mark is persisted and audited:

```
/priority                                                    # list marks
/priority add C:\cases\invoice.pdf :: check for execution    # '::' separates target from note
/priority remove 2                                           # by index, P-id, or target
```

Marks live in `output/<case>/priorities.json` and are injected into the system prompt under
"Marked Priorities (investigate first)", so the agent covers them before broad sweeps in this and
every later session. The agent adds marks with the `mark_important` tool (a file, view, entity, or
case question plus a one-sentence reason); only the analyst removes them.

External Tools (CLI + pip)
---------------------------
Anything already on PATH (or importable) is usable through `run_terminal`. To give the LLM
extra tools, register paths and install packages from inside the CLI — these persist across
sessions in `~/.dfir-harness/toolbox.json` (override with `DFIR_TOOLBOX_CONFIG`):

```
/tools                                       # show registered dirs/files, pip packages, AI tools
/tools add C:\tools\hayabusa                 # a directory: prepended to PATH for every command
/tools add "C:\Program Files\7-Zip\7z.exe"   # a single file: exposed by absolute path only
/tools remove 2                              # or /tools remove <path>
/tools pip install yara-python pefile        # installs into this interpreter (auto-detected after)
```

Registered directories are put on PATH for both the process and each `run_terminal`
subprocess. Registered files (standalone exes living in shared folders, e.g. 7-Zip) are not
added to PATH — the system prompt lists their absolute paths so the model calls them
directly (`& "C:\Program Files\7-Zip\7z.exe" l archive.7z`). Every installed pip package is
listed too, auto-detected via `importlib.metadata`, so packages added with a normal
`pip install` outside the harness are picked up automatically.

Analyst Check-ins
-----------------
The agent pauses every few tool rounds to report what it has established and the single
next step it plans to take, then waits for you (default: every 2 rounds):

```
+- Analyst Check-in (round 2) ------------------------------------------------+
| Findings                                                                    |
| target.exe has an alternate data stream + a suspicious Run key value        |
|                                                                             |
| Scope                                                                       |
| new lead - the ADS payload is outside the requested ingest                  |
|                                                                             |
| Next step                                                                   |
| dump and hash the ADS payload, then check Autoruns for persistence          |
|                                                                             |
| Not verified yet                                                            |
| payload not extracted; no reputation check                                  |
+-----------------------------------------------------------------------------+
Continue? [Y]es / [f]inish (report now) / [n]o (or 'n <redirection>'): _
```

Enter/y continues; `n <direction>` (or `n` plus the feedback prompt) redirects the model
instead, and a bare `n` stops the turn. `f` ends tool use immediately and makes the model
write its final report from what it already established — the quickest way to stop a model
that is running ahead of you. Adjust the cadence in-session with `/checkin <rounds|on|off>`
— `off` gives the model its full 10-round budget uninterrupted.

Scope control: the system prompt tells the agent to do exactly what was asked and to stop when
it notices something suspicious beyond the request (reported under `Scope: new lead`), instead of
pivoting into it. New lines of inquiry need a new instruction or your approval at a check-in.

Findings Log (CER)
------------------
Whenever the agent reaches a major conclusion it records it with the `record_finding` tool, which
appends a CER entry to `output/<case>/findings.md` (claim, direct evidence, reasoning chain, plus
alternatives, caveats and open verification steps). Routine lookups are not logged. The check-in
prompt also reports how many findings are already recorded, so nothing major is left implicit.

```
## F-001 - target.exe executed the ADS payload

- **Recorded (UTC):** 2026-11-27T02:40:11Z
- **Confidence:** high
- **Status:** agent-recorded, pending analyst verification

**Direct evidence**
1. `evtx view / Security.evtx` - EventId 4688: ProcessName=C:\Users\bob\Downloads\target.exe ...
2. `mft view` - target.exe:payload ADS size=48KB, modified 2026-11-27T02:13:52Z

**Reasoning chain**
4688 shows the process start; the ADS predates it by 8s, so the stream is the executed payload.

**Alternatives considered** ...   **Caveats / limits** ...   **Open verification steps** ...
```

Evidence items are deliberately strict — every one needs a `source` (artifact, view/query, or
command) and a quotable `detail` (path, hash, timestamp, row value), so each claim can be traced
back to raw data. Every write prints a transcript confirmation (id, confidence, evidence count,
total, path) or a rejection reason, and `/findings` displays the whole log any time.

The log is also re-injected into the system prompt when a session starts (full text up to a
bounded budget, otherwise every finding heading plus the most recent entries). A new chat therefore
resumes the case narrative without re-reading everything, and `record_finding` keeps numbering
where the previous session stopped. The prompt frames those entries as unverified earlier-agent
work, not established fact.

Context Window Management
-------------------------
Long sessions are compacted per request, so the model never receives more than it can hold:

- Budget = `DFIR_CONTEXT_WINDOW` (default 32,768 tokens) minus `MAX_TOKENS / 2` reserved for the reply.
- Size is estimated at ~4 characters per token — no tokenizer dependency, so it is an estimate with
  margin, not an exact count.
- The system prompt (schemas, paths, rules) is **always sent verbatim** and is never compacted away.
- The analyst's opening request and the newest exchanges are kept verbatim; older exchanges are
  replaced by a single `[CONTEXT COMPACTED]` digest listing which tools ran and what came back. If the
  recent tail is itself too large, the recency allowance shrinks step by step (3 → 2 → 1 exchanges)
  before any payload is truncated.
- Tool calls are never split from their results (providers reject orphaned `tool` messages).
- The stored transcript is **not** modified — only the request view. `/show`, `/findings`, `/audit`
  and the result pane keep working over full history, and `findings.md` remains the durable record.

Tune with `$env:DFIR_CONTEXT_WINDOW="131072"` for a large-window model, or `/clear` to reset entirely.

Safety Layers
-------------
The harness assumes it runs inside a VM; on top of that, the evidence tree and the model's
side effects are guarded:

- **Kernel write protection** — on start the evidence directory gets a deny ACE
  (`icacls … /deny "<user>:(OI)(CI)(DE,WD,AD,WEA,WA)"`), so any create/modify/rename/delete
  beneath it fails at the OS level, regardless of the command. Reads are unaffected. The ACE is
  removed on exit (also via a crash handler). There is no switch to disable it; `/guard` shows
  the state plus the manual `icacls` restore command (needed only if a crash leaves it behind).
- **Tamper detection** — after every `run_terminal`, the ACE is re-checked; if it was removed it
  is re-applied and audited as `guard_tampered`. A cheap path/size/mtime fingerprint of the
  evidence tree runs too, so any change (including one made after removing the ACE in the same
  command) is flagged, audited as `evidence_modified`, and reported to the model.
- **Scratch confinement** — `run_terminal` defaults to `root="scratch"`
  (`output/<case>/_scratch`), so relative-path writes land outside the case and evidence.
  `write_scratch_file` (the model's file-authoring tool) is hard-confined to the same folder:
  absolute paths and `..` escapes are rejected, and every write is approval-gated, size-capped
  and audited. `/scratch` shows usage, `/scratch clean` wipes it; it is cleaned automatically on
  exit.
- **Tamper-evident audit log** — `output/<case>/audit.jsonl`, hash-chained (`prev` + `hash`):
  proposed / approved / declined / executed (+ exit code and stdout hash) / timeout / error /
  evidence_modified / guard_applied / guard_tampered / guard_restored / finding / cleanup.
  `/audit [n]` shows recent events, `/audit verify` detects edits, deletions or reordering.
- **Evidence integrity baseline** — sha256 manifest of the evidence tree at start
  (`output/<case>/evidence_manifest.json`); `/integrity verify` reports added/removed/modified and
  `/integrity snapshot` re-baselines (e.g. after an accepted, documented change). The baseline
  itself always runs.

Limits (deliberate): the model runs as your account, so it *can* deliberately remove the deny
ACE — that is re-applied, alerted and audited, and evidence changes are still detected; elevated
processes bypass ACLs; FAT/exFAT and network shares cannot be guarded (warned at start); writes
to unrelated system paths are audited but not blocked. The VM remains the real containment
boundary for detonating malware.

Tests: `python -m unittest discover -s tests` (guard, audit, integrity).

Template Tool:
```python
def _my_handler(args: dict, ctx: dict) -> dict:
    # ctx gives you access to ctx["con"], ctx["base_output"], ctx["mounted_views"], ctx["state"]
    return {"converted": "..."}

REGISTER = [
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "convert_filetime",
                "description": "Convert a 64-bit Windows FILETIME integer into UTC ISO-8601.",
                "parameters": {
                    "type": "object",
                    "properties": {"filetime": {"type": "string"}},
                    "required": ["filetime"],
                },
            },
        },
        "handler": _my_handler,
    }
]

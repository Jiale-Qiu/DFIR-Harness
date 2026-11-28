from pathlib import Path

from modules.parsers._common import console, run_ez_command


def _top_level_dirs(file_list: list[Path]) -> list[Path]:
    """Collapses detected folders so JLECmd's recursive scan never processes a jump list twice."""
    resolved = sorted({jl.parent.resolve() for jl in file_list})
    return [
        folder
        for folder in resolved
        if not any(other != folder and other in folder.parents for other in resolved)
    ]


def parse(file_list: list[Path], out_dir: Path, dry_run: bool = False) -> None:
    if not file_list:
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    out_str = str(out_dir)
    target_dirs = _top_level_dirs(file_list)
    status_msg = f"[cyan]Parsing {len(file_list)} JumpList files...[/cyan]"
    failed = 0

    for idx, jl_dir in enumerate(target_dirs, start=1):
        # --csvf is extended with _AutomaticDestinations / _CustomDestinations by JLECmd,
        # so the index keeps parallel runs from overwriting each other.
        cmd = ["JLECmd.exe", "-d", str(jl_dir), "--csv", out_str, "--csvf", f"JumpLists_{idx}.csv", "-q"]
        if not run_ez_command(cmd, fail_label=f"JumpList directory {jl_dir}", dry_run=dry_run, status_msg=status_msg):
            failed += 1

    if not dry_run:
        console.print(
            f"[green][+] Parsed {len(file_list)} JumpList files across {len(target_dirs) - failed} folder(s) into {out_dir}[/green]"
        )

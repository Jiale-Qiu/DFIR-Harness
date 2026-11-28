from pathlib import Path

from modules.parsers._common import console, run_ez_command


def parse(file_list: list[Path], out_dir: Path, dry_run: bool = False) -> None:
    if not file_list:
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    out_str = str(out_dir)
    failed = 0

    for idx, hive in enumerate(file_list, start=1):
        # One run writes several CSVs (unassociated/associated files, programs, shortcuts, drivers),
        # each named <csvf>_<kind>.csv, so the base name must be unique per hive.
        csv_name = "Amcache.hve.csv" if len(file_list) == 1 else f"Amcache_{idx}.hve.csv"
        cmd = [
            "AmcacheParser.exe",
            "-f",
            str(hive),
            "-i",
            "--csv",
            out_str,
            "--csvf",
            csv_name,
        ]
        if not run_ez_command(cmd, fail_label=hive.name, dry_run=dry_run, status_msg=f"[cyan]Parsing {hive.name}...[/cyan]"):
            failed += 1

    if not dry_run:
        console.print(f"[green][+] Parsed {len(file_list) - failed}/{len(file_list)} Amcache hive(s) into {out_dir}[/green]")

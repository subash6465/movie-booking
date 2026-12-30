"""Consistent SQLite backup; safe while the monitor is running."""

import argparse
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


def backup_state(source: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / ("movie-watch-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + ".sqlite3")
    with NamedTemporaryFile(
        dir=folder, prefix=".movie-watch-", suffix=".tmp", delete=False
    ) as file:
        temporary = Path(file.name)
    try:
        with (
            closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(temporary)) as dst,
        ):
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup integrity check failed")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/watch/state.sqlite3")
    parser.add_argument("--directory", default="data/backups")
    args = parser.parse_args()
    source = Path(args.db).resolve()
    if not source.is_file():
        parser.error("Source database does not exist")
    target = backup_state(source, Path(args.directory))
    print(f"Backup verified: {target}")


if __name__ == "__main__":
    main()

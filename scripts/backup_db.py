#!/usr/bin/env python3
"""在部署机在线备份看板 SQLite，校验成功后仅轮换 daily-YYYY-MM-DD.sqlite3。"""
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DAILY_COPIES = 3
CST = timezone(timedelta(hours=8))


def backup(source: Path, directory: Path, today: date) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / f"daily-{today.isoformat()}.sqlite3"
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        snapshot = Path(tmp) / "tasks.db"
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live, \
                closing(sqlite3.connect(snapshot)) as copy:
            live.backup(copy, pages=512, sleep=0.15)
            copy.execute("PRAGMA journal_mode=DELETE")
        with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as check:
            if check.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("备份完整性检查失败")
            check.execute("SELECT id FROM ai_tasks LIMIT 1")
        snapshot.chmod(0o600)
        os.replace(snapshot, destination)

    # 仅在新快照已通过校验并原子发布后按份数轮换。失败日不占名额，同日重跑只替换当天文件。
    published = []
    for path in directory.glob("daily-????-??-??.sqlite3"):
        try:
            day = date.fromisoformat(path.stem[6:])
        except ValueError:
            continue
        if day > today or path.name != f"daily-{day.isoformat()}.sqlite3":
            continue
        if not path.is_symlink() and path.is_file():
            published.append(path)
    for old in sorted(published, reverse=True)[DAILY_COPIES:]:
        old.unlink()
    return destination


if __name__ == "__main__":
    os.umask(0o077)
    path = backup(Path(__file__).resolve().parents[1] / "data/tasks.db",
                  Path.home() / "backup/ai-task-dashboard", datetime.now(CST).date())
    print(f"备份校验通过 {path.name} ({path.stat().st_size} bytes)")

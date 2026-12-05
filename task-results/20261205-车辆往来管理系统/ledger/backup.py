import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from django.conf import settings


def make_backup(label="手动"):
    folder = settings.DATA_DIR / "备份"
    folder.mkdir(parents=True, exist_ok=True)
    suffix = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    target = folder / f"车辆往来_{label}_{suffix}_{uuid4().hex[:5]}.sqlite3"
    source = Path(settings.DATABASES["default"]["NAME"])
    with sqlite3.connect(str(source)) as read, sqlite3.connect(str(target)) as write:
        read.backup(write)
        if write.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("备份完整性校验失败。")
    return target


def start_daily_backups():
    stop = threading.Event()
    def worker():
        last = None
        while not stop.is_set():
            today = datetime.now().date()
            if last != today:
                try:
                    folder = settings.DATA_DIR / "备份"
                    if not any(folder.glob(f"车辆往来_每日_{today.isoformat()}_*.sqlite3")):
                        make_backup("每日")
                    last = today
                except (OSError, sqlite3.Error, ValueError) as exc:
                    import logging
                    logging.getLogger(__name__).error("每日备份失败：%s", exc)
            stop.wait(300)
    threading.Thread(target=worker, name="每日备份", daemon=True).start()
    return stop

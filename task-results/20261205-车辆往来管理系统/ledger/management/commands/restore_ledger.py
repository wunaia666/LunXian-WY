import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from ledger.backup import make_backup


class Command(BaseCommand):
    help = "关闭网页服务后，从本地备份恢复账本。"

    def add_arguments(self, parser):
        parser.add_argument("backup", type=Path)
        parser.add_argument("--confirm", action="store_true")

    def handle(self, *args, **options):
        source = options["backup"].resolve()
        dest = Path(settings.DATABASES["default"]["NAME"]).resolve()
        if not options["confirm"]:
            raise CommandError("请先关闭网页服务，再使用确认参数执行恢复。")
        if source == dest or not source.is_file():
            raise CommandError("请选择独立的数据库备份文件。")
        connections.close_all()
        with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as read:
            if read.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise CommandError("备份文件完整性检查失败。")
            if not read.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_vehicle'").fetchone():
                raise CommandError("该文件不是本系统的账本备份。")
            previous = make_backup("恢复前") if dest.exists() else None
            with sqlite3.connect(dest, timeout=5) as write:
                read.backup(write)
        self.stdout.write(self.style.SUCCESS("恢复完成。" + (f"原账本已备份到 {previous}" if previous else "")))

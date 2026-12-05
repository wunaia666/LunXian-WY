import getpass
import webbrowser

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError
from django.db import transaction
from django.urls import reverse

from ledger.domain import audit
from ledger.recovery import issue_admin_recovery


class Command(BaseCommand):
    help = "在台账主机为启用的管理员重置密码。"

    def add_arguments(self, parser):
        parser.add_argument("username", nargs="?", help="管理员账号")
        parser.add_argument("--browser", action="store_true", help="打开本机网页设置密码")

    def handle(self, *args, **options):
        admins = get_user_model().objects.filter(is_staff=True, is_active=True)
        username = options["username"]
        if not username:
            names = list(admins.order_by("username").values_list("username", flat=True))
            if not names:
                raise CommandError("当前没有启用的管理员账号。")
            if len(names) == 1:
                username = names[0]
            else:
                self.stdout.write("管理员账号  " + "、".join(names))
                username = input("请输入要重置的管理员账号  ").strip()

        admin = admins.filter(username=username).first()
        if admin is None:
            raise CommandError("找不到该启用的管理员账号。")

        if options["browser"]:
            path = reverse("admin-recovery")
            address = f"http://127.0.0.1:8876{path}#{issue_admin_recovery(admin)}"
            if not webbrowser.open(address):
                raise CommandError("未能打开浏览器，请检查默认浏览器后重试。")
            self.stdout.write("已打开本机网页，请在浏览器设置新密码。")
            return

        self.stdout.write(f"正在重置管理员账号 {admin.username} 的密码。输入时密码字符不会显示。")
        for _ in range(3):
            password = getpass.getpass("请输入新密码  ")
            confirmation = getpass.getpass("请再输入一次新密码  ")
            if password != confirmation:
                self.stderr.write("两次输入不同，请重输。")
                continue
            try:
                validate_password(password, admin)
            except ValidationError as error:
                for message in error.messages:
                    self.stderr.write(message)
                continue
            break
        else:
            raise CommandError("请重新打开重置窗口。")

        with transaction.atomic():
            admin.set_password(password)
            admin.save(update_fields=["password"])
            audit(admin, "主机重置管理员密码", admin.username, after={"来源": "主机本地"})
        self.stdout.write(self.style.SUCCESS("密码重置完成。请返回台账登录页。"))

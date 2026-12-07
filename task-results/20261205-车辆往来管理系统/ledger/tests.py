from datetime import date
from io import BytesIO, StringIO

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from openpyxl import load_workbook

from .domain import report
from .importer import commit, preview
from .models import Access, Audit, Fee, Partner, Payment, Vehicle
from .views import SOURCE


class LedgerChecks(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user("管理员测试", password="临时验证账号甲74892", is_staff=True)
        self.member = User.objects.create_user("成员测试", password="临时验证账号乙74892")
        self.member_access = Access.objects.create(user=self.member)
        self.client.force_login(self.admin)
        self.second = Client()
        self.second.force_login(self.member)
        self.sell = Partner.objects.create(name="演示销售方")
        self.day = date(2026, 12, 5)

    def new_vehicle(self, client, number):
        return client.post(reverse("vehicle-new"), {
            "number": number, "staff": "试录", "plate": "沪A12345", "loaded": self.day.isoformat(),
            "downstream": self.sell.pk, "sell_qty": "10", "sell_price": "100", "assigned": self.member.pk,
        })

    def test_full_workbook_export(self):
        route = reverse("ledger-export")
        self.assertEqual(Client().get(route).status_code, 302)
        self.assertEqual(self.second.get(route).status_code, 403)
        self.assertContains(self.client.get(reverse("home")), "导出全部台账")
        self.assertNotContains(self.second.get(reverse("home")), "导出全部台账")
        self.assertEqual(self.new_vehicle(self.second, "001").status_code, 302)
        fee = Fee.objects.get()
        Payment.objects.create(fee=fee, actual=self.day, cents=12345,
                               reference="0001", note="=1+1", author=self.member)
        response = self.client.get(route)
        self.assertEqual(response.status_code, 200)
        self.assertIn(".xlsx", response["Content-Disposition"])
        with BytesIO(b"".join(response.streaming_content)) as content:
            book = load_workbook(content)
        self.assertEqual(book.sheetnames, ["车辆明细", "往来款项", "收付款", "往来单位"])
        self.assertEqual(book["车辆明细"]["A2"].value, "001")
        self.assertEqual(book["往来款项"]["I2"].value, 876.55)
        self.assertEqual(book["收付款"]["F2"].value, "0001")
        self.assertEqual(book["收付款"]["H2"].data_type, "s")
        self.assertEqual(book["往来单位"]["A2"].value, self.sell.name)
        self.assertTrue(all(sheet.freeze_panes == "A2" for sheet in book.worksheets))

    def test_workflow_and_conflict(self):
        self.assertEqual(self.new_vehicle(self.client, "甲001").status_code, 302)
        self.assertEqual(self.new_vehicle(self.second, "乙002").status_code, 302)
        self.assertEqual(Vehicle.objects.count(), 2)
        car = Vehicle.objects.get(number="甲001")
        route = reverse("vehicle-edit", args=[car.pk])
        edit = {"loaded": str(self.day), "downstream": self.sell.pk, "sell_qty": "10", "sell_price": "100", "revision_token": 1}
        self.assertEqual(self.client.post(route, edit | {"staff": "甲方已保存"}).status_code, 302)
        response = self.second.post(route, edit | {"staff": "乙方旧副本"})
        self.assertContains(response, "已被其他成员更新")
        car.refresh_from_db()
        self.assertEqual(car.staff, "甲方已保存")
        fee = car.fees.get()
        self.assertEqual(fee.cents, 100000)
        form = {"fee": fee.pk, "actual": str(self.day), "amount": "400", "submit_token": "a"*32}
        self.assertEqual(self.second.post(reverse("payment-new"), form).status_code, 302)
        self.assertEqual(self.second.post(reverse("payment-new"), form).status_code, 302)
        self.assertEqual(self.client.post(reverse("payment-new"), form | {"amount": "-50", "submit_token": "b"*32}).status_code, 302)
        self.assertEqual(Payment.objects.count(), 2)
        totals = report(None, self.day, self.sell)["in"]
        self.assertEqual((totals["due"], totals["cash"], totals["balance"]), (200000, 35000, 165000))
        res = self.second.get(reverse("partner", args=[self.sell.pk]) + f"?end={self.day}")
        self.assertContains(res, "650.00")
        res = self.second.get(reverse("partner-export", args=[self.sell.pk]) + f"?end={self.day}")
        data = BytesIO(b"".join(res.streaming_content))
        book = load_workbook(data, read_only=True)
        self.assertEqual(book.sheetnames, ["款项明细", "滚动余额"])
        book.close()
        self.assertGreaterEqual(Audit.objects.count(), 5)
        dashboard = self.second.get(reverse("home"), {"end": str(self.day)})
        self.assertContains(dashboard, "业务看板")
        self.assertContains(dashboard, "我的工作")
        self.assertContains(dashboard, "最近车辆业务")
        self.assertContains(dashboard, "1,650.00")
        self.assertEqual(dashboard.context["unit_balances"][0]["in"], 165000)
        self.assertContains(dashboard, "乙002")
        earlier = self.second.get(reverse("home"), {"end": "2026-12-04"})
        self.assertContains(earlier, "该期间没有未结余额")
        self.assertNotContains(earlier, "乙002")
        self.assertContains(self.second.get(reverse("vehicles") + "?mine=1"), "乙002")
        self.assertContains(self.second.get(reverse("sales")), "业务员统计")

    def test_remembered_login_and_logout(self):
        browser = Client()
        credentials = {"username": self.member.username, "password": "临时验证账号乙74892"}
        self.assertContains(browser.get(reverse("login")), "记住登录 30 天")

        response = browser.post(reverse("login"), credentials | {"remember_login": "on"})
        self.assertRedirects(response, reverse("home"))
        cookie = response.cookies["sessionid"]
        self.assertEqual(int(cookie["max-age"]), 30 * 24 * 60 * 60)

        reopened = Client()
        reopened.cookies["sessionid"] = cookie.value
        self.assertContains(reopened.get(reverse("home")), "业务看板")
        self.assertRedirects(reopened.post(reverse("logout")), reverse("login"))
        self.assertEqual(browser.get(reverse("home")).status_code, 302)

        regular = Client().post(reverse("login"), credentials)
        self.assertEqual(int(regular.cookies["sessionid"]["max-age"]), 12 * 60 * 60)

    def test_account_lookup_and_generated_password(self):
        accounts_url = reverse("accounts")
        reset_url = reverse("account-password", args=[self.member.pk])
        results = self.client.get(accounts_url, {"q": self.member.username})
        self.assertContains(results, self.member.username)
        self.assertEqual([obj.pk for obj in results.context["page"]], [self.member.pk])

        page = self.client.get(reset_url)
        request = {"action": "generate", "version": page.context["reset_version"]}
        self.assertEqual(self.second.post(reset_url, request).status_code, 403)
        reset = self.client.post(reset_url, request)
        password = reset.context["generated_password"]
        self.assertContains(reset, password)
        self.assertIn("no-store", reset["Cache-Control"])
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(password))
        self.assertNotContains(self.client.get(reset_url), password)
        self.assertRedirects(self.client.post(reset_url, request), reset_url)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(password))
        self.assertEqual(Audit.objects.filter(action="重置成员密码", item=self.member.username).count(), 1)
        self.assertNotContains(self.client.get(reverse("audit")), password)

    def test_operation_log_filters(self):
        from django.utils import timezone

        browser = Client()
        response = browser.post(reverse("login"), {
            "username": self.member.username, "password": "临时验证账号乙74892",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(browser.get(reverse("audit")).status_code, 403)
        browser.post(reverse("logout"))
        today = str(timezone.localdate())
        view = self.client.get(reverse("audit"), {"q": self.member.username, "start": today, "end": today})
        self.assertContains(view, "操作日志")
        self.assertEqual([row.action for row in view.context["page"]], ["退出系统", "登录系统"])
        no_results = self.client.get(reverse("audit"), {"q": "不存在的操作"})
        self.assertEqual(list(no_results.context["page"]), [])


    def test_admin_password_recovery_from_host(self):
        from unittest.mock import patch
        from django.core.management import CommandError, call_command

        with self.assertRaises(CommandError):
            call_command("reset_admin_password", self.member.username, stdout=StringIO())

        new_password = "Local-Admin-Recovery-4098"
        with patch("getpass.getpass", side_effect=[new_password, new_password]):
            call_command("reset_admin_password", stdout=StringIO())
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(new_password))
        self.assertEqual(Audit.objects.filter(action="主机重置管理员密码", item=self.admin.username).count(), 1)
        self.assertContains(Client().get(reverse("login")), "管理员重置密码")

    def test_admin_password_recovery_page(self):
        from unittest.mock import patch
        from urllib.parse import urlsplit
        from django.core.management import call_command
        from ledger.forms import AdminRecoveryPasswordForm
        from ledger.recovery import issue_admin_recovery

        url = reverse("admin-recovery")
        browser = Client(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1", REMOTE_ADDR="127.0.0.1")
        with patch("webbrowser.open", return_value=True) as launch:
            call_command("reset_admin_password", browser=True, stdout=StringIO())
        address = urlsplit(launch.call_args.args[0])
        self.assertEqual(address.hostname, "127.0.0.1")
        self.assertEqual(address.path, url)
        self.assertTrue(address.fragment)
        form = browser.get(url)
        self.assertContains(form, "设置管理员密码")
        self.assertContains(form, "请输入你想用的新密码。")
        self.assertNotContains(form, 'inputmode="numeric"')
        self.assertIn("no-store", form["Cache-Control"])
        csrf = browser.cookies["csrftoken"].value
        fields = {"csrfmiddlewaretoken": csrf, "recovery_token": address.fragment,
                  "new_password1": "123", "new_password2": "123"}
        remote = Client(HTTP_HOST="127.0.0.1", REMOTE_ADDR="192.168.1.50")
        self.assertEqual(remote.post(url, fields).status_code, 403)
        self.assertEqual(browser.post(url, fields | {"csrfmiddlewaretoken": ""}).status_code, 403)
        self.assertRedirects(browser.post(url, fields | {"recovery_token": issue_admin_recovery(self.member)}), url)
        blank = browser.post(url, fields | {"new_password1": "", "new_password2": ""})
        self.assertTrue(blank.context["form"].has_error("new_password1", "required"))
        freeform_password = "台账@2026自选密码组合"
        self.assertTrue(AdminRecoveryPasswordForm(self.admin, {
            "new_password1": freeform_password,
            "new_password2": freeform_password,
        }).is_valid())
        mismatch = browser.post(url, fields | {"new_password2": "209347"})
        self.assertContains(mismatch, address.fragment)
        self.assertRedirects(browser.post(url, fields), reverse("login"))
        self.assertRedirects(browser.post(url, fields), url)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(fields["new_password1"]))
        self.assertRedirects(Client().post(reverse("login"), {
            "username": self.admin.username,
            "password": fields["new_password1"],
        }), reverse("home"))
        self.assertEqual(Audit.objects.filter(action="主机重置管理员密码", item=self.admin.username).count(), 1)

    def test_permissions(self):
        self.member_access.payments = False
        self.member_access.save()
        self.assertEqual(self.second.get(reverse("payment-new")).status_code, 403)
        self.assertEqual(self.second.get(reverse("imports")).status_code, 403)
        self.assertEqual(self.second.get(reverse("vehicles")).status_code, 200)
        self.assertEqual(Client().get(reverse("vehicles")).status_code, 302)

    def test_original_workbook_preview_and_dedup(self):
        if not SOURCE.is_file():
            self.skipTest("本机底稿未挂载")
        first = preview(self.admin, SOURCE.name, SOURCE.read_bytes())
        self.assertEqual(first.payload["errors"], [])
        self.assertEqual((len(first.payload["partners"]), len(first.payload["vehicles"]), len(first.payload["payments"])), (14, 2, 4))
        self.assertEqual(sum(row["flagged"] for row in first.payload["payments"]), 3)
        additions = commit(first.pk, self.admin, set())
        self.assertEqual(additions["收付款"], 1)
        self.assertEqual(additions["暂缓试填"], 3)
        second = preview(self.admin, SOURCE.name, SOURCE.read_bytes())
        selected = {row["identity"] for row in second.payload["payments"] if row["flagged"]}
        more = commit(second.pk, self.admin, selected)
        self.assertEqual(more["收付款"], 3)
        source_book = load_workbook(SOURCE, read_only=True, data_only=True)
        try:
            sheet = source_book["日期统计"]
            from openpyxl.utils.datetime import from_excel
            from ledger.domain import units_to_cents
            def read_date(cell):
                value = sheet[cell].value
                return from_excel(value, source_book.epoch).date() if isinstance(value, (float, int)) else value.date()
            totals = report(read_date("B4"), read_date("D4"))
            for direction, key, cell in (("in", "cash", "E7"), ("out", "cash", "G7"),
                    ("in", "balance", "A10"), ("out", "balance", "C10")):
                self.assertEqual(totals[direction][key], units_to_cents(sheet[cell].value))
        finally:
            source_book.close()


class FirstRunChecks(TestCase):
    def test_visible_fields_and_first_click(self):
        import re

        browser = Client(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1", REMOTE_ADDR="127.0.0.1")
        setup_url = reverse("setup")
        form = browser.get(reverse("home"), follow=True)
        self.assertEqual(form.redirect_chain[-1], (setup_url, 302))
        for name in ("username", "password1", "password2"):
            self.assertContains(form, f'name="{name}"')
        token = browser.cookies["csrftoken"].value
        invalid = browser.post(setup_url, {"csrfmiddlewaretoken": token, "username": "验收管理员"})
        self.assertContains(invalid, 'name="password1"')
        self.assertEqual(get_user_model().objects.count(), 0)
        created = browser.post(setup_url, {
            "csrfmiddlewaretoken": token, "username": "验收管理员",
            "password1": "Ace-Local-9327-Fresh", "password2": "Ace-Local-9327-Fresh",
        }, follow=True)
        self.assertContains(created, "我的工作")
        self.assertContains(created, "新增车辆")
        self.assertContains(created, "登记收付款")
        self.assertTrue(get_user_model().objects.get(username="验收管理员").is_staff)
        for route, required_name in (("vehicle-new", "number"), ("payment-new", "amount"),
                                     ("partner-new", "name"), ("account-new", "username")):
            with self.subTest(route=route):
                page = browser.get(reverse(route))
                self.assertContains(page, f'name="{required_name}"')
        links = re.findall(r'<a href="[^"]+"[^>]*>([^<]+)</a>', created.content.decode("utf-8"))
        self.assertIn("单位对账", links)

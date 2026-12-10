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

    def test_vehicle_can_add_units_inline_with_partner_permission(self):
        url = reverse("vehicle-new")
        self.assertContains(self.second.get(url), "直接填进货单位名称")
        self.assertContains(self.second.get(url), "直接填销售单位名称")
        data = {"loaded": str(self.day), "number": "直填001", "new_upstream": "新进货单位", "new_downstream": "新销售单位",
                "new_carrier": "新运输单位", "sell_qty": "10", "sell_price": "100"}
        self.assertEqual(self.second.post(url, data).status_code, 302)
        vehicle = Vehicle.objects.get(number="直填001")
        self.assertEqual(vehicle.upstream.name, "新进货单位")
        self.assertEqual(vehicle.downstream.name, "新销售单位")
        self.assertEqual(vehicle.carrier.name, "新运输单位")
        self.assertEqual(vehicle.fees.get().partner, vehicle.downstream)
        self.assertEqual(self.second.post(url, data | {"number": "直填001", "new_carrier": "应当回滚"}).status_code, 200)
        self.assertFalse(Partner.objects.filter(name="应当回滚").exists())
        self.member_access.partners = False
        self.member_access.save()
        self.assertNotContains(self.second.get(url), "直接填销售单位名称")
        self.second.post(url, data | {"number": "无单位权限", "new_downstream": "禁止新增"})
        self.assertFalse(Partner.objects.filter(name="禁止新增").exists())

    def test_vehicle_can_save_return_charges_with_typed_partners_in_empty_directory(self):
        self.sell.delete()
        route = reverse("vehicle-new")
        data = {"loaded": str(self.day), "number": "返款001", "new_upstream": "首个进货单位",
                "new_downstream": "首个销售单位", "upstream_rebate": "100", "downstream_rebate": "50"}
        missing = self.second.post(route, data)
        self.assertContains(missing, "请选择或直接填写上游返款单位")
        self.assertContains(missing, '<details class="form-details" open>')
        self.assertEqual(Partner.objects.count(), 0)
        data.update(new_upstream_rebate_partner="首个进货单位", new_downstream_rebate_partner="另一家返款单位")
        self.assertEqual(self.second.post(route, data).status_code, 302)
        vehicle = Vehicle.objects.get(number="返款001")
        self.assertEqual(vehicle.upstream_id, vehicle.upstream_rebate_partner_id)
        self.assertEqual(Partner.objects.count(), 3)
        self.assertEqual(set(vehicle.fees.values_list("kind", "partner__name", "cents")), {
            (Fee.Kind.UP, "首个进货单位", 10000),
            (Fee.Kind.DOWN, "另一家返款单位", 5000),
        })

    def test_payable_reconciliation_matches_paper_statement_sign(self):
        vendor = Partner.objects.create(name="纸质对账示例")
        old = Fee.objects.create(key="上期购货", partner=vendor, direction=Fee.Direction.OUT,
                                 kind=Fee.Kind.OPENING, booked=self.day.replace(day=4), cents=15007200)
        current = Fee.objects.create(key="本期购货", partner=vendor, direction=Fee.Direction.OUT,
                                     kind=Fee.Kind.BUY, booked=self.day, cents=63428820)
        Payment.objects.create(fee=old, actual=self.day, cents=15007200, author=self.member)
        Payment.objects.create(fee=current, actual=self.day, cents=32181000, author=self.member)
        route = reverse("partner-reconciliation", args=[vendor.pk])
        filters = {"direction": "out", "start": str(self.day), "end": str(self.day)}
        page = self.client.get(route, filters)
        self.assertContains(page, "-312478.20")
        unit_page = self.client.get(reverse("partner", args=[vendor.pk]), {"start": str(self.day), "end": str(self.day)})
        self.assertContains(unit_page, "-312478.20")
        self.assertContains(unit_page, "下载对账单")
        self.assertLess(unit_page.content.index(b'reconcile-paper">'), unit_page.content.index(b'partner-detail">'))

        self.assertEqual(page.context["report_data"]["prior"], -150072)
        response = self.client.get(route, filters | {"download": "1"})
        with BytesIO(b"".join(response.streaming_content)) as data:
            book = load_workbook(data, data_only=True)
        self.assertEqual(book.active.cell(book.active.max_row, 2).value, -312478.20)

    def test_bank_dashboard_and_reconciliation(self):
        upstream = Partner.objects.create(name="上游演示", contact="测试联系人")
        old_day = self.day.replace(day=4)
        Fee.objects.create(key="历史应收", partner=self.sell, direction=Fee.Direction.IN,
                           kind=Fee.Kind.OPENING, booked=old_day, cents=30000)
        Fee.objects.create(key="上游待付", partner=upstream, direction=Fee.Direction.OUT,
                           kind=Fee.Kind.OPENING, booked=old_day, cents=50000)
        self.assertEqual(self.new_vehicle(self.client, "对账车001").status_code, 302)
        current = Fee.objects.get(vehicle__number="对账车001")
        self.assertEqual(self.client.post(reverse("payment-new"), {
            "fee": current.pk, "actual": str(self.day), "amount": "100", "bank": "演示银行",
            "submit_token": "d" * 32,
        }).status_code, 302)
        params = {"start": str(self.day), "end": str(self.day)}
        dashboard = self.client.get(reverse("home"), params)
        self.assertContains(dashboard, "演示银行")
        self.assertContains(dashboard, '<h2 id="dashboard-journal">银行收付款明细</h2>')
        dashboard_tables = dashboard.content.split(b'<div class="dashboard-panels">', 1)[1]
        self.assertLess(dashboard_tables.index("往来单位未结余额".encode()),
                        dashboard_tables.index(b'id="dashboard-journal"'))
        self.assertContains(dashboard, str(self.day))
        self.assertContains(dashboard, "上游演示")
        self.assertContains(dashboard, self.sell.name)
        balances = {row["partner"].name: row for row in dashboard.context["unit_balances"]}
        self.assertEqual(balances[self.sell.name]["receivable"], 120000)
        self.assertEqual(balances[upstream.name]["payable"], 50000)
        self.assertEqual(balances[self.sell.name]["day_in"], 10000)
        bank_page = self.client.get(reverse("payments"), {"bank": "演示银行"})
        self.assertContains(bank_page, "演示银行")
        route = reverse("partner-reconciliation", args=[self.sell.pk])
        statement = self.client.get(route, params | {"company": "我方演示"})
        self.assertContains(statement, "我方演示")
        self.assertEqual(statement.context["report_data"]["balance"], 1200)
        for url, query, sheets in (
            (reverse("dashboard-download"), params, ["单位未结余额", "银行收付款日记账"]),
            (route, params | {"download": 1}, ["模板对账单"]),
        ):
            response = self.client.get(url, query)
            with BytesIO(b"".join(response.streaming_content)) as data:
                workbook = load_workbook(data, data_only=True)
            self.assertEqual(workbook.sheetnames, sheets)
            if len(sheets) == 1:
                self.assertEqual(workbook.active.cell(workbook.active.max_row, 2).value, 1200)
            else:
                self.assertEqual(workbook["银行收付款日记账"]["B2"].value, "演示银行")

    def test_partner_delete_requires_confirmation_and_preserves_references(self):
        unused = Partner.objects.create(name="填错的单位")
        route = reverse("partner-delete", args=[unused.pk])
        self.assertContains(self.second.get(route), unused.name)
        self.assertTrue(Partner.objects.filter(pk=unused.pk).exists())
        self.assertEqual(self.second.post(route, {"confirmed_name": "旧名称"}).status_code, 302)
        self.member_access.partners = False
        self.member_access.save()
        self.assertEqual(self.second.post(route, {"confirmed_name": unused.name}).status_code, 403)
        self.assertRedirects(self.client.post(route, {"confirmed_name": unused.name}), reverse("partners"))
        self.assertFalse(Partner.objects.filter(pk=unused.pk).exists())
        self.assertTrue(Audit.objects.filter(action="删除单位", item=unused.name).exists())

        self.assertEqual(self.new_vehicle(self.client, "保护关联001").status_code, 302)
        protected = reverse("partner-delete", args=[self.sell.pk])
        self.assertRedirects(self.client.post(protected, {"confirmed_name": self.sell.name}),
                             reverse("partner", args=[self.sell.pk]))
        self.assertTrue(Fee.objects.filter(partner=self.sell).exists())

    def test_business_record_crud_and_protected_links(self):
        self.assertEqual(self.new_vehicle(self.client, "增删改演示001").status_code, 302)
        vehicle = Vehicle.objects.get(number="增删改演示001")
        fee = vehicle.fees.get()
        payment = Payment.objects.create(fee=fee, actual=self.day, cents=2000, author=self.member)
        vehicle_url = reverse("vehicle-delete", args=[vehicle.pk])
        vehicle_confirm = self.client.get(vehicle_url)
        self.assertContains(vehicle_confirm, vehicle.number)
        self.assertTrue(Vehicle.objects.filter(pk=vehicle.pk).exists())
        vehicle_token = {"version": vehicle_confirm.context["version"]}
        self.assertRedirects(self.client.post(vehicle_url, vehicle_token), reverse("vehicle", args=[vehicle.pk]))
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())

        payment_url = reverse("payment-delete", args=[payment.pk])
        payment_token = {"version": self.client.get(payment_url).context["version"]}
        self.member_access.payments = False
        self.member_access.save()
        self.assertEqual(self.second.post(payment_url, payment_token).status_code, 403)
        self.assertRedirects(self.client.post(payment_url, {"version": "错误"}), payment_url)
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
        self.assertRedirects(self.client.post(payment_url, payment_token), reverse("payments"))
        self.assertEqual(report(None, self.day, self.sell)["in"]["balance"], fee.cents)
        self.assertRedirects(self.client.post(vehicle_url, vehicle_token), reverse("vehicles"))
        self.assertFalse(Fee.objects.filter(pk=fee.pk).exists())

        form = {"key": "历史001", "booked": str(self.day), "partner": self.sell.pk,
                "direction": Fee.Direction.IN, "amount": "20", "note": "期初演示"}
        detail = reverse("partner", args=[self.sell.pk])
        self.assertRedirects(self.client.post(reverse("opening"), form), detail)
        opening = Fee.objects.get(key="期初-历史001")
        edit = reverse("opening-edit", args=[opening.pk])
        self.assertContains(self.client.get(reverse("openings"), {"q": "历史001"}), edit)
        version = self.client.get(edit).context["form"].initial["version"]
        edit_form = form | {"version": version, "amount": "88.50"}
        self.assertRedirects(self.client.post(edit, edit_form), detail)
        opening.refresh_from_db()
        self.assertEqual(opening.cents, 8850)
        self.assertContains(self.client.post(edit, edit_form), "已被其他成员修改")

        delete = reverse("opening-delete", args=[opening.pk])
        token = {"version": self.client.get(delete).context["version"]}
        self.assertRedirects(self.client.post(delete, token), detail)
        self.assertFalse(Fee.objects.filter(pk=opening.pk).exists())
        for action in ("删除车辆业务", "删除收付款", "修改期初余额", "删除期初余额"):
            self.assertTrue(Audit.objects.filter(action=action).exists())

    def test_vehicle_row_actions_update_ledger_and_can_delete_confirmed_chain(self):
        self.assertEqual(self.new_vehicle(self.client, "联动车辆").status_code, 302)
        self.assertEqual(self.new_vehicle(self.client, "同单位另一辆车").status_code, 302)
        vehicle = Vehicle.objects.get(number="联动车辆")
        fee = vehicle.fees.get()
        payment = Payment.objects.create(fee=fee, actual=self.day, cents=2000, author=self.member)
        other_fee = Vehicle.objects.get(number="同单位另一辆车").fees.get()
        other_payment = Payment.objects.create(fee=other_fee, actual=self.day, cents=3000, author=self.member)
        edit = reverse("vehicle-edit", args=[vehicle.pk])
        delete = reverse("vehicle-delete", args=[vehicle.pk])
        partner = reverse("partner", args=[self.sell.pk])

        for url in (reverse("vehicles"), reverse("vehicle-summary"), reverse("sales"), partner):
            shown = self.second.get(url, {"end": self.day.isoformat()})
            self.assertContains(shown, f'href="{edit}"')
            self.assertContains(shown, f'href="{delete}"')
        self.assertContains(self.client.get(reverse("home"), {"end": self.day.isoformat()}),
                            reverse("payment-delete", args=[payment.pk]))
        self.assertContains(self.client.get(reverse("payments")), reverse("openings"))

        self.member_access.vehicles = False
        self.member_access.save()
        readonly = self.second.get(reverse("vehicles"), {"end": self.day.isoformat()})
        self.assertContains(readonly, reverse("vehicle", args=[vehicle.pk]))
        self.assertNotContains(readonly, edit)
        self.assertEqual(self.second.get(edit).status_code, 403)
        self.member_access.vehicles = True
        self.member_access.payments = False
        self.member_access.save()

        saved = self.second.post(edit, {"number": "联动更正", "plate": "验收车牌", "loaded": str(self.day),
                                       "downstream": self.sell.pk, "sell_qty": "10", "sell_price": "120",
                                       "revision_token": vehicle.revision})
        self.assertRedirects(saved, reverse("vehicle", args=[vehicle.pk]))
        fee.refresh_from_db()
        self.assertEqual((fee.key, fee.cents), ("联动更正|销售液款", 120000))
        self.assertTrue(Payment.objects.filter(pk=payment.pk, fee=fee).exists())
        self.assertEqual(report(None, self.day, self.sell)["in"]["balance"], 215000)
        self.assertContains(self.second.get(reverse("vehicle-summary"), {"end": str(self.day)}), "验收车牌")

        confirm = self.client.get(delete)
        self.assertContains(confirm, "一并删除上面列出的实际收付款")
        token = {"version": confirm.context["version"], "linked_version": confirm.context["linked_version"],
                 "delete_linked": "1"}
        self.assertEqual(self.second.post(delete, token).status_code, 403)
        Payment.objects.filter(pk=payment.pk).update(cents=2500)
        self.assertRedirects(self.client.post(delete, token), delete)
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
        token["linked_version"] = self.client.get(delete).context["linked_version"]
        self.assertRedirects(self.client.post(delete, token), reverse("vehicles"))
        self.assertFalse(Vehicle.objects.filter(pk=vehicle.pk).exists())
        self.assertFalse(Fee.objects.filter(pk=fee.pk).exists())
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())
        self.assertTrue(Payment.objects.filter(pk=other_payment.pk).exists())
        self.assertEqual(report(None, self.day, self.sell)["in"]["balance"], 97000)
        audit_entry = Audit.objects.get(action="删除车辆业务", item="联动更正")
        self.assertEqual(len(audit_entry.before["关联款项"]), 1)
        self.assertEqual(audit_entry.before["关联收付款"][0]["cents"], 2500)

    def test_vehicle_summary_combines_unit_and_plate_filters(self):
        buyer = Partner.objects.create(name="北方销售")
        supplier = Partner.objects.create(name="西部供货")
        Vehicle.objects.create(number="目标车辆", plate="辽A12345", loaded=self.day,
                               downstream=buyer, upstream=supplier)
        Vehicle.objects.create(number="不同车牌", plate="辽B12345", loaded=self.day,
                               downstream=buyer, upstream=supplier)
        Vehicle.objects.create(number="不同卖方", plate="辽A12345", loaded=self.day, downstream=buyer)
        Vehicle.objects.create(number="原表未匹配", loaded=self.day, plate="辽A12346", downstream=buyer,
                               extras={"pending_partners": {"upstream": "西部原表单位"}})
        filters = {"sales_unit": "北方", "purchase_unit": "西部", "plate": "a12345"}
        page = self.second.get(reverse("vehicle-summary"), filters)
        self.assertContains(page, "目标车辆")
        self.assertNotContains(page, "不同车牌")
        self.assertNotContains(page, "不同卖方")
        self.assertNotContains(page, "原表未匹配")
        self.assertContains(self.second.get(reverse("vehicle-summary"), filters | {"plate": "a12346"}), "原表未匹配")
        response = self.second.get(reverse("vehicle-download"), filters)
        with BytesIO(b"".join(response.streaming_content)) as data:
            workbook = load_workbook(data)
        self.assertEqual(workbook.active.max_row, 2)
        self.assertEqual(workbook.active["A2"].value, "目标车辆")

    def test_month_end_exports_follow_filters_and_include_new_vehicle_fields(self):
        route = reverse("vehicle-new")
        form = {
            "number": "月结001", "staff": "月结员", "plate": "演示001", "loaded": str(self.day),
            "downstream": self.sell.pk, "sell_qty": "10", "sell_price": "100",
            "detention_fee": "125.50", "note": "等待卸车",
        }
        self.assertEqual(self.second.post(route, form).status_code, 302)
        self.assertEqual(self.new_vehicle(self.second, "其他车002").status_code, 302)
        fee = Fee.objects.get(vehicle__number="月结001")
        Payment.objects.create(fee=fee, actual=self.day, cents=5000, reference="月结流水",
                               note="演示付款", author=self.member)
        filters = {"start": str(self.day), "end": str(self.day)}
        page = self.second.get(reverse("vehicle-summary"), filters | {"q": "月结员"})
        self.assertContains(page, "押车费（元）")
        self.assertContains(page, "等待卸车")
        self.assertNotContains(page, "其他车002")

        def read_export(name, params=None, args=None):
            response = self.second.get(reverse(name, args=args), params)
            self.assertEqual(response.status_code, 200)
            self.assertIn(".xlsx", response["Content-Disposition"])
            with BytesIO(b"".join(response.streaming_content)) as data:
                return load_workbook(data)

        vehicle_book = read_export("vehicle-download", filters | {"q": "月结员"})
        header, row = list(vehicle_book.active.values)
        self.assertEqual(row[header.index("押车费（元）")], 125.5)
        self.assertEqual(row[header.index("备注")], "等待卸车")
        self.assertEqual(fee.cents, 100000)
        self.assertEqual(read_export("payment-download", filters).active["F2"].value, "月结流水")
        partner_book = read_export("partner-export", filters, [self.sell.pk])
        self.assertEqual(partner_book["实际收付款"]["H2"].value, "演示付款")
        self.assertEqual(read_export("partners-download").active["A2"].value, self.sell.name)
        sales_book = read_export("sales-download", filters | {"staff": "月结员"})
        self.assertEqual(sales_book["业务员汇总"]["G2"].value, 50)
        self.assertEqual(sales_book["逐车明细"].max_row, 2)

    def test_statement_uses_booking_and_payment_dates_separately(self):
        before, after = date(2026, 12, 4), date(2026, 12, 6)
        self.assertEqual(self.new_vehicle(self.client, "报告车辆001").status_code, 302)
        current = Fee.objects.get(vehicle__number="报告车辆001")
        opening = Fee.objects.create(key="前一期", partner=self.sell, direction=Fee.Direction.IN,
                                     kind=Fee.Kind.OPENING, booked=before, cents=50000)
        for fee, day, amount in ((current, self.day, 30000), (current, after, 40000),
                                 (opening, self.day, 20000)):
            Payment.objects.create(fee=fee, actual=day, cents=amount, author=self.member)
        period = {"start": str(self.day), "end": str(self.day)}
        page = self.second.get(reverse("statement"), period)
        self.assertContains(page, "总统计表")
        figures = dict(page.context["figures"])
        self.assertEqual(figures["期间新增应收"], 100000)
        self.assertEqual(figures["期间实收"], 50000)
        self.assertEqual(figures["应收未收"], 70000)
        self.assertContains(page, "报告车辆001")
        self.assertNotContains(page, "前一期")
        sales = self.second.get(reverse("sales"), period | {"staff": "试录"})
        self.assertEqual(sales.context["sale_totals"], {
            "count": 1, "tonnes": 10, "due": 100000, "settled": 30000,
            "remaining": 70000, "advance": 0,
        })
        response = self.second.get(reverse("statement-download"), period)
        with BytesIO(b"".join(response.streaming_content)) as data:
            workbook = load_workbook(data)
        self.assertEqual(workbook.sheetnames, ["总统计表", "余额款项明细"])
        self.assertEqual(workbook["余额款项明细"]["I2"].value, 700)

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
        self.assertEqual(book.sheetnames, ["款项明细", "滚动余额", "实际收付款"])
        book.close()
        self.assertGreaterEqual(Audit.objects.count(), 5)
        dashboard = self.second.get(reverse("home"), {"end": str(self.day)})
        self.assertContains(dashboard, "业务看板")
        self.assertContains(dashboard, "我的工作")
        self.assertContains(dashboard, "银行收付款明细")
        self.assertContains(dashboard, "1,650.00")
        self.assertEqual(dashboard.context["unit_balances"][0]["receivable"], 165000)
        earlier = self.second.get(reverse("home"), {"end": "2026-12-04"})
        self.assertContains(earlier, "银行收付款明细")
        self.assertNotContains(earlier, "乙002")
        self.assertContains(self.second.get(reverse("vehicles") + "?mine=1"), "乙002")
        sales_page = self.second.get(reverse("sales"), {"staff": "甲方已保存", "end": str(self.day)})
        self.assertContains(sales_page, "业务员查询")
        self.assertContains(sales_page, "甲001")
        self.assertNotContains(sales_page, "乙002")
        account_page = self.second.get(reverse("partner", args=[self.sell.pk]), {"end": str(self.day)})
        self.assertContains(account_page, "实际收付款明细")
        self.assertEqual(sorted(entry.cents for entry in account_page.context["cash_page"]), [-5000, 40000])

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

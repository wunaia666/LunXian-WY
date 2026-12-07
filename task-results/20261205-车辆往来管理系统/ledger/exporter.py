from datetime import date
from decimal import Decimal
from io import BytesIO

from django.db import transaction
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from .domain import fee_line, open_fees
from .forms import EXTRA_LABELS
from .models import Partner, Payment, Vehicle


def yuan(cents):
    return Decimal(cents) / 100


def add_sheet(book, title, headers, rows):
    sheet = book.create_sheet(title)
    sheet.append(headers)
    for values in rows:
        sheet.append(values)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17324D")
        sheet.column_dimensions[cell.column_letter].width = max(20, len(cell.value) * 2 + 4)
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name="Arial")
            if cell.data_type in ("f", "e"):
                cell.data_type = "s"
            if isinstance(cell.value, Decimal):
                cell.number_format = "#,##0.00##"


def vehicle_values(vehicle, fields):
    values = []
    for field in fields:
        value = getattr(vehicle, field.name)
        if field.name == "assigned" and value:
            value = value.get_full_name() or value.username
        elif field.is_relation and value:
            value = value.name
        values.append(value)
    return [*values, *(vehicle.extras.get(key) for key, _ in EXTRA_LABELS)]


def fee_values(fee):
    line = fee_line(fee)
    return (fee.key, fee.booked, fee.partner.name, str(fee.vehicle) if fee.vehicle else None,
            fee.get_direction_display(), fee.get_kind_display(), yuan(fee.cents), yuan(fee.settled),
            yuan(line["remaining"]), yuan(line["advance"]), fee.note)


def payment_values(payment):
    member = payment.assigned
    return (payment.actual, payment.fee.key, payment.fee.partner.name,
            payment.fee.get_direction_display(), yuan(payment.cents), payment.reference,
            (member.get_full_name() or member.username) if member else None, payment.note)


def export_ledger():
    fields = [field for field in Vehicle._meta.fields
              if field.name not in {"id", "extras", "revision", "created_at", "updated_at"}]
    related = [field.name for field in fields if field.is_relation]
    # 同一次导出的四张表取自同一个数据库快照。
    with transaction.atomic():
        vehicles = [vehicle_values(vehicle, fields)
                    for vehicle in Vehicle.objects.select_related(*related).iterator()]
        fees = [fee_values(fee) for fee in open_fees(None, date.max).iterator()]
        payments = [payment_values(payment) for payment in Payment.objects.select_related(
            "fee__partner", "assigned").iterator()]
        partners = list(Partner.objects.values_list("name", "note"))

    book = Workbook()
    book.remove(book.active)
    add_sheet(book, "车辆明细", [*(field.verbose_name for field in fields),
              *(label for _, label in EXTRA_LABELS)], vehicles)
    add_sheet(book, "往来款项", ["款项编号", "单据日期", "往来单位", "业务编号", "方向", "费用项目",
              "应计金额（元）", "已结金额（元）", "未结余额（元）", "预收或预付（元）", "摘要"], fees)
    add_sheet(book, "收付款", ["实际收付日期", "款项编号", "往来单位", "方向", "金额（元）",
              "凭证或流水号", "负责成员", "备注"], payments)
    add_sheet(book, "往来单位", ["单位名称", "备注"], partners)
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer

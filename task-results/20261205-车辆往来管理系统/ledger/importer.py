from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import json
from zipfile import BadZipFile, ZipFile

from django.db import transaction
from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string
from openpyxl.utils.datetime import from_excel

from .domain import DomainError, audit, sync_fees, units_to_cents
from .forms import EXTRA_LABELS, clean_name
from .models import Fee, ImportPreview, Partner, Payment, Vehicle


COLUMNS = {
    "number": "A", "staff": "B", "loaded": "C", "unloaded": "D", "upstream": "E",
    "downstream": "F", "carrier": "G", "plate": "H", "loaded_qty": "I", "unloaded_qty": "J",
    "buy_qty": "L", "buy_price": "M", "sell_qty": "Q", "sell_price": "R",
    "freight_price": "V", "upstream_rebate_partner": "Z", "upstream_rebate": "AA",
    "downstream_rebate_partner": "AD", "downstream_rebate": "AE",
    "freight_date": "BG", "upstream_rebate_date": "BH", "downstream_rebate_date": "BI",
}
PARTNER_FIELDS = {"upstream", "downstream", "carrier", "upstream_rebate_partner", "downstream_rebate_partner"}
DATE_FIELDS = {"loaded", "unloaded", "freight_date", "upstream_rebate_date", "downstream_rebate_date"}
NUMERIC_FIELDS = {"loaded_qty", "unloaded_qty", "buy_qty", "sell_qty", "buy_price", "sell_price",
                  "freight_price", "upstream_rebate", "downstream_rebate"}


def as_text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value).strip()


def day(value, epoch):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        value = from_excel(value, epoch)
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        value = date.fromisoformat(as_text(value).replace("/", "-"))
    if not 2000 <= value.year <= 2099:
        raise ValueError("日期超出可用范围")
    return value.isoformat()


def decimal(value):
    if value in (None, ""):
        return None
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("金额格式无效")
    return str(result)


def parse(payload):
    with ZipFile(BytesIO(payload)) as zip_file:
        if sum(member.file_size for member in zip_file.infolist()) > 350_000_000:
            raise DomainError("文件解压后的体积过大，请核对工作簿。")
    book = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
    data = {"partners": [], "vehicles": [], "opening": [], "payments": [], "errors": [], "warnings": []}
    used_numbers = set()
    used_openings = set()
    counts = Counter()
    try:
        required = {"总表", "单位目录", "期初余额"}
        if not required.issubset(book.sheetnames):
            raise DomainError("工作簿缺少车辆总表、单位目录或期初余额工作表。")
        directory = {}
        partner_names = set()
        for row in book["单位目录"].iter_rows(min_row=8, max_col=3, values_only=True):
            name, tab = as_text(row[1]), as_text(row[2])
            if name:
                if name in partner_names or tab in directory or tab not in book.sheetnames:
                    data["errors"].append(f"单位目录中「{name}」重复或缺少对应分表。")
                    continue
                partner_names.add(name)
                directory[tab] = name
                data["partners"].append(name)
        for index, row in enumerate(book["总表"].iter_rows(min_row=8, max_col=61, values_only=True), 8):
            if not as_text(row[0]):
                if any(row[column_index_from_string(col) - 1] not in (None, "") for col in ("C", "E", "F", "H", "I", "J", "M", "R")):
                    data["errors"].append(f"总表第 {index} 行有车辆资料但缺业务编号。")
                continue
            try:
                obj = {}
                for field, col in COLUMNS.items():
                    value = row[column_index_from_string(col) - 1]
                    obj[field] = day(value, book.epoch) if field in DATE_FIELDS else decimal(value) if field in NUMERIC_FIELDS else as_text(value)
                if not obj["loaded"] or obj["number"] in used_numbers:
                    raise ValueError("缺装车日期或业务编号重复")
                missing = {field: obj[field] for field in sorted(PARTNER_FIELDS) if obj[field] and obj[field] not in partner_names}
                if missing:
                    labels = "、".join(sorted(set(missing.values())))
                    data["warnings"].append(f"总表第 {index} 行，以下单位未登记：{labels}。原字段会保留，相应款项暂不入账。")
                used_numbers.add(obj["number"])
                obj["extras"] = {name: as_text(row[37 + i]) for i, (name, _) in enumerate(EXTRA_LABELS) if as_text(row[37 + i])}
                if missing:
                    obj["extras"]["pending_partners"] = missing
                obj["row"] = index
                data["vehicles"].append(obj)
            except (ValueError, InvalidOperation, TypeError) as exc:
                data["errors"].append(f"总表第 {index} 行，{exc}。")
        for index, row in enumerate(book["期初余额"].iter_rows(min_row=8, max_col=6, values_only=True), 8):
            if not any(v not in (None, "") for v in row):
                continue
            try:
                number, booked, partner, direction, amount, note = row
                number, partner = as_text(number), as_text(partner)
                if not number or number in used_openings or partner not in partner_names or direction not in ("应收", "应付") or not day(booked, book.epoch) or units_to_cents(amount) <= 0:
                    raise ValueError("缺编号、重复编号或金额、方向、单位有误")
                used_openings.add(number)
                data["opening"].append(dict(key="期初-" + number, booked=day(booked, book.epoch), partner=partner,
                    direction=Fee.Direction.IN if direction == "应收" else Fee.Direction.OUT, cents=units_to_cents(amount), note=as_text(note)))
            except (ValueError, InvalidOperation, TypeError) as exc:
                data["errors"].append(f"期初余额第 {index} 行，{exc}。")
        for tab, partner in directory.items():
            for index, row in enumerate(book[tab].iter_rows(min_row=9, max_row=248, min_col=15, max_col=19, values_only=True), 9):
                if not any(v not in (None, "") for v in row):
                    continue
                try:
                    actual, key, reference, amount, note = row
                    key, reference, note = as_text(key), as_text(reference), as_text(note)
                    actual = day(actual, book.epoch)
                    if not actual or not key or amount in (None, "") or units_to_cents(amount) == 0:
                        raise ValueError("缺日期、款项编号或非零金额")
                    cents = units_to_cents(amount)
                    signature = json.dumps([partner, key, actual, cents, reference, note], ensure_ascii=False)
                    counts[signature] += 1
                    identity = sha256(signature.encode()).hexdigest() + f":{counts[signature]}"
                    tagged = any(tag in (reference + " " + note).lower() for tag in ("test", "测试", "试填", "试算"))
                    data["payments"].append(dict(actual=actual, key=key, partner=partner, cents=cents,
                        reference=reference, note=note, flagged=tagged, identity=identity, row=f"{tab} 第 {index} 行"))
                except (ValueError, InvalidOperation, TypeError) as exc:
                    data["errors"].append(f"{tab} 第 {index} 行，{exc}。")
    finally:
        book.close()
    return data


def preview(user, filename, payload):
    if len(payload) > 30_000_000:
        raise DomainError("请选择不超过 30 兆字节的台账文件。")
    try:
        values = parse(payload)
    except (BadZipFile, KeyError, TypeError, ValueError, OSError) as exc:
        raise DomainError(f"读取失败，请核对是否为原台账格式。{exc}") from exc
    return ImportPreview.objects.create(owner=user, filename=filename[:250],
        digest=sha256(payload).hexdigest(), payload=values)


@transaction.atomic
def commit(batch_id, owner, selected):
    batch = ImportPreview.objects.get(pk=batch_id, owner=owner)
    if batch.committed:
        raise DomainError("这次预览已经导入。")
    items = batch.payload
    if items["errors"]:
        raise DomainError("请先处理预览中的数据问题，再重新预览。")
    partners = {}
    result = Counter()
    for name in items["partners"]:
        obj, created = Partner.objects.get_or_create(name=clean_name(name))
        partners[name] = obj
        result["单位"] += created
    for row in items["vehicles"]:
        attrs = dict(row)
        attrs.pop("row")
        attrs["number"] = clean_name(attrs["number"])
        for field in PARTNER_FIELDS:
            attrs[field] = partners.get(attrs[field])
        if Vehicle.objects.filter(number=attrs["number"]).exists():
            continue
        for field in DATE_FIELDS:
            attrs[field] = date.fromisoformat(attrs[field]) if attrs[field] else None
        for field in NUMERIC_FIELDS:
            attrs[field] = Decimal(attrs[field]) if attrs[field] is not None else None
        obj = Vehicle(**attrs)
        obj.full_clean()
        obj.save()
        sync_fees(obj, allow_incomplete=True)
        result["车辆"] += 1
    for opening in items["opening"]:
        values = dict(opening)
        key = values.pop("key")
        values["partner"] = partners[values["partner"]]
        _, created = Fee.objects.get_or_create(key=key, defaults=dict(kind=Fee.Kind.OPENING, **values))
        result["期初"] += created
    for row in items["payments"]:
        if row["flagged"] and row["identity"] not in selected:
            result["暂缓试填"] += 1
            continue
        if Payment.objects.filter(source_key=row["identity"]).exists():
            continue
        fee = Fee.objects.filter(key=row["key"], partner__name=row["partner"]).first()
        if not fee:
            raise DomainError(f"{row['row']} 找不到对应款项。请确认原表后重试，整批数据尚未写入。")
        Payment.objects.create(fee=fee, actual=row["actual"], cents=row["cents"], reference=row["reference"],
                               note=row["note"], source_key=row["identity"], author=owner)
        result["收付款"] += 1
    batch.committed = True
    batch.save(update_fields=["committed"])
    audit(owner, "导入台账", batch.filename, after=dict(result))
    return result

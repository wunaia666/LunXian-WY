from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.forms.models import model_to_dict
import json

from .models import Audit, Fee, Payment, Vehicle


class EditConflict(ValidationError):
    pass


class DomainError(ValidationError):
    pass


def units_to_cents(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def amount_text(amount):
    return f"{Decimal(amount or 0) / 100:,.2f}"


def snapshot(obj, exclude=()):
    return json.loads(json.dumps(model_to_dict(obj, exclude=exclude), cls=DjangoJSONEncoder))


def audit(user, action, item, before=None, after=None):
    Audit.objects.create(user=user, action=action, item=str(item)[:160], before=before or {}, after=after or {})


def fee_specs(vehicle):
    sale_day = vehicle.unloaded or vehicle.loaded
    def product(qty, price):
        return qty * price if qty is not None and qty > 0 and price is not None else None

    return [
        (Fee.Kind.BUY, Fee.Direction.OUT, vehicle.upstream_id, vehicle.loaded, product(vehicle.buy_qty, vehicle.buy_price)),
        (Fee.Kind.SELL, Fee.Direction.IN, vehicle.downstream_id, sale_day, product(vehicle.sell_qty, vehicle.sell_price)),
        (Fee.Kind.FREIGHT, Fee.Direction.OUT, vehicle.carrier_id, vehicle.freight_date or vehicle.loaded, product(vehicle.buy_qty, vehicle.freight_price)),
        (Fee.Kind.UP, Fee.Direction.OUT, vehicle.upstream_rebate_partner_id, vehicle.upstream_rebate_date or vehicle.loaded, vehicle.upstream_rebate),
        (Fee.Kind.DOWN, Fee.Direction.OUT, vehicle.downstream_rebate_partner_id, vehicle.downstream_rebate_date or sale_day, vehicle.downstream_rebate),
    ]


def vehicle_totals(vehicle):
    amounts = {kind: units_to_cents(amount) if amount is not None else None for kind, _, _, _, amount in fee_specs(vehicle)}
    costs = [amounts[k] for k in (Fee.Kind.BUY, Fee.Kind.FREIGHT, Fee.Kind.UP)]
    revenue = amounts[Fee.Kind.SELL]
    rebate = amounts[Fee.Kind.DOWN]
    cost = sum(value or 0 for value in costs) if any(value is not None for value in costs) else None
    income = (revenue or 0) - (rebate or 0) if revenue is not None or rebate is not None else None
    return cost, income, income - cost if cost is not None and income is not None else None


def sync_fees(vehicle, allow_incomplete=False, *, rename=False):
    existing = {fee.kind: fee for fee in vehicle.fees.all()}
    for kind, direction, partner_id, date, amount in fee_specs(vehicle):
        fee = existing.get(kind)
        cents = units_to_cents(amount) if amount is not None else 0
        if cents and not partner_id and not allow_incomplete:
            raise DomainError(f"请为「{kind.label}」选择往来单位。")
        if fee and fee.payments.exists() and (not cents or partner_id != fee.partner_id):
            raise DomainError(f"「{kind.label}」已有收付款记录。请先核对相关流水，再变更该项所属单位或取消该款项。")
        if not cents or not partner_id:
            if fee:
                fee.delete()
            continue
        values = dict(partner_id=partner_id, direction=direction, booked=date, cents=cents)
        if fee:
            if rename:
                values["key"] = f"{vehicle.number}|{kind.label}"
            for field, value in values.items():
                setattr(fee, field, value)
            fee.save(update_fields=list(values))
        else:
            Fee.objects.create(vehicle=vehicle, kind=kind, key=f"{vehicle.number}|{kind.label}", **values)


@transaction.atomic
def save_vehicle(obj, revision, user, vehicle_id=None):
    before = {}
    action = "新增车辆"
    rename = False
    if vehicle_id:
        stored = Vehicle.objects.get(pk=vehicle_id)
        if stored.revision != revision:
            raise EditConflict("这笔业务已被其他成员更新。请打开最新记录后核对再提交。")
        rename = obj.number != stored.number
        before = snapshot(stored)
        obj.revision = stored.revision + 1
        action = "修改车辆"
    obj.save()
    sync_fees(obj, rename=rename)
    audit(user, action, obj.number, before, snapshot(obj))
    return obj


@transaction.atomic
def save_payment(obj, revision, user, payment_id=None):
    before = {}
    action = "登记收付款"
    if payment_id:
        stored = Payment.objects.get(pk=payment_id)
        if stored.revision != revision:
            raise EditConflict("这笔收付款已被其他成员更新。请打开最新记录后核对再提交。")
        if obj.fee_id != stored.fee_id:
            raise DomainError("请用冲回保留原款项记录，再为新款项登记。")
        before = snapshot(stored, ("request_key", "source_key"))
        obj.revision = stored.revision + 1
        action = "修改收付款"
    else:
        duplicate = Payment.objects.filter(request_key=obj.request_key).first()
        if duplicate:
            if duplicate.author_id != user.pk:
                raise DomainError("提交标识有误，请重新打开登记页面。")
            return duplicate
        obj.author = user
    obj.save()
    audit(user, action, obj.fee.key, before, snapshot(obj, ("request_key", "source_key")))
    return obj


def open_fees(start, end, partner=None):
    fees = Fee.objects.filter(booked__lte=end)
    if start:
        fees = fees.filter(booked__gte=start)
    if partner:
        fees = fees.filter(partner=partner)
    return fees.select_related("partner", "vehicle").annotate(
        settled=Coalesce(Sum("payments__cents", filter=Q(payments__actual__lte=end)), 0,
                         output_field=Payment._meta.get_field("cents"))
    ).order_by("-booked", "key")


def fee_line(fee):
    remaining = fee.cents - fee.settled
    return {"fee": fee, "settled": fee.settled, "remaining": max(remaining, 0), "advance": max(-remaining, 0)}


def report(start, end, partner=None):
    totals, _ = summarize_accounts(start, end, partner)
    return totals


def summarize_accounts(start, end, partner=None, *, include_units=False):
    totals = {direction: dict(due=0, cash=0, balance=0, advance=0) for direction in Fee.Direction.values}
    units = {}
    fees = open_fees(start, end, partner)
    for fee in fees.iterator():
        row = totals[fee.direction]
        line = fee_line(fee)
        row["due"] += fee.cents
        row["balance"] += line["remaining"]
        row["advance"] += line["advance"]
        if include_units and line["remaining"]:
            unit = units.setdefault(fee.partner_id, {"partner": fee.partner, "in": 0, "out": 0})
            unit[fee.direction] += line["remaining"]
    cash = Payment.objects.filter(actual__lte=end)
    if start:
        cash = cash.filter(actual__gte=start)
    if partner:
        cash = cash.filter(fee__partner=partner)
    for row in cash.values("fee__direction").annotate(total=Sum("cents")):
        totals[row["fee__direction"]]["cash"] = row["total"]
    return totals, units.values()


def rolling(start, end, partner):
    entries = []
    for fee in Fee.objects.filter(partner=partner, booked__lte=end):
        entries.append((fee.booked, 0, fee.pk, fee.direction, fee.key, "单据入账", fee.cents))
    for payment in Payment.objects.filter(fee__partner=partner, actual__lte=end).select_related("fee"):
        entries.append((payment.actual, 1, payment.pk, payment.fee.direction,
                        payment.fee.key, "退款或冲回" if payment.cents < 0 else "实际收付", -payment.cents))
    balances = defaultdict(int)
    for date, _, _, direction, key, label, change in sorted(entries):
        balances[direction] += change
        if not start or date >= start:
            yield date, key, label, change, balances["in"], balances["out"]

from datetime import date
from functools import wraps
from pathlib import Path
from secrets import token_urlsafe

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.views import LoginView, LogoutView, PasswordChangeView
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.db.models.deletion import ProtectedError
from django.http import FileResponse, HttpResponseNotFound
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .backup import make_backup
from .domain import (DomainError, audit, fee_line, open_fees, report, rolling, save_payment,
                     save_vehicle, snapshot, summarize_accounts, units_to_cents, vehicle_totals)
from .exporter import (PARTNER_HEADERS, PAYMENT_HEADERS, VEHICLE_FIELDS, VEHICLE_HEADERS,
                       export_ledger, export_statement, payment_values, vehicle_values,
                       workbook_buffer, yuan)
from .forms import (
    AccessForm, AdminRecoveryPasswordForm, EXTRA_LABELS, LedgerLoginForm, NewAccountForm,
    OpeningForm, PartnerForm, PaymentForm, SetupAccountForm, VehicleForm,
)
from .importer import commit, preview
from .models import Access, Audit, Fee, ImportPreview, Partner, Payment, Vehicle
from .templatetags.ledger_ui import cash_direction
from .reconciliation import DETAIL_HEADERS, export_reconciliation, reconciliation
from .recovery import password_reset_version, recoverable_admin


User = get_user_model()
SOURCE = settings.BASE_DIR.parent / "车辆上下游往来账" / "车辆上下游往来台账-联机试用版.xlsx"


def allowed(user, feature):
    if user.is_staff:
        return True
    profile = getattr(user, "ledger_access", None)
    return profile is not None and getattr(profile, feature)


def manager(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapped


def render_page(request, title, **context):
    context.update(title=title, can_vehicle=request.user.is_authenticated and allowed(request.user, "vehicles"),
        can_payment=request.user.is_authenticated and allowed(request.user, "payments"),
        can_partner=request.user.is_authenticated and allowed(request.user, "partners"))
    return render(request, context.pop("template", "页面.html"), context)


def simple_form(request, title, form, groups=(), **context):
    fields = form.visible_fields()
    grouped_names = {name for _, names in groups for name in names}
    sections = []
    for label, names in groups:
        members = [field for field in fields if field.name in names]
        if members:
            sections.append(dict(title=label, fields=members, has_errors=any(field.errors for field in members)))
    return render_page(request, title, template="表单.html", form=form,
        main_fields=[field for field in fields if field.name not in grouped_names], sections=sections, **context)


def conflict(form, error):
    form.add_error(None, error.message)


def pager(request, rows, key="page"):
    page = Paginator(rows, 50).get_page(request.GET.get(key))
    parameters = request.GET.copy()
    parameters.pop(key, None)
    return page, parameters.urlencode()


def period(request, *, open_end=False):
    today = timezone.localdate()
    start_value = request.GET.get("start", "")
    end_value = request.GET.get("end", "")
    try:
        start = date.fromisoformat(start_value) if start_value else None
        end = date.fromisoformat(end_value) if end_value else (date.max if open_end else today)
        if start and start > end:
            raise ValueError
    except ValueError:
        messages.error(request, "日期范围有误，已显示截至今天的数据。")
        start, end = None, today
    return start, end


def date_context(start, end):
    return dict(start=start.isoformat() if start else "", end=end.isoformat() if end != date.max else "")


def metrics(totals):
    return [("应收", totals["in"]["due"]), ("应付", totals["out"]["due"]),
            ("实收", totals["in"]["cash"]), ("实付", totals["out"]["cash"]),
            ("应收未收", totals["in"]["balance"]), ("应付未付", totals["out"]["balance"]),
            ("预收金额", totals["in"]["advance"]), ("预付金额", totals["out"]["advance"])]


class LedgerLogin(LoginView):
    template_name = "登录.html"
    authentication_form = LedgerLoginForm
    remembered_login_seconds = 30 * 24 * 60 * 60

    def dispatch(self, request, *args, **kwargs):
        if not User.objects.exists() and local_request(request):
            return redirect("setup")
        if request.user.is_authenticated:
            return redirect("home")
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        identity = request.POST.get("username", "").strip().lower()[:150]
        client = request.headers.get("X-Forwarded-For", request.META.get("REMOTE_ADDR", "")).split(",")[0].strip()[:64]
        self.limit_key = f"ledger-login:{client}:{identity}"
        if cache.get(self.limit_key, 0) >= 8:
            form = self.get_form()
            form.add_error(None, "尝试过多，请过十五分钟再试。")
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        cache.add(self.limit_key, 0, 900)
        try:
            cache.incr(self.limit_key)
        except ValueError:
            cache.set(self.limit_key, 1, 900)
        return super().form_invalid(form)

    def form_valid(self, form):
        cache.delete(self.limit_key)
        response = super().form_valid(form)
        if form.cleaned_data["remember_login"]:
            self.request.session.set_expiry(self.remembered_login_seconds)
        user = form.get_user()
        audit(user, "登录系统", user.username)
        return response


class LedgerLogout(LogoutView):
    def post(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            audit(request.user, "退出系统", request.user.username)
        return super().post(request, *args, **kwargs)


class LedgerPasswordChange(PasswordChangeView):
    def form_valid(self, form):
        response = super().form_valid(form)
        audit(self.request.user, "修改本人密码", self.request.user.username)
        return response


def local_request(request):
    return (request.META.get("REMOTE_ADDR") in ("127.0.0.1", "::1")
            and request.get_host().split(":")[0] in ("127.0.0.1", "localhost")
            and "X-Forwarded-For" not in request.headers)


def setup(request):
    if not local_request(request):
        raise PermissionDenied
    if User.objects.exists():
        return redirect("login")
    form = SetupAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            if User.objects.exists():
                return redirect("login")
            obj = form.save(commit=False)
            obj.is_staff = True
            obj.is_superuser = True
            obj.save()
            audit(obj, "初始化管理员", obj.username)
        login(request, obj)
        return redirect("home")
    return simple_form(request, "设置管理员账号", form, help_text="首次使用只需设置一次。", submit="创建账号并进入")


@never_cache
def admin_recovery(request):
    if not local_request(request):
        raise PermissionDenied

    token = ""
    form = AdminRecoveryPasswordForm(None)
    if request.method == "POST":
        token = request.POST.get("recovery_token", "")
        with transaction.atomic():
            admin = recoverable_admin(token)
            if admin is None:
                messages.error(request, "这个重置入口已过期或已使用。请从主机打开新的入口。")
                return redirect("admin-recovery")

            form = AdminRecoveryPasswordForm(admin, request.POST)
            if form.is_valid():
                form.save()
                audit(admin, "主机重置管理员密码", admin.username, after={"来源": "本机网页"})
                messages.success(request, "密码已设置，请用新密码登录。")
                return redirect("login")

    return render_page(request, "设置管理员密码", template="管理员恢复.html", form=form, recovery_token=token)


@login_required
def home(request, *, download=False):
    start, end = period(request)
    totals, _ = summarize_accounts(start, end)
    units = {partner.pk: dict(partner=partner, receivable=0, payable=0, prepaid_in=0,
                             prepaid_out=0, day_in=0, day_out=0, count=0, staff=set())
             for partner in Partner.objects.all()}
    for fee in open_fees(None, end).iterator():
        row = units[fee.partner_id]
        line = fee_line(fee)
        incoming = fee.direction == Fee.Direction.IN
        row["receivable" if incoming else "payable"] += line["remaining"]
        row["prepaid_in" if incoming else "prepaid_out"] += line["advance"]
        row["count"] += int(bool(line["remaining"]))
        if fee.vehicle and fee.vehicle.staff:
            row["staff"].add(fee.vehicle.staff)
    for entry in Payment.objects.filter(actual=end).values("fee__partner_id", "fee__direction").annotate(total=Sum("cents")):
        row = units[entry["fee__partner_id"]]
        row["day_in" if entry["fee__direction"] == Fee.Direction.IN else "day_out"] = entry["total"]
    unit_balances = sorted(units.values(), key=lambda row: (-(row["receivable"] + row["payable"]), row["partner"].name))
    for row in unit_balances:
        row["staff_names"] = "、".join(sorted(row["staff"]))
    journal = Payment.objects.filter(actual__lte=end).select_related("fee__partner")
    if start:
        journal = journal.filter(actual__gte=start)
    if download:
        balance_rows = ((index, row["partner"].name, row["staff_names"], yuan(row["receivable"]),
                         yuan(row["payable"]), yuan(row["prepaid_in"]), yuan(row["prepaid_out"]),
                         yuan(row["day_in"]), yuan(row["day_out"]), row["count"])
                        for index, row in enumerate(unit_balances, 1))
        journal_rows = ((item.actual, item.bank, item.fee.partner.name,
                         cash_direction(item.fee.direction, item.cents), yuan(abs(item.cents)))
                        for item in journal.iterator())
        return workbook_response("业务看板",
            ("单位未结余额", ["编号", "往来单位", "业务员", "应收未收（元）", "应付未付（元）", "预收多收（元）",
                             "预付多付（元）", "查询日实收（元）", "查询日实付（元）", "未结款项"], balance_rows),
            ("银行收付款日记账", ["日期", "银行", "收付款单位", "收款／付款", "金额（元）"], journal_rows))
    journal_page, journal_parameters = pager(request, journal, "journal")
    return render_page(
        request, "业务看板", screen="home", metrics=metrics(totals),
        my_vehicles=Vehicle.objects.filter(assigned=request.user).count(),
        my_payments=Payment.objects.filter(assigned=request.user).count(),
        journal_page=journal_page, journal_parameters=journal_parameters, unit_balances=unit_balances,
        **date_context(start, end),
    )


def statement_rows(start, end):
    totals = report(start, end)
    incoming, outgoing = totals["in"], totals["out"]
    pending = open_fees(start, end).exclude(cents=F("settled"))
    return [
        ("期间新增应收", incoming["due"]), ("期间新增应付", outgoing["due"]),
        ("期间实收", incoming["cash"]), ("期间实付", outgoing["cash"]),
        ("期间净收款", incoming["cash"] - outgoing["cash"]),
        ("应收未收", incoming["balance"]), ("应付未付", outgoing["balance"]),
        ("未收减未付", incoming["balance"] - outgoing["balance"]),
        ("预收／多收", incoming["advance"]), ("预付／多付", outgoing["advance"]),
    ], pending


@login_required
def statement(request):
    start, end = period(request, open_end=True)
    figures, pending = statement_rows(start, end)
    page, parameters = pager(request, pending)
    return render_page(request, "总统计表", template="总统计表.html", screen="statement",
        figures=figures, page=page, parameters=parameters,
        lines=[fee_line(fee) for fee in page], detail_end=end.isoformat(), **date_context(start, end))


@never_cache
@login_required
def statement_download(request):
    start, end = period(request, open_end=True)
    with transaction.atomic():
        figures, pending = statement_rows(start, end)
        buffer = export_statement(start, end, figures, pending)
    return FileResponse(buffer, as_attachment=True, filename=f"往来总统计表_{timezone.localdate()}.xlsx")


def workbook_response(filename, *sheets):
    response = FileResponse(workbook_buffer(*sheets), as_attachment=True,
                            filename=f"{filename}_{timezone.localdate()}.xlsx")
    add_never_cache_headers(response)
    return response


@login_required
def vehicles(request, *, summary=False, download=False):
    search = request.GET.get("q", "").strip()
    mine = request.GET.get("mine") == "1"
    start, end = period(request, open_end=True)
    rows = Vehicle.objects.select_related(*(field.name for field in VEHICLE_FIELDS if field.is_relation))
    if start:
        rows = rows.filter(loaded__gte=start)
    rows = rows.filter(loaded__lte=end)
    if mine:
        rows = rows.filter(assigned=request.user)
    if search:
        rows = rows.filter(Q(number__icontains=search) | Q(plate__icontains=search) |
                           Q(staff__icontains=search) | Q(upstream__name__icontains=search) | Q(downstream__name__icontains=search))
    sales_unit = request.GET.get("sales_unit", "").strip()[:60]
    purchase_unit = request.GET.get("purchase_unit", "").strip()[:60]
    plate = request.GET.get("plate", "").strip()[:40]
    if sales_unit:
        rows = rows.filter(Q(downstream__name__icontains=sales_unit) |
                           Q(downstream__isnull=True, extras__pending_partners__downstream__icontains=sales_unit))
    if purchase_unit:
        rows = rows.filter(Q(upstream__name__icontains=purchase_unit) |
                           Q(upstream__isnull=True, extras__pending_partners__upstream__icontains=purchase_unit))
    if plate:
        rows = rows.filter(plate__icontains=plate)
    if download:
        return workbook_response("车辆汇总明细表", ("车辆汇总明细表", VEHICLE_HEADERS, map(vehicle_values, rows.iterator())))
    page, parameters = pager(request, rows)
    if summary:
        return render_page(request, "车辆汇总明细表", template="车辆汇总明细.html", screen="vehicle-summary",
            headers=VEHICLE_HEADERS, rows=[(item.pk, vehicle_values(item)) for item in page],
            page=page, parameters=parameters, q=search, mine=mine, sales_unit=sales_unit,
            purchase_unit=purchase_unit, plate=plate, **date_context(start, end))
    for vehicle in page:
        vehicle.margin = vehicle_totals(vehicle)[2]
    return render_page(request, "车辆业务", screen="vehicles", page=page, parameters=parameters, q=search,
        mine=mine, **date_context(start, end))


@login_required
def vehicle_detail(request, pk):
    obj = get_object_or_404(Vehicle.objects.select_related("upstream", "downstream", "carrier", "assigned"), pk=pk)
    costs, income, margin = vehicle_totals(obj)
    fees = [fee_line(fee) for fee in open_fees(None, timezone.localdate()).filter(vehicle=obj)]
    return render_page(request, f"车辆业务 {obj.number}", screen="vehicle", vehicle=obj, lines=fees,
        detail_metrics=[("上游成本", costs), ("下游收入", income), ("单车毛利", margin)],
        extras=[(label, obj.extras[name]) for name, label in EXTRA_LABELS if name in obj.extras])


@login_required
def vehicle_edit(request, pk=None):
    if not allowed(request.user, "vehicles"):
        raise PermissionDenied
    obj = get_object_or_404(Vehicle, pk=pk) if pk else None
    form = VehicleForm(request.POST or None, instance=obj, initial={} if obj else {"assigned": request.user},
                       can_add_partners=allowed(request.user, "partners"))
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                vehicle = form.save(commit=False)
                pending = vehicle.extras.get("pending_partners", {})
                for key in form.inline_partners:
                    name = form.cleaned_data.get(f"new_{key}")
                    if name:
                        partner_obj, created = Partner.objects.get_or_create(name=name)
                        if created:
                            audit(request.user, "新增单位", partner_obj.name, after=snapshot(partner_obj))
                        setattr(vehicle, key, partner_obj)
                        pending.pop(key, None)
                if not pending:
                    vehicle.extras.pop("pending_partners", None)
                item = save_vehicle(vehicle, form.cleaned_data["revision_token"], request.user, pk)
        except ValidationError as exc:
            conflict(form, exc)
        except IntegrityError:
            form.add_error("number", "这个业务编号已经存在。")
        else:
            messages.success(request, "车辆业务已保存。")
            return redirect("vehicle", pk=item.pk)
    return simple_form(request, "修改车辆业务" if pk else "新增车辆业务", form,
        wide=True, cancel=reverse("vehicle", args=[pk]) if pk else reverse("vehicles"),
        groups=(
            ("返款及单独入账日期", {
                *form.rebate_partners, *(f"new_{key}" for key in form.rebate_partners),
                "upstream_rebate", "downstream_rebate", "freight_date", "upstream_rebate_date", "downstream_rebate_date",
            }),
            ("其他车辆、司机与票据资料", {name for name, _ in EXTRA_LABELS}),
        ))


@login_required
def payments(request, *, download=False):
    search = request.GET.get("q", "").strip()
    mine = request.GET.get("mine") == "1"
    start, end = period(request, open_end=True)
    rows = Payment.objects.select_related("fee__partner", "assigned", "author").filter(actual__lte=end)
    if start:
        rows = rows.filter(actual__gte=start)
    if mine:
        rows = rows.filter(assigned=request.user)
    if search:
        rows = rows.filter(Q(fee__key__icontains=search) | Q(fee__partner__name__icontains=search) | Q(reference__icontains=search) | Q(bank__icontains=search))
    bank = request.GET.get("bank", "").strip()
    banks = Payment.objects.exclude(bank="").order_by("bank").values_list("bank", flat=True).distinct()
    if bank:
        rows = rows.filter(bank=bank)
    if download:
        return workbook_response("银行收付款明细", ("收付款", PAYMENT_HEADERS, map(payment_values, rows.iterator())))
    page, parameters = pager(request, rows)
    return render_page(request, "银行收付款明细", screen="payments", page=page, parameters=parameters, q=search,
        mine=mine, bank=bank, banks=banks, **date_context(start, end))


@login_required
def payment_edit(request, pk=None):
    if not allowed(request.user, "payments"):
        raise PermissionDenied
    obj = get_object_or_404(Payment, pk=pk) if pk else None
    initial = {} if pk else {"assigned": request.user}
    if not pk and request.GET.get("fee", "").isdigit():
        initial["fee"] = int(request.GET["fee"])
    partner_id = request.GET.get("partner", "")
    partner_id = int(partner_id) if partner_id.isdigit() and not pk else None
    form = PaymentForm(request.POST or None, instance=obj, initial=initial, selected_partner=partner_id)
    if request.method == "POST" and form.is_valid():
        try:
            saved = save_payment(form.save(commit=False), form.cleaned_data["revision_token"], request.user, pk)
        except (ValidationError, IntegrityError) as exc:
            form.add_error(None, exc.message if isinstance(exc, ValidationError) else "保存冲突，请刷新后再核对。")
        else:
            messages.success(request, "收付款已保存。")
            return redirect("partner", pk=saved.fee.partner_id)
    return simple_form(request, "修改收付款" if pk else "登记收付款", form, cancel=reverse("payments"),
        groups=(("凭证及备注", {"reference", "note"}),))


@login_required
def partners(request, *, download=False):
    search = request.GET.get("q", "").strip()
    rows = Partner.objects.filter(name__icontains=search) if search else Partner.objects.all()
    if download:
        return workbook_response("往来单位目录", ("往来单位", PARTNER_HEADERS, rows.values_list("name", "note")))
    page, parameters = pager(request, rows)
    return render_page(request, "单位对账", screen="partners", page=page, parameters=parameters, q=search)


@login_required
def partner(request, pk):
    obj = get_object_or_404(Partner, pk=pk)
    start, end = period(request)
    page, parameters = pager(request, open_fees(start, end, obj))
    cash = Payment.objects.filter(fee__partner=obj, actual__lte=end).select_related("fee")
    if start:
        cash = cash.filter(actual__gte=start)
    cash_page, cash_parameters = pager(request, cash, "cash")
    flow_page, flow_parameters = pager(request, list(reversed(list(rolling(start, end, obj)))), "flow")
    statement = partner_statement_context(request, obj, start, end)
    return render_page(request, obj.name, screen="partner", partner=obj, page=page, parameters=parameters,
        lines=[fee_line(fee) for fee in page], metrics=metrics(report(start, end, obj)),
        cash_page=cash_page, cash_parameters=cash_parameters,
        flows=flow_page, flow_parameters=flow_parameters, **statement)


def partner_statement_context(request, partner, start, end):
    direction = request.GET.get("direction")
    if direction not in Fee.Direction.values:
        directions = set(Fee.objects.filter(partner=partner, booked__lte=end).order_by()
                         .values_list("direction", flat=True).distinct())
        direction = Fee.Direction.OUT if directions == {Fee.Direction.OUT} else Fee.Direction.IN
    company = tuple(request.GET.get(key, "").strip()[:100] for key in ("company", "contact", "phone"))
    counterparty = (partner.name, partner.contact, partner.phone)
    seller, buyer = (company, counterparty) if direction == Fee.Direction.IN else (counterparty, company)
    statement_title = "应收对账单" if direction == Fee.Direction.IN else "应付对账单"
    with transaction.atomic():
        report_data = reconciliation(partner, direction, start, end)
    dates = date_context(start, end)
    parameters = request.GET.copy()
    for key in ("page", "cash", "flow"):
        parameters.pop(key, None)
    for key, value in dates.items():
        parameters[key] = value
    parameters["direction"] = direction
    parameters["download"] = "1"
    return dict(seller=seller, buyer=buyer, company=company, direction=direction,
                statement_title=statement_title, headers=DETAIL_HEADERS, report_data=report_data,
                download_query=parameters.urlencode(), **dates)


@never_cache
@login_required
def partner_reconciliation(request, pk):
    partner = get_object_or_404(Partner, pk=pk)
    start, end = period(request)
    context = partner_statement_context(request, partner, start, end)
    title = context["statement_title"]
    if request.GET.get("download") == "1":
        span = f"{context['start'] or '不限'} 至 {context['end']}"
        buffer = export_reconciliation(title, context["seller"], context["buyer"], span, context["report_data"])
        return FileResponse(buffer, as_attachment=True, filename=f"{partner.name}_{title}_{end}.xlsx")
    return render_page(request, title, template="模板对账单.html", screen="partner", partner=partner, **context)


@login_required
def partner_edit(request, pk=None):
    if not allowed(request.user, "partners"):
        raise PermissionDenied
    obj = get_object_or_404(Partner, pk=pk) if pk else None
    form = PartnerForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                orig = Partner.objects.get(pk=pk) if pk else None
                if orig and any(getattr(orig, field) != form.cleaned_data[f"original_{field}"] for field in ("name", "note", "contact", "phone")):
                    raise DomainError("单位资料已被其他成员修改，请刷新后重新编辑。")
                saved = form.save()
                audit(request.user, "修改单位" if pk else "新增单位", saved.name,
                      snapshot(orig) if orig else None, snapshot(saved))
        except (DomainError, IntegrityError) as exc:
            form.add_error(None, exc.message if isinstance(exc, DomainError) else "该单位名称已存在。")
        else:
            messages.success(request, "单位资料已保存。")
            return redirect("partner", pk=saved.pk)
    return simple_form(request, "修改单位" if pk else "新增单位", form, cancel=reverse("partners"))


@login_required
@require_http_methods(["GET", "POST"])
def partner_delete(request, pk):
    if not allowed(request.user, "partners"):
        raise PermissionDenied
    if request.method == "POST":
        try:
            with transaction.atomic():
                obj = get_object_or_404(Partner, pk=pk)
                if obj.name != request.POST.get("confirmed_name"):
                    messages.error(request, "单位名称已被修改，请核对后重新确认。")
                    return redirect("partner-delete", pk=pk)
                before = snapshot(obj)
                obj.delete()
                audit(request.user, "删除单位", before["name"], before=before)
        except ProtectedError:
            messages.error(request, "这个单位已有车辆或款项关联。可以编辑名称，或先核对并更正关联记录。")
            return redirect("partner", pk=pk)
        messages.success(request, "该单位已删除。")
        return redirect("partners")

    obj = get_object_or_404(Partner, pk=pk)
    return render_page(request, "确认删除单位", template="删除单位.html", screen="partner", partner=obj)


def payment_chain_version(payments):
    versions = ":".join(record_version(payment) for payment in payments)
    return salted_hmac("ledger.payment_chain_version", versions).hexdigest()


def record_version(obj):
    return salted_hmac("ledger.record_version", f"{obj._meta.label}:{obj.pk}:{snapshot(obj)}").hexdigest()


@login_required
def openings(request):
    search = request.GET.get("q", "").strip()
    start, end = period(request, open_end=True)
    rows = open_fees(start, end).filter(kind=Fee.Kind.OPENING)
    if search:
        rows = rows.filter(Q(key__icontains=search) | Q(partner__name__icontains=search))
    page, parameters = pager(request, rows)
    return render_page(request, "期初余额明细", template="期初余额.html", screen="payments",
                       lines=[fee_line(fee) for fee in page], page=page, parameters=parameters,
                       q=search, **date_context(start, end))


@login_required
def opening(request, pk=None):
    if not allowed(request.user, "payments"):
        raise PermissionDenied
    original = get_object_or_404(Fee, pk=pk, kind=Fee.Kind.OPENING) if pk else None
    chosen = request.GET.get("partner", "")
    initial = {"booked": timezone.localdate(), "partner": chosen if chosen.isdigit() else None}
    if original:
        initial = {"key": original.key.removeprefix("期初-"), "booked": original.booked,
                   "partner": original.partner_id, "direction": original.direction,
                   "amount": yuan(original.cents), "note": original.note, "version": record_version(original)}
    form = OpeningForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                fields = dict(form.cleaned_data)
                version = fields.pop("version")
                fields["cents"] = units_to_cents(fields.pop("amount"))
                fields["key"] = "期初-" + fields["key"]
                if original:
                    fee = get_object_or_404(Fee, pk=pk, kind=Fee.Kind.OPENING)
                    if not constant_time_compare(record_version(fee), version):
                        raise DomainError("这笔期初余额已被其他成员修改。请重新打开后核对。")
                    if (fee.partner_id != fields["partner"].pk or fee.direction != fields["direction"]) and fee.payments.exists():
                        raise DomainError("这笔期初余额已有收付款。请先核对原流水，再更改单位或方向。")
                    before = snapshot(fee)
                    for name, value in fields.items():
                        setattr(fee, name, value)
                    fee.save(update_fields=fields)
                    audit(request.user, "修改期初余额", fee.key, before=before, after=snapshot(fee))
                else:
                    fee = Fee.objects.create(kind=Fee.Kind.OPENING, **fields)
                    audit(request.user, "登记期初余额", fee.key, after=snapshot(fee))
        except DomainError as exc:
            conflict(form, exc)
        except IntegrityError:
            form.add_error("key", "期初编号已存在。")
        else:
            messages.success(request, "期初余额已保存。")
            return redirect("partner", pk=fee.partner_id)
    return simple_form(request, "修改期初余额" if pk else "登记期初余额", form,
        cancel=reverse("partner", args=[original.partner_id]) if original else reverse("partners"),
        help_text="录入启用台账前已经存在的应收或应付款。选择单位、期初日期和方向，再填金额。")


RECORD_DELETIONS = {
    "vehicle": ("vehicles", "车辆业务", Vehicle.objects.all()),
    "payment": ("payments", "收付款", Payment.objects.select_related("fee__partner")),
    "opening": ("payments", "期初余额", Fee.objects.filter(kind=Fee.Kind.OPENING).select_related("partner")),
}


@login_required
@require_http_methods(["GET", "POST"])
def record_delete(request, pk, *, kind):
    permission, label, queryset = RECORD_DELETIONS[kind]
    if not allowed(request.user, permission):
        raise PermissionDenied
    obj = get_object_or_404(queryset, pk=pk)
    if kind == "vehicle":
        title, detail = obj.number, f"车牌 {obj.plate or '未填写'} · 装车日期 {obj.loaded}"
        cancel, destination = reverse("vehicle", args=[pk]), "vehicles"
        linked = Payment.objects.filter(fee__vehicle_id=pk).select_related("fee__partner").order_by("pk")
    elif kind == "payment":
        title = obj.fee.key
        detail = f"{obj.fee.partner} · {obj.actual} · {yuan(obj.cents):,.2f} 元 · 凭证 {obj.reference or '未填写'}"
        cancel, destination = reverse("payments"), "payments"
        linked = Payment.objects.none()
    else:
        title, detail = obj.key, f"{obj.partner} · {obj.booked} · {yuan(obj.cents):,.2f} 元"
        cancel, destination = reverse("partner", args=[obj.partner_id]), "partners"
        linked = Payment.objects.filter(fee_id=pk).select_related("fee__partner").order_by("pk")

    if request.method == "POST":
        try:
            with transaction.atomic():
                obj = get_object_or_404(queryset, pk=pk)
                if not constant_time_compare(record_version(obj), request.POST.get("version", "")):
                    messages.error(request, "这条记录已被修改，请重新核对后再确认。")
                    return redirect(request.path)

                payments = list(linked)
                delete_linked = request.POST.get("delete_linked") == "1"
                if payments and delete_linked:
                    if not allowed(request.user, "payments"):
                        raise PermissionDenied
                    if not constant_time_compare(payment_chain_version(payments), request.POST.get("linked_version", "")):
                        messages.error(request, "关联收付款已变化，请核对最新清单后重新确认。")
                        return redirect(request.path)
                elif payments:
                    messages.error(request, "这条记录已有实际收付款。请核对删除页上的关联流水并明确确认。")
                    return redirect(cancel)

                before = snapshot(obj, ("request_key", "source_key")) if kind == "payment" else snapshot(obj)
                if payments:
                    before["关联收付款"] = [snapshot(payment, ("request_key", "source_key")) for payment in payments]
                    linked.delete()
                if kind == "vehicle":
                    before["关联款项"] = [snapshot(fee) for fee in obj.fees.all()]
                    obj.fees.all().delete()
                obj.delete()
                audit(request.user, f"删除{label}", title, before=before)
        except ProtectedError:
            messages.error(request, "存在仍被引用的关联记录，请刷新后重新核对。")
            return redirect(cancel)
        messages.success(request, f"{label}已删除。" + (f"已一并删除 {len(payments)} 笔关联收付款。" if payments else ""))
        return redirect(destination) if kind != "opening" else redirect(cancel)

    payments = list(linked)
    return render_page(request, f"确认删除{label}", template="删除业务记录.html",
                       item=title, detail=detail, cancel=cancel, version=record_version(obj),
                       fee_count=obj.fees.count() if kind == "vehicle" else 0,
                       linked_payments=payments, linked_version=payment_chain_version(payments))


@never_cache
@manager
def export_all(request):
    filename = f"车辆往来全部台账_{timezone.localdate()}.xlsx"
    return FileResponse(export_ledger(), as_attachment=True, filename=filename)


@login_required
def export_partner(request, pk):
    obj = get_object_or_404(Partner, pk=pk)
    start, end = period(request)
    with transaction.atomic():
        charges = []
        for fee in open_fees(start, end, obj).iterator():
            line = fee_line(fee)
            charges.append((fee.key, fee.booked, fee.get_direction_display(), yuan(fee.cents),
                            yuan(fee.settled), yuan(line["remaining"]), yuan(line["advance"])))
        cash = Payment.objects.filter(fee__partner=obj, actual__lte=end).select_related("fee__partner", "assigned")
        if start:
            cash = cash.filter(actual__gte=start)
        movements = [(day, key, note, yuan(delta), yuan(receivable), yuan(payable))
                     for day, key, note, delta, receivable, payable in rolling(start, end, obj)]
        receipts = list(map(payment_values, cash.iterator()))
    return workbook_response(f"{obj.name}往来对账",
        ("款项明细", ["款项编号", "单据日期", "方向", "应计金额（元）", "截至实结（元）", "未结余额（元）", "预收预付（元）"], charges),
        ("滚动余额", ["日期", "款项编号", "摘要", "余额变动（元）", "应收滚动余额（元）", "应付滚动余额（元）"], movements),
        ("实际收付款", PAYMENT_HEADERS, receipts),
    )


@login_required
def sales(request, *, download=False):
    start, end = period(request, open_end=True)
    choice = request.GET.get("staff", "").strip()
    matches = Vehicle.objects.filter(Q(unloaded__lte=end) | Q(unloaded__isnull=True, loaded__lte=end))
    if start:
        matches = matches.filter(Q(unloaded__gte=start) | Q(unloaded__isnull=True, loaded__gte=start))
    if choice:
        matches = matches.filter(staff=choice)
    staff_names = Vehicle.objects.exclude(staff="").order_by("staff").values_list("staff", flat=True).distinct()
    matches = matches.select_related("downstream")
    if download:
        displayed = list(matches)
    else:
        page, parameters = pager(request, matches)
        displayed = list(page)
    summary = [0, 0, 0]
    for item in matches.iterator():
        for i, value in enumerate(vehicle_totals(item)):
            summary[i] += value or 0
    sale_fees = open_fees(start, end).filter(kind=Fee.Kind.SELL, vehicle__isnull=False)
    if choice:
        sale_fees = sale_fees.filter(vehicle__staff=choice)
    page_vehicle_ids = {item.pk for item in displayed}
    sale_totals = dict(count=0, tonnes=0, due=0, settled=0, remaining=0, advance=0)
    page_sales = {}
    for fee in sale_fees.iterator():
        line = fee_line(fee)
        sale_totals["count"] += 1
        sale_totals["tonnes"] += fee.vehicle.sell_qty or 0
        sale_totals["due"] += fee.cents
        for key in ("settled", "remaining", "advance"):
            sale_totals[key] += line[key]
        if fee.vehicle_id in page_vehicle_ids:
            page_sales[fee.vehicle_id] = line
    for item in displayed:
        item.totals = vehicle_totals(item)
        item.sale = page_sales.get(item.pk)
    if download:
        details = []
        for item in displayed:
            line = item.sale
            details.append((item.number, item.staff, str(item.downstream) if item.downstream else None,
                item.unloaded or item.loaded, item.plate, item.sell_qty, yuan(line["fee"].cents) if line else None,
                *(yuan(line[key]) if line else None for key in ("settled", "remaining", "advance")),
                *(yuan(value) if value is not None else None for value in item.totals)))
        return workbook_response("业务员销售统计",
            ("业务员汇总", ["业务员", "开始日期", "截止日期", "销售车次", "销售吨数（吨）", "销售应收（元）",
                          "累计实收（元）", "未收余额（元）", "预收多收（元）", "上游成本（元）", "下游收入（元）", "毛利（元）"],
             [(choice or "全部业务员", start, end if end != date.max else None, sale_totals["count"], sale_totals["tonnes"],
               *(yuan(sale_totals[key]) for key in ("due", "settled", "remaining", "advance")), *(yuan(value) for value in summary))]),
            ("逐车明细", ["业务编号", "业务员", "销售单位", "业务日期", "车牌号", "销售吨数（吨）", "销售应收（元）",
                        "累计实收（元）", "未收（元）", "预收（元）", "上游成本（元）", "下游收入（元）", "毛利（元）"], details),
        )
    return render_page(request, "业务员查询", screen="sales", metrics=list(zip(("上游成本", "下游收入", "总毛利"), summary)),
        sale_totals=sale_totals, page=page, parameters=parameters, staff_names=staff_names,
        selected_staff=choice, **date_context(start, end))


@manager
def accounts(request):
    search = request.GET.get("q", "").strip()[:150]
    users = User.objects.select_related("ledger_access").order_by("username")
    if search:
        users = users.filter(Q(username__icontains=search) | Q(first_name__icontains=search))
    page, parameters = pager(request, users)
    return render_page(request, "成员与权限", screen="accounts", page=page, parameters=parameters, q=search)


@manager
def account_new(request):
    form = NewAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            obj = form.save()
            Access.objects.create(user=obj)
            audit(request.user, "创建成员", obj.username, after={"显示名": obj.first_name})
        messages.success(request, "成员已创建。")
        return redirect("account-edit", pk=obj.pk)
    return simple_form(request, "新增成员", form, cancel=reverse("accounts"))


@manager
def account_edit(request, pk):
    obj = get_object_or_404(User, pk=pk, is_staff=False)
    profile, _ = Access.objects.get_or_create(user=obj)
    form = AccessForm(request.POST or None, instance=profile, initial={"active": obj.is_active})
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            old_profile = Access.objects.get(pk=profile.pk)
            before = snapshot(old_profile)
            old_user = User.objects.get(pk=obj.pk)
            before["允许登录"] = old_user.is_active
            updated = form.save()
            old_user.is_active = form.cleaned_data["active"]
            old_user.save(update_fields=["is_active"])
            audit(request.user, "调整成员权限", obj.username, before, snapshot(updated) | {"允许登录": old_user.is_active})
        messages.success(request, "成员权限已保存。")
        return redirect("accounts")
    return simple_form(request, f"调整成员权限 · {obj.username}", form, cancel=reverse("accounts"))


@manager
@never_cache
def password_reset(request, pk):
    member = get_object_or_404(User, pk=pk, is_staff=False)
    generate = request.POST.get("action") == "generate"
    form = SetPasswordForm(member, request.POST if request.method == "POST" and not generate else None)
    if request.method == "POST" and (generate or form.is_valid()):
        with transaction.atomic():
            member = get_object_or_404(User, pk=pk, is_staff=False)
            if not constant_time_compare(request.POST.get("version", ""), password_reset_version(member)):
                messages.error(request, "密码重置页面已过期。请在需要时重新操作。")
                return redirect("account-password", pk=pk)
            new_password = token_urlsafe(18) if generate else form.cleaned_data["new_password1"]
            member.set_password(new_password)
            member.save(update_fields=["password"])
            audit(request.user, "重置成员密码", member.username)
        if generate:
            return render_page(request, "成员密码已重置", template="成员密码.html",
                member=member, generated_password=new_password)
        messages.success(request, "成员密码已重置。")
        return redirect("accounts")
    return render_page(request, f"重置密码 · {member.username}", template="成员密码.html",
        member=member, form=form, reset_version=password_reset_version(member))


@manager
def imports(request, pk=None):
    batch = get_object_or_404(ImportPreview, pk=pk, owner=request.user) if pk else None
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "commit" and batch:
                values = commit(batch.pk, request.user, set(request.POST.getlist("include")))
                messages.success(request, "已导入。" + "，".join(f"{k} {v} 条" for k,v in values.items()))
                return redirect("imports")
            if action == "default":
                if not SOURCE.is_file():
                    raise DomainError("找不到约定的底稿，请手动选择本地工作簿。")
                data = SOURCE.read_bytes()
                name = SOURCE.name
            elif action == "upload":
                uploaded = request.FILES.get("workbook")
                if not uploaded or uploaded.size > 30_000_000 or not uploaded.name.lower().endswith(".xlsx"):
                    raise DomainError("请选择 30 兆字节以内的电子表格工作簿。")
                data, name = uploaded.read(), uploaded.name
            else:
                raise DomainError("请选择要执行的导入操作。")
            batch = preview(request.user, name, data)
            return redirect("import-preview", pk=batch.pk)
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, "；".join(exc.messages) if isinstance(exc, ValidationError) else "导入存在重复或不完整数据，本批未写入。")
    return render_page(request, "旧账导入", screen="imports", batch=batch, has_source=SOURCE.is_file(),
        previous=ImportPreview.objects.filter(owner=request.user).defer("payload").order_by("-pk")[:12])


@manager
def audit_log(request):
    start, end = period(request)
    search = request.GET.get("q", "").strip()[:150]
    rows = Audit.objects.select_related("user").filter(happened__date__lte=end)
    if start:
        rows = rows.filter(happened__date__gte=start)
    if search:
        rows = rows.filter(Q(user__username__icontains=search) | Q(user__first_name__icontains=search)
                           | Q(action__icontains=search) | Q(item__icontains=search))
    page, parameters = pager(request, rows)
    return render_page(request, "操作日志", screen="audit", page=page, parameters=parameters,
        q=search, **date_context(start, end))


@manager
def backups(request):
    if request.method == "POST":
        item = make_backup()
        audit(request.user, "创建数据库备份", item.name)
        messages.success(request, "备份已创建。")
        return redirect("backups")
    folder = settings.DATA_DIR / "备份"
    files = sorted(folder.glob("车辆往来_*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)[:40]
    return render_page(request, "账本备份", screen="backups", backups=files)


@manager
def backup_download(request, name):
    path = settings.DATA_DIR / "备份" / name
    if not name.startswith("车辆往来_") or not name.endswith(".sqlite3") or not path.is_file():
        return HttpResponseNotFound()
    audit(request.user, "下载数据库备份", name)
    return FileResponse(path.open("rb"), as_attachment=True, filename=name)


def style(request):
    return FileResponse((Path(settings.BASE_DIR) / "界面" / "样式.css").open("rb"), content_type="text/css")

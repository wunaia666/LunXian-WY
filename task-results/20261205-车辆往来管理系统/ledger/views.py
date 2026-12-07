from datetime import date
from functools import wraps
from io import BytesIO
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
from django.db.models import Q
from django.http import FileResponse, HttpResponseNotFound
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from openpyxl import Workbook

from .backup import make_backup
from .domain import (DomainError, audit, fee_line, open_fees, report, rolling, save_payment,
                     save_vehicle, snapshot, summarize_accounts, units_to_cents, vehicle_totals)
from .exporter import export_ledger
from .forms import (
    AccessForm, AdminRecoveryPasswordForm, EXTRA_LABELS, LedgerLoginForm, NewAccountForm,
    OpeningForm, PartnerForm, PaymentForm, SetupAccountForm, VehicleForm,
)
from .importer import commit, preview
from .models import Access, Audit, Fee, ImportPreview, Partner, Payment, Vehicle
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


def period(request):
    today = timezone.localdate()
    start_value = request.GET.get("start", "")
    end_value = request.GET.get("end", "")
    try:
        start = date.fromisoformat(start_value) if start_value else None
        end = date.fromisoformat(end_value) if end_value else today
        if start and start > end:
            raise ValueError
    except ValueError:
        messages.error(request, "日期范围有误，已显示截至今天的数据。")
        start, end = None, today
    return start, end


def date_context(start, end):
    return dict(start=start.isoformat() if start else "", end=end.isoformat())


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
def home(request):
    start, end = period(request)
    totals, units = summarize_accounts(start, end, include_units=True)
    unit_balances = sorted(units, key=lambda row: (-(row["in"] + row["out"]), row["partner"].name))[:6]
    chart_max = max((max(row["in"], row["out"]) for row in unit_balances), default=1)
    recent = Vehicle.objects.filter(loaded__lte=end).select_related("upstream", "downstream")
    if start:
        recent = recent.filter(loaded__gte=start)
    return render_page(
        request, "业务看板", screen="home", metrics=metrics(totals),
        my_vehicles=Vehicle.objects.filter(assigned=request.user).count(),
        my_payments=Payment.objects.filter(assigned=request.user).count(),
        recent_vehicles=recent[:6], unit_balances=unit_balances, chart_max=chart_max,
        **date_context(start, end),
    )


@login_required
def vehicles(request):
    search = request.GET.get("q", "").strip()
    mine = request.GET.get("mine") == "1"
    rows = Vehicle.objects.select_related("upstream", "downstream", "carrier", "assigned")
    if mine:
        rows = rows.filter(assigned=request.user)
    if search:
        rows = rows.filter(Q(number__icontains=search) | Q(plate__icontains=search) |
                           Q(staff__icontains=search) | Q(upstream__name__icontains=search) | Q(downstream__name__icontains=search))
    page, parameters = pager(request, rows)
    for vehicle in page:
        vehicle.margin = vehicle_totals(vehicle)[2]
    return render_page(request, "车辆业务", screen="vehicles", page=page, parameters=parameters, q=search, mine=mine)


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
    form = VehicleForm(request.POST or None, instance=obj, initial={} if obj else {"assigned": request.user})
    if request.method == "POST" and form.is_valid():
        try:
            item = save_vehicle(form.save(commit=False), form.cleaned_data["revision_token"], request.user, pk)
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
            ("返款及单独入账日期", {"upstream_rebate_partner", "downstream_rebate_partner",
                "upstream_rebate", "downstream_rebate", "freight_date", "upstream_rebate_date", "downstream_rebate_date"}),
            ("其他车辆、司机与票据资料", {name for name, _ in EXTRA_LABELS}),
        ))


@login_required
def payments(request):
    search = request.GET.get("q", "").strip()
    mine = request.GET.get("mine") == "1"
    rows = Payment.objects.select_related("fee__partner", "assigned", "author")
    if mine:
        rows = rows.filter(assigned=request.user)
    if search:
        rows = rows.filter(Q(fee__key__icontains=search) | Q(fee__partner__name__icontains=search) | Q(reference__icontains=search))
    page, parameters = pager(request, rows)
    return render_page(request, "收付款", screen="payments", page=page, parameters=parameters, q=search, mine=mine)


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
def partners(request):
    search = request.GET.get("q", "").strip()
    rows = Partner.objects.filter(name__icontains=search) if search else Partner.objects.all()
    page, parameters = pager(request, rows)
    return render_page(request, "单位对账", screen="partners", page=page, parameters=parameters, q=search)


@login_required
def partner(request, pk):
    obj = get_object_or_404(Partner, pk=pk)
    start, end = period(request)
    page, parameters = pager(request, open_fees(start, end, obj))
    flow_page, flow_parameters = pager(request, list(reversed(list(rolling(start, end, obj)))), "flow")
    return render_page(request, obj.name, screen="partner", partner=obj, page=page, parameters=parameters,
        lines=[fee_line(fee) for fee in page], metrics=metrics(report(start, end, obj)),
        flows=flow_page, flow_parameters=flow_parameters, **date_context(start, end))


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
                if orig and (orig.name != form.cleaned_data["original_name"] or orig.note != form.cleaned_data["original_note"]):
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
def opening(request):
    if not allowed(request.user, "payments"):
        raise PermissionDenied
    chosen = request.GET.get("partner", "")
    form = OpeningForm(request.POST or None, initial={"booked": timezone.localdate(), "partner": chosen if chosen.isdigit() else None})
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                fields = dict(form.cleaned_data)
                amount = fields.pop("amount")
                fields["key"] = "期初-" + fields["key"]
                fee = Fee.objects.create(kind=Fee.Kind.OPENING, cents=units_to_cents(amount), **fields)
                audit(request.user, "登记期初余额", fee.key, after=snapshot(fee))
        except IntegrityError:
            form.add_error("key", "期初编号已存在。")
        else:
            messages.success(request, "期初余额已保存。")
            return redirect("partner", pk=fee.partner_id)
    return simple_form(request, "登记期初余额", form, cancel=reverse("partners"))


@never_cache
@manager
def export_all(request):
    filename = f"车辆往来全部台账_{timezone.localdate()}.xlsx"
    return FileResponse(export_ledger(), as_attachment=True, filename=filename)


@login_required
def export_partner(request, pk):
    obj = get_object_or_404(Partner, pk=pk)
    start, end = period(request)
    book = Workbook()
    first = book.active
    first.title = "款项明细"
    first.append(["款项编号", "单据日期", "方向", "应计金额", "截至实结", "未结余额", "预收预付"])
    for fee in open_fees(start, end, obj):
        line = fee_line(fee)
        first.append([fee.key, fee.booked, fee.get_direction_display(), fee.cents / 100,
            fee.settled / 100, line["remaining"] / 100, line["advance"] / 100])
    second = book.create_sheet("滚动余额")
    second.append(["日期", "款项编号", "摘要", "余额变动", "应收滚动余额", "应付滚动余额"])
    for day, key, note, delta, receivable, payable in rolling(start, end, obj):
        second.append([day, key, note, delta / 100, receivable / 100, payable / 100])
    from openpyxl.styles import Font, PatternFill
    for sheet in book.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="17324D")
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = 21
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
                if isinstance(cell.value, (float, int)):
                    cell.number_format = "#,##0.00"
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return FileResponse(buffer, as_attachment=True, filename=f"{obj.name}往来对账_{end}.xlsx")


@login_required
def sales(request):
    start, end = period(request)
    choice = request.GET.get("staff", "").strip()
    matches = Vehicle.objects.filter(Q(unloaded__lte=end) | Q(unloaded__isnull=True, loaded__lte=end))
    if start:
        matches = matches.filter(Q(unloaded__gte=start) | Q(unloaded__isnull=True, loaded__gte=start))
    if choice:
        matches = matches.filter(staff=choice)
    staff_names = Vehicle.objects.exclude(staff="").order_by("staff").values_list("staff", flat=True).distinct()
    page, parameters = pager(request, matches.select_related("downstream"))
    summary = [0, 0, 0]
    for item in matches.iterator():
        for i, value in enumerate(vehicle_totals(item)):
            summary[i] += value or 0
    for item in page:
        item.totals = vehicle_totals(item)
    return render_page(request, "业务员统计", screen="sales", metrics=list(zip(("上游成本", "下游收入", "总毛利"), summary)),
        page=page, parameters=parameters, staff_names=staff_names, selected_staff=choice, **date_context(start, end))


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

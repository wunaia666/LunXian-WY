from datetime import date
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm, UserCreationForm
from django.core.exceptions import ValidationError

from .domain import units_to_cents
from .models import Access, Fee, Partner, Payment, Vehicle


def date_widget():
    return forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


def clean_name(value):
    value = value.strip()
    if not value or any(char in value for char in "|*?~"):
        raise ValidationError("名称或编号不能为空，也不能含竖线、星号、问号或波浪号。")
    return value


def staff_queryset():
    return get_user_model().objects.filter(is_active=True).order_by("username")


EXTRA_LABELS = (
    ("pickup", "提货方式"), ("origin", "货源地"), ("driver", "司机姓名"), ("phone", "司机电话"),
    ("up_method", "上游结算方式"), ("up_bill_date", "上游开票日期"), ("up_bill_no", "上游发票号"),
    ("up_bill_amt", "上游发票金额"), ("up_note", "上游备注"), ("down_method", "下游结算方式"),
    ("down_bill_date", "下游开票日期"), ("down_bill_no", "下游发票号"), ("down_bill_amt", "下游发票金额"),
    ("mail_no", "邮寄单号"), ("mail_date", "邮寄日期"), ("down_note", "下游备注"), ("market", "气库均价"),
    ("list_price", "销售标价"), ("float_amt", "浮动金额"), ("km", "公里数"), ("reward", "奖励金额"),
)


class VehicleForm(forms.ModelForm):
    rebate_partners = {"upstream_rebate_partner": "上游返款单位", "downstream_rebate_partner": "下游返款单位"}
    inline_partners = {"upstream": "进货单位", "downstream": "销售单位", "carrier": "运输单位", **rebate_partners}
    revision_token = forms.IntegerField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = Vehicle
        exclude = ("revision", "extras")
        widgets = {name: date_widget() for name in ("loaded", "unloaded", "freight_date", "upstream_rebate_date", "downstream_rebate_date")}

    def __init__(self, *args, can_add_partners=False, **kwargs):
        super().__init__(*args, **kwargs)
        if can_add_partners:
            order = []
            for key in list(self.fields):
                order.append(key)
                if key in self.inline_partners:
                    name = f"new_{key}"
                    self.fields[name] = forms.CharField(
                        label=f"直接填{self.inline_partners[key]}名称",
                        max_length=Partner._meta.get_field("name").max_length, required=False,
                        help_text="填了这里，就使用这里的名称。目录中没有时会自动添加。",
                    )
                    order.append(name)
            self.order_fields(order)
        else:
            for key in self.inline_partners:
                self.fields[key].help_text = "从单位目录选择。目录缺少单位时，请联系有单位维护权限的同事。"
        for key in self.rebate_partners:
            if can_add_partners:
                self.fields[key].help_text = "有返款时，可在下拉框选择或直接填写单位名称。"
        self.fields["assigned"].queryset = staff_queryset()
        self.fields["assigned"].label_from_instance = lambda user: user.get_full_name() or user.username
        self.fields["note"].widget.attrs["rows"] = 2
        if self.instance.pk:
            number_field = self.add_prefix("number")
            if self.is_bound and number_field not in self.data:
                self.data = self.data.copy()
                self.data[number_field] = self.instance.number
            self.initial["revision_token"] = self.instance.revision
        else:
            self.initial.setdefault("loaded", date.today())
        for name, label in EXTRA_LABELS:
            self.fields[name] = forms.CharField(label=label, max_length=200, required=False)
            self.initial[name] = self.instance.extras.get(name, "")

    def clean_number(self):
        return clean_name(self.cleaned_data["number"])

    def clean(self):
        cleaned = super().clean()
        for key in self.inline_partners:
            field = f"new_{key}"
            if cleaned.get(field):
                try:
                    cleaned[field] = clean_name(cleaned[field])
                except ValidationError as error:
                    self.add_error(field, error)
        for key, label in self.rebate_partners.items():
            amount = key.removesuffix("_partner")
            typed = f"new_{key}"
            if (cleaned.get(amount) and not (cleaned.get(key) or cleaned.get(typed))
                    and key not in self.errors and typed not in self.errors):
                message = f"已填写返款金额，请选择或直接填写{label}。" if typed in self.fields else f"已填写返款金额，请选择{label}。"
                self.add_error(key, message)
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        pending = {name: value for name, value in instance.extras.get("pending_partners", {}).items() if not getattr(instance, name)}
        instance.extras = {name: self.cleaned_data[name] for name, _ in EXTRA_LABELS if self.cleaned_data[name]}
        if pending:
            instance.extras["pending_partners"] = pending
        if commit:
            instance.save()
        return instance


class PaymentForm(forms.ModelForm):
    amount = forms.DecimalField(label="金额（元）", max_digits=15, decimal_places=2)
    revision_token = forms.IntegerField(required=False, widget=forms.HiddenInput)
    submit_token = forms.CharField(max_length=64, required=False, widget=forms.HiddenInput)

    class Meta:
        model = Payment
        fields = ("fee", "actual", "bank", "amount", "reference", "note", "assigned")
        widgets = {"actual": date_widget(), "note": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, selected_partner=None, **kwargs):
        super().__init__(*args, **kwargs)
        fees = Fee.objects.select_related("partner")
        if selected_partner:
            fees = fees.filter(partner_id=selected_partner)
        self.fields["fee"].queryset = fees
        self.fields["fee"].label_from_instance = lambda fee: f"{fee.key} ｜ {fee.partner.name} ｜ {fee.get_direction_display()}"
        self.fields["assigned"].queryset = staff_queryset()
        self.fields["assigned"].label_from_instance = lambda user: user.get_full_name() or user.username
        self.fields["amount"].help_text = "实际收付填正数，退款或冲回填负数。"
        self.fields["bank"].widget.attrs["placeholder"] = "例如：中国银行或中国银行基本户"
        if self.instance.pk:
            self.fields["fee"].disabled = True
            self.initial["amount"] = self.instance.cents / 100
            self.initial["revision_token"] = self.instance.revision
        else:
            self.initial.setdefault("actual", date.today())
            self.initial["submit_token"] = uuid4().hex

    def clean_amount(self):
        value = self.cleaned_data["amount"]
        if not value:
            raise ValidationError("金额不能为零。")
        return value

    def clean_submit_token(self):
        value = self.cleaned_data["submit_token"]
        if not self.instance.pk and (len(value) != 32 or any(c not in "0123456789abcdef" for c in value)):
            raise ValidationError("提交标识无效，请重新打开登记页面。")
        return value

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.cents = units_to_cents(self.cleaned_data["amount"])
        if not instance.pk:
            instance.request_key = self.cleaned_data["submit_token"]
        if commit:
            instance.save()
        return instance


class PartnerForm(forms.ModelForm):
    original_name = forms.CharField(required=False, widget=forms.HiddenInput)
    original_note = forms.CharField(required=False, widget=forms.HiddenInput)
    original_contact = forms.CharField(required=False, widget=forms.HiddenInput, strip=False)
    original_phone = forms.CharField(required=False, widget=forms.HiddenInput, strip=False)

    class Meta:
        model = Partner
        fields = ("name", "contact", "phone", "note")
        widgets = {"note": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial.update(original_name=self.instance.name, original_note=self.instance.note,
                                original_contact=self.instance.contact, original_phone=self.instance.phone)

    def clean_name(self):
        return clean_name(self.cleaned_data["name"])


class OpeningForm(forms.Form):
    version = forms.CharField(required=False, widget=forms.HiddenInput)
    key = forms.CharField(label="期初编号", max_length=Fee._meta.get_field("key").max_length - len("期初-"))
    partner = forms.ModelChoiceField(label="往来单位", queryset=Partner.objects.all())
    direction = forms.ChoiceField(label="方向", choices=Fee.Direction.choices)
    booked = forms.DateField(label="入账日期", widget=date_widget())
    amount = forms.DecimalField(label="未结金额（元）", max_digits=15, decimal_places=2, min_value=0.01)
    note = forms.CharField(label="摘要", required=False, widget=forms.Textarea(attrs={"rows": 3}))

    def clean_key(self):
        return clean_name(self.cleaned_data["key"])


class NewAccountForm(UserCreationForm):
    class Meta:
        model = get_user_model()
        fields = ("username", "first_name")
        labels = {"first_name": "姓名或显示名"}


class LedgerLoginForm(AuthenticationForm):
    remember_login = forms.BooleanField(label="记住登录 30 天", required=False)


class AdminRecoveryPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].help_text = "请输入你想用的新密码。"

    def validate_password_for_user(self, user, password_field_name="new_password2"):
        # 主机恢复页只校验必填和两次输入是否一致。
        pass


class SetupAccountForm(NewAccountForm):
    class Meta(NewAccountForm.Meta):
        fields = ("username",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = "管理员账号"
        self.fields["username"].help_text = ""
        self.fields["password1"].label = "密码"
        self.fields["password1"].help_text = "至少 10 个字符，请使用不易猜到的密码。"
        self.fields["password2"].label = "再输一次密码"
        self.fields["password2"].help_text = ""


class AccessForm(forms.ModelForm):
    active = forms.BooleanField(label="允许登录", required=False, initial=True)

    class Meta:
        model = Access
        fields = ("vehicles", "payments", "partners")

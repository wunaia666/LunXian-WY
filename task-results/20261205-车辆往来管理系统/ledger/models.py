from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models


class Partner(models.Model):
    name = models.CharField("单位名称", max_length=60, unique=True)
    note = models.TextField("备注", blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Access(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ledger_access")
    vehicles = models.BooleanField("可录入车辆", default=True)
    payments = models.BooleanField("可登记收付款", default=True)
    partners = models.BooleanField("可维护单位资料", default=True)


class Vehicle(models.Model):
    number = models.CharField("业务编号", max_length=30, unique=True)
    staff = models.CharField("业务员", max_length=80, blank=True)
    plate = models.CharField("车牌号", max_length=40, blank=True)
    loaded = models.DateField("装车日期")
    unloaded = models.DateField("卸车日期", null=True, blank=True)
    upstream = models.ForeignKey(Partner, verbose_name="进货单位", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    downstream = models.ForeignKey(Partner, verbose_name="销售单位", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    carrier = models.ForeignKey(Partner, verbose_name="运输单位", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    loaded_qty = models.DecimalField("装载量（吨）", max_digits=13, decimal_places=3, null=True, blank=True, validators=[MinValueValidator(0)])
    unloaded_qty = models.DecimalField("实卸量（吨）", max_digits=13, decimal_places=3, null=True, blank=True, validators=[MinValueValidator(0)])
    buy_qty = models.DecimalField("上游结算量（吨）", max_digits=13, decimal_places=3, null=True, blank=True, validators=[MinValueValidator(0)])
    sell_qty = models.DecimalField("下游结算量（吨）", max_digits=13, decimal_places=3, null=True, blank=True, validators=[MinValueValidator(0)])
    buy_price = models.DecimalField("进货单价（元/吨）", max_digits=13, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    sell_price = models.DecimalField("销售单价（元/吨）", max_digits=13, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    freight_price = models.DecimalField("运费单价（元/吨）", max_digits=13, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    upstream_rebate_partner = models.ForeignKey(Partner, verbose_name="上游返款单位", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    downstream_rebate_partner = models.ForeignKey(Partner, verbose_name="下游返款单位", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    upstream_rebate = models.DecimalField("应付上游返款（元）", max_digits=15, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    downstream_rebate = models.DecimalField("应付下游返款（元）", max_digits=15, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    freight_date = models.DateField("运费入账日", null=True, blank=True)
    upstream_rebate_date = models.DateField("上游返款入账日", null=True, blank=True)
    downstream_rebate_date = models.DateField("下游返款入账日", null=True, blank=True)
    assigned = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="负责成员", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    extras = models.JSONField("扩展资料", default=dict, blank=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-loaded", "-pk"]

    def __str__(self):
        return self.number


class Fee(models.Model):
    class Direction(models.TextChoices):
        IN = "in", "应收"
        OUT = "out", "应付"

    class Kind(models.TextChoices):
        BUY = "buy", "进货液款"
        SELL = "sell", "销售液款"
        FREIGHT = "freight", "运费"
        UP = "up", "上游返款"
        DOWN = "down", "下游返款"
        OPENING = "opening", "期初余额"

    key = models.CharField("款项编号", max_length=100, unique=True)
    vehicle = models.ForeignKey(Vehicle, on_delete=models.PROTECT, null=True, blank=True, related_name="fees")
    partner = models.ForeignKey(Partner, verbose_name="往来单位", on_delete=models.PROTECT, related_name="fees")
    direction = models.CharField("方向", max_length=3, choices=Direction.choices)
    kind = models.CharField("费用项目", max_length=12, choices=Kind.choices)
    booked = models.DateField("单据日期", db_index=True)
    cents = models.PositiveBigIntegerField("金额分")
    note = models.TextField("摘要", blank=True)

    class Meta:
        ordering = ["-booked", "key"]
        constraints = [models.UniqueConstraint(fields=["vehicle", "kind"], name="one_vehicle_fee_kind")]
        indexes = [models.Index(fields=["partner", "booked"])]

    def __str__(self):
        return f"{self.key} ｜ {self.partner}"


class Payment(models.Model):
    fee = models.ForeignKey(Fee, verbose_name="款项", on_delete=models.PROTECT, related_name="payments")
    actual = models.DateField("实际收付日期", db_index=True)
    cents = models.BigIntegerField("金额分")
    reference = models.CharField("凭证或流水号", max_length=100, blank=True)
    note = models.TextField("备注", blank=True)
    assigned = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="负责成员", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    revision = models.PositiveIntegerField(default=1)
    request_key = models.CharField(max_length=64, unique=True, null=True)
    source_key = models.CharField(max_length=150, unique=True, null=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-actual", "-pk"]
        constraints = [models.CheckConstraint(condition=~models.Q(cents=0), name="payment_nonzero")]


class Audit(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    action = models.CharField(max_length=40)
    item = models.CharField(max_length=160)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    happened = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-happened", "-pk"]


class ImportPreview(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    filename = models.CharField(max_length=250)
    digest = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    committed = models.BooleanField(default=False)

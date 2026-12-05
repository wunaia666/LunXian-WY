from django import template
from ledger.domain import amount_text

register = template.Library()


@register.filter
def money(value):
    return amount_text(value) if value is not None else "—"

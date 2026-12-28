from decimal import Decimal

from django import template

from cla_payment import report

register = template.Library()


@register.filter
def euros(amount):
    return report.euros(Decimal(amount))

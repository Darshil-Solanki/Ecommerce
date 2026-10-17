from django.contrib import admin
from django.template.response import TemplateResponse

from .charts import bar_chart
from .summary import ALLOWED_RANGES, sales_summary


def dashboard(request):
    try:
        days = int(request.GET.get("days", 30))
    except ValueError:
        days = 30
    if days not in ALLOWED_RANGES:
        days = 30

    summary = sales_summary(days)
    context = {
        **admin.site.each_context(request),
        "title": "Sales dashboard",
        "summary": summary,
        "chart": bar_chart(summary.series),
        "ranges": ALLOWED_RANGES,
        "days": days,
    }
    return TemplateResponse(request, "admin/dashboard.html", context)

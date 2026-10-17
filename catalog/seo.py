"""robots.txt and sitemap.xml. Addresses come from SITE_URL, never from the Host header."""

from xml.sax.saxutils import escape

from django.conf import settings
from django.http import HttpResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from .models import Product

PRIVATE_PATHS = ("/admin/", "/accounts/", "/cart/", "/checkout/", "/orders/", "/process_order/")


def _site() -> str:
    return settings.SITE_URL.rstrip("/")


@require_GET
def robots(request):
    lines = ["User-agent: *", *(f"Disallow: {path}" for path in PRIVATE_PATHS)]
    lines.append(f"Sitemap: {_site()}{reverse('sitemap')}")
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain")


@require_GET
def sitemap(request):
    paths = [reverse("store")] + [
        reverse("product", args=[pk])
        for pk in Product.objects.order_by("pk").values_list("pk", flat=True)
    ]
    urls = "".join(f"<url><loc>{escape(_site() + path)}</loc></url>" for path in paths)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    )
    return HttpResponse(xml, content_type="application/xml")

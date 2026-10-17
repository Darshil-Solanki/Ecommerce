from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from core.throttle import allow

from .forms import ReviewForm
from .models import Product
from .services import ReviewError, can_review, catalog_products, search_products, submit_review

PAGE_SIZE = 12
REVIEW_LIMIT = (20, 60 * 60)  # review posts per hour per user


def store(request):
    query = request.GET.get("q", "").strip()
    page = Paginator(search_products(query), PAGE_SIZE).get_page(request.GET.get("page"))
    return render(request, "catalog/store.html", {"products": page, "query": query})


def product_detail(request, pk):
    product = get_object_or_404(catalog_products(), pk=pk)
    context = {
        "product": product,
        "reviews": product.reviews.select_related("user")[:20],
        "can_review": can_review(request.user, product),
        "my_review": (
            product.reviews.filter(user=request.user).first()
            if request.user.is_authenticated
            else None
        ),
    }
    return render(request, "catalog/product.html", context)


@login_required
@require_POST
def review_product(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ReviewForm(request.POST)
    if not allow(f"review:{request.user.pk}", *REVIEW_LIMIT):
        messages.error(request, "You are posting reviews too quickly. Try again later.")
    elif not form.is_valid():
        messages.error(request, "Please choose a rating from 1 to 5.")
    else:
        try:
            submit_review(request.user, product, **form.cleaned_data)
            messages.success(request, "Thanks, your review was saved.")
        except ReviewError as error:
            messages.error(request, str(error))
    return redirect("product", pk=pk)

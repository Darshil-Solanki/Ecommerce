from django.urls import path

from . import seo, views

urlpatterns = [
    path("", views.store, name="store"),
    path("robots.txt", seo.robots, name="robots"),
    path("sitemap.xml", seo.sitemap, name="sitemap"),
    path("products/<int:pk>/", views.product_detail, name="product"),
    path("products/<int:pk>/review/", views.review_product, name="review_product"),
]

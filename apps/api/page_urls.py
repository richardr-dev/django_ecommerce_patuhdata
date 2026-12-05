from django.urls import path

from . import page_views

urlpatterns = [
    path("books/settings/api/", page_views.merchant_api_keys, name="merchant-api-keys"),
]

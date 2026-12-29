from django.urls import path

from . import views

urlpatterns = [
    path("books/resep/", views.recipe_list, name="merchant-recipes"),
    path("books/resep/baru/", views.recipe_edit, name="merchant-recipe-new"),
    path("books/resep/<int:pk>/", views.recipe_edit, name="merchant-recipe"),
    path("books/resep/bahan/", views.ingredient_list, name="merchant-ingredients"),
    path("books/resep/masak/", views.cooking, name="merchant-cooking"),
    path("books/resep/pemakaian/", views.usage, name="merchant-ingredient-usage"),
]

"""Recipes of a restaurant, a cafe or a caterer, and each time one was cooked. See ``services.py``."""
import uuid

from django.db import models
from django.db.models import Q

from apps.shops.models import Store


class Recipe(models.Model):
    """What goes into a dish (a product, or one size of it). ``portions`` is how much one recipe makes."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="recipes")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="recipes")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="recipes")
    portions = models.PositiveIntegerField(default=1)
    # Cooked when it is sold (nasi goreng). Off: cooked beforehand in a batch and typed on Masak (sambal, rendang).
    on_sale = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["product__name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["product"], condition=Q(variant__isnull=True), name="one_recipe_per_product"),
            models.UniqueConstraint(fields=["variant"], condition=Q(variant__isnull=False), name="one_recipe_per_variant"),
            models.CheckConstraint(condition=Q(portions__gt=0), name="recipe_portions_positive")]

    def __str__(self):
        return self.name

    @property
    def name(self):
        return f"{self.product.name} · {self.variant.name}" if self.variant_id else self.product.name

    @property
    def sku(self):
        return self.variant.sku if self.variant_id else self.product.sku


class RecipeLine(models.Model):
    """One ingredient, in its own base unit (gram, ml, butir) for one whole recipe."""
    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="used_in_recipes")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="used_in_recipes")
    quantity = models.PositiveIntegerField()

    class Meta:
        ordering = ["id"]
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name="recipe_line_positive")]

    @property
    def name(self):
        return f"{self.product.name} · {self.variant.name}" if self.variant_id else self.product.name

    @property
    def sku(self):
        return self.variant.sku if self.variant_id else self.product.sku


class Cooking(models.Model):
    """Ingredients turned into dishes: they leave the shelf at their cost and the dish arrives at the sum of it, so
    Persediaan stays the same and nothing is posted. ``order`` is the sale or ``delivery`` the surat jalan it was cooked for; both empty for a batch."""
    POSTED, VOID = "posted", "void"
    STATUS = [(POSTED, "Tercatat"), (VOID, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="cookings")
    number = models.CharField(max_length=40)
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.PROTECT, related_name="+")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)
    order = models.ForeignKey("orders.Order", on_delete=models.PROTECT, null=True, blank=True, related_name="cookings")
    delivery = models.ForeignKey("tax.Delivery", on_delete=models.PROTECT, null=True, blank=True, related_name="cookings")
    status = models.CharField(max_length=10, choices=STATUS, default=POSTED)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_cooking_number")]

    def __str__(self):
        return self.number

    @property
    def name(self):
        return f"{self.product.name} · {self.variant.name}" if self.variant_id else self.product.name


class CookingLine(models.Model):
    cooking = models.ForeignKey(Cooking, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["id"]

    @property
    def name(self):
        return f"{self.product.name} · {self.variant.name}" if self.variant_id else self.product.name

    @property
    def value(self):
        return self.quantity * self.unit_cost

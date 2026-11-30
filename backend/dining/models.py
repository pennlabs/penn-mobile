from django.db import models
from django.utils import timezone
from pgvector.django import VectorField


class Venue(models.Model):
    venue_id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=255, null=True)
    image_url = models.URLField()

    def __str__(self):
        return f"{self.name}-{str(self.venue_id)}"


class DiningEmbedding(models.Model):
    source_text = models.TextField()
    text_hash = models.CharField(max_length=64)
    model_name = models.CharField(
        max_length=255
    )  # may not be necessary but useful for debugging if we change models in the future
    model_revision = models.CharField(max_length=40)
    vector = VectorField(dimensions=384)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("text_hash", "model_name", "model_revision"),
                name="unique_dining_embedding_text_model",
            )
        ]


class DiningItem(models.Model):
    item_id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=255)
    description = models.CharField(max_length=1000, blank=True)
    ingredients = models.CharField(max_length=1000, blank=True)  # comma separated list
    embedding = models.ForeignKey(
        DiningEmbedding,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,  # allow blank embedding in Django forms
        related_name="items",
    )
    allergens = models.CharField(max_length=1000, blank=True)
    nutrition_info = models.CharField(max_length=1000, blank=True)  # json string.
    # Technically, postgres supports json fields but that involves local postgres
    # instead of sqlite AND we don't need to query on this field

    # Dietary information fields (stored as cor_icons)
    vegetarian = models.BooleanField(default=False)
    vegan = models.BooleanField(default=False)
    in_balance = models.BooleanField(default=False)
    halal = models.BooleanField(default=False)
    kosher = models.BooleanField(default=False)
    jain = models.BooleanField(default=False)
    farm_to_fork = models.BooleanField(default=False)
    locally_crafted = models.BooleanField(default=False)
    garden_grown = models.BooleanField(default=False)
    seafood_watch = models.BooleanField(default=False)
    organic = models.BooleanField(default=False)
    humane = models.BooleanField(default=False)
    raw_undercooked = models.BooleanField(default=False)
    peanut = models.BooleanField(default=False)
    tree_nut = models.BooleanField(default=False)
    sesame = models.BooleanField(default=False)
    shellfish = models.BooleanField(default=False)
    fish = models.BooleanField(default=False)
    soy = models.BooleanField(default=False)
    milk = models.BooleanField(default=False)
    egg = models.BooleanField(default=False)
    ask_us = models.BooleanField(default=False)
    wheat_gluten = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name}"


class DiningStation(models.Model):
    name = models.CharField(max_length=255)
    items = models.ManyToManyField(DiningItem)
    menu = models.ForeignKey("DiningMenu", on_delete=models.CASCADE, related_name="stations")


class DiningMenu(models.Model):
    venue = models.ForeignKey(Venue, on_delete=models.CASCADE)
    date = models.DateField(default=timezone.now)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    service = models.CharField(max_length=255)

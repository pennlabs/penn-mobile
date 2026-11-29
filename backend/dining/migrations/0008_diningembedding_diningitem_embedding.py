import django.db.models.deletion
import pgvector.django
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("dining", "0007_diningitem_allergen_booleans"),
    ]

    operations = [
        pgvector.django.VectorExtension(),
        migrations.CreateModel(
            name="DiningEmbedding",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("source_text", models.TextField()),
                ("text_hash", models.CharField(max_length=64)),
                ("model_name", models.CharField(max_length=255)),
                ("model_revision", models.CharField(max_length=40)),
                ("vector", pgvector.django.VectorField(dimensions=384)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("text_hash", "model_name", "model_revision"),
                        name="unique_dining_embedding_text_model",
                    )
                ],
            },
        ),
        migrations.AddField(
            model_name="diningitem",
            name="embedding",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="items",
                to="dining.diningembedding",
            ),
        ),
    ]

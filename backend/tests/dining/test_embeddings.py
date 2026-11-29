import hashlib
from io import StringIO
from unittest.mock import Mock, patch

import numpy as np
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from dining.api_wrapper import DiningAPIWrapper
from dining.embeddings import (
    EMBEDDING_DIMENSIONS,
    MODEL_NAME,
    MODEL_REVISION,
    generate_item_embeddings,
    item_embedding_text,
)
from dining.models import DiningEmbedding, DiningItem
from dining.serializers import DiningItemSerializer


def fake_encode(texts, **kwargs):
    vectors = np.zeros((len(texts), EMBEDDING_DIMENSIONS), dtype=np.float32)
    vectors[:, 0] = 1
    return vectors


class TestDiningEmbeddings(TestCase):
    def setUp(self):
        self.item = DiningItem.objects.create(
            item_id=1, name="Chicken", description="Grilled", ingredients="chicken, salt"
        )
        self.model = Mock()
        self.model.encode.side_effect = fake_encode
        loader = patch("dining.embeddings.load_embedding_model", return_value=self.model)
        self.load_model = loader.start()
        self.addCleanup(loader.stop)

    def generate(self, **kwargs):
        result = generate_item_embeddings(**kwargs)
        self.item.refresh_from_db()
        return result

    def test_identical_normalized_text_shares_one_embedding(self):
        other = DiningItem.objects.create(
            item_id=2,
            name=" CHICKEN ",
            description="<p>Grilled</p>",
            ingredients="chicken,  salt",
            peanut=True,
        )
        stats = self.generate()
        other.refresh_from_db()
        self.assertEqual(
            stats, {"embeddings_created": 1, "embeddings_reused": 0, "items_updated": 2}
        )
        self.assertEqual(self.item.embedding_id, other.embedding_id)
        embedding = self.item.embedding
        self.assertEqual(set(embedding.items.values_list("pk", flat=True)), {1, 2})
        self.assertEqual(embedding.model_name, MODEL_NAME)
        self.assertEqual(embedding.model_revision, MODEL_REVISION)
        self.assertEqual(len(embedding.vector), EMBEDDING_DIMENSIONS)
        self.assertEqual(embedding.source_text, item_embedding_text(self.item))
        self.assertIn("ingredients: chicken, salt", embedding.source_text)
        self.model.encode.assert_called_once_with(
            [embedding.source_text],
            batch_size=32,
            normalize_embeddings=True,
            show_progress_bar=False,
        )

    def test_same_name_with_different_description_or_ingredients_does_not_share(self):
        DiningItem.objects.create(
            item_id=2, name="Chicken", description="Roasted", ingredients=self.item.ingredients
        )
        DiningItem.objects.create(
            item_id=3,
            name="Chicken",
            description=self.item.description,
            ingredients="chicken, peanut",
        )
        self.assertEqual(self.generate()["embeddings_created"], 3)
        self.assertEqual(DiningItem.objects.values("embedding_id").distinct().count(), 3)

    def test_rerun_and_new_duplicate_reuse_without_loading_model(self):
        self.generate()
        DiningItem.objects.create(
            item_id=2,
            name=self.item.name,
            description=self.item.description,
            ingredients=self.item.ingredients,
        )
        self.load_model.reset_mock()
        self.assertEqual(
            self.generate(), {"embeddings_created": 0, "embeddings_reused": 1, "items_updated": 1}
        )
        self.load_model.assert_not_called()
        self.assertEqual(self.generate()["items_updated"], 0)

    def test_text_edit_creates_new_embedding_without_mutating_shared_row(self):
        other = DiningItem.objects.create(
            item_id=2,
            name=self.item.name,
            description=self.item.description,
            ingredients=self.item.ingredients,
        )
        self.generate()
        old_embedding = self.item.embedding
        DiningItem.objects.filter(pk=self.item.pk).update(ingredients="chicken, lemon")
        self.assertEqual(self.generate()["embeddings_created"], 1)
        other.refresh_from_db()
        old_embedding.refresh_from_db()
        self.assertNotEqual(self.item.embedding_id, old_embedding.pk)
        self.assertEqual(other.embedding_id, old_embedding.pk)
        self.assertEqual(old_embedding.source_text, item_embedding_text(other))

    def test_model_revision_change_creates_separate_embedding(self):
        self.generate()
        old_id = self.item.embedding_id
        with patch("dining.embeddings.MODEL_REVISION", "a" * 40):
            self.assertEqual(self.generate()["embeddings_created"], 1)
        self.assertNotEqual(self.item.embedding_id, old_id)
        self.assertEqual(self.item.embedding.model_revision, "a" * 40)

    def test_batches_and_empty_database(self):
        for item_id in range(2, 6):
            DiningItem.objects.create(item_id=item_id, name=f"Item {item_id}")
        self.assertEqual(self.generate(batch_size=2)["embeddings_created"], 5)
        self.assertEqual(
            [len(call.args[0]) for call in self.model.encode.call_args_list], [2, 2, 1]
        )
        DiningItem.objects.all().delete()
        self.load_model.reset_mock()
        self.assertEqual(generate_item_embeddings()["embeddings_created"], 0)
        self.load_model.assert_not_called()

    def test_concurrent_item_change_is_not_linked_to_stale_embedding(self):
        def encode_and_change(texts, **kwargs):
            DiningItem.objects.filter(pk=self.item.pk).update(
                ingredients="changed during inference"
            )
            return fake_encode(texts, **kwargs)

        self.model.encode.side_effect = encode_and_change
        self.assertEqual(self.generate()["items_updated"], 0)
        self.assertIsNone(self.item.embedding_id)

    def test_invalid_model_output_does_not_create_or_link_rows(self):
        self.model.encode.side_effect = None
        for vectors in (np.zeros((1, 10)), np.full((1, EMBEDDING_DIMENSIONS), np.nan)):
            with self.subTest(shape=vectors.shape):
                self.model.encode.return_value = vectors
                with self.assertRaisesMessage(ValueError, "invalid vectors"):
                    self.generate()
                self.assertFalse(DiningEmbedding.objects.exists())
                self.item.refresh_from_db()
                self.assertIsNone(self.item.embedding_id)

    def test_duplicate_text_model_constraint_and_deletion(self):
        self.generate()
        embedding = self.item.embedding
        with self.assertRaises(IntegrityError), transaction.atomic():
            DiningEmbedding.objects.create(
                text_hash=embedding.text_hash,
                source_text=embedding.source_text,
                model_name=embedding.model_name,
                model_revision=embedding.model_revision,
                vector=embedding.vector,
            )
        embedding.delete()
        self.item.refresh_from_db()
        self.assertIsNone(self.item.embedding_id)

    def test_embedding_does_not_change_item_response(self):
        before = DiningItemSerializer(self.item).data
        self.generate()
        self.assertEqual(DiningItemSerializer(self.item).data, before)
        self.assertNotIn("embedding", before)

    def test_menu_refresh_preserves_or_invalidates_embedding_by_text(self):
        self.generate()
        embedding_id = self.item.embedding_id
        payload = {
            "label": self.item.name,
            "description": self.item.description,
            "ingredients": self.item.ingredients,
            "cor_icon": {"253": "Peanut"},
            "nutrition_details": {},
        }
        wrapper = DiningAPIWrapper()
        wrapper.load_items({str(self.item.pk): payload})
        self.item.refresh_from_db()
        self.assertEqual(self.item.embedding_id, embedding_id)
        self.assertTrue(self.item.peanut)
        payload["label"] = "  CHICKEN  "
        wrapper.load_items({str(self.item.pk): payload})
        self.item.refresh_from_db()
        self.assertEqual(self.item.embedding_id, embedding_id)
        payload["ingredients"] = "chicken, lemon"
        wrapper.load_items({str(self.item.pk): payload})
        self.item.refresh_from_db()
        self.assertIsNone(self.item.embedding_id)
        self.assertTrue(DiningEmbedding.objects.filter(pk=embedding_id).exists())
        self.assertEqual(self.generate()["embeddings_created"], 1)

    def test_source_text_hash_is_deterministic(self):
        self.item.name = "<b>Rice &amp; Beans</b>"
        self.item.description = ""
        self.item.ingredients = "rice\n  beans"
        self.item.save()
        self.generate()
        text = "name: rice & beans\ndescription: \ningredients: rice beans"
        self.assertEqual(self.item.embedding.source_text, text)
        self.assertEqual(self.item.embedding.text_hash, hashlib.sha256(text.encode()).hexdigest())

    def test_command_validates_batch_size_and_database(self):
        with self.assertRaisesMessage(CommandError, "--batch-size must be positive"):
            call_command("generate_dining_embeddings", batch_size=0)
        if connection.vendor != "postgresql":
            with self.assertRaisesMessage(CommandError, "PostgreSQL"):
                call_command("generate_dining_embeddings")
        else:
            output = StringIO()
            call_command("generate_dining_embeddings", stdout=output)
            self.assertIn("Created 1 embeddings", output.getvalue())
            self.item.refresh_from_db()
            self.assertIsNotNone(self.item.embedding_id)

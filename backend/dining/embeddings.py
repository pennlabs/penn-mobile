"""Generate reusable embeddings outside the menu-loading and request paths."""

import hashlib
import html
import unicodedata
from datetime import timedelta

import numpy as np
from django.utils import timezone
from django.utils.html import strip_tags

from dining.models import DiningEmbedding, DiningItem


MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
EMBEDDING_DIMENSIONS = 384


def item_embedding_text(item):
    """Use name, description, and ingredients to generate a normalized text for embedding."""
    parts = []
    for field in ("name", "description", "ingredients"):
        text = strip_tags(html.unescape(getattr(item, field)))
        text = unicodedata.normalize("NFKC", text)
        text = " ".join(text.split())
        text = text.casefold()
        parts.append(f"{field}: {text}")
    return "\n".join(parts)


def load_embedding_model():
    """Import only when new embeddings are needed"""
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(MODEL_NAME, revision=MODEL_REVISION, device="cpu")


def generate_item_embeddings(batch_size=32):
    """Reuse identical text/model pairs; SBERT handles inference batches internally.

    Shared embeddings are immutable. Each item is linked only if its text still
    matches the snapshot, so a concurrent menu refresh cannot get an old vector.
    Rerunning also repairs links after text edits made outside the menu loader.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive.")

    # Load in only the items in menus today to next week
    today = timezone.localdate()
    end_date = today + timedelta(days=6)
    items = (
        DiningItem.objects.filter(diningstation__menu__date__range=(today, end_date))
        .distinct()
        .only("item_id", "name", "description", "ingredients")
    )

    # Group items that have identical normalized text.
    groups = {}
    for item in items.iterator():
        text = item_embedding_text(item)
        text_hash = hashlib.sha256(
            text.encode("utf-8")
        ).hexdigest()  # hash to avoid storing long text in the database
        if text_hash not in groups:
            groups[text_hash] = {"text": text, "items": []}
        groups[text_hash]["items"].append(item)

    # Fetch reusable embeddings once, then find the texts that need encoding.
    existing = DiningEmbedding.objects.filter(
        text_hash__in=groups, model_name=MODEL_NAME, model_revision=MODEL_REVISION
    )
    embeddings = {}
    for embedding in existing:
        embeddings[embedding.text_hash] = embedding

    stats = {
        "embeddings_created": 0,
        "embeddings_reused": len(embeddings),
        "items_updated": 0,
    }
    missing = [text_hash for text_hash in groups if text_hash not in embeddings]
    if missing:
        model = load_embedding_model()
        texts = [groups[text_hash]["text"] for text_hash in missing]
        vectors = np.asarray(
            model.encode(
                texts,
                batch_size=batch_size,
                normalize_embeddings=True,
                show_progress_bar=True,
            ),
            dtype=np.float32,
        )
        if vectors.shape != (len(missing), EMBEDDING_DIMENSIONS) or not np.isfinite(vectors).all():
            raise ValueError("The embedding model returned invalid vectors.")

        for text_hash, vector in zip(missing, vectors):
            embedding, created = DiningEmbedding.objects.get_or_create(
                text_hash=text_hash,
                model_name=MODEL_NAME,
                model_revision=MODEL_REVISION,
                defaults={"source_text": groups[text_hash]["text"], "vector": vector},
            )
            embeddings[text_hash] = embedding
            if created:
                stats["embeddings_created"] += 1
            else:
                stats["embeddings_reused"] += 1

    # Link each item only if its text has not changed while we were encoding.
    for text_hash, group in groups.items():
        embedding = embeddings[text_hash]
        for item in group["items"]:
            updated = (
                DiningItem.objects.filter(
                    pk=item.pk,
                    name=item.name,
                    description=item.description,
                    ingredients=item.ingredients,
                )
                .exclude(embedding_id=embedding.pk)  # here
                .update(embedding=embedding)
            )
            stats["items_updated"] += updated
    return stats

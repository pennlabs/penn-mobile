"""Generate reusable embeddings outside the menu-loading and request paths."""

import hashlib
import html
import unicodedata

import numpy as np
from django.utils.html import strip_tags

from dining.models import DiningEmbedding, DiningItem


MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
EMBEDDING_DIMENSIONS = 384


def item_embedding_text(item):
    """Use all three text fields; dietary tags remain independent strict filters."""
    parts = []
    for field in ("name", "description", "ingredients"):
        text = strip_tags(html.unescape(getattr(item, field)))
        text = " ".join(unicodedata.normalize("NFKC", text).split()).casefold()
        parts.append(f"{field}: {text}")
    return "\n".join(parts)


def load_embedding_model():
    # Import only when new embeddings are needed, not during Django startup.
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(MODEL_NAME, revision=MODEL_REVISION, device="cpu")


def generate_item_embeddings(*, batch_size=32):
    """Reuse identical text/model pairs and encode missing texts in batches.

    Shared embeddings are immutable. Each item is linked only if its text still
    matches the snapshot, so a concurrent menu refresh cannot get an old vector.
    Rerunning also repairs links after text edits made outside the menu loader.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive.")

    groups = {}
    items = DiningItem.objects.only("item_id", "name", "description", "ingredients")
    for item in items.iterator():
        text = item_embedding_text(item)
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        group = groups.setdefault(text_hash, {"text": text, "items": []})
        group["items"].append(item)

    stats = {"embeddings_created": 0, "embeddings_reused": 0, "items_updated": 0}
    model = None
    hashes = list(groups)
    for offset in range(0, len(hashes), batch_size):
        batch = hashes[offset : offset + batch_size]
        embeddings = {
            embedding.text_hash: embedding
            for embedding in DiningEmbedding.objects.filter(
                text_hash__in=batch, model_name=MODEL_NAME, model_revision=MODEL_REVISION
            )
        }
        stats["embeddings_reused"] += len(embeddings)
        missing = [text_hash for text_hash in batch if text_hash not in embeddings]
        if missing:
            if model is None:
                model = load_embedding_model()
            vectors = np.asarray(
                model.encode(
                    [groups[text_hash]["text"] for text_hash in missing],
                    batch_size=batch_size,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                ),
                dtype=np.float32,
            )
            if (
                vectors.shape != (len(missing), EMBEDDING_DIMENSIONS)
                or not np.isfinite(vectors).all()
            ):
                raise ValueError("The embedding model returned invalid vectors.")
            for text_hash, vector in zip(missing, vectors):
                embedding, created = DiningEmbedding.objects.get_or_create(
                    text_hash=text_hash,
                    model_name=MODEL_NAME,
                    model_revision=MODEL_REVISION,
                    defaults={"source_text": groups[text_hash]["text"], "vector": vector},
                )
                embeddings[text_hash] = embedding
                stats["embeddings_created" if created else "embeddings_reused"] += 1

        for text_hash in batch:
            embedding = embeddings[text_hash]
            for item in groups[text_hash]["items"]:
                stats["items_updated"] += (
                    DiningItem.objects.filter(
                        pk=item.pk,
                        name=item.name,
                        description=item.description,
                        ingredients=item.ingredients,
                    )
                    .exclude(embedding_id=embedding.pk)
                    .update(embedding=embedding)
                )
    return stats

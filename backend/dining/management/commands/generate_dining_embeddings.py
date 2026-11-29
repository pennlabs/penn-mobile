from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from dining.embeddings import generate_item_embeddings


class Command(BaseCommand):
    help = "Generate SBERT embeddings for dining items, reusing identical text and model versions."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=32)

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be positive.")
        if connection.vendor != "postgresql":
            raise CommandError(
                "Set DATABASE_URL to your PostgreSQL database before generating embeddings."
            )
        self.stdout.write(
            "Generating dining embeddings (the first run downloads the SBERT model)..."
        )
        stats = generate_item_embeddings(batch_size=options["batch_size"])
        self.stdout.write(
            self.style.SUCCESS(
                f"Created {stats['embeddings_created']} embeddings, "
                f"reused {stats['embeddings_reused']}, "
                f"updated {stats['items_updated']} item links."
            )
        )

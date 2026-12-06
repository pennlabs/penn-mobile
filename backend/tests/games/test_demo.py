import runpy
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from games.models import Game


class TestWordHuntDemo(TestCase):
    def test_demo_saves_valid_submission_and_rejects_invalid_words(self):
        game = Game.objects.create(
            date=timezone.localdate(),
            board=[list("cats"), list("dome"), list("fish"), list("logy")],
            possible_words=["cat", "cats"],
            seed="",
        )

        with redirect_stdout(StringIO()):
            runpy.run_path(str(Path(__file__).resolve().parents[2] / "demo_games.py"))

        self.assertEqual(500, game.scores.get(user__username="testuser").score)
        self.assertFalse(game.scores.filter(user__username="testuser2").exists())

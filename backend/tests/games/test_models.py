import datetime
from unittest.mock import patch

from accounts.models import AccessToken
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from games.models import Game, GameUser, LeaderboardEntry


User = get_user_model()

DATE = datetime.date(2024, 3, 15)
BOARD = [["a", "b", "c", "d", "e"]] * 5
POSSIBLE_WORDS = ["cat", "dog", "fog", "log", "lag"]
SEED = "garden"


class TestGameModel(TestCase):
    def test_str_representation(self):
        game = Game(date=DATE, board=BOARD, possible_words=POSSIBLE_WORDS, seed=SEED)
        self.assertEqual(str(DATE), str(game))


class TestGameUserModel(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("user1", "user1@seas.upenn.edu", "pass")

    def test_for_user_defaults_to_anonymized(self):
        game_user = GameUser.for_user(self.user)

        self.assertTrue(game_user.anonymized)
        self.assertEqual(self.user, game_user.user)

    @patch("games.models.authenticated_request")
    def test_sync_from_platform_updates_demographics(self, request):
        AccessToken.objects.create(user=self.user, expires_at=timezone.now())
        request.return_value.status_code = 200
        request.return_value.json.return_value = {
            "student": {
                "school": [{"name": "SEAS"}],
                "major": [{"name": "CIS"}],
                "graduation_year": 2026,
            }
        }

        game_user = GameUser.sync_from_platform(self.user)
        game_user.refresh_from_db()

        self.assertEqual(
            ("SEAS", "CIS", 2026), (game_user.school, game_user.major, game_user.graduation_year)
        )
        self.assertTrue(game_user.anonymized)
        request.assert_called_once_with(
            self.user, "GET", "https://platform.pennlabs.org/accounts/me/"
        )

    @patch("games.models.authenticated_request")
    def test_sync_without_access_token_skips_platform(self, request):
        GameUser.sync_from_platform(self.user)

        request.assert_not_called()

    @patch("games.models.authenticated_request")
    def test_failed_platform_request_preserves_demographics(self, request):
        AccessToken.objects.create(user=self.user, expires_at=timezone.now())
        game_user = GameUser.objects.create(user=self.user, school="SEAS")
        request.return_value.status_code = 403

        GameUser.sync_from_platform(self.user)
        game_user.refresh_from_db()

        self.assertEqual("SEAS", game_user.school)


class TestLeaderboardEntryModel(TestCase):
    def test_same_user_cannot_submit_twice_for_game(self):
        user = User.objects.create_user("user1", "user1@seas.upenn.edu", "pass")
        game = Game.objects.create(date=DATE, board=BOARD, possible_words=POSSIBLE_WORDS, seed=SEED)
        LeaderboardEntry.objects.create(game=game, user=user, score=300, num_words_found=3)

        with self.assertRaises(IntegrityError):
            LeaderboardEntry.objects.create(game=game, user=user, score=400, num_words_found=4)

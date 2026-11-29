from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import models
from django.test import TestCase, override_settings
from django.urls import reverse

from dining.api_wrapper import DINING_ICON_IDS
from dining.models import DiningItem, DiningMenu, DiningStation, Venue
from dining.search import DIETARY_FILTER_FIELDS, search_menus
from dining.serializers import DiningMenuSerializer


@override_settings(
    TIME_ZONE="America/New_York",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class TestDiningSearch(TestCase):
    now = datetime(2026, 9, 20, 12, tzinfo=ZoneInfo("America/New_York"))

    @classmethod
    def setUpTestData(cls):
        cls.venue = Venue.objects.create(venue_id=101, name="Hill", image_url="https://x.test/hill")
        cls.menu = DiningMenu.objects.create(
            venue=cls.venue,
            date=cls.now.date(),
            start_time=cls.now.replace(hour=11),
            end_time=cls.now.replace(hour=14),
            service="Lunch",
        )
        cls.chicken = DiningItem.objects.create(item_id=1, name="Chicken", halal=True)
        cls.lemon = DiningItem.objects.create(
            item_id=2, name="Lemon Chicken", halal=True, peanut=True
        )
        cls.tofu = DiningItem.objects.create(item_id=3, name="Tofu", vegan=True, peanut=True)
        cls.bread = DiningItem.objects.create(item_id=4, name="Bread")
        cls.sauce = DiningItem.objects.create(item_id=5, name="Sauce", ask_us=True)
        cls.grill = DiningStation.objects.create(menu=cls.menu, name="Grill")
        cls.grill.items.add(cls.lemon, cls.chicken, cls.tofu, cls.bread)
        cls.condiments = DiningStation.objects.create(menu=cls.menu, name="Condiments")
        cls.condiments.items.add(cls.sauce)

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        clock = patch("dining.search.timezone.now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.url = reverse("menus-search")

    def get_results(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def item_ids(self, results):
        return [
            item["item_id"]
            for menu in results
            for station in menu["stations"]
            for item in station["items"]
        ]

    def add_menu(self, start, end, *, venue=None, item=None):
        menu = DiningMenu.objects.create(
            venue=venue or self.venue,
            date=start.date(),
            start_time=start,
            end_time=end,
            service="Meal",
        )
        station = DiningStation.objects.create(menu=menu, name="Station")
        station.items.add(item or self.chicken)
        return menu

    def test_default_preserves_response_shape(self):
        results = self.get_results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], self.menu.pk)
        self.assertEqual(results[0]["venue"]["venue_id"], self.venue.pk)
        expected = DiningMenuSerializer(self.menu).data
        self.assertEqual(set(results[0]), set(expected))
        self.assertEqual(set(results[0]["stations"][0]), {"name", "items"})
        item = results[0]["stations"][0]["items"][0]
        self.assertEqual(set(item), set(expected["stations"][0]["items"][0]))
        self.assertEqual(set(self.item_ids(results)), {1, 2, 3, 4, 5})

    def test_all_model_and_ingested_tags_are_supported(self):
        model_tags = {
            field.name
            for field in DiningItem._meta.fields
            if isinstance(field, models.BooleanField)
        }
        self.assertEqual(set(DIETARY_FILTER_FIELDS), model_tags)
        self.assertEqual(set(DIETARY_FILTER_FIELDS), set(DINING_ICON_IDS))
        for tag in DIETARY_FILTER_FIELDS:
            with self.subTest(tag=tag):
                DiningItem.objects.filter(pk=self.chicken.pk).update(**{tag: True})
                self.assertIn(self.chicken.pk, self.item_ids(self.get_results(**{tag: "true"})))
                self.assertNotIn(self.chicken.pk, self.item_ids(self.get_results(**{tag: "false"})))

    def test_all_filters_must_match_the_same_item(self):
        self.assertEqual(self.get_results(vegan="true", peanut="false"), [])
        self.assertEqual(self.item_ids(self.get_results(halal="true", peanut="false")), [1])

    def test_missing_tags_and_ask_us_are_literal_booleans(self):
        self.assertEqual(set(self.item_ids(self.get_results(peanut="false"))), {1, 4, 5})
        self.assertEqual(
            set(self.item_ids(self.get_results(peanut="false", ask_us="false"))), {1, 4}
        )
        self.assertEqual(self.item_ids(self.get_results(ask_us="true")), [5])

    def test_name_search_and_exact_match_order(self):
        for query in ("chicken", "CHICKEN", "  Chicken  "):
            with self.subTest(query=query):
                self.assertEqual(self.item_ids(self.get_results(q=query)), [1, 2])
        self.assertEqual(self.item_ids(self.get_results(q="lemon chicken")), [2])
        self.assertEqual(self.item_ids(self.get_results(q="icken", peanut="false")), [1])
        self.assertEqual(self.get_results(q="chikcen"), [])

    def test_blank_query_and_description_are_not_search_filters(self):
        self.assertEqual(self.get_results(q="   "), self.get_results())
        DiningItem.objects.filter(pk=self.bread.pk).update(
            description="zucchini", ingredients="kale"
        )
        self.assertEqual(self.get_results(q="zucchini"), [])
        self.assertEqual(self.get_results(q="kale"), [])

    def test_empty_stations_and_menus_are_omitted(self):
        self.add_menu(self.now, self.now + timedelta(hours=1), item=self.tofu)
        results = self.get_results(q="chicken")
        self.assertEqual([menu["id"] for menu in results], [self.menu.pk])
        self.assertEqual([station["name"] for station in results[0]["stations"]], ["Grill"])
        self.assertEqual(self.get_results(q="nonexistent"), [])

    def test_search_across_venues(self):
        venue = Venue.objects.create(venue_id=102, name="Commons", image_url="https://x.test/c")
        self.add_menu(self.now, self.now + timedelta(hours=1), venue=venue)
        self.assertEqual(
            {menu["venue"]["venue_id"] for menu in self.get_results(q="chicken")}, {101, 102}
        )

    def test_serving_time_includes_start_and_excludes_end(self):
        self.assertEqual(len(self.get_results(serving_time=self.menu.start_time.isoformat())), 1)
        self.assertEqual(self.get_results(serving_time=self.menu.end_time.isoformat()), [])
        self.assertEqual(self.get_results(serving_time="2026-09-20T15:00:00Z"), self.get_results())
        self.assertEqual(self.get_results(serving_time="2026-09-20T12:00:00"), self.get_results())

    def test_default_and_today_only_include_active_meals(self):
        self.add_menu(self.now - timedelta(hours=4), self.now)
        self.add_menu(self.now + timedelta(hours=1), self.now + timedelta(hours=3))
        self.assertEqual([menu["id"] for menu in self.get_results()], [self.menu.pk])
        self.assertEqual(self.get_results(date="2026-09-20"), self.get_results())

    def test_future_date_includes_all_meals_and_explicit_time_narrows(self):
        tomorrow = self.now + timedelta(days=1)
        breakfast = self.add_menu(tomorrow.replace(hour=8), tomorrow.replace(hour=10))
        dinner = self.add_menu(tomorrow.replace(hour=18), tomorrow.replace(hour=20))
        self.assertEqual(
            [menu["id"] for menu in self.get_results(date="2026-09-21")],
            [breakfast.pk, dinner.pk],
        )
        self.assertEqual(
            [menu["id"] for menu in self.get_results(serving_time="2026-09-21T19:00:00-04:00")],
            [dinner.pk],
        )

    def test_today_uses_penn_timezone_at_utc_date_boundary(self):
        evening = self.now.replace(hour=23)
        dinner = self.add_menu(evening, evening + timedelta(hours=1))
        with patch("dining.search.timezone.now", return_value=evening.astimezone(ZoneInfo("UTC"))):
            self.assertEqual(
                [menu["id"] for menu in self.get_results(date="2026-09-20")], [dinner.pk]
            )

    def test_latest_menu_selected_before_search(self):
        replacement = DiningMenu.objects.create(
            venue=self.venue,
            date=self.menu.date,
            start_time=self.menu.start_time,
            end_time=self.menu.end_time,
            service=self.menu.service,
        )
        station = DiningStation.objects.create(menu=replacement, name="New menu")
        station.items.add(self.tofu)
        self.assertEqual(self.get_results(q="chicken"), [])
        self.assertEqual([menu["id"] for menu in self.get_results()], [replacement.pk])

    def test_invalid_parameters_return_400(self):
        for params, field in (
            ({"vegan": "invalid"}, "vegan"),
            ({"peanut": ""}, "peanut"),
            ({"date": "2026-02-30"}, "date"),
            ({"serving_time": "2026-09-20T12:12:00PM"}, "serving_time"),
            ({"serving_time": ""}, "serving_time"),
            ({"q": "x" * 256}, "q"),
            ({"date": "2026-09-20", "serving_time": self.now.isoformat()}, "serving_time"),
        ):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_prefetch_query_count_does_not_grow_with_menus(self):
        for offset in range(1, 5):
            self.add_menu(self.now - timedelta(minutes=offset), self.now + timedelta(hours=offset))
        with self.assertNumQueries(3):
            data = DiningMenuSerializer(search_menus({"q": "chicken"}), many=True).data
            self.assertEqual(len(data), 5)

    def test_search_bypasses_both_caches_and_preserves_legacy_responses(self):
        legacy_urls = [reverse("menus"), reverse("menus-with-date", args=["2026-09-20"])]
        original = [self.client.get(url).json() for url in legacy_urls]
        with (
            patch("dining.views.get_menu_view_cache") as get_cache,
            patch("dining.views.set_menu_view_cache") as set_cache,
        ):
            response = self.client.get(self.url, {"vegan": "true"})
            self.assertEqual(self.item_ids(response.json()), [3])
            self.assertIn("no-store", response["Cache-Control"])
            DiningItem.objects.filter(pk=self.bread.pk).update(vegan=True)
            self.assertEqual(set(self.item_ids(self.get_results(vegan="true"))), {3, 4})
            get_cache.assert_not_called()
            set_cache.assert_not_called()
        self.assertEqual([self.client.get(url).json() for url in legacy_urls], original)

    def test_search_does_not_seed_legacy_caches(self):
        self.assertEqual(self.item_ids(self.get_results(vegan="true")), [3])
        response = self.client.get(reverse("menus"))
        self.assertEqual(set(self.item_ids(response.json())), {1, 2, 3, 4, 5})

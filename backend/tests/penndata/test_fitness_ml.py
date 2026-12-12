import datetime
import tempfile
from pathlib import Path

import pandas as pd
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from penndata.ml.baselines import historical_average, smoothed_historical_average
from penndata.ml.constants import BUCKET_NAMES, HORIZON_FEATURES
from penndata.ml.features import add_lags, infer_people_capacity, is_open_at, prepare_frame
from penndata.ml.predict import _predict_count, occupancy_bucket
from penndata.ml.train import _with_fold_capacity, fit_final_models
from penndata.models import FitnessRoom, FitnessSnapshot


def _frame(rows):
    return prepare_frame(pd.DataFrame(rows))


class TestFitnessFeatures(TestCase):
    def test_academic_calendar_features_and_hard_coded_fallback(self):
        rows = [
            {
                "date": f"{ts}-04:00",
                "count": 20,
                "room_id": 1,
                "capacity": 100,
            }
            for ts in (
                "2024-04-30 12:00:00",
                "2024-05-28 12:00:00",
                "2024-08-26 12:00:00",
                "2024-08-27 12:00:00",
                "2024-09-02 12:00:00",
                "2024-11-28 12:00:00",
                "2024-12-10 12:00:00",
                "2025-12-10 12:00:00",
            )
        ]
        calendar_rows = [
            ("Fall 2024", "First day of classes", "2024-08-27", "2024-08-27", ""),
            ("Fall 2024", "Fall Term ends", "2024-12-19", "2024-12-19", ""),
            ("Fall 2024", "Labor Day (no classes)", "2024-09-02", "2024-09-02", ""),
            ("Fall 2024", "Thanksgiving Break", "2024-11-28", "2024-12-01", ""),
            ("Fall 2024", "Reading Days", "2024-12-10", "2024-12-11", ""),
            ("Fall 2024", "Final Examinations", "2024-12-12", "2024-12-19", ""),
            (
                "Summer 2024",
                "Memorial Day observed (no classes) May 27 May 26 May 25 "
                "11-Week Session classes begin",
                "2024-05-28",
                "2024-05-28",
                "",
            ),
            ("Fall 2025", "Course Selection Period ends", "", "", "TBD"),
        ]

        with tempfile.TemporaryDirectory() as directory:
            calendar_path = Path(directory) / "penn-calendar.csv"
            pd.DataFrame(
                calendar_rows,
                columns=["term", "event", "start", "end", "status"],
            ).to_csv(calendar_path, index=False)
            frame = prepare_frame(
                pd.DataFrame(rows),
                calendar_path=calendar_path,
            )

        self.assertEqual(frame["in_session"].tolist(), [1, 0, 0, 1, 1, 1, 1, 1])
        self.assertEqual(frame["is_holiday"].iloc[1], 0)
        self.assertEqual(frame["is_holiday"].iloc[4], 1)
        self.assertEqual(frame["is_break"].iloc[5], 1)
        self.assertEqual(frame["is_break"].iloc[4], 0)
        self.assertEqual(frame["finals_window"].iloc[6], 1)
        self.assertEqual(frame["finals_window"].iloc[7], 1)
        self.assertIn("is_break", HORIZON_FEATURES["7d"])

        fallback = prepare_frame(
            pd.DataFrame(rows),
            calendar_path=Path("/path/that/does/not/exist.csv"),
        )
        self.assertEqual(fallback["in_session"].iloc[2], 0)
        self.assertEqual(fallback["in_session"].iloc[3], 0)
        self.assertEqual(fallback["finals_window"].iloc[6], 1)
        self.assertEqual(fallback["is_break"].sum(), 0)

    def test_summer_calendar_sessions(self):
        rows = pd.DataFrame(
            [
                {
                    "date": "2024-06-01 12:00:00-04:00",
                    "count": 20,
                    "room_id": 1,
                    "capacity": 100,
                },
                {
                    "date": "2024-08-15 12:00:00-04:00",
                    "count": 20,
                    "room_id": 1,
                    "capacity": 100,
                },
            ]
        )
        calendar_rows = [
            ("Summer 2024", "Session I classes begin", "2024-05-28", "2024-05-28", ""),
            ("Summer 2024", "Session I classes end", "2024-07-03", "2024-07-03", ""),
            ("Summer 2024", "Session II classes begin", "2024-07-05", "2024-07-05", ""),
            (
                "Summer 2024",
                "Session II & 11-Week Session classes end",
                "2024-08-09",
                "2024-08-09",
                "",
            ),
            (
                "Summer 2024",
                "Memorial Day observed (no classes) May 27 May 26 May 25 "
                "11-Week Session classes begin",
                "2024-05-28",
                "2024-05-28",
                "",
            ),
        ]

        with tempfile.TemporaryDirectory() as directory:
            calendar_path = Path(directory) / "penn-calendar.csv"
            pd.DataFrame(
                calendar_rows,
                columns=["term", "event", "start", "end", "status"],
            ).to_csv(calendar_path, index=False)
            frame = prepare_frame(rows, calendar_path=calendar_path)

        self.assertEqual(frame["in_session"].tolist(), [1, 0])

    def test_walk_forward_capacity_uses_training_rows_only(self):
        frame = _frame(
            [
                {
                    "date": "2026-01-01 18:00:00+00",
                    "count": 20,
                    "room_id": 1,
                    "capacity": 100,
                },
                {
                    "date": "2026-01-02 18:00:00+00",
                    "count": 25,
                    "room_id": 1,
                    "capacity": 100,
                },
                {
                    "date": "2026-01-03 18:00:00+00",
                    "count": 200,
                    "room_id": 1,
                    "capacity": 500,
                },
            ]
        )

        train, test = _with_fold_capacity(frame.iloc[:2], frame.iloc[2:])

        self.assertEqual(train["room_capacity"].iloc[0], 100)
        self.assertEqual(test["room_capacity"].iloc[0], 100)
        self.assertEqual(test["occ_rate"].iloc[0], 2)

    def test_short_horizon_uses_historical_fallback(self):
        class NeverPredict:
            def predict(self, features):
                raise AssertionError("The 24h model must not serve a 1h forecast")

        history = pd.DataFrame([{"room_id": 1, "dow": 0, "hour": 18, "count": 20.0}])
        row = pd.DataFrame([{"room_id": 1, "dow": 0, "hour": 18}])
        artifact = {"model": NeverPredict(), "features": ["room_id"]}

        prediction, method = _predict_count(row, history, "1h", artifact)

        self.assertEqual(prediction, 20.0)
        self.assertEqual(method, "hist-avg")

    def test_capacity_percent_vs_people(self):
        percent_era = _frame(
            [
                {
                    "date": "2023-03-23 18:00:00+00",
                    "count": 4,
                    "room_id": 1,
                    "capacity": 7.14,
                },
                {
                    "date": "2023-03-23 21:00:00+00",
                    "count": 8,
                    "room_id": 1,
                    "capacity": 14.29,
                },
            ]
        )
        people_era = _frame(
            [
                {
                    "date": "2026-09-01 18:00:00+00",
                    "count": 20,
                    "room_id": 1,
                    "capacity": 56.0,
                },
                {
                    "date": "2026-09-01 21:00:00+00",
                    "count": 30,
                    "room_id": 1,
                    "capacity": 56.0,
                },
            ]
        )
        percent_cap = infer_people_capacity(percent_era)
        people_cap = infer_people_capacity(people_era)
        self.assertAlmostEqual(percent_cap[1], 56.0, delta=1)
        self.assertEqual(people_cap[1], 56.0)

    def test_lags_do_not_use_future_counts(self):
        df = add_lags(
            _frame(
                [
                    {
                        "date": "2026-09-01 15:00:00-04:00",
                        "count": 10,
                        "room_id": 3,
                        "capacity": 160,
                    },
                    {
                        "date": "2026-09-01 18:00:00-04:00",
                        "count": 50,
                        "room_id": 3,
                        "capacity": 160,
                    },
                    {
                        "date": "2026-09-01 20:00:00-04:00",
                        "count": 99,
                        "room_id": 3,
                        "capacity": 160,
                    },
                ]
            )
        )
        at_18 = df[df["hour"] == 18].iloc[0]
        self.assertNotEqual(at_18["lag_1h"], 50)
        self.assertNotEqual(at_18["lag_1h"], 99)

    def test_historical_average_uses_room_dow_hour(self):
        df = _frame(
            [
                {
                    "date": "2026-09-01 18:00:00-04:00",
                    "count": 40,
                    "room_id": 3,
                    "capacity": 160,
                },
                {
                    "date": "2026-09-08 18:00:00-04:00",
                    "count": 50,
                    "room_id": 3,
                    "capacity": 160,
                },
                {
                    "date": "2026-09-15 18:00:00-04:00",
                    "count": 60,
                    "room_id": 3,
                    "capacity": 160,
                },
            ]
        )
        pred = historical_average(df.iloc[:2], df.iloc[2:])
        self.assertEqual(pred.iloc[0], 45.0)

    def test_occupancy_bucket_and_closed_hours(self):
        self.assertEqual(occupancy_bucket(0.1), BUCKET_NAMES[0])
        self.assertEqual(occupancy_bucket(0.4), BUCKET_NAMES[1])
        self.assertEqual(occupancy_bucket(0.6), BUCKET_NAMES[2])
        self.assertEqual(occupancy_bucket(0.9), BUCKET_NAMES[3])
        monday_5am = datetime.datetime(2026, 9, 7, 5, 0)
        monday_6pm = datetime.datetime(2026, 9, 7, 18, 0)
        self.assertFalse(is_open_at(monday_5am))
        self.assertTrue(is_open_at(monday_6pm))

    def test_smoothed_historical_average_blends_with_room_average(self):
        df = _frame(
            [
                {
                    "date": "2026-09-01 18:00:00-04:00",
                    "count": 40,
                    "room_id": 3,
                    "capacity": 160,
                },
                {
                    "date": "2026-09-08 18:00:00-04:00",
                    "count": 50,
                    "room_id": 3,
                    "capacity": 160,
                },
                {
                    "date": "2026-09-15 18:00:00-04:00",
                    "count": 60,
                    "room_id": 3,
                    "capacity": 160,
                },
            ]
        )
        pred = smoothed_historical_average(df.iloc[:2], df.iloc[2:])
        self.assertAlmostEqual(pred.iloc[0], 45.0, places=6)

    def test_fit_final_models_accepts_string_artifact_dir(self):
        rows = []
        start = datetime.datetime(2026, 1, 1, 9, 0, tzinfo=datetime.timezone.utc)
        for i in range(120):
            ts = start + datetime.timedelta(days=i, hours=(i % 2) * 9)
            rows.append(
                {
                    "date": ts.isoformat(),
                    "count": 30 + (i % 7) * 5 + (ts.hour % 3),
                    "room_id": 3,
                    "capacity": 160,
                }
            )
        df = _frame(rows)
        tmp = Path("/tmp") / "fitness_test_artifacts"
        tmp.mkdir(exist_ok=True)
        output = fit_final_models(df, artifact_dir=str(tmp))
        self.assertTrue(any(Path(p).exists() for p in output.values()))


class TestFitnessPredictionApi(TestCase):
    def setUp(self):
        call_command("load_fitness_rooms")
        self.client = APIClient()
        self.room = FitnessRoom.objects.first()
        now = timezone.localtime()
        for hours_ago, count in ((3, 10), (6, 8), (24, 12), (24 * 7, 15)):
            FitnessSnapshot.objects.create(
                room=self.room,
                date=now - datetime.timedelta(hours=hours_ago),
                count=count,
                capacity=56.0,
            )

    def test_prediction_endpoint_returns_payload(self):
        url = reverse("fitness-prediction", args=[self.room.id])
        response = self.client.get(url, {"hours_ahead": 1})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["room_id"], self.room.id)
        self.assertIn("current", body)
        self.assertEqual(len(body["predictions"]), 1)
        self.assertIn(
            body["predictions"][0]["method"],
            ("hist-avg", "gbm-24h", "gbm-7d", "closed"),
        )

    def test_invalid_at_param(self):
        url = reverse("fitness-prediction", args=[self.room.id])
        response = self.client.get(url, {"at": "not-a-date"})
        self.assertEqual(response.status_code, 400)

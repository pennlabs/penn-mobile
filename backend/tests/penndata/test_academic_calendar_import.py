import datetime

from django.test import SimpleTestCase

from penndata.management.commands.import_academic_calendar import (
    merge_calendar_rows,
    validate_events,
)


def _event(term, event_name="Calendar event", start=datetime.date(2026, 1, 1)):
    return {
        "term": term,
        "event": event_name,
        "start": start,
        "end": start,
        "note": "",
        "tbd": False,
    }


def _complete_calendar():
    return [
        _event(f"{season} {year}", f"Event {index}")
        for season in ("Fall", "Spring", "Summer")
        for year in (2024, 2025, 2026)
        for index in range(5)
    ]


class AcademicCalendarImportTests(SimpleTestCase):
    def test_import_requires_three_years_for_each_season(self):
        events = _complete_calendar()
        validate_events(events)

        with self.assertRaisesRegex(ValueError, "Summer"):
            validate_events([event for event in events if event["term"] != "Summer 2026"])

    def test_merge_replaces_only_terms_present_in_new_calendar(self):
        existing = [
            {
                "term": "Fall 2025",
                "event": "Old event",
                "start": "2025-01-01",
                "end": "2025-01-01",
                "note": "",
                "status": "",
            },
            {
                "term": "Fall 2022",
                "event": "Historical event",
                "start": "2022-01-01",
                "end": "2022-01-01",
                "note": "",
                "status": "",
            },
        ]
        incoming = [
            _event("Fall 2025", "New event"),
            {
                "term": "Fall 2025",
                "event": "Date to be decided",
                "start": None,
                "end": None,
                "note": "",
                "tbd": True,
            },
        ]

        merged, replaced_terms, removed_count = merge_calendar_rows(
            existing,
            incoming,
        )

        self.assertEqual(replaced_terms, {"Fall 2025"})
        self.assertEqual(removed_count, 1)
        self.assertEqual(
            [(row["term"], row["event"]) for row in merged],
            [
                ("Fall 2022", "Historical event"),
                ("Fall 2025", "Date to be decided"),
                ("Fall 2025", "New event"),
            ],
        )
        self.assertEqual(merged[1]["status"], "TBD")
        self.assertEqual(merged[1]["start"], "")

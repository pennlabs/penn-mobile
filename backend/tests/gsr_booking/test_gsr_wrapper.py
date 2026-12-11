import json
from datetime import timedelta
from threading import BoundedSemaphore, Event
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from requests.exceptions import ConnectTimeout
from rest_framework.test import APIClient

from gsr_booking.api_wrapper import APIError, GSRBooker, WhartonGSRBooker
from gsr_booking.models import GSR, Group, GroupMembership, GSRBooking, Reservation


User = get_user_model()


def mock_requests_get(obj, *args, **kwargs):
    class Mock:
        def __init__(self, json_data, status_code):
            self.json_data = json_data
            self.status_code = status_code
            self.ok = True

        def json(self):
            return self.json_data

    url = args[1]
    # Wharton API (existing)
    if "wharton" in url and "privileges" in url:  # is wharton check
        file_path = "tests/gsr_booking/api_is_wharton.json"
    elif "wharton" in url and "student_reserve" in url:  # wharton booking
        file_path = "tests/gsr_booking/api_wharton_book.json"
    elif "wharton" in url and "availability" in url:  # wharton availability
        file_path = "tests/gsr_booking/api_wharton_availability.json"
    elif "wharton" in url and "reservations" in url:  # wharton / libcal reservations
        file_path = "tests/gsr_booking/api_wharton_reservations.json"
    elif "wharton" in url and "cancel" in url:  # wharton cancelling
        file_path = "tests/gsr_booking/api_wharton_cancel.json"
    elif "libcal" in url and "space/categories" in url:  # libcal availability part 1
        file_path = "tests/gsr_booking/api_libcal_space_categories.json"
    elif "libcal" in url and "space/category" in url:  # libcal availability part 2
        file_path = "tests/gsr_booking/api_libcal_space_category.json"
    elif "libcal" in url and "space/item" in url:  # libcal availability part 3
        file_path = "tests/gsr_booking/api_libcal_space_item.json"
    elif "libcal" in url and "space/reserve" in url:  # libcal book
        file_path = "tests/gsr_booking/api_libcal_book.json"
    elif "libcal" in url and "space/cancel" in url:  # libcal cancel
        file_path = "tests/gsr_booking/api_libcal_cancel.json"

    with open(file_path) as data:
        return Mock(json.load(data), 200)


def mock_penngroups_api_get(*args, **kwargs):
    """Mock for requests.get calls to PennGroups API"""

    class MockResponse:
        def __init__(self, json_data, status_code=200):
            self.json_data = json_data
            self.status_code = status_code
            self.ok = True

        def json(self):
            return self.json_data

    url = args[0] if args else kwargs.get("url", "")

    if "grouperWs" in url and "groups" in url:
        # Check if the URL contains a username that should be non-SEAS
        # We'll use a convention: if username contains "not_seas" or "non_seas", return non-SEAS
        # Otherwise return SEAS by default
        if "not_seas" in url or "non_seas" in url:
            with open("tests/gsr_booking/api_penngroups_not_seas.json") as f:
                return MockResponse(json.load(f))
        else:
            # Return SEAS user by default for tests
            with open("tests/gsr_booking/api_penngroups_seas.json") as f:
                return MockResponse(json.load(f))

    # Default empty response
    return MockResponse({})


def mock_agh_libcal_request(obj, *args, **kwargs):
    """Mock for PennGroupsBookingWrapper.request() - handles AGH LibCal API calls"""

    class Mock:
        def __init__(self, json_data, status_code):
            self.json_data = json_data
            self.status_code = status_code
            self.ok = True

        def json(self):
            return self.json_data

    method = args[0] if len(args) > 0 else kwargs.get("method", "GET")
    url = args[1] if len(args) > 1 else kwargs.get("url", "")

    # AGH category
    if method == "GET" and "space/category/42437" in url:
        file_path = "tests/gsr_booking/api_penngroups_agh_category.json"
    # AGH single item (for authorization check in book_room)
    elif method == "GET" and "space/item/" in url and "?" not in url:
        # Single item request - LibCal API returns a list with one item
        item_id = url.split("space/item/")[1].split("/")[0]
        if item_id in ["172129", "191384"]:
            file_path = "tests/gsr_booking/api_penngroups_agh_item.json"
            with open(file_path) as data:
                item_data = json.load(data)
                if item_id == "191384":
                    # Modify the first (and only) item in the list
                    item_data[0]["id"] = 191384
                    item_data[0]["name"] = "AGH 334"
                    item_data[0]["capacity"] = 5
                    item_data[0]["zoneId"] = 10798
                return Mock(item_data, 200)
        else:
            return Mock({"error": "invalid item id"}, 404)
    # AGH availability (multiple items with query params)
    elif method == "GET" and "space/item" in url and "?" in url:
        file_path = "tests/gsr_booking/api_penngroups_agh_availability.json"
    # AGH book
    elif method == "POST" and "space/reserve" in url:
        file_path = "tests/gsr_booking/api_penngroups_book.json"
    # AGH cancel
    elif method == "POST" and "space/cancel" in url:
        file_path = "tests/gsr_booking/api_penngroups_cancel.json"
    else:
        return Mock({}, 404)

    with open(file_path) as data:
        return Mock(json.load(data), 200)


def mock_non_seas_get(*args, **kwargs):
    """Mock for non-SEAS users"""

    class MockResponse:
        def __init__(self, json_data, status_code=200):
            self.json_data = json_data
            self.status_code = status_code
            self.ok = True

        def json(self):
            return self.json_data

    url = args[0] if args else kwargs.get("url", "")
    if "grouperWs" in url and "groups" in url:
        with open("tests/gsr_booking/api_penngroups_not_seas.json") as f:
            return MockResponse(json.load(f))
    return MockResponse({})


class TestBookingWrapper(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("load_gsrs")

    def setUp(self):
        self.user = User.objects.create_user("user", "user@seas.upenn.edu", "user")
        self.group_user = User.objects.create_user(
            "grou_user", "group_user@seas.upenn.edu", "group_user"
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        with mock.patch(
            "gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False
        ), mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False):
            self.group = Group.objects.create(owner=self.group_user, name="Penn Labs", color="blue")

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_is_wharton(self, mock_is_seas, mock_is_wharton):
        self.assertFalse(WhartonGSRBooker.is_wharton(self.user))

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_wharton_availability(self, mock_is_seas, mock_is_wharton):
        availability = GSRBooker.get_availability("JMHH", 1, "2021-01-07", "2022-01-08", self.user)
        self.assertIn("name", availability)
        self.assertIn("gid", availability)
        self.assertIn("rooms", availability)
        self.assertIn("room_name", availability["rooms"][0])
        self.assertIn("id", availability["rooms"][0])
        self.assertIn("availability", availability["rooms"][0])

    # @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.check_credits", mock_check_credits)
    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_book_wharton(self, mock_is_seas, mock_is_wharton):
        book_wharton = GSRBooker.book_room(
            1, 94, "241", "2021-12-05T16:00:00-05:00", "2021-12-05T16:30:00-05:00", self.user
        )
        self.assertEqual("241", book_wharton.gsrbooking_set.first().room_name)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_wharton_reservations(self, mock_is_seas, mock_is_wharton):
        reservations = WhartonGSRBooker.get_reservations(self.user)
        self.assertTrue(isinstance(reservations, list))
        self.assertIn("booking_id", reservations[0])
        self.assertIn("gid", reservations[0])

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_cancel_wharton(self, mock_is_seas, mock_is_wharton):
        cancel = GSRBooker.cancel_room("987654", self.user)
        self.assertIsNone(cancel)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.LibCalBookingWrapper.request", mock_requests_get)
    def test_libcal_availability(self, mock_is_seas, mock_is_wharton):
        availability = GSRBooker.get_availability(
            "1086", 1889, "2021-01-07", "2022-01-08", self.user
        )
        self.assertIn("name", availability)
        self.assertIn("gid", availability)
        self.assertIn("rooms", availability)
        self.assertIn("room_name", availability["rooms"][0])
        self.assertIn("id", availability["rooms"][0])
        self.assertIn("availability", availability["rooms"][0])

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.LibCalBookingWrapper.request", mock_requests_get)
    def test_book_libcal(self, mock_is_seas, mock_is_wharton):
        book_libcal = GSRBooker.book_room(
            1889,
            7192,
            "VP WIC Booth 01",
            "2021-12-05T16:00:00-05:00",
            "2021-12-05T16:30:00-05:00",
            self.user,
        )
        self.assertEqual("VP WIC Booth 01", book_libcal.gsrbooking_set.first().room_name)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch(
        "gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get
    )  # purposefully wharton request here
    def test_libcal_reservations(self, mock_is_seas, mock_is_wharton):
        reservations = GSRBooker.get_reservations(self.user)
        self.assertTrue(isinstance(reservations, list))
        self.assertIn("booking_id", reservations[0])
        self.assertIn("gsr", reservations[0])

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.LibCalBookingWrapper.request", mock_requests_get)
    def test_cancel_libcal(self, mock_is_seas, mock_is_wharton):
        group = Group.objects.create(owner=self.user)
        reservation = Reservation.objects.create(creator=self.user, group=group)
        GSRBooking.objects.create(
            reservation=reservation,
            user=self.user,
            booking_id="123",
            gsr=GSR.objects.filter(kind="LIBCAL").first(),
            room_id=1,
            room_name="room",
        )
        cancel = GSRBooker.cancel_room("123", self.user)
        self.assertIsNone(cancel)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_group_book_wharton(self, mock_is_seas, mock_is_wharton):
        # make sure group_user is treated as a wharton user so they
        # are returned in list of wharton users in gb.book_room
        membership1 = GroupMembership.objects.filter(group=self.group).first()
        membership1.is_wharton = True
        membership1.save()

        # adds user to the group as a wharton user
        GroupMembership.objects.create(
            user=self.user, group=self.group, accepted=True, is_wharton=True
        )

        # reservation under user with group
        reservation = GSRBooker.book_room(
            1,
            94,
            "241",
            "2021-12-05T16:00:00-05:00",
            "2021-12-05T18:00:00-05:00",
            self.user,
            self.group,
        )

        bookings = list(reservation.gsrbooking_set.all())
        bookings.sort(key=lambda x: x.start)
        # check bookings cover entire range and enough time
        for i in range(len(bookings) - 1):
            self.assertEqual(bookings[i].end, bookings[i + 1].start)
        total_time = sum([booking.end - booking.start for booking in bookings], timedelta())
        self.assertEqual(total_time, timedelta(hours=2))

        # check reservation exists
        self.assertIsNotNone(Reservation.objects.get(pk=reservation.id))

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.LibCalBookingWrapper.request", mock_requests_get)
    def test_group_book_libcal(self, mock_is_seas, mock_is_wharton):
        # add user to the group
        GroupMembership.objects.create(user=self.user, group=self.group, accepted=True)

        start = timezone.localtime()
        end = start + timedelta(hours=2)

        reservation = GSRBooker.book_room(
            1889,
            7192,
            "VP WIC Booth 01",
            start.strftime("%Y-%m-%dT%H:%M:%S%z"),
            end.strftime("%Y-%m-%dT%H:%M:%S%z"),
            self.user,
            self.group,
        )

        bookings = list(reservation.gsrbooking_set.all())
        bookings.sort(key=lambda x: x.start)
        # check bookings cover entire range and enough time
        for i in range(len(bookings) - 1):
            self.assertEqual(bookings[i].end, bookings[i + 1].start)
        total_time = sum([booking.end - booking.start for booking in bookings], timedelta())
        self.assertEqual(total_time, timedelta(hours=2))
        # check reservation exists
        self.assertIsNotNone(Reservation.objects.get(pk=reservation.id))

        res = GSRBooker.get_reservations(self.user, self.group)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["room_name"], "[Me] VP WIC Booth 01")

        credit_owner = reservation.gsrbooking_set.first().user
        res = GSRBooker.get_reservations(credit_owner, self.group)
        self.assertEqual(len(res), 1)
        self.assertEqual(
            res[0]["room_name"],
            f"{'[Penn Labs]' if credit_owner != self.user else '[Me]'} VP WIC Booth 01",
        )

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.WhartonBookingWrapper.request", mock_requests_get)
    def test_group_wharton_availability(self, mock_is_seas, mock_is_wharton):
        with self.assertRaises(APIError):
            GSRBooker.get_availability(
                "JMHH", 1, "2021-01-07", "2022-01-08", self.group_user, self.group
            )
        GroupMembership.objects.create(
            user=self.user, group=self.group, accepted=True, is_wharton=True
        )
        availability = GSRBooker.get_availability(
            "JMHH", 1, "2021-01-07", "2022-01-08", self.group_user, self.group
        )
        self.assertIn("name", availability)
        self.assertIn("gid", availability)
        self.assertIn("rooms", availability)
        self.assertIn("room_name", availability["rooms"][0])
        self.assertIn("id", availability["rooms"][0])
        self.assertIn("availability", availability["rooms"][0])

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    @mock.patch("requests.get", mock_penngroups_api_get)
    def test_is_seas(self, mock_is_wharton):
        """Test SEAS status checking via PennGroups API"""
        from gsr_booking.api_wrapper import PennGroupsGSRBooker

        # Create a SEAS user (default mock returns SEAS)
        seas_user = User.objects.create_user("seas_user", "seas_user@seas.upenn.edu", "pass")

        # This should return True based on mock
        is_seas = PennGroupsGSRBooker.is_seas(seas_user)
        self.assertTrue(is_seas)

        # Test non-SEAS user - need to create a user with username that triggers non-SEAS mock
        non_seas_user = User.objects.create_user("not_seas_user", "user@sas.upenn.edu", "pass")

        # Patch to return non-SEAS response for this user
        def mock_non_seas_get_local(*args, **kwargs):
            class MockResponse:
                def __init__(self, json_data, status_code=200):
                    self.json_data = json_data
                    self.status_code = status_code
                    self.ok = True

                def json(self):
                    return self.json_data

            url = args[0] if args else kwargs.get("url", "")
            if "grouperWs" in url and "groups" in url:
                with open("tests/gsr_booking/api_penngroups_not_seas.json") as f:
                    return MockResponse(json.load(f))
            return MockResponse({})

        with mock.patch("requests.get", mock_non_seas_get_local):
            is_seas_result = PennGroupsGSRBooker.is_seas(non_seas_user)
            self.assertFalse(is_seas_result)

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    def test_groupmembership_auto_sets_is_seas(self, mock_model_is_seas, mock_is_wharton):
        """Test that GroupMembership automatically sets is_seas when created"""
        # Create a user - the model will check SEAS status when membership is created
        seas_user = User.objects.create_user("seas_user", "seas_user@seas.upenn.edu", "pass")

        # Create a group
        group = Group.objects.create(owner=self.user, name="Test Group", color="blue")

        # Create membership WITHOUT explicitly setting is_seas
        # The model's save() method will automatically call check_seas() if is_seas is None
        membership = GroupMembership.objects.create(
            user=seas_user,
            group=group,
            accepted=True,
            is_seas=None,  # Not set - will be auto-checked
        )

        # Refresh from DB to get the value that was saved
        membership.refresh_from_db()

        # Verify is_seas was automatically set to True by the model
        self.assertTrue(membership.is_seas)
        # Verify that the mock was called
        mock_model_is_seas.assert_called()

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    @mock.patch("requests.get", mock_non_seas_get)
    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    def test_groupmembership_auto_sets_is_seas_false(self, mock_model_is_seas, mock_is_wharton):
        """Test that GroupMembership automatically sets is_seas=False for non-SEAS users"""
        # Create a non-SEAS user
        non_seas_user = User.objects.create_user("not_seas_user", "user@sas.upenn.edu", "pass")

        # Create a group
        group = Group.objects.create(owner=self.user, name="Test Group", color="blue")

        # Create membership WITHOUT explicitly setting is_seas
        # The model's save() method will automatically call check_seas() if is_seas is None
        membership = GroupMembership.objects.create(
            user=non_seas_user,
            group=group,
            accepted=True,
            is_seas=None,  # Not set - will be auto-checked
        )

        # Refresh from DB to get the value that was saved
        membership.refresh_from_db()

        # Verify is_seas was automatically set to False by the model
        self.assertFalse(membership.is_seas)
        # Verify that the mock was called
        mock_model_is_seas.assert_called()

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_penngroups_availability(self, mock_is_seas, mock_is_wharton):
        """Test AGH room availability for SEAS students"""
        availability = GSRBooker.get_availability(
            "20157", 42437, "2025-10-30", "2025-10-31", self.user
        )

        self.assertIn("name", availability)
        self.assertIn("gid", availability)
        self.assertIn("rooms", availability)
        self.assertEqual("Amy Gutmann Hall", availability["name"])

        rooms = availability["rooms"]
        self.assertGreater(len(rooms), 0)
        room = rooms[0]
        self.assertIn("room_name", room)
        self.assertIn("id", room)
        self.assertIn("availability", room)

        # Verify only authorized rooms are returned
        room_names = [r["room_name"] for r in rooms]
        self.assertIn("AGH 206", room_names)
        self.assertIn("AGH 334", room_names)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_book_penngroups(self, mock_is_seas, mock_is_wharton):
        """Test booking an AGH room"""
        initial_reservation_count = Reservation.objects.count()
        initial_booking_count = GSRBooking.objects.count()

        book_agh = GSRBooker.book_room(
            42437,
            172129,
            "AGH 206",
            "2025-10-30T23:30:00-04:00",
            "2025-10-31T00:00:00-04:00",
            self.user,
        )

        # Verify reservation and booking counts incremented
        self.assertEqual(Reservation.objects.count(), initial_reservation_count + 1)
        self.assertEqual(GSRBooking.objects.count(), initial_booking_count + 1)

        # Verify reservation details
        self.assertEqual(book_agh.creator, self.user)
        self.assertIsNotNone(book_agh.start)
        self.assertIsNotNone(book_agh.end)

        # Verify booking details
        booking = book_agh.gsrbooking_set.first()
        self.assertEqual(booking.room_name, "AGH 206")
        self.assertEqual(booking.room_id, 172129)
        self.assertEqual(booking.user, self.user)
        self.assertIsNotNone(booking.booking_id)

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_cancel_penngroups(self, mock_is_seas, mock_is_wharton):
        """Test canceling an AGH room booking"""
        group = Group.objects.create(owner=self.user)
        reservation = Reservation.objects.create(creator=self.user, group=group)
        GSRBooking.objects.create(
            reservation=reservation,
            user=self.user,
            booking_id="476df5dc92c1",
            gsr=GSR.objects.filter(kind="PENNGRP").first(),
            room_id=172129,
            room_name="AGH 206",
        )
        cancel = GSRBooker.cancel_room("476df5dc92c1", self.user)
        self.assertIsNone(cancel)

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    def test_group_book_penngroups(self, mock_model_is_seas, mock_is_wharton):
        """Test group booking for AGH rooms"""
        # Make sure group_user is SEAS - when membership is created, is_seas will be auto-set
        # First, get the existing membership (owner is automatically added)
        membership1 = GroupMembership.objects.filter(group=self.group).first()
        # Since is_seas might already be set, refresh it by checking via API
        membership1.is_seas = None  # Reset to trigger auto-check
        membership1.save()  # This will call check_seas() which is mocked to return True
        self.assertTrue(membership1.is_seas)

        # Add user to the group - is_seas will be auto-set to True by the model's save method
        membership2 = GroupMembership.objects.create(
            user=self.user, group=self.group, accepted=True, is_seas=None
        )
        # Verify is_seas was automatically set to True
        membership2.refresh_from_db()
        self.assertTrue(membership2.is_seas)

        start = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=2)

        reservation = GSRBooker.book_room(
            42437,
            172129,
            "AGH 206",
            start.strftime("%Y-%m-%dT%H:%M:%S%z"),
            end.strftime("%Y-%m-%dT%H:%M:%S%z"),
            self.user,
            self.group,
        )

        bookings = list(reservation.gsrbooking_set.all())
        bookings.sort(key=lambda x: x.start)

        # Check bookings cover entire range
        for i in range(len(bookings) - 1):
            self.assertEqual(bookings[i].end, bookings[i + 1].start)

        total_time = sum([booking.end - booking.start for booking in bookings], timedelta())
        self.assertEqual(total_time, timedelta(hours=2))

        # Check reservation exists
        self.assertIsNotNone(Reservation.objects.get(pk=reservation.id))

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_non_seas_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_non_seas_availability(self, mock_is_seas, mock_is_wharton):
        """Test that non-SEAS users get empty availability"""
        non_seas_user = User.objects.create_user("not_seas_user", "user@sas.upenn.edu", "pass")
        availability = GSRBooker.get_availability(
            "20157", 42437, "2025-10-30", "2025-10-31", non_seas_user
        )

        # Should return empty list for non-SEAS users
        self.assertIn("rooms", availability)
        self.assertEqual(0, len(availability["rooms"]))

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_non_seas_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_non_seas_book_fails(self, mock_is_seas, mock_is_wharton):
        """Test that non-SEAS users cannot book AGH rooms"""
        non_seas_user = User.objects.create_user("not_seas_user", "user@sas.upenn.edu", "pass")

        with self.assertRaises(APIError) as context:
            GSRBooker.book_room(
                42437,
                172129,
                "AGH 206",
                "2025-10-30T23:30:00-04:00",
                "2025-10-31T00:00:00-04:00",
                non_seas_user,
            )

        self.assertIn("SEAS", str(context.exception))

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request")
    def test_unauthorized_room_booking_fails(self, mock_request, mock_is_seas, mock_is_wharton):
        """Test that users cannot book rooms they're not authorized for"""

        # User is only authorized for rooms 206 and 334 (based on mock_penngroups_api_get)
        # Try to book an unauthorized room (e.g., room 999)
        def mock_unauthorized_item_request(*args, **kwargs):
            class Mock:
                def __init__(self, json_data, status_code):
                    self.json_data = json_data
                    self.status_code = status_code
                    self.ok = status_code == 200

                def json(self):
                    return self.json_data

            method = args[0] if len(args) > 0 else kwargs.get("method", "GET")
            url = args[1] if len(args) > 1 else kwargs.get("url", "")

            # For unauthorized room, return a room not in the authorized list
            if method == "GET" and "space/item/" in url and "?" not in url:
                item_id = url.split("space/item/")[1].split("/")[0]
                if item_id == "999999":
                    # Return a room that's not authorized (e.g., AGH 999)
                    # The user is only authorized for rooms 206 and 334 based on the PennGroups mock
                    # LibCal returns a list with one item
                    return Mock(
                        [
                            {
                                "id": 999999,
                                "name": "AGH 999",  # Not in authorized rooms (206, 334)
                                "capacity": 4,
                                "zoneId": 10798,
                            }
                        ],
                        200,
                    )
            # For booking, return success (but authorization check should fail before this)
            elif method == "POST" and "space/reserve" in url:
                # This shouldn't be reached, but return success if it is
                return Mock({"booking_id": "test"}, 200)

            # Otherwise use the normal mock for other requests
            return mock_agh_libcal_request(None, *args, **kwargs)

        mock_request.side_effect = mock_unauthorized_item_request

        with self.assertRaises(APIError) as context:
            GSRBooker.book_room(
                42437,
                999999,
                "AGH 999",
                "2025-10-30T23:30:00-04:00",
                "2025-10-31T00:00:00-04:00",
                self.user,
            )

        self.assertIn("authorized", str(context.exception).lower())

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_group_penngroups_availability(self, mock_is_wharton):
        with mock.patch(
            "gsr_booking.api_wrapper.PENN_LABS_AGH_ROOM_IDS", {172129}
        ), mock.patch.object(
            GSRBooker.PBW, "get_authorized_rooms", return_value={"GroupStudyRoom_334": {}}
        ) as get_authorized_rooms:
            args = ("20157", 42437, "2025-10-30", "2025-10-31", self.group_user, self.group)
            availability = GSRBooker.get_availability(*args)
            get_authorized_rooms.assert_called_once_with(self.group_user)
            self.assertEqual(
                ["AGH 206", "AGH 334"], [room["room_name"] for room in availability["rooms"]]
            )

            get_authorized_rooms.side_effect = APIError("PennGroups unavailable")
            availability = GSRBooker.get_availability(*args)
            self.assertEqual(["AGH 206"], [room["room_name"] for room in availability["rooms"]])

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_group_penngroups_preflights_authorized_credits(self, mock_is_wharton):
        start = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        args = (
            42437,
            "172129",
            "AGH 206",
            start.isoformat(),
            end.isoformat(),
            self.group_user,
            self.group,
        )
        candidates = [(self.group_user, timedelta(hours=2)), (self.user, timedelta(minutes=30))]

        with mock.patch.object(GSRBooker, "get_seas_members", return_value=candidates):
            with mock.patch.object(GSRBooker.PBW, "get_authorized_rooms", return_value={}):
                with self.assertRaisesMessage(APIError, "Not enough credits"):
                    GSRBooker.book_room(*args)
                self.assertFalse(Reservation.objects.exists())

            with mock.patch.object(
                GSRBooker.PBW, "get_authorized_rooms", side_effect=APIError("outage")
            ):
                with self.assertRaisesMessage(APIError, "Couldn't verify enough PennGroups access"):
                    GSRBooker.book_room(*args)
                self.assertFalse(Reservation.objects.exists())

            with mock.patch.object(
                GSRBooker.PBW,
                "get_authorized_rooms",
                side_effect=lambda candidate, **kwargs: (
                    {"GroupStudyRoom_206": {}} if candidate == self.user else {}
                ),
            ):
                reservation = GSRBooker.book_room(*args)

        self.assertEqual(self.user, reservation.gsrbooking_set.get().user)

        with mock.patch(
            "gsr_booking.api_wrapper.PENN_LABS_AGH_ROOM_IDS", {172129}
        ), mock.patch.object(
            GSRBooker.PBW, "get_authorized_rooms", return_value={"GroupStudyRoom_334": {}}
        ) as get_authorized_rooms, mock.patch.object(
            GSRBooker, "get_seas_members"
        ) as get_seas_members:
            reservation = GSRBooker.book_room(args[0], 191384, "AGH 334", *args[3:])
            self.assertIsNone(reservation.group_id)
            self.assertEqual(self.group_user, reservation.gsrbooking_set.get().user)
            get_authorized_rooms.assert_called_once_with(self.group_user)
            get_seas_members.assert_not_called()

            get_authorized_rooms.return_value = {"GroupStudyRoom_206": {}}
            with self.assertRaisesMessage(APIError, "User not authorized for room AGH 334"):
                GSRBooker.book_room(args[0], 191384, "AGH 334", *args[3:])

    def test_agh_preflight_stops_after_first_candidate_with_enough_credit(self):
        start = timezone.localtime()
        candidates = [(self.user, timedelta(hours=4)), (self.group_user, timedelta(hours=1))]
        with mock.patch.object(
            GSRBooker, "get_seas_members", return_value=candidates
        ), mock.patch.object(
            GSRBooker.PBW, "get_authorized_rooms", return_value={"GroupStudyRoom_206": {}}
        ) as check_permission:
            members = GSRBooker.get_authorized_agh_members(
                self.group, "AGH 206", start, start + timedelta(hours=1)
            )
        self.assertEqual([candidates[0]], members)
        check_permission.assert_called_once_with(self.user, timeout=1)

    def test_agh_rejects_requests_over_two_hours_before_provider_calls(self):
        start = timezone.localtime()
        end = start + timedelta(minutes=121)
        with mock.patch.object(GSRBooker.PBW, "request") as request:
            for group in (None, self.group):
                with self.subTest(group=group):
                    with self.assertRaisesMessage(
                        APIError, "AGH bookings are limited to 120 minutes"
                    ):
                        GSRBooker.book_room(
                            42437,
                            172129,
                            "AGH 206",
                            start.strftime("%Y-%m-%dT%H:%M:%S%z"),
                            end.strftime("%Y-%m-%dT%H:%M:%S%z"),
                            self.user,
                            group,
                        )
            request.assert_not_called()
        self.assertFalse(Reservation.objects.exists())

    def test_agh_group_shortfall_is_definite_despite_unverified_credits(self):
        start = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        candidates = [(self.user, timedelta(hours=2)), (self.group_user, timedelta(hours=1))]

        def check_permission(candidate, timeout):
            if candidate == self.group_user:
                raise APIError("outage")
            return {}

        with mock.patch.object(
            GSRBooker, "get_seas_members", return_value=candidates
        ), mock.patch.object(
            GSRBooker.PBW, "get_room_name", return_value="AGH 206"
        ) as room_lookup, mock.patch.object(
            GSRBooker.PBW, "get_authorized_rooms", side_effect=check_permission
        ), mock.patch.object(
            GSRBooker.PBW, "_reserve_room"
        ) as reserve:
            with self.assertRaisesMessage(APIError, "Not enough credits"):
                GSRBooker.book_room(
                    42437,
                    172129,
                    "AGH 206",
                    start.isoformat(),
                    (start + timedelta(hours=2)).isoformat(),
                    self.user,
                    self.group,
                )
            room_lookup.reset_mock()
            with self.assertRaisesMessage(APIError, "must fit within one calendar day"):
                GSRBooker.book_room(
                    42437,
                    172129,
                    "AGH 206",
                    start.replace(hour=23).isoformat(),
                    (start + timedelta(days=1)).replace(hour=1).isoformat(),
                    self.user,
                    self.group,
                )
            room_lookup.assert_not_called()
            reserve.assert_not_called()
            self.assertFalse(Reservation.objects.exists())

    def test_agh_preflight_caps_contributors_at_six(self):
        start = timezone.localtime()
        candidates = [(User(id=index), timedelta(minutes=30)) for index in range(1, 8)]
        with mock.patch.object(
            GSRBooker, "get_seas_members", return_value=candidates
        ), mock.patch.object(GSRBooker.PBW, "get_authorized_rooms") as check_permission:
            members = GSRBooker.get_authorized_agh_members(
                self.group, "AGH 206", start, start + timedelta(hours=3, minutes=30)
            )
        self.assertEqual([], members)
        check_permission.assert_not_called()

    def test_agh_preflight_deadline_ignores_late_permission_result(self):
        started = Event()
        release = Event()
        slots = BoundedSemaphore(1)

        def check_permission(candidate, timeout):
            started.set()
            release.wait(2)
            return {"GroupStudyRoom_206": {}}

        start = timezone.localtime()
        with mock.patch.object(
            GSRBooker, "get_seas_members", return_value=[(self.user, timedelta(hours=4))]
        ), mock.patch.object(
            GSRBooker.PBW, "get_authorized_rooms", side_effect=check_permission
        ), mock.patch(
            "gsr_booking.api_wrapper.agh_preflight_slots", slots
        ), mock.patch(
            "gsr_booking.api_wrapper.AGH_PREFLIGHT_TIMEOUT", 0.25
        ):
            try:
                with self.assertRaisesMessage(APIError, "Couldn't verify enough PennGroups access"):
                    GSRBooker.get_authorized_agh_members(
                        self.group, "AGH 206", start, start + timedelta(hours=1)
                    )
                self.assertTrue(started.is_set())
                self.assertFalse(slots.acquire(blocking=False))
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(slots.acquire(timeout=2))

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    def test_agh_credits_use_requested_local_day(self, mock_is_wharton):
        GroupMembership.objects.create(
            user=self.user, group=self.group, accepted=True, is_seas=True
        )
        today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow = today + timedelta(days=1)
        gsr = GSR.objects.get(gid=42437)
        for start, end, is_cancelled in (
            (today + timedelta(hours=10), today + timedelta(hours=12), False),
            (tomorrow - timedelta(minutes=30), tomorrow + timedelta(minutes=30), False),
            (tomorrow + timedelta(hours=10), tomorrow + timedelta(hours=11), True),
        ):
            GSRBooking.objects.create(
                user=self.user,
                gsr=gsr,
                room_id=172129,
                room_name="AGH 206",
                start=start,
                end=end,
                is_cancelled=is_cancelled,
            )

        members = GSRBooker.get_seas_members(self.group, tomorrow + timedelta(hours=12))
        self.assertEqual([(self.user, timedelta(hours=3, minutes=30))], members)

    def test_extract_room_number(self):
        """Test room number extraction from LibCal room names"""
        from gsr_booking.api_wrapper import PennGroupsGSRBooker

        # Test valid room names
        self.assertEqual("206", PennGroupsGSRBooker.extract_room_number("AGH 206"))
        self.assertEqual("334", PennGroupsGSRBooker.extract_room_number("AGH 334"))
        self.assertEqual("123", PennGroupsGSRBooker.extract_room_number("AGH 123"))

        # Test with extra spaces
        self.assertEqual("206", PennGroupsGSRBooker.extract_room_number("AGH  206"))

        # Test invalid formats
        self.assertIsNone(PennGroupsGSRBooker.extract_room_number("Room 206"))
        self.assertIsNone(PennGroupsGSRBooker.extract_room_number("AGH"))
        self.assertIsNone(PennGroupsGSRBooker.extract_room_number(""))
        self.assertIsNone(PennGroupsGSRBooker.extract_room_number("206"))

    def test_is_room_authorized(self):
        """Test room authorization checking logic"""
        from gsr_booking.api_wrapper import PennGroupsGSRBooker

        # Mock authorized extensions
        authorized_extensions = {"GroupStudyRoom_206", "GroupStudyRoom_334"}

        # Test authorized rooms
        self.assertTrue(PennGroupsGSRBooker.is_room_authorized("AGH 206", authorized_extensions))
        self.assertTrue(PennGroupsGSRBooker.is_room_authorized("AGH 334", authorized_extensions))

        # Test unauthorized rooms
        self.assertFalse(PennGroupsGSRBooker.is_room_authorized("AGH 999", authorized_extensions))
        self.assertFalse(PennGroupsGSRBooker.is_room_authorized("AGH 100", authorized_extensions))

        # Test invalid room names
        self.assertFalse(PennGroupsGSRBooker.is_room_authorized("Room 206", authorized_extensions))
        self.assertFalse(PennGroupsGSRBooker.is_room_authorized("", authorized_extensions))

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get")
    def test_get_authorized_rooms_api_errors(self, mock_get, mock_is_wharton):
        """Test error handling in get_authorized_rooms"""
        from gsr_booking.api_wrapper import PennGroupsGSRBooker

        # Test HTTP error
        class MockResponse:
            def __init__(self, status_code):
                self.status_code = status_code
                self.ok = False

            def json(self):
                return {}

        mock_get.return_value = MockResponse(500)

        with self.assertRaises(APIError) as context:
            PennGroupsGSRBooker.get_authorized_rooms(self.user)
        self.assertIn("HTTP 500", str(context.exception))

        # Test timeout
        mock_get.side_effect = ConnectTimeout()
        with self.assertRaises(APIError) as context:
            PennGroupsGSRBooker.get_authorized_rooms(self.user)
        self.assertIn("timeout", str(context.exception).lower())

    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=False)
    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    def test_cancel_penngroups_marks_booking_cancelled(self, mock_is_seas, mock_is_wharton):
        """Test that canceling properly marks bookings as cancelled"""
        # Create a booking first
        group = Group.objects.create(owner=self.user)
        gsr = GSR.objects.filter(kind="PENNGRP").first()
        reservation = Reservation.objects.create(
            creator=self.user,
            group=group,
            start=timezone.now(),
            end=timezone.now() + timedelta(hours=1),
        )
        booking = GSRBooking.objects.create(
            reservation=reservation,
            user=self.user,
            booking_id="test_cancel_id",
            gsr=gsr,
            room_id=172129,
            room_name="AGH 206",
            start=timezone.now(),
            end=timezone.now() + timedelta(hours=1),
        )

        # Verify booking is not cancelled initially
        self.assertFalse(booking.is_cancelled)

        # Cancel the booking
        GSRBooker.cancel_room("test_cancel_id", self.user)

        # Verify booking is now marked as cancelled
        booking.refresh_from_db()
        self.assertTrue(booking.is_cancelled)

        # Verify the booking can be retrieved from database with cancelled status
        cancelled_booking = GSRBooking.objects.get(booking_id="test_cancel_id")
        self.assertTrue(cancelled_booking.is_cancelled)

    @mock.patch("gsr_booking.models.WhartonGSRBooker.is_wharton", return_value=False)
    @mock.patch("requests.get", mock_penngroups_api_get)
    @mock.patch("gsr_booking.api_wrapper.PennGroupsBookingWrapper.request", mock_agh_libcal_request)
    @mock.patch("gsr_booking.models.PennGroupsGSRBooker.is_seas", return_value=True)
    def test_group_book_penngroups_credit_distribution(self, mock_model_is_seas, mock_is_wharton):
        """Test that group bookings properly distribute credits among members"""
        # Set up group with multiple SEAS members
        membership1 = GroupMembership.objects.filter(group=self.group).first()
        membership1.is_seas = True
        membership1.save()

        membership2 = GroupMembership.objects.create(
            user=self.user, group=self.group, accepted=True, is_seas=True
        )
        # Verify membership was created correctly
        membership2.refresh_from_db()
        self.assertTrue(membership2.is_seas)

        start = timezone.localtime().replace(hour=14, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=2)
        gsr = GSR.objects.get(gid=42437)
        # Each member already booked three hours, leaving one hour each.
        for member in (self.user, self.group_user):
            for hours_earlier in (6, 4):
                booking_start = start - timedelta(hours=hours_earlier)
                GSRBooking.objects.create(
                    user=member,
                    gsr=gsr,
                    room_id=172129,
                    room_name="AGH 206",
                    start=booking_start,
                    end=booking_start + timedelta(minutes=90),
                )

        reservation = GSRBooker.book_room(
            42437,
            172129,
            "AGH 206",
            start.strftime("%Y-%m-%dT%H:%M:%S%z"),
            end.strftime("%Y-%m-%dT%H:%M:%S%z"),
            self.user,
            self.group,
        )

        # Verify multiple bookings were created (one per member's credit)
        bookings = list(reservation.gsrbooking_set.all())
        self.assertEqual(len(bookings), 2)

        # Verify bookings are continuous
        bookings.sort(key=lambda x: x.start)
        for i in range(len(bookings) - 1):
            self.assertEqual(bookings[i].end, bookings[i + 1].start)

        # Verify total time matches requested duration
        total_time = sum([booking.end - booking.start for booking in bookings], timedelta())
        self.assertEqual(total_time, timedelta(hours=2))

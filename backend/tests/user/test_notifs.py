import datetime
import io
import json
import ssl
import tempfile
from unittest import mock

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from identity.identity import attest, container, get_platform_jwks
from rest_framework.test import APIClient

from gsr_booking.models import GSR, GSRBooking, Reservation
from user.models import AndroidNotificationToken, IOSNotificationToken, NotificationService
from user.notifications import IOSNotificationSender, IOSNotificationWrapper


User = get_user_model()


def initialize_b2b():
    get_platform_jwks()
    attest()


def get_b2b_client():
    client = APIClient()
    client.logout()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + container.access_jwt.serialize())
    return client


def create_certificate_pem():
    """
    Create a throwaway self-signed certificate and private key in one PEM.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


class MockAPNsMixin:
    """
    Replaces APNs with a mock transport and the push certificates with a throwaway one.
    Requests sent to APNs are recorded in `self.apns_requests`, and the arguments of
    the clients that sent them in `self.apns_clients`.
    """

    apns_status_code = 200

    def setUp(self):
        super().setUp()
        cert_file = tempfile.NamedTemporaryFile("wb", suffix=".pem")
        cert_file.write(create_certificate_pem())
        cert_file.flush()
        self.addCleanup(cert_file.close)

        self.apns_requests = []
        self.apns_clients = []

        def handler(request):
            self.apns_requests.append(request)
            if self.apns_status_code == 200:
                return httpx.Response(200)
            return httpx.Response(self.apns_status_code, json={"reason": "BadDeviceToken"})

        client = httpx.Client

        def create_client(**kwargs):
            self.apns_clients.append(kwargs)
            return client(transport=httpx.MockTransport(handler), **kwargs)

        patches = [
            mock.patch.object(
                IOSNotificationWrapper,
                "CERT_PATHS",
                {False: cert_file.name, True: cert_file.name},
            ),
            mock.patch("user.notifications.httpx.Client", create_client),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)


class TestIOSNotificationToken(TestCase):
    """Tests for associating and deleting IOS Notification Tokens"""

    def setUp(self):
        self.client = APIClient()
        self.test_user = User.objects.create_user("user", "user@seas.upenn.edu", "user")
        self.client.force_authenticate(user=self.test_user)
        self.token = "1234"

    def test_create_token(self):
        response = self.client.post(f"/user/notifications/tokens/ios/{self.token}/")
        self.assertEqual(201, response.status_code)
        self.assertEqual(1, IOSNotificationToken.objects.all().count())
        the_token = IOSNotificationToken.objects.first()
        self.assertEqual(self.token, the_token.token)
        self.assertEqual(self.test_user, the_token.user)
        self.assertEqual(False, the_token.is_dev)

    def test_update_token(self):
        # test that posting to same token updates the token
        user2 = User.objects.create_user("user2", "user2@seas.upenn.edu", "user2")
        IOSNotificationToken.objects.create(user=user2, token=self.token, is_dev=True)

        response = self.client.post(f"/user/notifications/tokens/ios/{self.token}/")
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, IOSNotificationToken.objects.all().count())
        the_token = IOSNotificationToken.objects.first()
        self.assertEqual(self.token, the_token.token)
        self.assertEqual(self.test_user, the_token.user)
        self.assertEqual(False, the_token.is_dev)

    def test_delete_token(self):
        response = self.client.post(f"/user/notifications/tokens/ios/{self.token}/")
        self.assertEqual(201, response.status_code)
        self.assertEqual(1, IOSNotificationToken.objects.all().count())

        response = self.client.delete(f"/user/notifications/tokens/ios/{self.token}/")
        self.assertEqual(200, response.status_code)
        self.assertEqual(0, IOSNotificationToken.objects.all().count())


class TestNotificationService(TransactionTestCase):
    """Tests for CRUD Notification Settings"""

    def setUp(self):
        NotificationService.objects.bulk_create(
            [
                NotificationService(name="PENN_MOBILE"),
                NotificationService(name="OHQ"),
            ]
        )
        self.client = APIClient()
        self.test_user = User.objects.create_user("user", "user@seas.upenn.edu", "user")
        self.client.force_authenticate(user=self.test_user)

    def test_get_services(self):
        # test that services visible via GET
        response = self.client.get("/user/notifications/services/")
        res_json = json.loads(response.content)
        self.assertEqual(["OHQ", "PENN_MOBILE"], sorted(res_json))

    def test_get_settings(self):
        response = self.client.get("/user/notifications/settings/")
        res_json = json.loads(response.content)
        self.assertDictEqual({"PENN_MOBILE": False, "OHQ": False}, res_json)

    def test_update_settings(self):
        response = self.client.put(
            "/user/notifications/settings/",
            json.dumps({"PENN_MOBILE": True}),
            content_type="application/json",
        )
        self.assertEqual(200, response.status_code)

        response = self.client.get("/user/notifications/settings/")
        res_json = json.loads(response.content)
        self.assertDictEqual({"PENN_MOBILE": True, "OHQ": False}, res_json)

    def test_invalid_settings_update(self):
        # Requires TransactionTestCase since relies on database rollback
        response = self.client.put(
            "/user/notifications/settings/",
            json.dumps({"UNKNOWN": True, "sPENN_MOBILE": True, "ABC": True, "OHQ": True}),
            content_type="application/json",
        )
        self.assertEqual(400, response.status_code)


class TestNotificationAlert(MockAPNsMixin, TestCase):
    """Tests for sending Notification Alerts"""

    def setUp(self):
        super().setUp()
        self.client = APIClient()

        NotificationService.objects.bulk_create(
            [
                NotificationService(name="PENN_MOBILE"),
                NotificationService(name="OHQ"),
            ]
        )

        user1 = User.objects.create_user("user", "user@seas.upenn.edu", "user")
        IOSNotificationToken.objects.create(user=user1, token="test123")

        user2 = User.objects.create_user("user2", "user2@seas.upenn.edu", "user2")
        IOSNotificationToken.objects.create(user=user2, token="test234")
        user2.notificationservice_set.add("PENN_MOBILE")

        # create user3
        user3 = User.objects.create_user("user3", "user3@seas.upenn.edu", "user3")
        IOSNotificationToken.objects.create(user=user3, token="test345")
        user3.notificationservice_set.add("PENN_MOBILE")

        self.client.force_authenticate(user=user3)

        initialize_b2b()

    def test_failed_notif(self):
        # missing title
        payload = {"body": ":D", "service": "PENN_MOBILE"}
        response = self.client.post("/user/notifications/alerts/", payload)
        self.assertEqual(response.status_code, 400)

        payload["title"] = "Test"
        response = self.client.post("/user/notifications/alerts/", payload)
        self.assertEqual(response.status_code, 200)

        # invalid service
        payload = {"body": ":D", "service": "OHS"}
        response = self.client.post("/user/notifications/alerts/", payload)
        self.assertEqual(response.status_code, 400)

    def test_single_notif(self):
        # test notif fail when setting is false
        payload = {"title": "Test", "body": ":D", "service": "OHQ"}
        response = self.client.post("/user/notifications/alerts/", payload)
        res_json = json.loads(response.content)
        self.assertEqual(0, len(res_json["success_users"]))
        self.assertEqual(1, len(res_json["failed_users"]))
        self.assertEqual(0, len(self.apns_requests))

        # test notif success when setting is true
        payload = {"title": "Test", "body": ":D", "service": "PENN_MOBILE"}
        response = self.client.post("/user/notifications/alerts/", payload)
        res_json = json.loads(response.content)
        self.assertEqual(1, len(res_json["success_users"]))
        self.assertEqual(0, len(res_json["failed_users"]))
        self.assertEqual(1, len(self.apns_requests))
        self.assertEqual("/3/device/test345", self.apns_requests[0].url.path)

    def test_enabled_service_without_token_not_reached(self):
        user4 = User.objects.create_user("user4", "user4@seas.upenn.edu", "user4")
        user4.notificationservice_set.add("PENN_MOBILE")
        self.client.force_authenticate(user=user4)

        payload = {"title": "Test", "body": ":D", "service": "PENN_MOBILE"}
        response = self.client.post("/user/notifications/alerts/", payload)
        res_json = json.loads(response.content)
        self.assertEqual([], res_json["success_users"])
        self.assertEqual(["user4"], res_json["failed_users"])
        self.assertEqual(0, len(self.apns_requests))

    @mock.patch("accounts.authentication.requests.post")
    @mock.patch("accounts.authentication.get_validated_claims")
    @mock.patch("identity.permissions.get_validated_claims")
    def test_service_request(self, permission_claims, authentication_claims, introspect):
        # Platform doesn't recognize the JWT as a user's access token, so it's checked as a JWT
        introspect.return_value.status_code = 401
        authentication_claims.return_value = {"sub": "urn:pennlabs:platform", "use": "access"}
        permission_claims.return_value = {"sub": "urn:pennlabs:platform", "use": "access"}

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer service-jwt")
        response = client.post(
            "/user/notifications/alerts/",
            {
                "users": ["user2", "user", "nobody"],
                "service": "PENN_MOBILE",
                "title": "Test",
                "body": ":D",
            },
            format="json",
        )
        self.assertEqual(200, response.status_code)
        res_json = json.loads(response.content)
        self.assertEqual(["user2"], res_json["success_users"])
        self.assertEqual(["nobody", "user"], res_json["failed_users"])
        self.assertEqual(1, len(self.apns_requests))
        self.assertEqual("/3/device/test234", self.apns_requests[0].url.path)

    def test_every_device_reached(self):
        user = User.objects.get(username="user3")
        IOSNotificationToken.objects.create(user=user, token="dev456", is_dev=True)
        AndroidNotificationToken.objects.create(user=user, token="android567")

        payload = {"title": "Test", "body": ":D", "service": "PENN_MOBILE", "urgent": True}
        with mock.patch("user.notifications.android_send_notification.apply_async") as android_send:
            response = self.client.post("/user/notifications/alerts/", payload, format="json")
        self.assertEqual(["user3"], json.loads(response.content)["success_users"])
        self.assertEqual(
            {"api.push.apple.com", "api.sandbox.push.apple.com"},
            {request.url.host for request in self.apns_requests},
        )
        android_send.assert_called_once_with(args=(["android567"], "Test", ":D", True), countdown=0)

    @mock.patch("user.notifications.ios_send_notification.apply_async")
    def test_delay(self, ios_send):
        payload = {"title": "Test", "body": ":D", "service": "PENN_MOBILE", "delay": 30}
        self.client.post("/user/notifications/alerts/", payload, format="json")
        ios_send.assert_called_once_with(args=(["test345"], "Test", ":D", False), countdown=30)


class TestIOSNotificationWrapper(MockAPNsMixin, TestCase):
    """Tests for sending notifications through APNs"""

    def test_notification(self):
        IOSNotificationSender.send_notification(["abc"], "Test", ":D", True)
        self.assertEqual(1, len(self.apns_requests))
        request = self.apns_requests[0]
        self.assertEqual("https://api.push.apple.com/3/device/abc", str(request.url))
        self.assertEqual("org.pennlabs.PennMobile", request.headers["apns-topic"])
        self.assertEqual("alert", request.headers["apns-push-type"])
        self.assertEqual("10", request.headers["apns-priority"])
        aps = json.loads(request.content)["aps"]
        self.assertEqual({"title": "Test", "body": ":D"}, aps["alert"])
        self.assertEqual("time-sensitive", aps["interruption-level"])

    def test_certificate_auth(self):
        IOSNotificationSender.send_notification(["abc", "def"], "Test", ":D", False)
        self.assertEqual(2, len(self.apns_requests))
        for request in self.apns_requests:
            self.assertNotIn("authorization", request.headers)
        self.assertIsInstance(self.apns_clients[0]["verify"], ssl.SSLContext)
        self.assertNotIn("interruption-level", json.loads(self.apns_requests[0].content)["aps"])

    def test_shadow_notification(self):
        IOSNotificationSender.send_shadow_notification(["abc"], {"refresh": "gsr"})
        request = self.apns_requests[0]
        self.assertEqual("background", request.headers["apns-push-type"])
        self.assertEqual("5", request.headers["apns-priority"])
        payload = json.loads(request.content)
        self.assertEqual("gsr", payload["refresh"])
        self.assertEqual(1, payload["aps"]["content-available"])

    def test_dev_notification(self):
        IOSNotificationWrapper(is_dev=True).send_notification(["abc"], "Test", ":D", False)
        request = self.apns_requests[0]
        self.assertEqual("api.sandbox.push.apple.com", request.url.host)
        self.assertEqual("org.pennlabs.PennMobile.dev", request.headers["apns-topic"])

    def test_apns_error_does_not_raise(self):
        self.apns_status_code = 400
        IOSNotificationSender.send_notification(["abc", "def"], "Test", ":D", False)
        self.assertEqual(2, len(self.apns_requests))

    def test_missing_certificate_does_not_raise(self):
        with mock.patch.object(
            IOSNotificationWrapper, "CERT_PATHS", {False: "/does/not/exist.pem"}
        ):
            IOSNotificationSender.send_notification(["abc"], "Test", ":D", False)
        self.assertEqual(0, len(self.apns_requests))

    def test_invalid_certificate_does_not_raise(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as cert_file:
            cert_file.write("not a certificate")
            cert_file.flush()
            with mock.patch.object(IOSNotificationWrapper, "CERT_PATHS", {False: cert_file.name}):
                IOSNotificationSender.send_notification(["abc"], "Test", ":D", False)
        self.assertEqual(0, len(self.apns_requests))


class TestSendGSRReminders(MockAPNsMixin, TestCase):
    """Test Sending GSR Reminders"""

    def setUp(self):
        super().setUp()
        service = NotificationService.objects.create(name="GSR_BOOKING")
        self.user = User.objects.create_user("user", "user@seas.upenn.edu", "user")
        self.user.notificationservice_set.add(service)
        IOSNotificationToken.objects.create(user=self.user, token="test123")

        start = timezone.now() + datetime.timedelta(minutes=5)
        self.reservation = Reservation.objects.create(
            creator=self.user, start=start, end=start + datetime.timedelta(minutes=30)
        )

    def test_send_reminder(self):
        gsr = GSR.objects.create(lid="1", gid=1, name="GSR", image_url="https://example.com")
        GSRBooking.objects.create(
            reservation=self.reservation, user=self.user, gsr=gsr, room_id=1, room_name="Room"
        )
        call_command("send_gsr_reminders", stdout=io.StringIO())
        self.reservation.refresh_from_db()
        self.assertTrue(self.reservation.reminder_sent)
        self.assertEqual(1, len(self.apns_requests))
        self.assertEqual("/3/device/test123", self.apns_requests[0].url.path)

    def test_send_reminder_no_booking(self):
        call_command("send_gsr_reminders", stdout=io.StringIO())
        self.reservation.refresh_from_db()
        self.assertFalse(self.reservation.reminder_sent)
        self.assertEqual(0, len(self.apns_requests))


class TestSendShadowNotifs(MockAPNsMixin, TestCase):
    """Test Sending Shadow Notifications"""

    def setUp(self):
        super().setUp()
        for username, token, is_dev in [("user", "test123", False), ("user2", "test234", True)]:
            user = User.objects.create_user(username, f"{username}@seas.upenn.edu", username)
            IOSNotificationToken.objects.create(user=user, token=token, is_dev=is_dev)

    def test_send_to_all(self):
        call_command("send_shadow_notifs", "yes", '{"test":"test"}', stdout=io.StringIO())
        self.assertEqual(["/3/device/test123"], [r.url.path for r in self.apns_requests])
        self.assertEqual("test", json.loads(self.apns_requests[0].content)["test"])

    def test_send_to_users(self):
        stdout = io.StringIO()
        call_command(
            "send_shadow_notifs", "no", '{"test":"test"}', users="user,nobody", stdout=stdout
        )
        self.assertEqual(1, len(self.apns_requests))
        self.assertIn("Unavailable token(s) for nobody.", stdout.getvalue())

    def test_send_to_dev(self):
        call_command(
            "send_shadow_notifs", "yes", '{"test":"test"}', is_dev="yes", stdout=io.StringIO()
        )
        self.assertEqual(["/3/device/test234"], [r.url.path for r in self.apns_requests])
        self.assertEqual("api.sandbox.push.apple.com", self.apns_requests[0].url.host)

import os
import ssl
from abc import ABC, abstractmethod

import firebase_admin
import httpx
from celery import shared_task
from firebase_admin import credentials, messaging

from user.models import AndroidNotificationToken, IOSNotificationToken


class NotificationWrapper(ABC):
    def send_notification(self, tokens, title, body, urgent):
        self.send_payload(tokens, self.create_payload(title, body, urgent))

    def send_shadow_notification(self, tokens, body):
        self.send_payload(tokens, self.create_shadow_payload(body))

    def send_payload(self, tokens, payload):
        if len(tokens) == 0:
            raise ValueError("No tokens provided")
        elif len(tokens) > 1:
            self.send_many_notifications(tokens, payload)
        else:
            self.send_one_notification(tokens[0], payload)

    @abstractmethod
    def create_payload(self, title, body, urgent):
        raise NotImplementedError  # pragma: no cover

    @abstractmethod
    def create_shadow_payload(self, body):
        raise NotImplementedError

    @abstractmethod
    def send_many_notifications(self, tokens, payload):
        raise NotImplementedError  # pragma: no cover

    @abstractmethod
    def send_one_notification(self, token, payload):
        raise NotImplementedError


class AndroidNotificationWrapper(NotificationWrapper):
    def __init__(self):
        try:
            auth_key_path = "/app/secrets/notifications/android/fcm.json"
            cred = credentials.Certificate(auth_key_path)
            firebase_admin.initialize_app(cred)
        except Exception as e:
            print(f"Notifications Error: Failed to initialize Firebase client: {e}")

    def create_payload(self, title, body, urgent):
        # TODO: do something with urgent
        return {"notification": messaging.Notification(title=title, body=body)}

    def create_shadow_payload(self, body):
        return {"data": body}

    def send_many_notifications(self, tokens, payload):
        message = messaging.MulticastMessage(tokens=tokens, **payload)
        messaging.send_each_for_multicast(message)
        # TODO: log response errors

    def send_one_notification(self, token, payload):
        message = messaging.Message(token=token, **payload)
        messaging.send(message)


class IOSNotificationWrapper(NotificationWrapper):
    # Certificate-based APNs auth. Each PEM holds a push certificate and its private key,
    # and certificates expire yearly. Prod is the penn-mobile-push secret.
    CERT_PATHS = {
        False: os.environ.get(
            "APNS_PROD_CERT_PATH", "/app/secrets/notifications/ios/prod/apns-prod.pem"
        ),
        True: os.environ.get(
            "APNS_DEV_CERT_PATH", "/app/secrets/notifications/ios/dev/apns-dev.pem"
        ),
    }

    def __init__(self, is_dev=False):
        self.is_dev = is_dev
        self.topic = "org.pennlabs.PennMobile" + (".dev" if is_dev else "")
        self.host = f"https://api{'.sandbox' if is_dev else ''}.push.apple.com"

    def get_ssl_context(self):
        context = ssl.create_default_context()
        context.load_cert_chain(self.CERT_PATHS[self.is_dev])
        return context

    def create_payload(self, title, body, urgent):
        # TODO: we might want to add category here, but there is no use on iOS side for now
        aps = {
            "alert": {"title": title, "body": body},
            "sound": "default",
            "badge": 0,
            "mutable-content": 1,
        }
        if urgent:
            aps["interruption-level"] = "time-sensitive"
        return {"aps": aps}

    def create_shadow_payload(self, body):
        return {**body, "aps": {"content-available": 1, "mutable-content": 1}}

    def get_headers(self, payload):
        # Shadow notifications are background pushes, which APNs requires to be low priority
        is_shadow = "alert" not in payload["aps"]
        return {
            "apns-topic": self.topic,
            "apns-push-type": "background" if is_shadow else "alert",
            "apns-priority": "5" if is_shadow else "10",
        }

    def send_many_notifications(self, tokens, payload):
        # TODO: log response errors and remove tokens APNs reports as invalid
        try:
            headers = self.get_headers(payload)
            with httpx.Client(http2=True, timeout=10, verify=self.get_ssl_context()) as client:
                for token in tokens:
                    response = client.post(
                        f"{self.host}/3/device/{token}", json=payload, headers=headers
                    )
                    if response.status_code != 200:
                        print(f"Notifications Error: APNs {response.status_code}: {response.text}")
        # A missing or invalid certificate raises an OSError
        except (OSError, httpx.HTTPError) as e:
            print(f"Notifications Error: Failed to send APNs notification: {e}")

    def send_one_notification(self, token, payload):
        self.send_many_notifications([token], payload)


IOSNotificationSender = IOSNotificationWrapper()
AndroidNotificationSender = AndroidNotificationWrapper()
IOSNotificationDevSender = IOSNotificationWrapper(is_dev=True)


@shared_task(name="notifications.ios_send_notification")
def ios_send_notification(tokens, title, body, urgent):
    IOSNotificationSender.send_notification(tokens, title, body, urgent)


@shared_task(name="notifications.ios_send_shadow_notification")
def ios_send_shadow_notification(tokens, body):
    IOSNotificationSender.send_shadow_notification(tokens, body)


@shared_task(name="notifications.android_send_notification")
def android_send_notification(tokens, title, body, urgent):
    AndroidNotificationSender.send_notification(tokens, title, body, urgent)


@shared_task(name="notifications.android_send_shadow_notification")
def android_send_shadow_notification(tokens, body):
    AndroidNotificationSender.send_shadow_notification(tokens, body)


@shared_task(name="notifications.ios_send_dev_notification")
def ios_send_dev_notification(tokens, title, body, urgent):
    IOSNotificationDevSender.send_notification(tokens, title, body, urgent)


@shared_task(name="notifications.ios_send_dev_shadow_notification")
def ios_send_dev_shadow_notification(tokens, body):
    IOSNotificationDevSender.send_shadow_notification(tokens, body)


def queue_notifications(usernames, tokens_and_tasks, args, delay):
    """
    Queue a task for each set of tokens and return the usernames with at least one token,
    followed by the requested usernames with none.
    """
    reached = set()
    for tokens, task in tokens_and_tasks:
        if rows := list(tokens.values_list("token", "user__username")):
            task.apply_async(args=([token for token, _ in rows], *args), countdown=delay)
            reached.update(username for _, username in rows)
    return sorted(reached), sorted(set(usernames or []) - reached)


def send_push_notifications(usernames, service, title, body, urgent=False, delay=0):
    """
    Queue a notification to every device of the given users that enabled the service.
    Users that disabled the service or have no devices are returned as not reached.
    """
    recipients = {"user__username__in": usernames, "user__notificationservice": service}
    return queue_notifications(
        usernames,
        [
            (
                IOSNotificationToken.objects.filter(is_dev=False, **recipients),
                ios_send_notification,
            ),
            (
                IOSNotificationToken.objects.filter(is_dev=True, **recipients),
                ios_send_dev_notification,
            ),
            (AndroidNotificationToken.objects.filter(**recipients), android_send_notification),
        ],
        (title, body, urgent),
        delay,
    )


def send_shadow_notifications(usernames, body, delay=0, is_dev=False):
    """
    Queue a silent notification to every device of the given users, or of all users if
    usernames is None. Shadow notifications ignore notification services.
    """
    recipients = {} if usernames is None else {"user__username__in": usernames}
    ios_tokens = IOSNotificationToken.objects.filter(is_dev=is_dev, **recipients)
    if is_dev:
        tokens_and_tasks = [(ios_tokens, ios_send_dev_shadow_notification)]
    else:
        tokens_and_tasks = [
            (ios_tokens, ios_send_shadow_notification),
            (
                AndroidNotificationToken.objects.filter(**recipients),
                android_send_shadow_notification,
            ),
        ]
    return queue_notifications(usernames, tokens_and_tasks, (body,), delay)

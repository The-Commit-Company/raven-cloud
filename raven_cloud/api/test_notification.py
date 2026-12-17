import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from firebase_admin import exceptions as firebase_exceptions
from firebase_admin import messaging
from frappe.tests import IntegrationTestCase

import raven_cloud.api.notification as notification_api
from raven_cloud.utils.notification import fit_push_limit


class TestNotificationSendToUsers(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self.site_name = f"rc-push-repro-{frappe.generate_hash(length=8)}.test"
        frappe.get_doc({"doctype": "RC Site", "site": self.site_name}).insert(ignore_permissions=True)

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def create_site_user_with_token(self, user_id: str, token: str):
        site_user = frappe.get_doc(
            {"doctype": "RC Site User", "site": self.site_name, "user_id": user_id}
        ).insert(ignore_permissions=True)
        frappe.get_doc(
            {"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": token}
        ).insert(ignore_permissions=True)

    def test_send_to_users_should_send_once_for_duplicate_users(self):
        self.create_site_user_with_token("prathamesh@example.com", "tok-prathamesh")

        sent_tokens = []

        with patch.object(notification_api, "get_app", return_value=object()), patch.object(
            notification_api.messaging,
            "Message",
            side_effect=lambda **kwargs: SimpleNamespace(token=kwargs["token"]),
        ), patch.object(
            notification_api.messaging,
            "send_each",
            side_effect=lambda fcm_messages, app=None: (
                sent_tokens.extend(message.token for message in fcm_messages)
                or SimpleNamespace(failure_count=0, responses=[])
            ),
        ):
            notification_api._send_to_users(
                [{"users": ["prathamesh@example.com", "prathamesh@example.com", "prathamesh@example.com"]}],
                self.site_name,
            )

        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})

        self.assertEqual(["tok-prathamesh"], sent_tokens)
        self.assertEqual(1, log.number_of_tokens)

    def test_send_to_users_should_send_once_for_shared_token(self):
        self.create_site_user_with_token("prathamesh@example.com", "tok-shared")
        self.create_site_user_with_token("aditya@example.com", "tok-shared")

        sent_tokens = []

        with patch.object(notification_api, "get_app", return_value=object()), patch.object(
            notification_api.messaging,
            "Message",
            side_effect=lambda **kwargs: SimpleNamespace(token=kwargs["token"]),
        ), patch.object(
            notification_api.messaging,
            "send_each",
            side_effect=lambda fcm_messages, app=None: (
                sent_tokens.extend(message.token for message in fcm_messages)
                or SimpleNamespace(failure_count=0, responses=[])
            ),
        ):
            notification_api._send_to_users(
                [{"users": ["prathamesh@example.com", "aditya@example.com"]}],
                self.site_name,
            )

        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})

        self.assertEqual(["tok-shared"], sent_tokens)
        self.assertEqual(1, log.number_of_tokens)


def sent() -> messaging.SendResponse:
    return messaging.SendResponse({"name": "projects/raven/messages/1"}, None)


def failed(error: Exception) -> messaging.SendResponse:
    return messaging.SendResponse(None, error)


UNREGISTERED = messaging.UnregisteredError("Requested entity was not found.")
UNAVAILABLE = firebase_exceptions.UnavailableError("The service is currently unavailable.")


class TestFailedSends(IntegrationTestCase):
    """Firebase answers each token of a send. Only an answer that says the token is dead may
    cost the device its token."""

    def setUp(self):
        super().setUp()
        self.site_name = f"rc-failed-sends-{frappe.generate_hash(length=8)}.test"
        frappe.get_doc({"doctype": "RC Site", "site": self.site_name}).insert(ignore_permissions=True)

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def firebase_answers(self, answers: dict[str, messaging.SendResponse]):
        """Firebase's answer for each token, in the order the tokens were sent."""
        return patch.multiple(
            notification_api.messaging,
            send_each=lambda fcm_messages, app=None: messaging.BatchResponse(
                [answers[message.token] for message in fcm_messages]
            ),
        )

    def send(self, answers: dict[str, messaging.SendResponse]) -> None:
        with patch.object(notification_api, "get_app", return_value=object()), self.firebase_answers(answers):
            notification_api._send(
                [{"tokens": list(answers), "notification": {"title": "Title", "body": "Body"}}],
                self.site_name,
            )

    def invalid_tokens(self) -> list[str]:
        return sorted(frappe.get_all("RC Invalid Tokens", {"site": self.site_name}, pluck="invalid_token"))

    def test_only_a_dead_token_is_marked_invalid(self):
        self.send(
            {
                "unregistered": failed(UNREGISTERED),
                "other-sender": failed(messaging.SenderIdMismatchError("SenderId mismatch")),
                "malformed": failed(
                    firebase_exceptions.InvalidArgumentError(
                        "The registration token is not a valid FCM registration token"
                    )
                ),
                "firebase-down": failed(UNAVAILABLE),
                "firebase-broke": failed(firebase_exceptions.InternalError("Internal error encountered.")),
                "too-fast": failed(messaging.QuotaExceededError("Quota exceeded")),
                "apns-key-refused": failed(messaging.ThirdPartyAuthError("Invalid APNs credential.")),
                "message-too-big": failed(firebase_exceptions.InvalidArgumentError("Android message is too big")),
                "unknown": failed(firebase_exceptions.UnknownError("Connection reset by peer")),
                "delivered": sent(),
            }
        )

        self.assertEqual(self.invalid_tokens(), ["malformed", "other-sender", "unregistered"])

    def test_the_log_counts_the_failures_by_reason(self):
        self.send(
            {
                "a": failed(UNAVAILABLE),
                "b": failed(UNAVAILABLE),
                "c": failed(UNREGISTERED),
                "d": sent(),
            }
        )

        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})
        self.assertEqual((log.number_of_tokens, log.success_tokens, log.failed_tokens), (4, 1, 3))
        self.assertEqual(
            frappe.parse_json(log.get("failure_reasons")),
            {
                "UNAVAILABLE: The service is currently unavailable.": 2,
                "UNREGISTERED: Requested entity was not found.": 1,
            },
        )

    def test_the_log_of_a_send_without_failures_has_no_reasons(self):
        self.send({"a": sent()})

        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})
        self.assertFalse(log.get("failure_reasons"))

    def test_an_invalid_token_keeps_the_reason(self):
        self.send({"gone": failed(UNREGISTERED)})

        row = frappe.get_last_doc("RC Invalid Tokens", filters={"site": self.site_name})
        self.assertEqual(row.get("reason"), "UNREGISTERED: Requested entity was not found.")

    def test_a_dead_token_is_listed_once(self):
        self.send({"gone": failed(UNREGISTERED)})
        self.send({"gone": failed(UNREGISTERED), "also-gone": failed(UNREGISTERED)})

        self.assertEqual(self.invalid_tokens(), ["also-gone", "gone"])

    def test_a_long_firebase_message_is_cut_to_fit(self):
        self.send({"a": failed(firebase_exceptions.InvalidArgumentError("x" * 500))})

        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})
        self.assertEqual(list(frappe.parse_json(log.get("failure_reasons"))), ["INVALID_ARGUMENT: " + "x" * 122])

    def test_send_to_users_only_marks_a_dead_token_invalid(self):
        site_user = frappe.get_doc(
            {"doctype": "RC Site User", "site": self.site_name, "user_id": "a@example.com"}
        ).insert(ignore_permissions=True)
        for token in ("gone", "firebase-down"):
            frappe.get_doc(
                {"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": token}
            ).insert(ignore_permissions=True)

        answers = {"gone": failed(UNREGISTERED), "firebase-down": failed(UNAVAILABLE)}
        with patch.object(notification_api, "get_app", return_value=object()), self.firebase_answers(answers):
            notification_api._send_to_users(
                [{"users": ["a@example.com"], "notification": {"title": "Title", "body": "Body"}}],
                self.site_name,
            )

        self.assertEqual(self.invalid_tokens(), ["gone"])
        log = frappe.get_last_doc("RC Push Notification Log", filters={"site": self.site_name})
        self.assertEqual(
            frappe.parse_json(log.get("failure_reasons")),
            {
                "UNAVAILABLE: The service is currently unavailable.": 1,
                "UNREGISTERED: Requested entity was not found.": 1,
            },
        )


APPLE_LIMIT = 4096
# Firebase adds its own keys (message id, sender, image) on the way to Apple.
ROOM_FOR_FIREBASE = 500


def apple_payload_size(message: messaging.Message) -> int:
    """The bytes of what Apple gets: Firebase puts the data beside the alert."""
    sent_to_firebase = json.loads(str(message))
    payload = {**sent_to_firebase.get("data", {}), **sent_to_firebase.get("apns", {}).get("payload", {})}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


class TestLongNotifications(IntegrationTestCase):
    """Apple refuses a push over 4,096 bytes, and the text of a message is in one push up to three
    times. A long text is cut so that the push is delivered."""

    HINDI = "नमस्ते दुनिया " * 72  # 1,008 characters, most of them 3 bytes. Raven sends up to 1,000.
    ENGLISH = "Please review the release notes. " * 9  # 297 characters

    def setUp(self):
        super().setUp()
        self.site_name = f"rc-long-push-{frappe.generate_hash(length=8)}.test"
        frappe.get_doc({"doctype": "RC Site", "site": self.site_name}).insert(ignore_permissions=True)

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def raven_data(self, text: str) -> dict:
        """The data Raven sends with a message."""
        return {
            "base_url": "https://chat.example.test",
            "message_url": "https://chat.example.test/raven/workspace/general-channel/",
            "sitename": "chat.example.test",
            "message_id": "0a1b2c3d4e",
            "channel_id": "general-channel",
            "raven_message_type": "Text",
            "channel_type": "Channel",
            "content": text,
            "from_user": "sender@example.test",
            "type": "New message",
            "is_thread": "0",
            "creation": 1797400000000,
            "image": "https://chat.example.test/files/sender-avatar.png",
            "workspace": "Workspace",
        }

    def raven_message(self, text: str, **changes) -> dict:
        """One push as Raven sends it for a message in a channel."""
        return {
            "tokens": ["device"],
            "notification": {"title": "Sender in #general (chat.example.test)", "body": text},
            "data": self.raven_data(text),
            "tag": "chat.example.test:general-channel",
            "click_action": "https://chat.example.test/raven/workspace/general-channel/",
            "image": "https://chat.example.test/files/sender-avatar.png",
            **changes,
        }

    def sent_message(self, send, messages: list[dict]) -> messaging.Message:
        """What goes to Firebase for the one device of the push."""
        sent_messages = []

        def send_each(fcm_messages, app=None):
            sent_messages.extend(fcm_messages)
            return messaging.BatchResponse([sent() for message in fcm_messages])

        with patch.object(notification_api, "get_app", return_value=object()), patch.object(
            notification_api.messaging, "send_each", send_each
        ):
            send(messages, self.site_name)

        self.assertEqual(len(sent_messages), 1)
        return sent_messages[0]

    def test_a_long_notification_fits_apples_limit(self):
        message = self.sent_message(notification_api._send, [self.raven_message(self.HINDI)])

        self.assertLessEqual(apple_payload_size(message) + ROOM_FOR_FIREBASE, APPLE_LIMIT)
        body = message.apns.payload.aps.alert.body
        self.assertTrue(body.endswith("…"))
        self.assertTrue(self.HINDI.startswith(body[:-1]))
        # The cut is no deeper than needed: the push still uses more than half of Apple's limit.
        self.assertGreater(apple_payload_size(message), APPLE_LIMIT / 2)

    def test_every_copy_of_the_text_is_cut_alike(self):
        message = self.sent_message(notification_api._send, [self.raven_message(self.HINDI)])

        body = message.apns.payload.aps.alert.body
        self.assertLess(len(body), len(self.HINDI))
        self.assertEqual(
            {
                message.data["body"],
                message.data["content"],
                message.webpush.notification.body,
                message.android.notification.body,
            },
            {body},
        )

    def test_only_the_text_is_cut(self):
        message = self.sent_message(notification_api._send, [self.raven_message(self.HINDI)])

        expected = {key: str(value) for key, value in self.raven_data(self.HINDI).items() if key != "content"}
        self.assertEqual({key: message.data[key] for key in expected}, expected)
        self.assertEqual(message.apns.payload.aps.alert.title, "Sender in #general (chat.example.test)")

    def test_a_notification_that_fits_is_sent_as_it_is(self):
        message = self.sent_message(notification_api._send, [self.raven_message(self.ENGLISH)])

        self.assertEqual(message.apns.payload.aps.alert.body, self.ENGLISH)
        self.assertEqual(message.data["content"], self.ENGLISH)
        self.assertEqual(message.data["body"], self.ENGLISH)

    def test_a_push_the_app_draws_itself_is_cut_to_fit(self):
        """Raven sends the Android app no title: the text is in the data only."""
        push = self.raven_message(self.HINDI)
        del push["notification"]
        push["data"] = {**push["data"], "push_title": "Sender in #general", "push_body": self.HINDI}

        message = self.sent_message(notification_api._send, [push])

        self.assertLessEqual(apple_payload_size(message) + ROOM_FOR_FIREBASE, APPLE_LIMIT)
        self.assertTrue(message.data["push_body"].endswith("…"))
        self.assertEqual(message.data["push_body"], message.data["content"])

    def test_a_push_that_cannot_fit_is_sent_as_it_is(self):
        """Cutting the text away would not make it fit, so Firebase gets to refuse it as it is."""
        push = self.raven_message(self.ENGLISH)
        push["data"] = {**push["data"], "message_url": "https://chat.example.test/" + "a" * 5000}

        message = self.sent_message(notification_api._send, [push])

        self.assertEqual(message.apns.payload.aps.alert.body, self.ENGLISH)
        self.assertEqual(message.data["content"], self.ENGLISH)

    def test_send_to_users_cuts_a_long_notification(self):
        site_user = frappe.get_doc(
            {"doctype": "RC Site User", "site": self.site_name, "user_id": "a@example.com"}
        ).insert(ignore_permissions=True)
        frappe.get_doc(
            {"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": "device"}
        ).insert(ignore_permissions=True)
        push = self.raven_message(self.HINDI, users=["a@example.com"])
        del push["tokens"]

        message = self.sent_message(notification_api._send_to_users, [push])

        self.assertLessEqual(apple_payload_size(message) + ROOM_FOR_FIREBASE, APPLE_LIMIT)
        self.assertTrue(message.apns.payload.aps.alert.body.endswith("…"))
        self.assertEqual(message.data["content"], message.apns.payload.aps.alert.body)

    def test_a_push_without_a_body_is_sent_as_it_is(self):
        self.assertEqual(fit_push_limit("Title", None, None), (None, None))
        self.assertEqual(fit_push_limit("", "", {"content": ""}), ("", {"content": ""}))

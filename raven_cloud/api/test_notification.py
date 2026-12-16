from types import SimpleNamespace
from unittest.mock import patch

import frappe
from firebase_admin import exceptions as firebase_exceptions
from firebase_admin import messaging
from frappe.tests import IntegrationTestCase

import raven_cloud.api.notification as notification_api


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

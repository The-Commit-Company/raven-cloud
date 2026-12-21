import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from firebase_admin import exceptions as firebase_exceptions
from firebase_admin import messaging
from frappe.tests import IntegrationTestCase
from google.auth.exceptions import TransportError

import raven_cloud.api.notification as notification_api
from raven_cloud.utils.notification import fit_push_limit
from raven_cloud.utils.test_fcm import REFUSED, app_with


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

        with patch.object(notification_api, "get_app", return_value=app_with()), patch.object(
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

        with patch.object(notification_api, "get_app", return_value=app_with()), patch.object(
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
        with patch.object(notification_api, "get_app", return_value=app_with()), self.firebase_answers(answers):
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
        with patch.object(notification_api, "get_app", return_value=app_with()), self.firebase_answers(answers):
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

        with patch.object(notification_api, "get_app", return_value=app_with()), patch.object(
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


def batch_stopped_by(cause: Exception) -> Exception:
    """What Firebase raises when a batch stops as a whole: an error that only wraps the cause."""
    return firebase_exceptions.UnknownError(
        f"Unknown error while making remote service calls: {cause}", cause=cause
    )


class TestSendsThatFailAsAWhole(IntegrationTestCase):
    """Each send job signs in to Google before it sends, and tries again when Google cannot be
    reached: a sign-in that fails inside the batch drops the whole batch. A send that still fails
    as a whole leaves an error log. It says which step failed and what Google answered, and
    nothing of what the messages said or whom they were for."""

    def setUp(self):
        super().setUp()
        self.site_name = f"rc-whole-{frappe.generate_hash(length=8)}.test"
        frappe.get_doc({"doctype": "RC Site", "site": self.site_name}).insert(ignore_permissions=True)
        site_user = frappe.get_doc(
            {"doctype": "RC Site User", "site": self.site_name, "user_id": "a@example.com"}
        ).insert(ignore_permissions=True)
        frappe.get_doc(
            {"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": "secret-device-token"}
        ).insert(ignore_permissions=True)
        self.message = {"notification": {"title": "Salary review", "body": "Your raise is approved"}}
        self.to_tokens = [{**self.message, "tokens": ["secret-device-token"]}]
        self.to_users = [{**self.message, "users": ["a@example.com"]}]

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def send(self, send=notification_api._send, messages=None, refresh=None, send_each=None, record_result=None):
        """Send while the given steps fail. Firebase takes every message unless `send_each` says otherwise."""
        with (
            patch.object(notification_api, "get_app", return_value=app_with(valid=refresh is None, refresh=refresh)),
            patch("raven_cloud.utils.fcm.time.sleep"),
            patch.object(
                notification_api.messaging,
                "send_each",
                side_effect=send_each
                or (lambda fcm_messages, app=None: messaging.BatchResponse([sent() for _ in fcm_messages])),
            ) as firebase,
            patch.object(
                notification_api, "record_result", wraps=notification_api.record_result, side_effect=record_result
            ),
        ):
            send(messages or self.to_tokens, self.site_name)
        return firebase

    def error_log(self):
        return frappe.get_last_doc("RC Push Notification Error Log", filters={"site": self.site_name})

    def logged(self) -> dict:
        return json.loads(self.error_log().error_response)

    def test_a_send_goes_out_after_the_sign_in_fails_once(self):
        for send, messages in ((notification_api._send, self.to_tokens), (notification_api._send_to_users, self.to_users)):
            with self.subTest(send=send.__name__):
                refresh = Mock(side_effect=[TransportError("Connection reset by peer"), None])

                self.send(send=send, messages=messages, refresh=refresh)

                self.assertEqual(refresh.call_count, 2)

        self.assertFalse(frappe.db.exists("RC Push Notification Error Log", {"site": self.site_name}))
        self.assertEqual(frappe.db.count("RC Push Notification Log", {"site": self.site_name, "success_tokens": 1}), 2)

    def test_a_send_without_tokens_does_not_reach_firebase(self):
        firebase = self.send(messages=[{**self.message, "tokens": []}])

        firebase.assert_not_called()
        self.assertFalse(frappe.db.exists("RC Push Notification Error Log", {"site": self.site_name}))
        self.assertFalse(frappe.db.exists("RC Push Notification Log", {"site": self.site_name}))

    def test_a_sign_in_that_google_refuses_is_logged_with_googles_answer(self):
        self.send(refresh=Mock(side_effect=REFUSED))

        self.assertEqual(
            self.logged(),
            {
                "stage": "sign_in",
                "type": "RefreshError",
                "code": "invalid_grant",
                "http_status": None,
                "message": "Invalid JWT Signature.",
                "messages": 1,
                "tokens": 1,
            },
        )

    def test_the_error_log_names_the_step_that_failed(self):
        """At "record" Firebase had taken the messages, and only their log was not written."""
        for stage, failure in (
            ("build", {"messages": [{**self.to_tokens[0], "data": "not a dict"}]}),
            ("send", {"send_each": batch_stopped_by(TransportError("Connection reset by peer"))}),
            ("record", {"record_result": frappe.QueryTimeoutError("Lock wait timeout exceeded")}),
        ):
            with self.subTest(stage=stage):
                self.send(**failure)

                self.assertEqual(self.logged()["stage"], stage)

    def test_a_send_to_users_is_logged_the_same_way(self):
        self.send(
            send=notification_api._send_to_users,
            messages=self.to_users,
            send_each=batch_stopped_by(TransportError("Connection reset by peer")),
        )

        logged = self.logged()
        self.assertEqual(
            (logged["stage"], logged["type"], logged["messages"], logged["tokens"]), ("send", "TransportError", 1, 1)
        )

    def test_the_error_log_holds_nothing_of_the_messages(self):
        """Not their words and not the devices: neither beside the error nor in its traceback."""
        self.send(send_each=batch_stopped_by(TransportError("Connection reset by peer")))

        error_log = self.error_log()
        self.assertIn("UnknownError", error_log.error_traceback)
        for field in (error_log.error_response, error_log.error_traceback):
            for private in ("Salary review", "Your raise is approved", "secret-device-token"):
                self.assertNotIn(private, field)


class TestImportUserTokens(IntegrationTestCase):
    """A site sends all its device tokens once a day."""

    def setUp(self):
        super().setUp()
        self.site_name = f"rc-token-sync-{frappe.generate_hash(length=8)}.test"
        frappe.get_doc({"doctype": "RC Site", "site": self.site_name}).insert(ignore_permissions=True)

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def sync(self, *pairs: tuple[str, str]) -> dict:
        tokens = [{"user": user, "fcm_token": token} for user, token in pairs]
        return notification_api.import_user_tokens(self.site_name, json.dumps(tokens))

    def tokens(self) -> list[str]:
        users = frappe.get_all("RC Site User", {"site": self.site_name}, pluck="name")
        return sorted(frappe.get_all("RC Site User Token", {"user": ("in", users)}, pluck="fcm_token"))

    def test_a_token_sent_twice_for_a_user_is_kept_once(self):
        self.sync(("a@example.com", "device-1"), ("a@example.com", "device-1"), ("a@example.com", "device-2"))

        self.assertEqual(self.tokens(), ["device-1", "device-2"])
        self.assertEqual(frappe.db.get_value("RC Site", self.site_name, "last_synced_status"), "Success")

    def test_a_user_id_written_in_another_case_is_the_same_user(self):
        # The database compares user IDs without regard to case, so both spellings find one user.
        self.sync(("A@example.com", "device-1"), ("a@example.com", "device-1"))

        self.assertEqual(self.tokens(), ["device-1"])
        self.assertEqual(frappe.db.count("RC Site User", {"site": self.site_name}), 1)

    def test_another_spelling_of_a_user_id_does_not_add_a_token_the_user_has(self):
        self.sync(("a@example.com", "device-1"))

        self.sync(("A@example.com", "device-1"), ("a@example.com", "device-1"))

        self.assertEqual(self.tokens(), ["device-1"])

    def test_a_failed_sync_is_recorded_on_the_site_and_changes_no_tokens(self):
        self.sync(("a@example.com", "device-1"))
        find_user = notification_api.get_site_user

        def fail_at_the_last_user(site_name, user_id):
            if user_id == "c@example.com":
                raise RuntimeError("The database went away.")
            return find_user(site_name, user_id)

        with (
            patch.object(notification_api, "get_site_user", side_effect=fail_at_the_last_user),
            patch.object(frappe, "log_error"),
            patch.object(frappe.db, "commit") as commit,
        ):
            # The answer is not an error, so the request ends as usual and its changes are saved.
            answer = self.sync(("a@example.com", "device-2"), ("b@example.com", "device-3"), ("c@example.com", "device-4"))

        self.assertEqual(answer["status"], "failed")
        self.assertIn("The database went away.", answer["message"])
        site = frappe.db.get_value(
            "RC Site", self.site_name, ["last_synced_status", "last_sync_error"], as_dict=True
        )
        self.assertEqual(site.last_synced_status, "Failed")
        self.assertIn("The database went away.", site.last_sync_error)
        self.assertEqual(self.tokens(), ["device-1"])
        commit.assert_not_called()

    def test_a_sync_that_loses_a_deadlock_still_records_its_failure(self):
        """The database has undone the whole sync by then, and the point to go back to with it."""
        # What Frappe raises: its own error around the driver's, not the driver's number first.
        deadlock = frappe.QueryDeadlockError(Exception(1213, "Deadlock found when trying to get lock"))
        with (
            patch.object(notification_api, "get_site_user", side_effect=deadlock),
            patch.object(frappe, "log_error"),
            patch.object(frappe.db, "rollback") as rollback,
        ):
            answer = self.sync(("a@example.com", "device-1"))

        rollback.assert_not_called()
        self.assertEqual(answer["status"], "failed")
        self.assertEqual(frappe.db.get_value("RC Site", self.site_name, "last_synced_status"), "Failed")

from types import SimpleNamespace
from unittest.mock import Mock, patch

from firebase_admin import exceptions, messaging
from frappe.tests import UnitTestCase
from google.auth.exceptions import RefreshError, TransportError

from raven_cloud.utils.fcm import SIGN_IN_TIMEOUT, describe_error, sign_in


def app_with(valid: bool = True, refresh=None) -> SimpleNamespace:
    """A Firebase app as the send code uses it: it only asks for the app's Google credential."""
    credential = SimpleNamespace(valid=valid, refresh=refresh)
    return SimpleNamespace(credential=SimpleNamespace(get_credential=lambda: credential))


REFUSED = RefreshError(
    "invalid_grant: Invalid JWT Signature.",
    {"error": "invalid_grant", "error_description": "Invalid JWT Signature."},
)


class TestSignIn(UnitTestCase):
    """The sign-in to Google that comes before a batch of pushes."""

    def sign_in(self, *answers, valid: bool = False) -> Mock:
        """Sign in while Google gives these answers in turn. Returns the sign-in call."""
        refresh = Mock(side_effect=list(answers))
        with patch("raven_cloud.utils.fcm.time.sleep"):
            sign_in(app_with(valid=valid, refresh=refresh))
        return refresh

    def test_a_token_that_is_still_good_is_kept(self):
        self.assertEqual(self.sign_in(valid=True).call_count, 0)

    def test_it_tries_again_when_google_does_not_answer_in_its_own_form(self):
        # A 502 comes as a page, and the library gives up on it at once.
        for failure in (TransportError("Connection reset by peer"), RefreshError("<html>502 Bad Gateway</html>")):
            with self.subTest(failure=type(failure).__name__):
                self.assertEqual(self.sign_in(failure, None).call_count, 2)

    def test_it_gives_up_after_three_attempts(self):
        failure = TransportError("Connection reset by peer")

        with self.assertRaises(TransportError):
            self.sign_in(failure, failure, failure, None)

    def test_it_does_not_try_again_what_cannot_work_or_was_tried_already(self):
        for name, failure in (
            ("Google refuses the credential", REFUSED),
            # The library tries these again itself, and marks the error when it gives up.
            ("Google fails", RefreshError("internal_failure: None", {"error": "internal_failure"}, retryable=True)),
            ("Google is down", RefreshError("<html>503 Service Unavailable</html>", retryable=True)),
        ):
            with self.subTest(name):
                refresh = Mock(side_effect=failure)

                with patch("raven_cloud.utils.fcm.time.sleep"), self.assertRaises(RefreshError):
                    sign_in(app_with(valid=False, refresh=refresh))

                self.assertEqual(refresh.call_count, 1)

    def test_it_does_not_wait_long_for_google(self):
        # The library waits 120 seconds by default, and a send job may not run that long.
        with patch("raven_cloud.utils.fcm.google.auth.transport.requests.Request") as http:
            refresh = self.sign_in(None)
            refresh.call_args.args[0](url="https://oauth2.googleapis.com/token")

        http.return_value.assert_called_once_with(url="https://oauth2.googleapis.com/token", timeout=SIGN_IN_TIMEOUT)


def answer(status_code: int) -> SimpleNamespace:
    """Google's HTTP answer, as the Firebase library keeps it on its errors."""
    return SimpleNamespace(status_code=status_code)


class TestDescribeError(UnitTestCase):
    """What is logged about a failure: Google's code, its HTTP status and its words, each in a
    field of its own."""

    def test_a_failed_send_is_described_with_firebases_code_and_status(self):
        error = messaging.UnregisteredError("Requested entity was not found.", http_response=answer(404))

        self.assertEqual(
            describe_error(error),
            {
                "type": "UnregisteredError",
                "code": "UNREGISTERED",
                "http_status": 404,
                "message": "Requested entity was not found.",
            },
        )

    def test_a_failure_before_google_answered_has_no_status(self):
        described = describe_error(exceptions.UnavailableError("Failed to establish a connection: Read timed out."))

        self.assertEqual((described["code"], described["http_status"]), ("UNAVAILABLE", None))

    def test_a_sign_in_that_google_refuses_gives_googles_code_and_words(self):
        self.assertEqual(
            describe_error(REFUSED),
            {"type": "RefreshError", "code": "invalid_grant", "http_status": None, "message": "Invalid JWT Signature."},
        )

    def test_a_sign_in_that_google_did_not_answer_has_no_code(self):
        described = describe_error(TransportError("Connection reset by peer"))

        self.assertEqual((described["code"], described["message"]), (None, "Connection reset by peer"))

    def test_a_batch_that_fails_as_a_whole_is_described_by_its_cause(self):
        """Firebase wraps what stopped a batch in an error that says nothing. The cause says it."""
        wrapper = exceptions.UnknownError(f"Unknown error while making remote service calls: {REFUSED}", cause=REFUSED)

        described = describe_error(wrapper)

        self.assertEqual((described["type"], described["code"]), ("RefreshError", "invalid_grant"))

    def test_a_long_answer_is_logged_as_one_short_line(self):
        message = describe_error(RefreshError("<html>\n  <title>Error 502</title>\n" + "x" * 1000))["message"]

        self.assertTrue(message.startswith("<html> <title>Error 502</title> x"))
        self.assertEqual(len(message), 300)

    def test_an_error_that_is_not_googles_says_nothing_about_google(self):
        self.assertEqual(
            describe_error(KeyError("tokens")),
            {"type": "KeyError", "code": None, "http_status": None, "message": "'tokens'"},
        )

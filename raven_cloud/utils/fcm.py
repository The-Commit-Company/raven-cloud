import functools
import json
import time

import firebase_admin
import frappe
import google.auth.transport.requests
from firebase_admin import exceptions, messaging
from frappe import _
from google.auth.exceptions import RefreshError, TransportError

SIGN_IN_ATTEMPTS = 3
# Seconds to wait for Google's answer. The library's own limit is 120.
SIGN_IN_TIMEOUT = 15


def get_app():
    """
    Fetch the firebase app instance
    Check if the app is already initialized, if not, initialize it
    """
    app = None
    try:
        app = firebase_admin.get_app(name="Raven")
    except:
        pass
    if not app:
        print("Initializing firebase app")
        fcm_settings = frappe.get_cached_doc("RC FCM Settings")
        if not fcm_settings.firebase_admin_credential:
            frappe.throw(_("Firebase Configuration is not set"))
        credential = firebase_admin.credentials.Certificate(json.loads(fcm_settings.firebase_admin_credential))
        app =firebase_admin.initialize_app(credential, name="Raven")

    return app


def sign_in(app) -> None:
    """Get the app's Google access token before a batch is sent, and try again when Google fails.

    Firebase would otherwise get the token while it sends, in the threads of the batch. One
    failure there fails the whole batch, though some of its messages may have gone out."""
    credential = app.credential.get_credential()
    if credential.valid:
        return

    request = functools.partial(google.auth.transport.requests.Request(), timeout=SIGN_IN_TIMEOUT)
    for attempt in range(1, SIGN_IN_ATTEMPTS + 1):
        try:
            credential.refresh(request)
            return
        except (TransportError, RefreshError) as error:
            # An answer in Google's own form is a refusal, which will not change. An error that the
            # library marks is a failure of Google's that the library has tried again already.
            if get_sign_in_answer(error) or error.retryable or attempt == SIGN_IN_ATTEMPTS:
                raise
            time.sleep(attempt)


def get_sign_in_answer(error: Exception) -> dict:
    """What Google answered to a sign-in, when it answered in its own form. It comes with the error."""
    return error.args[1] if len(error.args) > 1 and isinstance(error.args[1], dict) else {}


# Firebase's own codes. The Admin SDK reports any other failure with the platform code, such as
# UNAVAILABLE or INVALID_ARGUMENT.
FCM_CODES = {
    messaging.UnregisteredError: "UNREGISTERED",
    messaging.SenderIdMismatchError: "SENDER_ID_MISMATCH",
    messaging.QuotaExceededError: "QUOTA_EXCEEDED",
    messaging.ThirdPartyAuthError: "THIRD_PARTY_AUTH_ERROR",
}


def describe_error(error: Exception) -> dict:
    """What a failure was, for the error log.

    - type: the class of the error. There are few, so failures can be counted by it.
    - code: Google's own code, such as UNAVAILABLE or invalid_grant. None when Google did not answer.
    - http_status: the status of Google's answer, when the library keeps it.
    - message: Google's words, or the error's own text when the error is not Google's."""
    # Firebase wraps what stopped a whole batch in an error that says nothing. Its cause says it.
    if isinstance(error, exceptions.UnknownError) and isinstance(error.cause, (RefreshError, TransportError)):
        error = error.cause

    code = http_status = None
    message = error
    if isinstance(error, exceptions.FirebaseError):
        code = get_code(error)
        http_status = getattr(error.http_response, "status_code", None)
    elif isinstance(error, (RefreshError, TransportError)):
        answer = get_sign_in_answer(error)
        code = answer.get("error")
        message = answer.get("error_description") or (error.args[0] if error.args else error)

    return {
        "type": type(error).__name__,
        "code": code,
        "http_status": http_status,
        "message": " ".join(str(message).split())[:300],
    }


def get_code(error: Exception) -> str:
    return FCM_CODES.get(type(error)) or getattr(error, "code", None) or type(error).__name__


def get_failure_reason(error: Exception) -> str:
    """Firebase's code and message for a failed send, for example
    "UNAVAILABLE: The service is currently unavailable.". At most 140 characters."""
    return f"{get_code(error)}: {error}"[:140]


def is_dead_token(error: Exception) -> bool:
    """Firebase says the token will never receive again: the app is gone, the token belongs to
    another sender, or it is not a token at all. Every other failure is about the message, the
    credentials or Firebase itself, and the token stays."""
    if isinstance(error, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
        return True
    return isinstance(error, exceptions.InvalidArgumentError) and "registration token" in str(error).lower()

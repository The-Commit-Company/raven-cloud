import json

import firebase_admin
import frappe
from firebase_admin import exceptions, messaging
from frappe import _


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


# Firebase's own codes. The Admin SDK reports any other failure with the platform code, such as
# UNAVAILABLE or INVALID_ARGUMENT.
FCM_CODES = {
    messaging.UnregisteredError: "UNREGISTERED",
    messaging.SenderIdMismatchError: "SENDER_ID_MISMATCH",
    messaging.QuotaExceededError: "QUOTA_EXCEEDED",
    messaging.ThirdPartyAuthError: "THIRD_PARTY_AUTH_ERROR",
}


def get_failure_reason(error: Exception) -> str:
    """Firebase's code and message for a failed send, for example
    "UNAVAILABLE: The service is currently unavailable.". At most 140 characters."""
    code = FCM_CODES.get(type(error)) or getattr(error, "code", None) or type(error).__name__
    return f"{code}: {error}"[:140]


def is_dead_token(error: Exception) -> bool:
    """Firebase says the token will never receive again: the app is gone, the token belongs to
    another sender, or it is not a token at all. Every other failure is about the message, the
    credentials or Firebase itself, and the token stays."""
    if isinstance(error, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
        return True
    return isinstance(error, exceptions.InvalidArgumentError) and "registration token" in str(error).lower()

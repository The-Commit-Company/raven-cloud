import json

import frappe

def sanitize_fcm_data(data_dict):
    """
    Sanitize data for FCM by converting None values to empty strings.
    FCM requires all data values to be strings.
    """
    if not data_dict:
        return None

    sanitized = {}
    for key, value in data_dict.items():
        # convert None to empty string, everything else to string
        sanitized[key] = str(value) if value is not None else ""
    return sanitized


# Apple refuses a push over 4,096 bytes. The size measured here leaves out what Firebase adds on
# the way (message id, sender, image) and the alert's sound and thread. 700 bytes are kept for
# those: an estimate, not measured against Apple.
PUSH_SIZE_LIMIT = 4096 - 700
# The data keys that carry the text of the message, as Raven names them.
TEXT_KEYS = ("body", "content", "push_body")


def fit_push_limit(title: str, body: str | None, data: dict | None) -> tuple[str | None, dict | None]:
    """Cut the text of a push so that Apple accepts it. Return the body and the data.

    The text is in one push up to three times: as the body, and twice in the data for the devices
    that draw the notification themselves (Raven's `content` or `push_body`, and the `body` that
    the relay adds). Every copy is cut to the same length, the longest that fits. A push that
    would not fit without any text is returned as it is."""
    data = data or {}

    def cut(length: int) -> tuple[str, dict]:
        cut_data = data | {key: cut_text(data[key], length) for key in TEXT_KEYS if data.get(key)}
        return cut_text(body, length), cut_data

    def fits(length: int) -> bool:
        cut_body, cut_data = cut(length)
        return get_push_size(title, cut_body, cut_data) <= PUSH_SIZE_LIMIT

    longest = max(len(text or "") for text in (body, *(data.get(key) for key in TEXT_KEYS)))
    if fits(longest) or not fits(0):
        return body, data or None

    # `fitting` fits and `too_long` does not: they close in on the longest length that fits.
    fitting, too_long = 0, longest
    while too_long - fitting > 1:
        middle = (fitting + too_long) // 2
        if fits(middle):
            fitting = middle
        else:
            too_long = middle

    return cut(fitting)


def cut_text(text: str | None, length: int) -> str | None:
    """The text, ending in an ellipsis when it is longer than the length."""
    if not text or len(text) <= length:
        return text
    return text[:length].rstrip() + "…"


def get_push_size(title: str, body: str | None, data: dict) -> int:
    """About the bytes Apple gets: Firebase puts the data beside the alert."""
    payload = data | {"aps": {"alert": {"title": title, "body": body}}}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


def get_background_job_id(messages, site_name: str) -> str:
    first = (messages or [{}])[0]
    data = first.get("data") or {}

    channel_id = data.get("channel_id") or first.get("channel_id") or "no-channel"
    message_id = data.get("message_id") or first.get("message_id") or "no-message"

    return f"rc_push_{frappe.scrub(site_name)}_{frappe.scrub(channel_id)}_{frappe.scrub(message_id)}"

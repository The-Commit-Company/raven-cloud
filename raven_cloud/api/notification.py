import json
from collections import Counter
from typing import Any

import firebase_admin
import frappe
from firebase_admin import messaging
from frappe import _
from frappe.utils import now_datetime
from frappe.utils.response import Response

from raven_cloud.api.permission import is_waiting_for_site_key
from raven_cloud.utils.fcm import describe_error, get_app, get_failure_reason, is_dead_token, sign_in
from raven_cloud.utils.notification import fit_push_limit, get_background_job_id, sanitize_fcm_data
from raven_cloud.utils.rc_caching import get_push_tokens_for_user

Message = dict[str, Any]
Messages = list[Message]

@frappe.whitelist(methods=["POST"])
def register_site(site_name: str):
    frappe.only_for('Raven Cloud User')

    # Check if the site is already registered
    if frappe.db.exists('RC Site', site_name):
        check_site_access(site_name)
    else:
        frappe.get_doc(
            {
                'doctype': 'RC Site',
                'site': site_name,
            }
        ).insert()

    # update the last registered on and last registered by fields - to keep track of the last time the site was registered and by whom
    frappe.db.set_value(
        'RC Site',
        site_name,
        {
            'last_registered_on': now_datetime(),
            'last_registered_by': frappe.session.user,
        }
    )

    return get_push_settings()


def get_push_settings() -> dict:
    """The browser push settings that every registered site uses."""
    fcm_settings = frappe.get_doc('RC FCM Settings')

    return {
        'config': fcm_settings.firebase_client_configuration,
        'vapid_public_key': fcm_settings.vapid_public_key,
    }


@frappe.whitelist(methods=["POST"])
def send(messages: str, site_name: str):
    """
    API which is a wrapper around the _send function. It takes in the messages and enqueues a background job to send the messages to tokens via FCM.
    Before enqueuing the job, it checks if the user has the necessary permissions to send notifications.
    """

    frappe.only_for('Raven Cloud User')

    check_site_access(site_name)

    if isinstance(messages, str):
        messages = json.loads(messages)

    job_id = get_background_job_id(messages, site_name)

    # Enqueue the job of sending notifications
    frappe.enqueue(
        _send,
        messages=messages,
        site_url=site_name,
        queue='short',
        job_id=job_id,
        deduplicate=True
    )

    # TODO: Return the response from api itself.
    return


def _send(messages: Messages, site_url: str):
    """
    Send messages to tokens via FCM
        Each message is a dictionary with the following keys:
        - tokens: list[str] - list of device tokens to send the message to
        - notification: dict
            - title: str
            - body: str
        - data: dict - this is for custom data or background messages
        - tag(optional): str - tag to group messages together
        - image(optional): str - image to display in the notification
        - click_action(optional): str - action to perform when the user clicks the notification - web only
    """
    app = get_app()

    # TODO: Check if each message has less than 500 tokens. Else split into multiple messages

    fcm_messages = []
    all_tokens = []

    try:
        for message in messages:
            # remove duplicate tokens to avoid sending duplicate notifications
            message_tokens = list(dict.fromkeys(message.get("tokens", [])))

            if not message_tokens:
                continue

            data = None
            webpush = None
            apns = None

            notif = message.get('notification') or {}
            title = notif.get('title', '')
            body = notif.get('body', '')
            image = message.get('image')
            tag = message.get('tag')
            click_action = message.get('click_action')

            # Consolidate presentation fields into `data` so Web clients receive a data-only message.
            # Web path: top-level `notification` + `data` makes FCM auto-display AND fire
            # `onBackgroundMessage`, which causes duplicate notifications. Data-only stops the
            # auto-display and lets the Raven SW render exactly once from `payload.data`.
            merged_data = {
                **(message.get('data') or {}),
                'title': title,
                'body': body,
            }
            if image:
                merged_data['image'] = image
            if click_action:
                merged_data['click_action'] = click_action
            if tag:
                merged_data['tag'] = tag

            # FCM Data payload is Map<String, String> - sanitize_fcm_data coerces all values to strings.
            data = sanitize_fcm_data(merged_data) if merged_data else None
            # Apple refuses a push that is too large, so a long text is cut to fit.
            body, data = fit_push_limit(title, body, data)

            if notif:
                # WebpushNotification carries title/body on the wire so FCM sends the push to Safari
                # via APNs with `apns-push-type: alert` (required for Safari Web Push / iOS PWA to
                # display anything - background/silent pushes are dropped by Apple). Chrome/Firefox
                # also accept it and our SW still owns rendering via `onBackgroundMessage` (the FCM
                # JS SDK suppresses auto-display when a background handler is registered), so there
                # is no duplicate notification.
                webpush_fcm_options = None
                if click_action and click_action.startswith('https://'):
                    # `fcm_options.link` is a fallback click target for non-Chrome browsers where the SW
                    # defers to default FCM click handling.
                    webpush_fcm_options = messaging.WebpushFCMOptions(link=click_action)

                webpush = messaging.WebpushConfig(
                    notification=messaging.WebpushNotification(
                        title=title,
                        body=body,
                        icon=image or None,
                        tag=tag or (message.get('data') or {}).get('channel_id'),
                    ),
                    fcm_options=webpush_fcm_options,
                    # `Urgency=high` tells the push service to deliver immediately instead of
                    # batching (needed for chat-style real-time pushes).
                    headers={'Urgency': 'high'},
                )


                # - apns-priority=10: required by APNS for alerts that play sound / wake the screen.
                # - fcm_options.image: rich media attachment when an image URL is provided.
                apns = messaging.APNSConfig(
                    headers={'apns-priority': '10'},
                    fcm_options=messaging.APNSFCMOptions(image=image) if image else None,
                    payload=messaging.APNSPayload(
                        aps=messaging.Aps(
                            # content_available=True,
                            alert=messaging.ApsAlert(title=title, body=body),
                            sound='default',
                            # The app's notification service extension runs only on a mutable alert:
                            # it adds the sender's avatar and the site. thread_id groups a conversation.
                            mutable_content=True,
                            thread_id=tag,
                        ),
                    ),
                )

            # temp? don't send image to android for now
            # - priority='high' (both levels): wakes device out of Doze for prompt delivery. A push
            #   with no notification is drawn by the app itself, and needs waking just as much.
            # - tag: collapses notifications with the same tag (e.g. same channel) into one.
            android = messaging.AndroidConfig(
                priority='high',
                notification=messaging.AndroidNotification(
                    title=title,
                    body=body,
                    tag=tag,
                    # image=message.get('image', None),
                    priority='high',
                    sound='default',
                ) if notif else None,
            )

            for token in message_tokens:
                fcm_message = messaging.Message(
                    token=token,
                    # notification=None is the key change: no top-level notification => FCM does not
                    # auto-display on Web, killing the duplicate. Android/iOS fall through to their
                    # platform-specific configs above.
                    notification=None,
                    data=data,
                    webpush=webpush,
                    android=android,
                    apns=apns,
                )
                fcm_messages.append(fcm_message)
                all_tokens.append(token)

    except Exception as e:
        record_error(e, "build", len(messages), len(all_tokens), site_url)
        return

    deliver(app, fcm_messages, all_tokens, len(messages), site_url)


def deliver(app, fcm_messages: list, tokens: list[str], number_of_messages: int, site_url: str) -> None:
    """Sign in to Google, send the batch and record its result. A failure is logged with its step."""
    if not fcm_messages:
        return

    stage = "sign_in"
    try:
        sign_in(app)
        stage = "send"
        response = messaging.send_each(fcm_messages, app=app)
        stage = "record"
        record_result(response, tokens, number_of_messages, site_url)
    except Exception as e:
        record_error(e, stage, number_of_messages, len(tokens), site_url)


def record_error(error: Exception, stage: str, number_of_messages: int, number_of_tokens: int, site_url: str) -> None:
    """Log a send that failed as a whole: the step that failed and what Google answered.

    The steps are "build", "sign_in", "send" and "record". At "record" Firebase had taken the
    messages, and only their log was not written. The messages and the tokens are counted, not
    kept, and the traceback is the plain one, without the values of variables. What the log says
    of an error that is not Google's is that error's own text."""
    frappe.get_doc(
        {
            "doctype": "RC Push Notification Error Log",
            "user": frappe.session.user,
            "site": site_url,
            "error_traceback": frappe.get_traceback(),
            "error_response": json.dumps(
                {
                    "stage": stage,
                    **describe_error(error),
                    "messages": number_of_messages,
                    "tokens": number_of_tokens,
                }
            ),
        }
    ).insert()


def record_result(batch_response, tokens: list[str], number_of_messages: int, site_url: str) -> None:
    """Mark the tokens that Firebase calls dead as invalid, and log the counts of the send.
    Firebase answers in the order of the tokens. The log keeps why sends failed, not their content."""
    failures = [
        (token, response.exception)
        for token, response in zip(tokens, batch_response.responses)
        if not response.success
    ]

    reasons = Counter(get_failure_reason(error) for token, error in failures)

    # One lookup for the whole send. A dead token is listed once per site.
    dead = {token: get_failure_reason(error) for token, error in failures if is_dead_token(error)}
    if dead:
        listed = frappe.get_all(
            "RC Invalid Tokens",
            filters={"site": site_url, "invalid_token": ("in", list(dead))},
            pluck="invalid_token",
        )
        for token, reason in dead.items():
            if token not in listed:
                frappe.get_doc(
                    {"doctype": "RC Invalid Tokens", "site": site_url, "invalid_token": token, "reason": reason}
                ).insert()

    frappe.get_doc(
        {
            "doctype": "RC Push Notification Log",
            "user": frappe.session.user,
            "site": site_url,
            "number_of_messages": number_of_messages,
            "number_of_tokens": len(tokens),
            "success_tokens": len(tokens) - len(failures),
            "failed_tokens": len(failures),
            "failure_reasons": json.dumps(reasons, sort_keys=True) if reasons else None,
        }
    ).insert()


@frappe.whitelist(methods=["POST"])
def send_to_users(messages: str, site_name: str):
    """
    Send messages to users via FCM.
    Users is a list of user ids (Raven User ids)
    """
    frappe.only_for('Raven Cloud User')

    check_site_access(site_name)

    if isinstance(messages, str):
        messages = json.loads(messages)

    job_id = get_background_job_id(messages, site_name)

    # enqueue the job of sending notifications
    frappe.enqueue(
        _send_to_users,
        messages=messages,
        site_url=site_name,
        queue='short',
        job_id=job_id,
        deduplicate=True
    )

    # TODO: Return the response from api itself.
    return


def _send_to_users(messages: Messages, site_url: str):
    """
    Send messages to users via FCM

    - Messages is a list of messages to send to the users
    Each message is a dictionary with the following keys:
        - users: list(str)
        - notification: dict
            - title: str
            - body: str
        - data: dict - this is for custom data or background messages
        - tag(optional): str - tag to group messages together
        - image(optional): str - image to display in the notification
        - click_action(optional): str - action to perform when the user clicks the notification - web only
    """
    app = get_app()

    fcm_messages = []
    # Track ALL tokens for response processing
    all_tokens = []
    try:
        for message in messages:
            # get tokens for this message only
            message_tokens = []
            for user in message.get("users", []):
                message_tokens.extend(get_push_tokens_for_user(user, site_url))

            # remove duplicate tokens to avoid sending duplicate notifications - not using set() because it doesn't preserve order
            message_tokens = list(dict.fromkeys(message_tokens))

            if not message_tokens:
                continue

            # add this message's tokens to the global list - to keep track of the count of tokens
            all_tokens.extend(message_tokens)

            data = None
            webpush = None
            apns = None

            notif = message.get("notification") or {}
            title = notif.get("title", "")
            body = notif.get("body", "")
            image = message.get("image")
            tag = message.get("tag")
            click_action = message.get("click_action")

            # Consolidate presentation fields into `data` so Web clients receive a data-only message.
            # Web path: top-level `notification` + `data` makes FCM auto-display AND fire
            # `onBackgroundMessage`, which causes duplicate notifications. Data-only stops the auto-display and lets the Raven SW render exactly once from `payload.data`.
            merged_data = {
                **(message.get("data") or {}),
                "title": title,
                "body": body,
            }
            if image:
                merged_data["image"] = image
            if click_action:
                merged_data["click_action"] = click_action
            if tag:
                merged_data["tag"] = tag

            # sanitize_fcm_data coerces every value to a string because the FCM Data payload only accepts
            # string-typed values (None/bools/numbers would be rejected by the Admin SDK at send time).
            data = sanitize_fcm_data(merged_data) if merged_data else None
            # Apple refuses a push that is too large, so a long text is cut to fit.
            body, data = fit_push_limit(title, body, data)

            if notif:
                # WebpushNotification carries title/body on the wire so FCM sends the push to Safari
                # via APNs with `apns-push-type: alert` (required for Safari Web Push / iOS PWA to
                # display anything - background/silent pushes are dropped by Apple). Chrome/Firefox
                # also accept it and our SW still owns rendering via `onBackgroundMessage` (the FCM
                # JS SDK suppresses auto-display when a background handler is registered), so there
                # is no duplicate notification.
                webpush_fcm_options = None
                if click_action and click_action.startswith("https://"):
                    # `fcm_options.link` is a fallback click target for non-Chrome browsers where the SW
                    # defers to default FCM click handling.
                    webpush_fcm_options = messaging.WebpushFCMOptions(link=click_action)

                webpush = messaging.WebpushConfig(
                    notification=messaging.WebpushNotification(
                        title=title,
                        body=body,
                        icon=image or None,
                    ),
                    fcm_options=webpush_fcm_options,
                    # `Urgency=high` tells the push service to deliver immediately instead of
                    # batching (needed for chat-style real-time pushes).
                    headers={"Urgency": "high"},
                )

                # - aps.alert {title, body}: the user-visible content shown by iOS.
                # - sound="default": plays the default alert sound.
                # - apns-priority=10: immediate delivery for alert-type pushes; required by APNS for anything that wakes the screen / plays sound.
                # - fcm_options.image: lets APNS attach a rich image to the alert when provided.
                apns = messaging.APNSConfig(
                    headers={"apns-priority": "10"},
                    payload=messaging.APNSPayload(
                        aps=messaging.Aps(
                            alert=messaging.ApsAlert(title=title, body=body),
                            sound="default",
                            # content_available=True,
                            # The app's notification service extension runs only on a mutable alert:
                            # it adds the sender's avatar and the site. thread_id groups a conversation.
                            mutable_content=True,
                            thread_id=tag,
                        ),
                    ),
                    fcm_options=messaging.APNSFCMOptions(image=image) if image else None,
                )

            # - priority='high' (both levels): wakes device out of Doze for prompt delivery. A push
            #   with no notification is drawn by the app itself, and needs waking just as much.
            android = messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    title=title,
                    body=body,
                    priority="high",
                    sound="default",
                ) if notif else None,
            )

            # create FCM messages for THIS message's tokens only
            for token in message_tokens:
                fcm_message = messaging.Message(
                    token=token,
                    # `notification=None` is the critical change: without a top-level notification payload, FCM will NOT auto-display on Web, eliminating the duplicate. Android and iOS still render via their platform-specific configs above.
                    notification=None,
                    data=data,
                    webpush=webpush,
                    android=android,
                    apns=apns,
                )
                fcm_messages.append(fcm_message)

    except Exception as e:
        record_error(e, "build", len(messages), len(all_tokens), site_url)
        return

    deliver(app, fcm_messages, all_tokens, len(messages), site_url)

@frappe.whitelist(methods=["POST"])
def generate_api_keys():
    """
    Generate api key and api secret for the session user, stores it in User doctype and returns the api key and api secret
    """
    from raven_cloud.api.frappe_cloud import is_frappe_cloud_user

    frappe.only_for(["Raven Cloud User", "System Manager"])
    if is_frappe_cloud_user(frappe.session.user):
        frappe.throw(_("Frappe Cloud manages the keys of this account."), frappe.PermissionError)

    # storing api key and secret in a separate variable(to return) as upon saving the secret it will be a password field.
    user = frappe.get_doc("User", frappe.session.user)
    api_secret = frappe.generate_hash(length=15)
    api_key = None
    if not user.api_key:
        api_key = frappe.generate_hash(length=15)
        user.api_key = api_key
    user.api_secret = api_secret
    user.save(ignore_permissions=True)

    return {
        "api_key": api_key if api_key else user.api_key,
        "api_secret": api_secret,
    }


def check_site_access(site_name: str, allow_team_key: bool = True) -> None:
    """
    Only the account that registered a site may use it. A System Manager may use any site.
    Until a Frappe Cloud site gets its own keys, its team's shared key also works, unless the
    caller refuses it.
    """
    site = frappe.db.get_value(
        "RC Site", site_name, ["owner", "frappe_cloud_team", "last_registered_by"], as_dict=True
    )
    if not site:
        frappe.throw(_("Site not registered on Raven Cloud, please ask your System Manager to register the site."))

    user = frappe.session.user
    if site.owner == user or "System Manager" in frappe.get_roles():
        return

    if is_waiting_for_site_key(site, user):
        if allow_team_key:
            return
        # Raven gets the site's own keys when its keys are refused.
        frappe.throw(_("Get the keys of site {0} again.").format(site_name), frappe.AuthenticationError)

    frappe.throw(_("Site {0} is registered by another account.").format(site_name), frappe.PermissionError)

def get_site_user(site_name: str, user_id: str):
    """
    Get the site user for the given site and user id.
    """
    return frappe.db.exists("RC Site User", {"site": site_name, "user_id": user_id})

@frappe.whitelist(methods=["POST"])
def create_user_token(site_name: str, user_id: str, token: str):
    """
        This api would be used as a sync api between raven cloud and the raven client app.

    """
    # check if the site exists
    check_site_access(site_name)

    site_user = get_site_user(site_name, user_id)

    # check if the site user already exists, if not then create a new site user
    if not site_user:

        site_user = frappe.get_doc({
            "doctype": "RC Site User",
            "site": site_name,
            "user_id": user_id,
        })
        site_user.insert()

        # store the token in the RC Site User doctype
        frappe.get_doc({
            "doctype": "RC Site User Token",
            "user": site_user.name,
            "fcm_token": token,
        }).insert()

    else:
        # deduping - add a check to see if the token already exists
        if frappe.db.exists("RC Site User Token", {"user": site_user, "fcm_token": token}):
            return {
                "status": "success",
            }

        # store the token in the RC Site User doctype
        frappe.get_doc({
            "doctype": "RC Site User Token",
            "user": site_user,
            "fcm_token": token,
        }).insert()

    return {
        "status": "success",
    }

@frappe.whitelist(methods=["POST"])
def import_user_tokens(site_name: str, tokens: str):
    """
    Sync user tokens for the given site.
    tokens is a list of dictionaries with the following keys:
        - user: str
        - fcm_token: str
    This API syncs tokens on a per-user basis.
    For each user present in the incoming tokens:
    - Deletes tokens on RC that are not in the incoming set
    - Adds tokens that are not yet on RC
    Tokens for users NOT in the incoming payload are left untouched,
    making this safe to call with partial/chunked token lists.
    """
    check_site_access(site_name)

    # A sync that fails is undone to here, so that only its failure is saved.
    frappe.db.savepoint("token_sync")
    try:
        if isinstance(tokens, str):
            tokens = json.loads(tokens)

        # if no tokens are present, return
        if not tokens:
            frappe.db.set_value(
                "RC Site",
                site_name,
                {
                    "last_synced_on": now_datetime(),
                    "last_synced_status": "Success",
                    "last_sync_error": None,
                },
                update_modified=False,
            )
            return {
                "status": "success",
            }

        # building an incoming set for faster lookup
        incoming_users = list({token.get("user") for token in tokens})
        incoming_tokens = {(token.get("user"), token.get("fcm_token")) for token in tokens}

        rc_site_user = frappe.qb.DocType("RC Site User")
        rc_site_user_token = frappe.qb.DocType("RC Site User Token")

        # fetching all the existing tokens on RC for this site
        existing_tokens_query = (
            frappe.qb.from_(rc_site_user_token)
            .inner_join(rc_site_user)
            .on(rc_site_user_token.user == rc_site_user.name)
            .select(
                rc_site_user_token.fcm_token, rc_site_user_token.name, rc_site_user_token.user, rc_site_user.user_id
            )
            .where(rc_site_user.site == site_name)
            .where(rc_site_user.user_id.isin(incoming_users))
        )

        existing_tokens = existing_tokens_query.run(as_dict=True)

        existing_tokens_map = {(row.get("user_id"), row.get("fcm_token")) for row in existing_tokens}

        # deleting tokens on server that are not in incoming tokens
        tokens_to_delete = [
            row["name"] for row in existing_tokens
            if (row["user_id"], row["fcm_token"]) not in incoming_tokens
        ]

        # deleting the tokens on RC that are not present in the incoming tokens
        for token_name in tokens_to_delete:
            frappe.delete_doc("RC Site User Token", token_name)

        # adding tokens that don't exist on server
        tokens_to_add = [
            token for token in tokens
            if (token.get("user"), token.get("fcm_token")) not in existing_tokens_map
        ]


        user_map = {}
        # The tokens each site user has once the deletions above are done.
        deleted = set(tokens_to_delete)
        on_server = {(row["user"], row["fcm_token"]) for row in existing_tokens if row["name"] not in deleted}

        for token in tokens_to_add:
            user_id = token.get("user")
            fcm_token = token.get("fcm_token")

            if user_id not in user_map:
                user = get_site_user(site_name, user_id)
                if not user:
                    user = frappe.get_doc({
                        "doctype": "RC Site User",
                        "site": site_name,
                        "user_id": user_id,
                    }).insert().name

                user_map[user_id] = user

            # A site can send a token twice for a user, or under two spellings of the user's ID that
            # the database takes for one user.
            if (user_map[user_id], fcm_token) in on_server:
                continue
            on_server.add((user_map[user_id], fcm_token))

            frappe.get_doc({
                "doctype": "RC Site User Token",
                "user": user_map[user_id],
                "fcm_token": fcm_token,
            }).insert()

        frappe.db.set_value(
            "RC Site",
            site_name,
            {
                "last_synced_on": now_datetime(),
                "last_synced_status": "Success",
                "last_sync_error": None,
                "last_synced_by": frappe.session.user,
            },
            update_modified=False,
        )
    except Exception as e:
        # After a deadlock the database has undone the whole sync already, and the savepoint with it.
        # Not frappe.db.is_deadlocked: older Frappe does not know its own error by that check.
        if not isinstance(e, frappe.QueryDeadlockError):
            frappe.db.rollback(save_point="token_sync")
        frappe.db.set_value(
            "RC Site",
            site_name,
            {
                "last_synced_status": "Failed",
                "last_sync_error": str(e),
                "last_synced_by": frappe.session.user,
            },
            update_modified=False,
        )
        frappe.log_error(title=f"Error syncing user tokens for {site_name}", message=frappe.get_traceback())
        # Answered, not raised: Frappe rolls back a request that ends in an error, and the failure
        # recorded above would go with it. Raven 2.8.10 and later log the message of an answer that
        # is not a success. Older ones do not read the answer: for them the failure is recorded here only.
        return {
            "status": "failed",
            "message": _("Error syncing user tokens for {0} - {1}").format(site_name, str(e)),
        }

    return {
        "status": "success",
    }

@frappe.whitelist(methods=["POST"])
def delete_user_token(site_name: str, user_id: str, token: str):
    """
    Delete a user token for the given site and user.
    """
    check_site_access(site_name)

    site_user = get_site_user(site_name, user_id)

    id = frappe.db.exists("RC Site User Token", {"user": site_user, "fcm_token": token})

    if not id:
        return

    doc = frappe.get_doc("RC Site User Token", id)
    doc.delete()


@frappe.whitelist(methods=["POST"])
def create_site_channel(channel_id: str, site_name: str):
    """
    API for channel/topic creation.
    This would ideally be called when the user creates a new channel/topic in the raven client app.
    """

    check_site_access(site_name)

    try:

        # create a new channel if it doesn't exist
        if not frappe.db.exists("RC Site Channel", {"site": site_name, "channel_id": channel_id}):
            frappe.get_doc({
                "doctype": "RC Site Channel",
                "site": site_name,
                "channel_id": channel_id,
            }).insert()

    except Exception as e:
        frappe.log_error(title=f"Error creating site channel for {channel_id} of {site_name}", message=frappe.get_traceback())
        frappe.throw(_(f"Error creating site channel for {channel_id} of {site_name} - {str(e)}"))

    return {
        "status": "success",
    }

# @frappe.whitelist(methods=["POST"])
def subscribe_to_site_channel(channel_id: str, user_id: str, site_name: str):
    """
    API for channel/topic based subscription.

    Create a RC Site Channel if site channel does not exist.
    Create a RC Site User if site user does not exist.
    Create a RC Site Channel subscription if the user is not subscribed to the channel.
    """

    site = frappe.db.exists("RC Site", site_name)

    if not site:
        frappe.throw(_("Site not registered on Raven Cloud, please ask your System Manager to register the site."))

    try:
        channel = frappe.db.exists("RC Site Channel", {"site": site, "channel_id": channel_id})

        if not channel:
            channel = frappe.get_doc({
                "doctype": "RC Site Channel",
                "site": site,
                "channel_id": channel_id,
            }).insert()

        # check if the user exists
        user = frappe.db.exists("RC Site User", {"site": site, "user_id": user_id})

        if not user:
            user = frappe.get_doc({
                "doctype": "RC Site User",
                "site": site,
                "user_id": user_id,
            }).insert()

        # check if the user is subscribed to the channel
        if not frappe.db.exists("RC Site Channel Subscription", {"user": user, "channel": channel}):
            frappe.get_doc({
                "doctype": "RC Site Channel Subscription",
                "user": user,
                "channel": channel,
            }).insert()

    except Exception as e:
        frappe.log_error(title=f"Error subscribing to site channel for {user_id} of {site_name}", message=frappe.get_traceback())
        frappe.throw(_(f"Error subscribing to site channel for {user_id} of {site_name} - {str(e)}"))

    return {
        "status": "success",
    }

# @frappe.whitelist(methods=["POST"])
def unsubscribe_from_site_channel(channel_id: str, user_id: str, site_name: str):
    """
    API for channel/topic based unsubscription.

    Delete a RC Site Channel subscription if the user is subscribed to the channel.
    """

    site = frappe.db.exists("RC Site", site_name)

    if not site:
        frappe.throw(_("Site not registered on Raven Cloud, please ask your System Manager to register the site."))

    # channel subscription only exists if the channel and user exists, so we don't need to check for the existence of the channel and user
    channel = frappe.db.get_value("RC Site Channel", {"site": site, "channel_id": channel_id}, ["name"])
    user = frappe.db.get_value("RC Site User", {"site": site, "user_id": user_id}, ["name"])

    frappe.db.delete("RC Site Channel Subscription", {"user": user, "channel": channel})

    return {
        "status": "success",
    }

# @frappe.whitelist(methods=["POST"])
def bulk_create_site_user_and_token(site_name: str, users: list[dict]):
    """
    Bulk create site user and token for the given site and users.

    users is a list of dictionaries with the following keys:
        - user_id: str
        - token: str
    """

    error_messages = []

    for user in users:
        try:
            create_site_user_and_token(site_name, user.get("user_id"), user.get("token"))
        except Exception as e:
            error_message = f"Error creating site user and token for {user.get('user_id')} of {site_name}"
            error_messages.append(f"{error_message} - {str(e)}")
            frappe.log_error(title=error_message, message=frappe.get_traceback())

    if error_messages:
        frappe.throw(_(f"Failed to create some site users and tokens: {'; '.join(error_messages)}"))

    return {
        "status": "success",
    }

@frappe.whitelist(methods=["POST"])
def sync_invalid_tokens(site_name: str, batch_size: int = 10):
    """
    Sync Invalid Tokens is called by the client site(raven client) by sending in site name and batch size.
    We then fetch the invalid tokens from the RC Invalid tokens and send it to the client site.
    Meanwhile we delete the invalid tokens from the RC Invalid tokens.

    The client site will then delete the invalid tokens from the local database and send the token ids to the server.
    We then delete the invalid tokens from the RC Invalid tokens.
    This is done in batches. We send has_more flag to client site to let them know that there are more invalid tokens to be deleted.
    Until has_more is True, the client site will keep calling this API.

    This is a way to ensure that the invalid tokens are deleted from the RC Invalid tokens and the client site.

    """
    frappe.only_for("Raven Cloud User")
    # Raven calls this once a day, and a refused call costs no notification, so this is where a
    # Frappe Cloud site that still uses its team's key is sent to get its own keys.
    check_site_access(site_name, allow_team_key=False)

    # Get count first to determine has_more
    total_count = frappe.db.count("RC Invalid Tokens", filters={"site": site_name})

    # If there are no invalid tokens, we return an empty list with has_more as False.
    if not total_count:
        return {
            "invalid_tokens": [],
            "has_more": False,
            "processed_count": 0,
            "total_remaining": 0
        }

    # Fetch the batch of invalid tokens
    invalid_tokens = frappe.db.get_list(
        "RC Invalid Tokens",
        filters={"site": site_name},
        fields=["invalid_token", "name"],
        order_by="creation asc",
        start=0,
        page_length=batch_size,
    )

    if not invalid_tokens:
        return {
            "invalid_tokens": [],
            "has_more": False,
            "processed_count": 0,
            "total_remaining": 0
        }

    token_ids = [token.get("name") for token in invalid_tokens]

    try:
        # Delete the invalid tokens from the RC Invalid tokens
        frappe.db.delete("RC Invalid Tokens", {"name": ("in", token_ids)})

        # Calculate the remaining count and has_more flag
        remaining_count = total_count - len(invalid_tokens)
        has_more = remaining_count > 0

        return {
            "invalid_tokens": invalid_tokens,
            "has_more": has_more,
            "processed_count": len(invalid_tokens),
            "total_remaining": remaining_count
        }

    except Exception as e:
        frappe.log_error(
            title=f"Error in sync_invalid_tokens for {site_name}",
            message=frappe.get_traceback()
        )
        frappe.throw(_(f"Failed to sync invalid tokens: {str(e)}"))

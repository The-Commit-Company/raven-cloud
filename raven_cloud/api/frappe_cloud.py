import re
from functools import lru_cache

import frappe
import jwt
from frappe import _
from frappe.defaults import clear_default
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, now_datetime
from frappe.utils.password import remove_encrypted_password

from raven_cloud.api.notification import get_push_settings
from raven_cloud.raven_cloud.doctype.rc_frappe_cloud_account.rc_frappe_cloud_account import account_key

USER_ROLE = "Raven Cloud User"
ACCOUNT = "RC Frappe Cloud Account"
# New accounts get an address on this domain. Raven Cloud sends them no mail.
SERVICE_EMAIL_DOMAIN = "push.ravenchat.ai"
# The old exchange made accounts whose ID is an email on this domain.
OLD_DOMAIN = "frappe-cloud.invalid"
TEAM_KEYS_EXPIRE_ON = "frappe_cloud_team_keys_expire_on"


class ConcurrentExchange(Exception):
    """Another exchange for the team changed the rows this one read, after it began."""


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=30, seconds=60)
def exchange_frappe_cloud_token(token: str, site_name: str) -> dict:
    """Register a Frappe Cloud site for its team. Return the site's own API keys and the push
    settings. Each site gets its own keys, so one site cannot use another site of the team."""
    claims = verify_frappe_cloud_token(token)
    hosts = claims.get("hosts")
    if not isinstance(hosts, list) or site_name not in hosts:
        frappe.throw(_("Frappe Cloud does not list {0} for this team.").format(site_name), frappe.PermissionError)

    try:
        return register_site(claims, site_name)
    except (
        frappe.UniqueValidationError,
        frappe.DuplicateEntryError,
        frappe.QueryDeadlockError,
        frappe.TimestampMismatchError,
        ConcurrentExchange,
    ):
        # Another exchange for the team made or changed the same account, site or keys.
        # This transaction still reads rows as they were when it began, so the exchange starts again
        # in a new one, which finds them. From MariaDB 11.6, a clash raises QueryDeadlockError.
        frappe.db.rollback()
        return register_site(claims, site_name)


def register_site(claims: dict, site_name: str) -> dict:
    team = claims["sub"]
    team_name = claims.get("team_name") or team
    team_user = get_team_user(team, team_name)
    if not frappe.db.get_value("User", team_user, "enabled"):
        frappe.throw(_("Raven Cloud has disabled this team."), frappe.AuthenticationError)

    site_user = get_site_user(team, team_name, site_name)
    if not frappe.db.get_value("User", site_user, "enabled"):
        frappe.throw(_("Raven Cloud has disabled this site."), frappe.AuthenticationError)

    claim_site(site_name, site_user, team_user)
    revoke_team_key_when_unused(team_user)
    return {**get_api_keys(site_user), **get_push_settings()}


def is_frappe_cloud_user(user: str) -> bool:
    """Frappe Cloud token exchange owns the keys of these users."""
    return bool(frappe.db.exists(ACCOUNT, {"user": user}))


def verify_frappe_cloud_token(token: str) -> dict:
    issuer = frappe.conf.get("frappe_cloud_issuer")
    if not issuer:
        frappe.throw(_("Frappe Cloud sign-in is not configured."), frappe.AuthenticationError)

    try:
        signing_key = get_jwks_client(issuer).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["EdDSA"],
            audience=frappe.utils.get_url(),
            issuer=issuer,
            options={"require": ["exp", "sub", "scope"]},
        )
    except jwt.PyJWTError as error:
        frappe.throw(_("Invalid Frappe Cloud token: {0}").format(error), frappe.AuthenticationError)

    if claims["scope"] != "team-identity":
        frappe.throw(_("Not a Frappe Cloud identity token."), frappe.AuthenticationError)

    return claims


@lru_cache
def get_jwks_client(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer.rstrip('/')}/api/method/central.api.jwks.get_jwks", timeout=10)


def get_team_user(team: str, team_name: str) -> str:
    """The team's switch: disable it to refuse keys to every site of the team. The exchange gives
    it no keys; a team key the old exchange gave it is revoked once the team's sites have their own."""
    account = frappe.db.get_value(ACCOUNT, {"key": account_key(team, None)}, ["user", "team_is_slug"], as_dict=True)
    if account and not account.team_is_slug:
        return account.user
    # A team whose ID is its own slug finds its old account by key, but the account still has to
    # be marked as holding the ID.
    replace_slug(team)
    return get_or_create_account(team, None, team, team_name)


def get_site_user(team: str, team_name: str, site_name: str) -> str:
    """The user that owns one site of the team and holds that site's keys."""
    return get_or_create_account(team, site_name, site_name, team_name)


def find_account_user(team: str, site: str | None) -> str | None:
    return frappe.db.get_value(ACCOUNT, {"key": account_key(team, site)}, "user")


def replace_slug(team: str) -> None:
    """Accounts the old exchange made know their team only by its slug. The team's first exchange
    since then writes the team's ID in its place, on the team's account and on its sites'."""
    for name in frappe.get_all(ACCOUNT, filters={"team": slug(team), "team_is_slug": 1}, pluck="name"):
        account = frappe.get_doc(ACCOUNT, name)
        account.team = team
        account.team_is_slug = 0
        account.save(ignore_permissions=True)


def get_or_create_account(team: str, site: str | None, email_label: str, first_name: str) -> str:
    """The user of the team's account, or of its site's. A new one is created when there is none.
    Only the record makes a user an account: its ID and its address count for nothing."""
    if user := find_account_user(team, site):
        return user

    user = create_service_user(make_service_email(email_label), first_name)
    frappe.get_doc({"doctype": ACCOUNT, "user": user, "team": team, "site": site}).insert(ignore_permissions=True)
    return user


def create_service_user(email: str, first_name: str) -> str:
    """The user of a new account. It has no password and gets no mail; a site's account holds the
    site's API keys."""
    # The caller is a guest that the signed token identifies, so no session user can insert.
    user = frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "send_welcome_email": 0,
            "roles": [{"role": USER_ROLE}],
        }
    ).insert(ignore_permissions=True)
    frappe.get_doc({"doctype": "Email Unsubscribe", "email": email, "global_unsubscribe": 1}).insert(
        ignore_permissions=True
    )
    return user.name


def make_service_email(label: str) -> str:
    """For example acme.frappe.cloud.3f9a1c07be@push.ravenchat.ai. The random part means nobody
    can sign up with the address first."""
    label = re.sub(r"[^a-z0-9.-]+", "-", label.lower())
    label = re.sub(r"\.{2,}", ".", label)[:40].strip(".-")
    suffix = frappe.generate_hash(length=10)
    return f"{label}.{suffix}@{SERVICE_EMAIL_DOMAIN}" if label else f"{suffix}@{SERVICE_EMAIL_DOMAIN}"


def slug(team: str) -> str:
    """The old exchange's form of the team's ID. It is what the records of its accounts hold."""
    return re.sub(r"[^a-z0-9]+", "-", team.lower()).strip("-")


def get_api_keys(user: str) -> dict:
    """The user's keys, created once. The row lock stops two exchanges of the site from creating
    different keys."""
    doc = frappe.get_doc("User", user, for_update=True)
    if not doc.api_key:
        doc.api_key = frappe.generate_hash(length=15)
        doc.api_secret = frappe.generate_hash(length=15)
        # The caller is a guest that the signed token identifies, so no session user can save.
        doc.save(ignore_permissions=True)

    if api_secret := doc.get_password("api_secret", raise_exception=False):
        return {"api_key": doc.api_key, "api_secret": api_secret}

    # The locked read above sees keys another exchange made after this transaction began. A plain
    # read does not, and neither did the read of the secret.
    if not frappe.db.get_value("User", user, "api_key"):
        raise ConcurrentExchange
    # The keys were there when the transaction began, so the secret is. Raise why it cannot be read.
    return {"api_key": doc.api_key, "api_secret": doc.get_password("api_secret")}


def claim_site(site_name: str, owner: str, team_user: str) -> None:
    """Frappe Cloud vouches that the team serves the hostname, so the site's user takes over a site
    that another account registered, and that account's device tokens are removed."""
    current_owner = frappe.db.get_value("RC Site", site_name, "owner")
    if not current_owner:
        # The caller is a guest that the signed token identifies, so no session user can insert.
        frappe.get_doc({"doctype": "RC Site", "site": site_name}).insert(ignore_permissions=True)
    elif current_owner not in (owner, team_user):
        # The team's shared key registered the site before each site got its own user, so its
        # device tokens stay. Only another account's tokens are removed.
        if site_users := frappe.get_all("RC Site User", filters={"site": site_name}, pluck="name"):
            frappe.db.delete("RC Site User Token", {"user": ("in", site_users)})
            frappe.db.delete("RC Site User", {"site": site_name})

    # Insert records the guest as owner, so the site's user is set here.
    frappe.db.set_value(
        "RC Site",
        site_name,
        {
            "owner": owner,
            "frappe_cloud_team": team_user,
            "last_registered_on": now_datetime(),
            "last_registered_by": owner,
        },
    )


def revoke_team_key_when_unused(team_user: str) -> None:
    """The team's shared key works only for sites that have not yet exchanged for their own keys."""
    if not frappe.db.exists("RC Site", {"frappe_cloud_team": team_user, "last_registered_by": team_user}):
        revoke_team_key(team_user)


def revoke_team_key(team_user: str) -> None:
    if frappe.db.get_value("User", team_user, "api_key"):
        frappe.db.set_value("User", team_user, "api_key", None)
        remove_encrypted_password("User", team_user, "api_secret")


def revoke_expired_team_keys() -> None:
    """Revoke the team keys that are left when the grace period ends. A site that did not call
    Raven Cloud in that time gets its own keys at its next refused call."""
    expires_on = frappe.db.get_default(TEAM_KEYS_EXPIRE_ON)
    if not expires_on or get_datetime(expires_on) > now_datetime():
        return

    team_users = frappe.get_all(
        "User", filters={"name": ("like", f"%@{OLD_DOMAIN}"), "api_key": ("is", "set")}, pluck="name"
    )
    for team_user in team_users:
        revoke_team_key(team_user)
    clear_default(TEAM_KEYS_EXPIRE_ON)

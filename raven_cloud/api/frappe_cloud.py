import hashlib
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

USER_ROLE = "Raven Cloud User"
FRAPPE_CLOUD_DOMAIN = "frappe-cloud.invalid"
TEAM_KEYS_EXPIRE_ON = "frappe_cloud_team_keys_expire_on"


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=30, seconds=60)
def exchange_frappe_cloud_token(token: str, site_name: str) -> dict:
    """Register a Frappe Cloud site for its team. Return the site's own API keys and the push
    settings. Each site gets its own keys, so one site cannot use another site of the team."""
    claims = verify_frappe_cloud_token(token)
    if site_name not in claims.get("hosts", []):
        frappe.throw(_("Frappe Cloud does not list {0} for this team.").format(site_name), frappe.PermissionError)

    team_user = get_team_user(claims["sub"], claims.get("team_name") or claims["sub"])
    if not team_user.enabled:
        frappe.throw(_("Raven Cloud has disabled this team."), frappe.AuthenticationError)

    site_user = get_site_user(team_user, site_name)
    if not site_user.enabled:
        frappe.throw(_("Raven Cloud has disabled this site."), frappe.AuthenticationError)

    claim_site(site_name, site_user.name, team_user.name)
    revoke_team_key_when_unused(team_user.name)
    return {**get_api_keys(site_user.name), **get_push_settings()}


def is_frappe_cloud_user(user: str) -> bool:
    """Frappe Cloud token exchange owns the keys of these users."""
    # TODO(slice 2, task 2): drop the address rule once the exchange records every account.
    return bool(frappe.db.exists("RC Frappe Cloud Account", {"user": user})) or user.endswith(FRAPPE_CLOUD_DOMAIN)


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


def get_team_user(team: str, team_name: str):
    """The team's switch: disable it to refuse keys to every site of the team. It holds no keys.
    Its email is on the reserved .invalid domain, so it never receives mail."""
    slug = re.sub(r"[^a-z0-9]+", "-", team.lower()).strip("-")
    return get_or_create_user(f"{slug}@{FRAPPE_CLOUD_DOMAIN}", team_name)


def get_site_user(team_user, site_name: str):
    """The user that owns one site of the team and holds that site's keys."""
    return get_or_create_user(get_site_user_email(team_user.name, site_name), team_user.first_name)


def get_site_user_email(team_user: str, site_name: str) -> str:
    """For example acme.frappe.cloud@team-0042.frappe-cloud.invalid. The migration relies on it."""
    domain = f"{team_user.split('@')[0]}.{FRAPPE_CLOUD_DOMAIN}"
    local_part = site_name.lower()
    if len(local_part) + len(domain) + 1 > 140:
        # A user name holds at most 140 characters, so a long hostname is replaced by its hash.
        local_part = hashlib.sha256(local_part.encode()).hexdigest()[:32]
    return f"{local_part}@{domain}"


def get_or_create_user(email: str, first_name: str):
    if not frappe.db.exists("User", email):
        # The caller is a guest that the signed token identifies, so no session user can insert.
        # Two requests for a new user can arrive together, so the second insert is skipped.
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": first_name,
                "send_welcome_email": 0,
                "roles": [{"role": USER_ROLE}],
            }
        ).insert(ignore_permissions=True, ignore_if_duplicate=True)

    return frappe.get_doc("User", email)


def get_api_keys(user: str) -> dict:
    """The user's keys, created once. The row lock stops two sites from creating different keys."""
    doc = frappe.get_doc("User", user, for_update=True)
    if not doc.api_key:
        doc.api_key = frappe.generate_hash(length=15)
        doc.api_secret = frappe.generate_hash(length=15)
        # The caller is a guest that the signed token identifies, so no session user can save.
        doc.save(ignore_permissions=True)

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
        "User", filters={"name": ("like", f"%@{FRAPPE_CLOUD_DOMAIN}"), "api_key": ("is", "set")}, pluck="name"
    )
    for team_user in team_users:
        revoke_team_key(team_user)
    clear_default(TEAM_KEYS_EXPIRE_ON)

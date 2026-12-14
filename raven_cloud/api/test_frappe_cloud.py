import time
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from raven_cloud.api.frappe_cloud import (
    TEAM_KEYS_EXPIRE_ON,
    USER_ROLE,
    exchange_frappe_cloud_token,
    revoke_expired_team_keys,
)
from raven_cloud.api.notification import (
    check_site_access,
    create_user_token,
    generate_api_keys,
    sync_invalid_tokens,
)
from raven_cloud.patches.v1_0.give_each_frappe_cloud_site_its_own_user import execute as move_sites_to_site_users

ISSUER = "https://central.example.test"
TEAM_USER = "team-0042@frappe-cloud.invalid"
NEIGHBOUR = "chat.acme.example.test"


class TestExchangeFrappeCloudToken(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self.private_key = Ed25519PrivateKey.generate()
        jwks_client = SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key=self.private_key.public_key())
        )
        for patcher in (
            patch.dict(frappe.conf, {"frappe_cloud_issuer": ISSUER}),
            patch("raven_cloud.api.frappe_cloud.get_jwks_client", return_value=jwks_client),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.site = f"acme-{frappe.generate_hash(length=8)}.example.test"
        self.site_user = f"{self.site}@team-0042.frappe-cloud.invalid"
        frappe.set_user("Guest")

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.rollback()
        super().tearDown()

    def mint(self, **claims) -> str:
        payload = {
            "iss": ISSUER,
            "aud": frappe.utils.get_url(),
            "exp": int(time.time()) + 300,
            "sub": "TEAM-0042",
            "team_name": "Acme",
            "scope": "team-identity",
            "hosts": [self.site, NEIGHBOUR],
            **claims,
        }
        return jwt.encode(payload, self.private_key, algorithm="EdDSA")

    def exchange(self, site_name: str | None = None, **claims) -> dict:
        return exchange_frappe_cloud_token(self.mint(**claims), site_name or self.site)

    def test_each_site_of_a_team_gets_its_own_keys(self):
        first = self.exchange()
        second = self.exchange(NEIGHBOUR)

        self.assertNotEqual(first["api_key"], second["api_key"])
        self.assertIn("vapid_public_key", first)
        user = frappe.db.get_value("User", {"api_key": first["api_key"]}, ["name", "first_name"], as_dict=True)
        self.assertEqual(user.name, self.site_user)
        self.assertEqual(user.first_name, "Acme")
        self.assertIn(USER_ROLE, frappe.get_roles(user.name))

    def test_a_long_hostname_gets_its_own_keys(self):
        hostname = f"{'a' * 60}.{'b' * 60}.example.test"

        first = self.exchange(hostname, hosts=[hostname])

        self.assertEqual(first, self.exchange(hostname, hosts=[hostname]))
        self.assertLessEqual(len(frappe.db.get_value("RC Site", hostname, "owner")), 140)

    def test_a_site_gets_the_same_keys_again(self):
        self.assertEqual(self.exchange(), self.exchange())

    def test_the_site_user_owns_the_site_it_registers(self):
        self.exchange()

        site = frappe.db.get_value("RC Site", self.site, ["owner", "frappe_cloud_team"], as_dict=True)
        self.assertEqual(site.owner, self.site_user)
        self.assertEqual(site.frappe_cloud_team, TEAM_USER)

    def test_a_site_cannot_use_another_site_of_its_team(self):
        self.exchange()
        self.exchange(NEIGHBOUR)

        frappe.set_user(self.site_user)
        check_site_access(self.site)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(NEIGHBOUR)

    def test_a_frappe_cloud_site_cannot_replace_its_keys(self):
        self.exchange()

        frappe.set_user(self.site_user)
        with self.assertRaises(frappe.PermissionError):
            generate_api_keys()

    def test_a_hostname_the_token_does_not_list_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self.exchange("victim.example.test")
        self.assertFalse(frappe.db.exists("RC Site", "victim.example.test"))

    def test_the_team_takes_over_a_hostname_another_account_registered(self):
        frappe.set_user("Administrator")
        frappe.get_doc({"doctype": "RC Site", "site": self.site}).insert()
        site_user = frappe.get_doc({"doctype": "RC Site User", "site": self.site, "user_id": "a@example.test"}).insert()
        frappe.get_doc({"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": "squatter"}).insert()
        frappe.set_user("Guest")

        self.exchange()

        self.assertEqual(frappe.db.get_value("RC Site", self.site, "owner"), self.site_user)
        self.assertFalse(frappe.db.exists("RC Site User Token", {"fcm_token": "squatter"}))

    def test_another_account_cannot_use_the_teams_site(self):
        self.exchange()
        other = frappe.get_doc(
            {"doctype": "User", "email": "other@example.test", "first_name": "Other", "roles": [{"role": USER_ROLE}]}
        ).insert(ignore_permissions=True)

        frappe.set_user(other.name)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(self.site)
        frappe.set_user(self.site_user)
        check_site_access(self.site)

    def test_a_disabled_team_gets_no_keys(self):
        self.exchange()
        frappe.db.set_value("User", TEAM_USER, "enabled", 0)

        with self.assertRaises(frappe.AuthenticationError):
            self.exchange()

    def test_a_disabled_site_gets_no_keys(self):
        self.exchange()
        frappe.db.set_value("User", self.site_user, "enabled", 0)

        with self.assertRaises(frappe.AuthenticationError):
            self.exchange()
        self.exchange(NEIGHBOUR)

    def test_disabling_the_team_disables_its_sites_now_and_later(self):
        self.exchange()
        self.exchange(NEIGHBOUR)
        frappe.set_user("Administrator")

        frappe.get_doc("RC Site", self.site).disable_frappe_cloud_team()

        self.assertFalse(frappe.db.get_value("User", self.site_user, "enabled"))
        self.assertFalse(frappe.db.get_value("User", f"{NEIGHBOUR}@team-0042.frappe-cloud.invalid", "enabled"))
        frappe.set_user("Guest")
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange("new.acme.example.test", hosts=["new.acme.example.test"])

    def test_only_a_system_manager_can_disable_a_team(self):
        self.exchange()
        frappe.set_user(self.site_user)

        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc("RC Site", self.site).disable_frappe_cloud_team()

    def test_a_token_for_another_service_is_refused(self):
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange(aud="https://other.example.test")

    def test_a_token_from_another_issuer_is_refused(self):
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange(iss="https://evil.example.test")

    def test_a_login_token_is_refused(self):
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange(scope="site")

    def test_an_expired_token_is_refused(self):
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange(exp=int(time.time()) - 60)

    def test_a_token_signed_with_another_key_is_refused(self):
        forged = jwt.encode(
            jwt.decode(self.mint(), options={"verify_signature": False}),
            Ed25519PrivateKey.generate(),
            algorithm="EdDSA",
        )

        with self.assertRaises(frappe.AuthenticationError):
            exchange_frappe_cloud_token(forged, self.site)

    def test_the_migration_moves_the_site_and_keeps_the_team_key_working(self):
        team_key = self.make_team_owned_site()

        move_sites_to_site_users()

        site = frappe.db.get_value("RC Site", self.site, ["owner", "frappe_cloud_team"], as_dict=True)
        self.assertEqual(site.owner, self.site_user)
        self.assertEqual(site.frappe_cloud_team, TEAM_USER)
        self.assertEqual(frappe.db.get_value("User", TEAM_USER, "api_key"), team_key)
        self.assertTrue(frappe.db.get_default(TEAM_KEYS_EXPIRE_ON))

        frappe.set_user(TEAM_USER)
        check_site_access(self.site)
        create_user_token(self.site, "b@example.test", "new-device")
        self.assertEqual(frappe.get_list("RC Site User", pluck="name"), [])

    def test_the_daily_sync_sends_a_waiting_site_to_get_its_own_keys(self):
        self.make_team_owned_site()
        move_sites_to_site_users()

        frappe.set_user(TEAM_USER)
        with self.assertRaises(frappe.AuthenticationError):
            sync_invalid_tokens(self.site)

    def test_a_moved_site_keeps_its_device_tokens_when_it_gets_its_own_keys(self):
        team_key = self.make_team_owned_site()
        move_sites_to_site_users()

        frappe.set_user("Guest")
        site_key = self.exchange()

        self.assertNotEqual(site_key["api_key"], team_key)
        self.assertTrue(frappe.db.exists("RC Site User Token", {"fcm_token": f"device-{self.site}"}))
        frappe.set_user(TEAM_USER)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(self.site)

    def test_a_site_the_team_key_registered_keeps_its_tokens_before_the_migration(self):
        self.make_team_owned_site()

        frappe.set_user("Guest")
        self.exchange()

        self.assertTrue(frappe.db.exists("RC Site User Token", {"fcm_token": f"device-{self.site}"}))

    def test_the_team_key_is_revoked_when_its_last_site_gets_its_own_keys(self):
        self.make_team_owned_site()
        self.make_team_owned_site(NEIGHBOUR)
        move_sites_to_site_users()

        frappe.set_user("Guest")
        self.exchange()
        self.assertTrue(frappe.db.get_value("User", TEAM_USER, "api_key"))
        frappe.set_user(TEAM_USER)
        check_site_access(NEIGHBOUR)

        frappe.set_user("Guest")
        self.exchange(NEIGHBOUR)
        self.assertIsNone(frappe.db.get_value("User", TEAM_USER, "api_key"))
        self.assertFalse(frappe.db.exists("__Auth", {"doctype": "User", "name": TEAM_USER, "fieldname": "api_secret"}))

    def test_team_keys_that_are_left_are_revoked_when_the_grace_period_ends(self):
        self.make_team_owned_site()
        move_sites_to_site_users()

        revoke_expired_team_keys()
        self.assertTrue(frappe.db.get_value("User", TEAM_USER, "api_key"))

        frappe.db.set_default(TEAM_KEYS_EXPIRE_ON, str(add_days(now_datetime(), -1)))
        revoke_expired_team_keys()
        self.assertIsNone(frappe.db.get_value("User", TEAM_USER, "api_key"))
        self.assertFalse(frappe.db.get_default(TEAM_KEYS_EXPIRE_ON))

    def test_the_migration_keeps_a_disabled_team_disabled(self):
        self.make_team_owned_site()
        frappe.db.set_value("User", TEAM_USER, "enabled", 0)

        move_sites_to_site_users()

        self.assertFalse(frappe.db.get_value("User", self.site_user, "enabled"))

    def make_team_owned_site(self, site: str | None = None) -> str:
        """A site as the team key registered it, before each site had its own user. Returns the
        team key."""
        frappe.set_user("Administrator")
        site = site or self.site
        if not frappe.db.exists("User", TEAM_USER):
            frappe.get_doc(
                {"doctype": "User", "email": TEAM_USER, "first_name": "Acme", "roles": [{"role": USER_ROLE}]}
            ).insert()
        team_user = frappe.get_doc("User", TEAM_USER)
        if not team_user.api_key:
            team_user.api_key = frappe.generate_hash(length=15)
            team_user.api_secret = frappe.generate_hash(length=15)
            team_user.save()

        self.insert_as_team(doctype="RC Site", site=site)
        frappe.db.set_value("RC Site", site, "last_registered_by", TEAM_USER)
        site_user = self.insert_as_team(doctype="RC Site User", site=site, user_id="a@example.test")
        channel = self.insert_as_team(doctype="RC Site Channel", site=site, channel_id="general")
        self.insert_as_team(doctype="RC Site User Token", user=site_user, fcm_token=f"device-{site}")
        self.insert_as_team(doctype="RC Site Channel Subscription", channel=channel, user=site_user)
        self.insert_as_team(doctype="RC Invalid Tokens", site=site, invalid_token="stale")
        return team_user.api_key

    def insert_as_team(self, **fields) -> str:
        doc = frappe.get_doc(fields).insert()
        frappe.db.set_value(doc.doctype, doc.name, "owner", TEAM_USER)
        return doc.name

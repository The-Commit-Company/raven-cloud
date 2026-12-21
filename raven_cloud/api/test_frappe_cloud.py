import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from raven_cloud.api import frappe_cloud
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
from raven_cloud.patches.v1_0.record_frappe_cloud_accounts import execute as record_accounts
from raven_cloud.raven_cloud.doctype.rc_frappe_cloud_account.rc_frappe_cloud_account import account_key
from raven_cloud.raven_cloud.doctype.rc_frappe_cloud_account.test_rc_frappe_cloud_account import make_legacy_user

ISSUER = "https://central.example.test"
TEAM = "TEAM-0042"
# The team's account as the old exchange made it: its ID holds the slug of the team's ID.
OLD_TEAM_USER = "team-0042@frappe-cloud.invalid"
NEIGHBOUR = "chat.acme.example.test"


def account_user(team: str, site: str | None = None) -> str | None:
    # By key: the database compares the team without regard to case, and team IDs may differ in it.
    return frappe.db.get_value("RC Frappe Cloud Account", {"key": account_key(team, site)}, "user")


def service_users() -> int:
    return frappe.db.count("Has Role", {"role": USER_ROLE, "parenttype": "User"})


def run_as_two_requests(call, snapshot_isolation: bool) -> list:
    """Run the call twice at once, each in its own thread and database connection, as two requests
    would, committing what each does. Returns both results, or raises the first error.

    Prod's MariaDB 10.6 has snapshot isolation off; from 11.6 it is on, and a clash raises a
    different error. Each test runs both ways."""
    site, sites_path = frappe.local.site, frappe.local.sites_path
    results = [None, None]

    def request(i):
        frappe.init(site, sites_path=sites_path)
        frappe.connect()
        try:
            frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {int(snapshot_isolation)}")
            frappe.set_user("Guest")
            results[i] = call()
            frappe.db.commit()
        except Exception as error:
            frappe.db.rollback()
            results[i] = error
        finally:
            frappe.destroy()

    threads = [threading.Thread(target=request, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def wait_for_each_other(function):
    """Wrap the function so that each request's first call waits until the other request gets there
    too. Both have read the database by then, so neither sees the rows the other writes next."""
    both_here = threading.Barrier(2, timeout=30)
    request = threading.local()

    def wrapper(*args, **kwargs):
        if not getattr(request, "waited", False):
            request.waited = True
            both_here.wait()
        return function(*args, **kwargs)

    return wrapper


def delete_committed(teams: list[str], site: str) -> None:
    """Remove what run_as_two_requests committed, so later tests start clean."""
    accounts = frappe.get_all(
        "RC Frappe Cloud Account", filters={"team": ("in", teams)}, fields=["name", "user"], as_list=True
    )
    for name, user in accounts:
        frappe.delete_doc("RC Frappe Cloud Account", name, ignore_permissions=True, force=True)
        email = frappe.db.get_value("User", user, "email")
        frappe.db.delete("Email Unsubscribe", {"email": email})
        frappe.delete_doc("User", user, ignore_permissions=True, force=True)
        for contact in frappe.get_all("Contact", filters={"email_id": email}, pluck="name"):
            frappe.delete_doc("Contact", contact, ignore_permissions=True, force=True)
    frappe.db.delete("RC Site", {"name": site})
    frappe.db.commit()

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
            "sub": TEAM,
            "team_name": "Acme",
            "scope": "team-identity",
            "hosts": [self.site, NEIGHBOUR],
            **claims,
        }
        return jwt.encode(payload, self.private_key, algorithm="EdDSA")

    def exchange(self, site_name: str | None = None, **claims) -> dict:
        return exchange_frappe_cloud_token(self.mint(**claims), site_name or self.site)

    def site_user(self, site: str | None = None) -> str | None:
        return account_user(TEAM, site or self.site)

    def test_each_site_of_a_team_gets_its_own_keys(self):
        first = self.exchange()
        second = self.exchange(NEIGHBOUR)

        self.assertNotEqual(first["api_key"], second["api_key"])
        self.assertIn("vapid_public_key", first)
        user = frappe.db.get_value("User", {"api_key": first["api_key"]}, ["name", "first_name"], as_dict=True)
        self.assertEqual(user.name, self.site_user())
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
        self.assertEqual(site.owner, self.site_user())
        self.assertEqual(site.frappe_cloud_team, account_user(TEAM))

    def test_a_new_account_gets_a_service_address(self):
        hostname = f"{'a' * 60}.{'b' * 60}.example.test"
        self.exchange()
        self.exchange(hostname, hosts=[hostname])

        for user in (account_user(TEAM), self.site_user(), self.site_user(hostname)):
            local_part, domain = frappe.db.get_value("User", user, "email").split("@")
            self.assertEqual(domain, "push.ravenchat.ai")
            self.assertLessEqual(len(local_part), 64)

    def test_a_new_account_gets_no_mail(self):
        self.exchange()

        for user in (account_user(TEAM), self.site_user()):
            email = frappe.db.get_value("User", user, "email")
            self.assertTrue(frappe.db.exists("Email Unsubscribe", {"email": email, "global_unsubscribe": 1}))

    def test_a_site_cannot_use_another_site_of_its_team(self):
        self.exchange()
        self.exchange(NEIGHBOUR)

        frappe.set_user(self.site_user())
        check_site_access(self.site)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(NEIGHBOUR)

    def test_a_frappe_cloud_site_cannot_replace_its_keys(self):
        self.exchange()

        frappe.set_user(self.site_user())
        with self.assertRaises(frappe.PermissionError):
            generate_api_keys()

    def test_a_hostname_the_token_does_not_list_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self.exchange("victim.example.test")
        self.assertFalse(frappe.db.exists("RC Site", "victim.example.test"))

    def test_hosts_that_are_not_a_list_are_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self.exchange(self.site.removesuffix(".test"), hosts=self.site)

    def test_the_team_takes_over_a_hostname_another_account_registered(self):
        frappe.set_user("Administrator")
        frappe.get_doc({"doctype": "RC Site", "site": self.site}).insert()
        site_user = frappe.get_doc({"doctype": "RC Site User", "site": self.site, "user_id": "a@example.test"}).insert()
        frappe.get_doc({"doctype": "RC Site User Token", "user": site_user.name, "fcm_token": "squatter"}).insert()
        frappe.set_user("Guest")

        self.exchange()

        self.assertEqual(frappe.db.get_value("RC Site", self.site, "owner"), self.site_user())
        self.assertFalse(frappe.db.exists("RC Site User Token", {"fcm_token": "squatter"}))

    def test_another_account_cannot_use_the_teams_site(self):
        self.exchange()
        other = frappe.get_doc(
            {"doctype": "User", "email": "other@example.test", "first_name": "Other", "roles": [{"role": USER_ROLE}]}
        ).insert(ignore_permissions=True)

        frappe.set_user(other.name)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(self.site)
        frappe.set_user(self.site_user())
        check_site_access(self.site)

    def test_a_disabled_team_gets_no_keys(self):
        self.exchange()
        frappe.db.set_value("User", account_user(TEAM), "enabled", 0)

        with self.assertRaises(frappe.AuthenticationError):
            self.exchange()

    def test_a_disabled_site_gets_no_keys(self):
        self.exchange()
        frappe.db.set_value("User", self.site_user(), "enabled", 0)

        with self.assertRaises(frappe.AuthenticationError):
            self.exchange()
        self.exchange(NEIGHBOUR)

    def test_disabling_the_team_disables_its_sites_now_and_later(self):
        self.exchange()
        self.exchange(NEIGHBOUR)
        frappe.set_user("Administrator")

        frappe.get_doc("RC Site", self.site).disable_frappe_cloud_team()

        self.assertFalse(frappe.db.get_value("User", self.site_user(), "enabled"))
        self.assertFalse(frappe.db.get_value("User", self.site_user(NEIGHBOUR), "enabled"))
        frappe.set_user("Guest")
        with self.assertRaises(frappe.AuthenticationError):
            self.exchange("new.acme.example.test", hosts=["new.acme.example.test"])

    def test_disabling_the_team_disables_the_account_of_a_site_it_no_longer_has(self):
        # The account keeps its keys when its site is deleted, so it must not stay enabled.
        self.exchange()
        self.exchange(NEIGHBOUR)
        frappe.set_user("Administrator")
        frappe.delete_doc("RC Site", NEIGHBOUR, ignore_permissions=True, force=True)

        frappe.get_doc("RC Site", self.site).disable_frappe_cloud_team()

        self.assertFalse(frappe.db.get_value("User", self.site_user(NEIGHBOUR), "enabled"))

    def test_disabling_a_team_leaves_a_team_whose_id_differs_only_in_case(self):
        self.exchange()
        self.exchange(NEIGHBOUR, sub=TEAM.lower(), team_name="Other")
        frappe.set_user("Administrator")

        frappe.get_doc("RC Site", self.site).disable_frappe_cloud_team()

        self.assertTrue(frappe.db.get_value("User", account_user(TEAM.lower()), "enabled"))
        self.assertTrue(frappe.db.get_value("User", account_user(TEAM.lower(), NEIGHBOUR), "enabled"))

    def test_only_a_system_manager_can_disable_a_team(self):
        self.exchange()
        frappe.set_user(self.site_user())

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

    def test_a_team_keeps_its_accounts_when_its_id_replaces_its_slug(self):
        self.make_team_owned_site()
        self.migrate()
        old_site_user = frappe.db.get_value("RC Site", self.site, "owner")
        users_before = service_users()

        frappe.set_user("Guest")
        keys = self.exchange()

        self.assertEqual(frappe.db.get_value("User", {"api_key": keys["api_key"]}), old_site_user)
        self.assertEqual(service_users(), users_before)
        for user in (OLD_TEAM_USER, old_site_user):
            account = frappe.db.get_value("RC Frappe Cloud Account", {"user": user}, ["team", "team_is_slug"], as_dict=True)
            self.assertEqual(account, {"team": TEAM, "team_is_slug": 0})

    def test_another_team_with_the_same_slug_gets_its_own_accounts(self):
        self.make_team_owned_site()
        self.migrate()
        frappe.set_user("Guest")
        self.exchange()

        self.exchange(sub="team 0042", team_name="Other")

        self.assertNotIn(account_user("team 0042"), (None, OLD_TEAM_USER))
        self.assertNotIn(account_user("team 0042", self.site), (None, self.site_user()))

    def test_a_team_whose_id_is_its_slug_keeps_its_accounts_from_another_team(self):
        self.make_team_owned_site()
        self.migrate()
        old_site_user = frappe.db.get_value("RC Site", self.site, "owner")
        frappe.set_user("Guest")
        self.exchange(sub="team-0042")

        self.exchange(NEIGHBOUR, sub="TEAM-0042")

        self.assertEqual(account_user("team-0042"), OLD_TEAM_USER)
        self.assertEqual(account_user("team-0042", self.site), old_site_user)
        self.assertNotIn(account_user("TEAM-0042"), (None, OLD_TEAM_USER))

    def test_a_user_without_a_record_is_never_adopted(self):
        # Accounts are found by their records alone, so an address someone signed up with counts
        # for nothing: neither one of the form new accounts get, nor one of the old exchange's form.
        frappe.set_user("Administrator")
        strangers = {
            make_legacy_user("new-team@push.ravenchat.ai"),
            make_legacy_user(f"{self.site}@push.ravenchat.ai"),
            make_legacy_user("new-team@frappe-cloud.invalid"),
            make_legacy_user(f"{self.site}@new-team.frappe-cloud.invalid"),
        }
        frappe.set_user("Guest")

        self.exchange(sub="NEW-TEAM")

        self.assertNotIn(account_user("NEW-TEAM"), strangers)
        self.assertNotIn(account_user("NEW-TEAM", self.site), strangers)

    def test_a_secret_that_cannot_be_decrypted_fails_with_that_error(self):
        # For example after the site moved with another encryption key.
        self.exchange()
        frappe.db.sql(
            "update `__Auth` set password = 'not encrypted with this key' where doctype = 'User' and name = %s"
            " and fieldname = 'api_secret'",
            self.site_user(),
        )

        with self.assertRaisesRegex(frappe.ValidationError, "Encryption key is invalid"):
            self.exchange()

    def race(self, team: str, snapshot_isolation: bool, wait_in: str) -> list:
        """Two exchanges for the team's site at once, which wait for each other in the named function.
        It must come before the exchange writes, or the first one holds a row lock while it waits."""
        claims = {"sub": team, "team_name": "Race", "hosts": [self.site]}
        function = getattr(frappe_cloud, wait_in)
        with (
            patch("raven_cloud.api.frappe_cloud.verify_frappe_cloud_token", return_value=claims),
            patch(f"raven_cloud.api.frappe_cloud.{wait_in}", side_effect=wait_for_each_other(function)),
        ):
            return run_as_two_requests(lambda: exchange_frappe_cloud_token("token", self.site), snapshot_isolation)

    def test_two_exchanges_at_once_share_one_account(self):
        for snapshot_isolation in (False, True):
            with self.subTest(snapshot_isolation=snapshot_isolation):
                team = f"RACE-{frappe.generate_hash(length=8)}"
                try:
                    first, second = self.race(team, snapshot_isolation, wait_in="find_account_user")
                finally:
                    delete_committed([team], self.site)
                self.assertEqual(first["api_key"], second["api_key"])

    def test_a_teams_first_two_exchanges_at_once_share_its_old_account(self):
        for snapshot_isolation in (False, True):
            with self.subTest(snapshot_isolation=snapshot_isolation):
                team = f"RACE-{frappe.generate_hash(length=8)}"
                old_team_user = f"{team.lower()}@frappe-cloud.invalid"
                frappe.set_user("Administrator")
                make_legacy_user(old_team_user)
                frappe.get_doc(
                    {"doctype": "RC Frappe Cloud Account", "user": old_team_user, "team": team.lower(), "team_is_slug": 1}
                ).insert()
                frappe.db.commit()
                frappe.set_user("Guest")
                try:
                    first, second = self.race(team, snapshot_isolation, wait_in="replace_slug")
                    self.assertEqual(account_user(team), old_team_user)
                finally:
                    delete_committed([team, team.lower()], self.site)
                self.assertEqual(first["api_key"], second["api_key"])

    def test_two_exchanges_at_once_register_a_site_that_has_accounts_but_no_row(self):
        # The site's row was deleted, or its accounts were made for a site that never registered.
        for snapshot_isolation in (False, True):
            with self.subTest(snapshot_isolation=snapshot_isolation):
                team = f"RACE-{frappe.generate_hash(length=8)}"
                try:
                    self.race(team, snapshot_isolation, wait_in="find_account_user")
                    frappe.db.delete("RC Site", {"name": self.site})
                    frappe.db.commit()
                    first, second = self.race(team, snapshot_isolation, wait_in="claim_site")
                    owner = frappe.db.get_value("RC Site", self.site, "owner")
                    self.assertEqual(owner, account_user(team, self.site))
                finally:
                    delete_committed([team], self.site)
                self.assertEqual(first["api_key"], second["api_key"])

    def test_two_exchanges_at_once_give_a_site_without_keys_one_set(self):
        # Sites the 14 December migration moved have an account but no keys until they exchange.
        for snapshot_isolation in (False, True):
            with self.subTest(snapshot_isolation=snapshot_isolation):
                team = f"RACE-{frappe.generate_hash(length=8)}"
                try:
                    self.race(team, snapshot_isolation, wait_in="find_account_user")
                    site_user = account_user(team, self.site)
                    frappe.db.set_value("User", site_user, "api_key", None)
                    frappe.utils.password.remove_encrypted_password("User", site_user, "api_secret")
                    frappe.db.commit()
                    first, second = self.race(team, snapshot_isolation, wait_in="find_account_user")
                finally:
                    delete_committed([team], self.site)
                self.assertEqual(first["api_key"], second["api_key"])
                self.assertEqual(first["api_secret"], second["api_secret"])

    def test_the_migration_moves_the_site_and_keeps_the_team_key_working(self):
        team_key = self.make_team_owned_site()

        self.migrate()

        site = frappe.db.get_value("RC Site", self.site, ["owner", "frappe_cloud_team"], as_dict=True)
        self.assertEqual(site.owner, account_user("team-0042", self.site))
        self.assertEqual(site.frappe_cloud_team, OLD_TEAM_USER)
        self.assertEqual(frappe.db.get_value("User", OLD_TEAM_USER, "api_key"), team_key)
        self.assertTrue(frappe.db.get_default(TEAM_KEYS_EXPIRE_ON))

        frappe.set_user(OLD_TEAM_USER)
        check_site_access(self.site)
        create_user_token(self.site, "b@example.test", "new-device")
        self.assertEqual(frappe.get_list("RC Site User", pluck="name"), [])

    def test_the_daily_sync_sends_a_waiting_site_to_get_its_own_keys(self):
        self.make_team_owned_site()
        self.migrate()

        frappe.set_user(OLD_TEAM_USER)
        with self.assertRaises(frappe.AuthenticationError):
            sync_invalid_tokens(self.site)

    def test_a_moved_site_keeps_its_device_tokens_when_it_gets_its_own_keys(self):
        team_key = self.make_team_owned_site()
        self.migrate()

        frappe.set_user("Guest")
        site_key = self.exchange()

        self.assertNotEqual(site_key["api_key"], team_key)
        self.assertTrue(frappe.db.exists("RC Site User Token", {"fcm_token": f"device-{self.site}"}))
        frappe.set_user(OLD_TEAM_USER)
        with self.assertRaises(frappe.PermissionError):
            check_site_access(self.site)

    def test_a_site_the_team_key_registered_keeps_its_tokens(self):
        # The team key can register a site until it is revoked, and the team's account then owns it.
        self.make_team_owned_site()
        frappe.set_user("Administrator")
        record_accounts()

        frappe.set_user("Guest")
        self.exchange()

        self.assertTrue(frappe.db.exists("RC Site User Token", {"fcm_token": f"device-{self.site}"}))

    def test_the_team_key_is_revoked_when_its_last_site_gets_its_own_keys(self):
        self.make_team_owned_site()
        self.make_team_owned_site(NEIGHBOUR)
        self.migrate()

        frappe.set_user("Guest")
        self.exchange()
        self.assertTrue(frappe.db.get_value("User", OLD_TEAM_USER, "api_key"))
        frappe.set_user(OLD_TEAM_USER)
        check_site_access(NEIGHBOUR)

        frappe.set_user("Guest")
        self.exchange(NEIGHBOUR)
        self.assertIsNone(frappe.db.get_value("User", OLD_TEAM_USER, "api_key"))
        self.assertFalse(
            frappe.db.exists("__Auth", {"doctype": "User", "name": OLD_TEAM_USER, "fieldname": "api_secret"})
        )

    def test_team_keys_that_are_left_are_revoked_when_the_grace_period_ends(self):
        self.make_team_owned_site()
        self.migrate()

        revoke_expired_team_keys()
        self.assertTrue(frappe.db.get_value("User", OLD_TEAM_USER, "api_key"))

        frappe.db.set_default(TEAM_KEYS_EXPIRE_ON, str(add_days(now_datetime(), -1)))
        revoke_expired_team_keys()
        self.assertIsNone(frappe.db.get_value("User", OLD_TEAM_USER, "api_key"))
        self.assertFalse(frappe.db.get_default(TEAM_KEYS_EXPIRE_ON))

    def test_the_migration_keeps_a_disabled_team_disabled(self):
        self.make_team_owned_site()
        frappe.db.set_value("User", OLD_TEAM_USER, "enabled", 0)

        self.migrate()

        self.assertFalse(frappe.db.get_value("User", account_user("team-0042", self.site), "enabled"))

    def migrate(self) -> None:
        """The two migrations prod has run: each site gets its own user, then accounts are recorded."""
        frappe.set_user("Administrator")
        move_sites_to_site_users()
        record_accounts()

    def make_team_owned_site(self, site: str | None = None) -> str:
        """A site as the team key registered it, before each site had its own user. Returns the
        team key."""
        frappe.set_user("Administrator")
        site = site or self.site
        team_user = frappe.get_doc("User", make_legacy_user(OLD_TEAM_USER))
        if not team_user.api_key:
            team_user.api_key = frappe.generate_hash(length=15)
            team_user.api_secret = frappe.generate_hash(length=15)
            team_user.save()

        self.insert_as_team(doctype="RC Site", site=site)
        frappe.db.set_value("RC Site", site, "last_registered_by", OLD_TEAM_USER)
        site_user = self.insert_as_team(doctype="RC Site User", site=site, user_id="a@example.test")
        channel = self.insert_as_team(doctype="RC Site Channel", site=site, channel_id="general")
        self.insert_as_team(doctype="RC Site User Token", user=site_user, fcm_token=f"device-{site}")
        self.insert_as_team(doctype="RC Site Channel Subscription", channel=channel, user=site_user)
        self.insert_as_team(doctype="RC Invalid Tokens", site=site, invalid_token="stale")
        return team_user.api_key

    def insert_as_team(self, **fields) -> str:
        doc = frappe.get_doc(fields).insert()
        frappe.db.set_value(doc.doctype, doc.name, "owner", OLD_TEAM_USER)
        return doc.name

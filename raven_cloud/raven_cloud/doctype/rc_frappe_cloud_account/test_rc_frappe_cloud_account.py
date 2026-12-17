# Copyright (c) 2026, The Commit Company (Algocode Technologies Private Limited) and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from raven_cloud.api.frappe_cloud import USER_ROLE, is_frappe_cloud_user
from raven_cloud.patches.v1_0.record_frappe_cloud_accounts import execute as record_accounts


def make_legacy_user(user_id: str, first_name: str = "Acme") -> str:
	"""A user whose ID is its email, as on Frappe before December 2026, on any Frappe."""
	if frappe.db.exists("User", user_id):
		return user_id
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": user_id,
			"first_name": first_name,
			"send_welcome_email": 0,
			"roles": [{"role": USER_ROLE}],
		}
	)
	# Frappe develop since early December 2026 gives a random ID unless a test asks for the email.
	user.flags.email_as_id = True
	user.insert(ignore_permissions=True)
	assert user.name == user_id, user.name
	return user.name


class TestRecordFrappeCloudAccounts(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.team = f"team-{frappe.generate_hash(length=6)}"
		self.site = f"acme-{frappe.generate_hash(length=6)}.example.test"
		self.team_user = make_legacy_user(f"{self.team}@frappe-cloud.invalid")
		self.site_user = make_legacy_user(f"{self.site}@{self.team}.frappe-cloud.invalid")
		# As the migration of 14 December 2026 left it: the site's user owns it, the team is recorded.
		frappe.get_doc({"doctype": "RC Site", "site": self.site}).insert()
		frappe.db.set_value(
			"RC Site", self.site, {"owner": self.site_user, "frappe_cloud_team": self.team_user}
		)

	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def account(self, user: str) -> dict | None:
		return frappe.db.get_value(
			"RC Frappe Cloud Account", {"user": user}, ["team", "site", "team_is_slug"], as_dict=True
		)

	def test_the_backfill_records_the_team_account(self):
		record_accounts()

		self.assertEqual(self.account(self.team_user), {"team": self.team, "site": None, "team_is_slug": 1})

	def test_the_backfill_records_each_site_account_from_its_site(self):
		record_accounts()

		self.assertEqual(self.account(self.site_user), {"team": self.team, "site": self.site, "team_is_slug": 1})

	def test_the_backfill_takes_a_long_hostname_from_its_site(self):
		# A hostname too long for an address was replaced by its hash there, so only the site knows it.
		hostname = f"{'a' * 60}.{'b' * 60}.example.test"
		hashed_user = make_legacy_user(f"{'0123456789abcdef' * 2}@{self.team}.frappe-cloud.invalid")
		frappe.get_doc({"doctype": "RC Site", "site": hostname}).insert()
		frappe.db.set_value("RC Site", hostname, {"owner": hashed_user, "frappe_cloud_team": self.team_user})

		record_accounts()

		self.assertEqual(self.account(hashed_user), {"team": self.team, "site": hostname, "team_is_slug": 1})

	def test_the_backfill_records_a_site_account_whose_site_is_gone(self):
		orphan = make_legacy_user(f"old.example.test@{self.team}.frappe-cloud.invalid")

		record_accounts()

		self.assertEqual(self.account(orphan), {"team": self.team, "site": "old.example.test", "team_is_slug": 1})

	def test_the_backfill_can_run_twice(self):
		record_accounts()
		record_accounts()

		for user in (self.team_user, self.site_user):
			self.assertEqual(frappe.db.count("RC Frappe Cloud Account", {"user": user}), 1)

	def test_an_ordinary_user_is_not_a_frappe_cloud_user(self):
		ordinary = frappe.get_doc(
			{"doctype": "User", "email": f"someone-{self.team}@example.test", "first_name": "Someone"}
		).insert(ignore_permissions=True)

		record_accounts()

		self.assertFalse(is_frappe_cloud_user(ordinary.name))
		self.assertTrue(is_frappe_cloud_user(self.team_user))
		self.assertTrue(is_frappe_cloud_user(self.site_user))


class TestFrappeCloudAccount(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def insert(self, team: str, site: str | None = None):
		user = make_legacy_user(f"{frappe.generate_hash(length=10)}@example.test")
		return frappe.get_doc({"doctype": "RC Frappe Cloud Account", "user": user, "team": team, "site": site}).insert(
			ignore_permissions=True
		)

	def test_a_team_and_site_have_one_account(self):
		self.insert("team-a", "acme.example.test")

		with self.assertRaises(frappe.UniqueValidationError):
			self.insert("team-a", "acme.example.test")

	def test_a_team_has_one_account_of_its_own(self):
		self.insert("team-a")

		with self.assertRaises(frappe.UniqueValidationError):
			self.insert("team-a")

	def test_the_team_and_site_stay_unique_when_the_team_changes(self):
		# The exchange replaces an old account's team slug with Frappe Cloud's ID for the team.
		account = self.insert("team-a", "acme.example.test")
		account.team = "TEAM-A"
		account.save(ignore_permissions=True)

		self.insert("team-a", "acme.example.test")
		with self.assertRaises(frappe.UniqueValidationError):
			self.insert("TEAM-A", "acme.example.test")

	def test_an_account_cannot_make_itself_a_frappe_cloud_account(self):
		user = make_legacy_user(f"{frappe.generate_hash(length=10)}@example.test")
		frappe.set_user(user)
		self.addCleanup(frappe.set_user, "Administrator")

		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": "RC Frappe Cloud Account", "user": user, "team": "team-a"}).insert()


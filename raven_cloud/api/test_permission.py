import frappe
from frappe.tests import IntegrationTestCase

from raven_cloud.api.frappe_cloud import USER_ROLE

SCOPED_DOCTYPES = (
	"RC Site",
	"RC Site User",
	"RC Site User Token",
	"RC Site Channel",
	"RC Site Channel Subscription",
	"RC Invalid Tokens",
	"RC Push Notification Log",
	"RC Push Notification Error Log",
)


class TestSiteScopedPermissions(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.mine = self.make_site("mine")
		self.theirs = self.make_site("theirs")
		frappe.set_user(self.mine["owner"])

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		super().tearDown()

	def make_site(self, label: str) -> dict:
		"""A site, its owner, and one row of each scoped DocType, all owned by that owner."""
		suffix = frappe.generate_hash(length=6)
		owner = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"{label}-{suffix}@example.test",
				"first_name": label,
				"roles": [{"role": USER_ROLE}],
			}
		).insert()
		rows = {"owner": owner.name}

		def insert(**fields) -> str:
			doc = frappe.get_doc(fields).insert()
			frappe.db.set_value(doc.doctype, doc.name, "owner", owner.name)
			rows[doc.doctype] = doc.name
			return doc.name

		site = insert(doctype="RC Site", site=f"{label}-{suffix}.example.test")
		site_user = insert(doctype="RC Site User", site=site, user_id="a@example.test")
		channel = insert(doctype="RC Site Channel", site=site, channel_id="general")
		insert(doctype="RC Site User Token", user=site_user, fcm_token=suffix)
		insert(doctype="RC Site Channel Subscription", channel=channel, user=site_user)
		insert(doctype="RC Invalid Tokens", site=site, invalid_token=suffix)
		insert(doctype="RC Push Notification Log", site=site, user=owner.name, number_of_messages=1, number_of_tokens=1)
		insert(doctype="RC Push Notification Error Log", site=site, user=owner.name, error_response="{}")
		return rows

	def test_a_user_lists_only_the_rows_of_its_own_sites(self):
		for doctype in SCOPED_DOCTYPES:
			self.assertEqual(frappe.get_list(doctype, pluck="name"), [self.mine[doctype]], doctype)

	def test_a_user_can_read_the_rows_of_its_own_sites(self):
		for doctype in SCOPED_DOCTYPES:
			self.assertTrue(frappe.get_doc(doctype, self.mine[doctype]).has_permission("read"), doctype)

	def test_a_user_can_use_the_rows_another_account_wrote_on_its_site(self):
		# The team key wrote these rows before the site got its own user.
		for doctype in SCOPED_DOCTYPES[1:]:
			frappe.db.set_value(doctype, self.mine[doctype], "owner", "Administrator")

		for doctype in SCOPED_DOCTYPES[1:]:
			self.assertEqual(frappe.get_list(doctype, pluck="name"), [self.mine[doctype]], doctype)
			self.assertTrue(frappe.get_doc(doctype, self.mine[doctype]).has_permission("delete"), doctype)

	def test_a_user_cannot_read_the_rows_of_another_site(self):
		# Rows that this user owns, but of a site that another user owns, are refused too.
		for doctype in SCOPED_DOCTYPES[1:]:
			frappe.db.set_value(doctype, self.theirs[doctype], "owner", self.mine["owner"])
		for doctype in SCOPED_DOCTYPES:
			self.assertFalse(frappe.get_doc(doctype, self.theirs[doctype]).has_permission("read"), doctype)
			self.assertEqual(frappe.get_list(doctype, pluck="name"), [self.mine[doctype]], doctype)

	def test_a_user_cannot_add_a_row_to_another_site(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "RC Site User", "site": self.theirs["RC Site"], "user_id": "b@example.test"}
			).insert()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "RC Site User Token", "user": self.theirs["RC Site User"], "fcm_token": "x"}
			).insert()

	def test_a_subscription_needs_the_channel_and_the_user_of_an_own_site(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{
					"doctype": "RC Site Channel Subscription",
					"channel": self.mine["RC Site Channel"],
					"user": self.theirs["RC Site User"],
				}
			).insert()

	def test_a_user_can_register_a_new_site(self):
		frappe.get_doc({"doctype": "RC Site", "site": f"new-{frappe.generate_hash(length=6)}.example.test"}).insert()

	def test_a_system_manager_sees_every_site(self):
		frappe.set_user("Administrator")

		for doctype in SCOPED_DOCTYPES:
			names = frappe.get_list(doctype, pluck="name")
			self.assertIn(self.mine[doctype], names, doctype)
			self.assertIn(self.theirs[doctype], names, doctype)
			self.assertTrue(frappe.get_doc(doctype, self.theirs[doctype]).has_permission("read"), doctype)

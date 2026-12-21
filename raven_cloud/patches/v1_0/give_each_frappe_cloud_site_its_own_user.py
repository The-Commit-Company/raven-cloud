import hashlib

import frappe
from frappe.utils import add_days, now_datetime

from raven_cloud.api.frappe_cloud import TEAM_KEYS_EXPIRE_ON, USER_ROLE

# This patch ran on prod on 14 December 2026. It keeps its own copy of the old exchange's rules,
# which the exchange no longer uses.
OLD_DOMAIN = "frappe-cloud.invalid"


def execute():
	"""Give each site that a Frappe Cloud team key registered its own user. The team key keeps
	working for a site until Raven exchanges for the site's own keys, so no notification is lost.
	Raven Cloud revokes the team keys that are left after 7 days.

	Rows belong to their site, not to their owner, so only RC Site changes."""
	site = frappe.qb.DocType("RC Site")
	user = frappe.qb.DocType("User")
	sites = (
		frappe.qb.from_(site)
		.join(user)
		.on(user.name == site.owner)
		.select(site.name, site.owner, site.creation, user.first_name, user.enabled)
		.where(site.owner.like(f"%@{OLD_DOMAIN}"))
		.run(as_dict=True)
	)
	for row in sites:
		email = get_old_site_user_email(row.owner, row.name)
		is_new_user = not frappe.db.exists("User", {"email": email})
		site_user = get_or_create_user(email, row.first_name)
		if is_new_user:
			# The site's account dates from the site's registration. This also keeps these users out
			# of Frappe's sign-up throttle, which refuses new users after 60 in an hour.
			frappe.db.set_value("User", site_user.name, "creation", row.creation, update_modified=False)
		if not row.enabled:
			frappe.db.set_value("User", site_user.name, "enabled", 0)

		# last_registered_by stays the team user until the site exchanges, which marks it as waiting.
		frappe.db.set_value(
			"RC Site",
			row.name,
			{"owner": site_user.name, "frappe_cloud_team": row.owner, "last_registered_by": row.owner},
			update_modified=False,
		)

	if sites:
		frappe.db.set_default(TEAM_KEYS_EXPIRE_ON, str(add_days(now_datetime(), 7)))


def get_old_site_user_email(team_user: str, site_name: str) -> str:
	domain = f"{team_user.split('@')[0]}.{OLD_DOMAIN}"
	local_part = site_name.lower()
	if len(local_part) + len(domain) + 1 > 140:
		local_part = hashlib.sha256(local_part.encode()).hexdigest()[:32]
	return f"{local_part}@{domain}"


def get_or_create_user(email: str, first_name: str):
	# Found by the email field: on prod's Frappe the email is also the ID, from Frappe 17 it is not.
	if not frappe.db.exists("User", {"email": email}):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": first_name,
				"send_welcome_email": 0,
				"roles": [{"role": USER_ROLE}],
			}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
	return frappe.get_doc("User", frappe.db.get_value("User", {"email": email}))

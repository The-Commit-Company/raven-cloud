import frappe
from frappe.utils import add_days, now_datetime

from raven_cloud.api.frappe_cloud import (
	FRAPPE_CLOUD_DOMAIN,
	TEAM_KEYS_EXPIRE_ON,
	get_site_user,
	get_site_user_email,
)


def execute():
	"""Give each site that a Frappe Cloud team key registered its own user. The team key keeps
	working for a site until Raven exchanges for the site's own keys, so no notification is lost.
	Raven Cloud revokes the team keys that are left after 7 days.

	Rows belong to their site, not to their owner, so only RC Site changes. The site's user must be
	exactly the one the exchange derives, or the exchange would remove the site's device tokens."""
	site = frappe.qb.DocType("RC Site")
	user = frappe.qb.DocType("User")
	sites = (
		frappe.qb.from_(site)
		.join(user)
		.on(user.name == site.owner)
		.select(site.name, site.owner, site.creation, user.first_name, user.enabled)
		.where(site.owner.like(f"%@{FRAPPE_CLOUD_DOMAIN}"))
		.run(as_dict=True)
	)
	for row in sites:
		is_new_user = not frappe.db.exists("User", get_site_user_email(row.owner, row.name))
		site_user = get_site_user(frappe._dict(name=row.owner, first_name=row.first_name), row.name)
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

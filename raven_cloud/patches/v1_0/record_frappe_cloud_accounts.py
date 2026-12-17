import frappe

from raven_cloud.raven_cloud.doctype.rc_frappe_cloud_account.rc_frappe_cloud_account import account_key

# The old exchange made accounts whose ID is an email on this domain.
OLD_DOMAIN = "frappe-cloud.invalid"


def execute():
	"""Record which user is the account of each Frappe Cloud team and site, so the key exchange
	finds accounts without their email. The team is recorded as its slug, the part of the team
	account's email before the @, because the old accounts hold nothing else of the team's ID."""
	sites = frappe.get_all(
		"RC Site", filters={"frappe_cloud_team": ("is", "set")}, fields=["name", "owner", "frappe_cloud_team"]
	)
	team_users = {
		*frappe.get_all("User", filters={"name": ("like", f"%@{OLD_DOMAIN}")}, pluck="name"),
		*(site.frappe_cloud_team for site in sites),
	}
	emails = dict(frappe.get_all("User", filters={"name": ("in", list(team_users))}, fields=["name", "email"], as_list=True))
	teams = {user: (emails.get(user) or user).split("@")[0] for user in team_users}

	accounts = [(user, team, None) for user, team in teams.items()]
	accounts += [(site.owner, teams[site.frappe_cloud_team], site.name) for site in sites if site.owner != site.frappe_cloud_team]
	# A site's account stays when its site is deleted or another team takes the hostname over. For a
	# long hostname, the address holds its hash, so the hash is what is recorded as the site.
	for user in frappe.get_all("User", filters={"name": ("like", f"%@%.{OLD_DOMAIN}")}, pluck="name"):
		site, domain = user.split("@", 1)
		accounts.append((user, domain.split(".")[0], site))

	recorded = frappe.get_all("RC Frappe Cloud Account", fields=["user", "key"])
	users, keys = {row.user for row in recorded}, {row.key for row in recorded}
	for user, team, site in accounts:
		key = account_key(team, site)
		if user in users or key in keys:
			continue
		frappe.get_doc(
			{"doctype": "RC Frappe Cloud Account", "user": user, "team": team, "site": site, "team_is_slug": 1}
		).insert(ignore_permissions=True)
		users.add(user)
		keys.add(key)

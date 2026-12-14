import frappe


def has_app_permission():
	"""Check if user has permission to access the app (for showing the app on app screen)"""
	frappe.only_for("Raven Cloud User")


def is_unrestricted(user: str) -> bool:
	return "System Manager" in frappe.get_roles(user)


def is_waiting_for_site_key(site: dict, user: str) -> bool:
	"""The site has not yet exchanged for its own keys, so the key its Frappe Cloud team shared
	still works for it. The exchange sets `last_registered_by` to the site's own user."""
	return bool(site.frappe_cloud_team) and site.frappe_cloud_team == user and site.last_registered_by == user


def can_use_site(site_name: str | None, user: str) -> bool:
	"""1. The owner of the site. 2. Its Frappe Cloud team, until the site gets its own keys."""
	site = site_name and frappe.db.get_value(
		"RC Site", site_name, ["owner", "frappe_cloud_team", "last_registered_by"], as_dict=True
	)
	return bool(site) and (site.owner == user or is_waiting_for_site_key(site, user))


def get_owned_sites_query(user: str) -> str:
	return f"select `name` from `tabRC Site` where `owner` = {frappe.db.escape(user)}"


def get_owned_site_users_query(user: str) -> str:
	return f"select `name` from `tabRC Site User` where `site` in ({get_owned_sites_query(user)})"


def get_owned_site_channels_query(user: str) -> str:
	return f"select `name` from `tabRC Site Channel` where `site` in ({get_owned_sites_query(user)})"


def get_site_rows_condition(doctype: str, user: str | None) -> str:
	"""Lists show only the rows of the sites the user owns. A team key lists nothing."""
	user = user or frappe.session.user
	if is_unrestricted(user):
		return ""
	return f"`tab{doctype}`.`site` in ({get_owned_sites_query(user)})"


def has_site_row_permission(doc, user: str | None) -> bool:
	user = user or frappe.session.user
	return is_unrestricted(user) or can_use_site(doc.site, user)


def rc_site_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every site. 2. Others see the sites they own."""
	user = user or frappe.session.user
	if is_unrestricted(user):
		return ""
	return f"`tabRC Site`.`owner` = {frappe.db.escape(user)}"


def rc_site_has_permission(doc, ptype: str | None = None, user: str | None = None, debug: bool = False) -> bool:
	"""1. A System Manager may use every site. 2. Anyone may create a new site. 3. Others may use
	the sites they own."""
	user = user or frappe.session.user
	return is_unrestricted(user) or doc.is_new() or doc.owner == user


def rc_site_user_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every row. 2. Others see the rows of the sites they own."""
	return get_site_rows_condition("RC Site User", user)


def rc_site_user_has_permission(doc, ptype: str | None = None, user: str | None = None, debug: bool = False) -> bool:
	"""1. A System Manager may use every row. 2. Others may use the rows of the sites they can use."""
	return has_site_row_permission(doc, user)


def rc_site_channel_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every row. 2. Others see the rows of the sites they own."""
	return get_site_rows_condition("RC Site Channel", user)


def rc_site_channel_has_permission(doc, ptype: str | None = None, user: str | None = None, debug: bool = False) -> bool:
	"""1. A System Manager may use every row. 2. Others may use the rows of the sites they can use."""
	return has_site_row_permission(doc, user)


def rc_invalid_tokens_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every row. 2. Others see the rows of the sites they own."""
	return get_site_rows_condition("RC Invalid Tokens", user)


def rc_invalid_tokens_has_permission(
	doc, ptype: str | None = None, user: str | None = None, debug: bool = False
) -> bool:
	"""1. A System Manager may use every row. 2. Others may use the rows of the sites they can use."""
	return has_site_row_permission(doc, user)


def rc_push_notification_log_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every log. 2. Others see the logs of the sites they own."""
	return get_site_rows_condition("RC Push Notification Log", user)


def rc_push_notification_log_has_permission(
	doc, ptype: str | None = None, user: str | None = None, debug: bool = False
) -> bool:
	"""1. A System Manager may use every log. 2. Others may use the logs of the sites they can use."""
	return has_site_row_permission(doc, user)


def rc_push_notification_error_log_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every log. 2. Others see the logs of the sites they own."""
	return get_site_rows_condition("RC Push Notification Error Log", user)


def rc_push_notification_error_log_has_permission(
	doc, ptype: str | None = None, user: str | None = None, debug: bool = False
) -> bool:
	"""1. A System Manager may use every log. 2. Others may use the logs of the sites they can use."""
	return has_site_row_permission(doc, user)


def rc_site_user_token_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every token. 2. Others see the tokens of the site users of the sites
	they own."""
	user = user or frappe.session.user
	if is_unrestricted(user):
		return ""
	return f"`tabRC Site User Token`.`user` in ({get_owned_site_users_query(user)})"


def rc_site_user_token_has_permission(
	doc, ptype: str | None = None, user: str | None = None, debug: bool = False
) -> bool:
	"""1. A System Manager may use every token. 2. Others may use the tokens of the site users of
	the sites they can use."""
	user = user or frappe.session.user
	return is_unrestricted(user) or can_use_site(frappe.db.get_value("RC Site User", doc.user, "site"), user)


def rc_site_channel_subscription_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""1. A System Manager sees every subscription. 2. Others see a subscription when they own the
	site of both its channel and its user."""
	user = user or frappe.session.user
	if is_unrestricted(user):
		return ""
	return (
		f"`tabRC Site Channel Subscription`.`channel` in ({get_owned_site_channels_query(user)})"
		f" and `tabRC Site Channel Subscription`.`user` in ({get_owned_site_users_query(user)})"
	)


def rc_site_channel_subscription_has_permission(
	doc, ptype: str | None = None, user: str | None = None, debug: bool = False
) -> bool:
	"""1. A System Manager may use every subscription. 2. Others may use a subscription when they
	can use the site of both its channel and its user."""
	user = user or frappe.session.user
	if is_unrestricted(user):
		return True
	return can_use_site(frappe.db.get_value("RC Site Channel", doc.channel, "site"), user) and can_use_site(
		frappe.db.get_value("RC Site User", doc.user, "site"), user
	)

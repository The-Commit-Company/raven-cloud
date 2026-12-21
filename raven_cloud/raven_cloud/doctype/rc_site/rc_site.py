# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class RCSite(Document):
	# begin: auto-generated types
	# ruff: noqa

	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		frappe_cloud_team: DF.Link | None
		last_registered_by: DF.Link | None
		last_registered_on: DF.Datetime | None
		last_sync_error: DF.SmallText | None
		last_synced_by: DF.Link | None
		last_synced_on: DF.Datetime | None
		last_synced_status: DF.Literal["", "Failed", "Success"]
		site: DF.Data
	# ruff: noqa
	# end: auto-generated types

	@frappe.whitelist()
	def disable_frappe_cloud_team(self) -> None:
		"""Refuse keys to every site of the team, now and for sites it registers later."""
		frappe.only_for("System Manager")
		if not self.frappe_cloud_team:
			frappe.throw(_("Frappe Cloud did not register this site."))

		# The accounts of the team's sites include those whose site was deleted or taken over: they
		# still hold keys. The database compares the team without regard to case, and team IDs may
		# differ only in it, so the match is checked here.
		team = frappe.db.get_value("RC Frappe Cloud Account", {"user": self.frappe_cloud_team}, "team")
		accounts = frappe.get_all("RC Frappe Cloud Account", filters={"team": team}, fields=["user", "team"]) if team else []
		site_owners = frappe.get_all("RC Site", filters={"frappe_cloud_team": self.frappe_cloud_team}, pluck="owner")
		users = {self.frappe_cloud_team, *site_owners, *(account.user for account in accounts if account.team == team)}
		frappe.db.set_value("User", {"name": ("in", list(users))}, "enabled", 0)

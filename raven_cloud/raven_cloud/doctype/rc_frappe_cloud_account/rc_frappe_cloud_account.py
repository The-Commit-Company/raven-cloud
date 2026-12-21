# Copyright (c) 2026, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

import hashlib

from frappe.model.document import Document


class RCFrappeCloudAccount(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		key: DF.Data | None
		site: DF.Data | None
		team: DF.Data
		team_is_slug: DF.Check
		user: DF.Link
	# end: auto-generated types

	def validate(self):
		# Set on every save, so the team and site stay unique when the exchange changes the team.
		self.key = account_key(self.team, self.site)


def account_key(team: str, site: str | None) -> str:
	"""The same team and site give the same key. Hashed, because the team and the site together
	can be longer than the field."""
	return hashlib.sha256(f"{team}\n{site or ''}".encode()).hexdigest()[:32]

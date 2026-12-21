# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime

from raven_cloud.raven_cloud.doctype.rc_push_notification_weekly_summary.rc_push_notification_weekly_summary import (
	LOG,
	SUMMARY,
	get_weeks_with_logs,
)
from raven_cloud.utils import log_clearing


class RCPushNotificationLog(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		failed_tokens: DF.Int
		failure_reasons: DF.SmallText | None
		number_of_messages: DF.Int
		number_of_tokens: DF.Int
		site: DF.Link
		success_tokens: DF.Int
		user: DF.Link
	# end: auto-generated types

	@staticmethod
	def clear_old_logs(days: int = 30) -> None:
		"""Delete the logs older than the days whose week has a summary for their site.

		Frappe calls this each night with the days in Log Settings. See `raven_cloud.utils.log_clearing`."""
		cutoff = log_clearing.get_cutoff(days)
		stop_at = log_clearing.stop_time()

		for week_start, week_end in get_weeks_with_logs(before=cutoff):
			summarised_sites = frappe.get_all(
				SUMMARY, filters={"week_start_date": week_start, "site": ("is", "set")}, pluck="site"
			)
			if not summarised_sites:
				continue

			filters = [
				["creation", ">=", get_datetime(week_start)],
				# The week that holds the cutoff is deleted up to the cutoff only.
				["creation", "<", min(get_datetime(add_to_date(week_end, days=1)), cutoff)],
				["site", "in", summarised_sites],
			]
			if not log_clearing.delete_in_batches(LOG, filters, stop_at):
				return

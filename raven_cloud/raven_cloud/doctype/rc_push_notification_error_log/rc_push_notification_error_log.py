# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from raven_cloud.utils import log_clearing


class RCPushNotificationErrorLog(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		error_response: DF.LongText | None
		error_traceback: DF.LongText | None
		site: DF.Link | None
		user: DF.Link
	# end: auto-generated types

	@staticmethod
	def clear_old_logs(days: int = 30) -> None:
		"""Delete the error logs older than the days.

		Frappe calls this each night with the days in Log Settings. See `raven_cloud.utils.log_clearing`.
		Nothing is counted from an error log, so unlike the push logs it does not wait for a weekly summary."""
		filters = [["creation", "<", log_clearing.get_cutoff(days)]]
		log_clearing.delete_in_batches("RC Push Notification Error Log", filters, log_clearing.stop_time())

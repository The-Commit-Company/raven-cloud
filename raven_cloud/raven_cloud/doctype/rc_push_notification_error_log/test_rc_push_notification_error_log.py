# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and Contributors
# See license.txt

from itertools import pairwise
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, getdate

from raven_cloud.raven_cloud.doctype.rc_push_notification_error_log.rc_push_notification_error_log import (
	RCPushNotificationErrorLog,
)
from raven_cloud.utils import log_clearing

ERROR_LOG = "RC Push Notification Error Log"


class TestClearOldLogs(IntegrationTestCase):
	"""An error log says how a send failed as a whole, and the older ones hold the messages of that
	send too. Each night Frappe clears those older than the days in Log Settings, with its own logs.

	Frappe commits at the end, and until then a send can wait on the deleted rows to write its log.
	So a night deletes in batches and for a short time only. The push logs are deleted the same way."""

	def setUp(self):
		super().setUp()
		# Frappe commits when the logs are cleared. The test keeps its rows in one transaction instead.
		commit = patch.object(frappe.db, "commit")
		self.commit = commit.start()
		self.addCleanup(commit.stop)
		# The logs of this test only: the site's table may hold others.
		self.marker = f"rc-error-log-test-{frappe.generate_hash(length=8)}"

	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def create_error_log(self, days_ago: int) -> str:
		log = frappe.get_doc(
			{"doctype": ERROR_LOG, "user": "Administrator", "error_traceback": self.marker}
		).insert(ignore_permissions=True)
		# Noon, so that a log is never on the edge of its day.
		created_on = get_datetime(add_days(getdate(), -days_ago)).replace(hour=12)
		frappe.db.set_value(ERROR_LOG, log.name, "creation", created_on, update_modified=False)
		return log.name

	def logs_left(self) -> list[str]:
		return frappe.get_all(ERROR_LOG, {"error_traceback": self.marker}, pluck="name", order_by="creation asc")

	def test_an_old_error_log_is_deleted_and_a_recent_one_is_kept(self):
		self.create_error_log(days_ago=31)
		kept = self.create_error_log(days_ago=29)

		RCPushNotificationErrorLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [kept])

	def test_the_days_to_keep_are_the_ones_given(self):
		self.create_error_log(days_ago=18)
		kept = self.create_error_log(days_ago=12)

		RCPushNotificationErrorLog.clear_old_logs(days=14)

		self.assertEqual(self.logs_left(), [kept])

	def test_the_error_logs_are_deleted_in_batches(self):
		for _ in range(5):
			self.create_error_log(days_ago=40)

		with patch.object(log_clearing, "BATCH_SIZE", 2), patch.object(
			frappe.db, "delete", wraps=frappe.db.delete
		) as delete:
			RCPushNotificationErrorLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [])
		# At least batches of 2, 2 and 1: the site's table may hold other old logs.
		self.assertGreaterEqual(delete.call_count, 3)
		# Frappe commits once the logs are cleared: the cleanup itself never does.
		self.commit.assert_not_called()

	def test_each_batch_is_read_from_where_the_last_one_ended(self):
		"""Rows deleted earlier in the night are still in the index until Frappe commits. A batch
		that started at the oldest log again would read past all of them."""
		for days_ago in range(40, 45):
			self.create_error_log(days_ago=days_ago)
		reads = []

		def get_all(doctype, **arguments):
			rows = real_get_all(doctype, **arguments)
			if doctype == ERROR_LOG and "limit" in arguments:
				reads.append((arguments["filters"], rows))
			return rows

		real_get_all = frappe.get_all
		with patch.object(log_clearing, "BATCH_SIZE", 2), patch.object(frappe, "get_all", side_effect=get_all):
			RCPushNotificationErrorLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [])
		self.assertGreaterEqual(len(reads), 3)
		for (_, earlier_rows), (filters, _) in pairwise(reads):
			self.assertIn(["creation", ">=", earlier_rows[-1][1]], filters)

	def test_the_cleanup_stops_when_its_time_is_up(self):
		"""What is left is deleted the next night."""
		for _ in range(5):
			self.create_error_log(days_ago=400)

		with patch.object(log_clearing, "BATCH_SIZE", 2), patch.object(log_clearing, "MAX_SECONDS", 0), patch.object(
			frappe.db, "delete", wraps=frappe.db.delete
		) as delete:
			RCPushNotificationErrorLog.clear_old_logs(days=30)

		self.assertEqual(delete.call_count, 1)

	def test_frappe_clears_the_error_logs_with_its_own(self):
		"""The hook adds the error logs to Log Settings with 30 days, and Frappe's nightly clean-up
		deletes them and commits."""
		self.create_error_log(days_ago=40)
		kept = self.create_error_log(days_ago=29)
		frappe.client_cache.delete_value("app_hooks")
		settings = frappe.get_doc("Log Settings")
		settings.logs_to_clear = []

		settings.add_default_logtypes()
		# Only these logs: the test clears no other log of the site.
		settings.logs_to_clear = [entry for entry in settings.logs_to_clear if entry.ref_doctype == ERROR_LOG]
		self.assertEqual([entry.days for entry in settings.logs_to_clear], [30])
		settings.clear_logs()

		self.assertEqual(self.logs_left(), [kept])
		self.commit.assert_called_once()

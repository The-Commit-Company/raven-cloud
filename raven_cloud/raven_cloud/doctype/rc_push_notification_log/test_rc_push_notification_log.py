# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, getdate

from raven_cloud.raven_cloud.doctype.rc_push_notification_log import rc_push_notification_log as log_module
from raven_cloud.raven_cloud.doctype.rc_push_notification_log.rc_push_notification_log import cleanup_old_logs
from raven_cloud.raven_cloud.doctype.rc_push_notification_weekly_summary.rc_push_notification_weekly_summary import (
	_get_week_range,
)


class TestCleanupOldLogs(IntegrationTestCase):
	"""Each night the logs older than 30 days are deleted, once their week has a summary for the
	site. They go in small batches, so that the sends of that night can still write their logs."""

	def setUp(self):
		super().setUp()
		self.site = self.create_site()
		# The cleanup commits after each batch. The test keeps its rows in one transaction instead.
		commit = patch.object(frappe.db, "commit")
		self.commit = commit.start()
		self.addCleanup(commit.stop)

	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def create_site(self) -> str:
		site = f"rc-cleanup-{frappe.generate_hash(length=8)}.test"
		frappe.get_doc({"doctype": "RC Site", "site": site}).insert(ignore_permissions=True)
		return site

	def create_log(self, days_ago: int, site: str | None = None) -> str:
		log = frappe.get_doc(
			{
				"doctype": "RC Push Notification Log",
				"user": "Administrator",
				"site": site or self.site,
				"number_of_messages": 1,
				"number_of_tokens": 1,
			}
		).insert(ignore_permissions=True)
		# Noon, so that a log is never on the edge of its day.
		created_on = get_datetime(add_days(getdate(), -days_ago)).replace(hour=12)
		frappe.db.set_value("RC Push Notification Log", log.name, "creation", created_on, update_modified=False)
		return log.name

	def create_summary(self, days_ago: int, site: str | None = None) -> None:
		"""The summary of the week that the day is in."""
		week_start, week_end = _get_week_range(add_days(getdate(), -days_ago))
		frappe.get_doc(
			{
				"doctype": "RC Push Notification Weekly Summary",
				"site": site or self.site,
				"week_start_date": week_start,
				"week_end_date": week_end,
			}
		).insert(ignore_permissions=True)

	def logs_left(self, site: str | None = None) -> list[str]:
		return frappe.get_all("RC Push Notification Log", {"site": site or self.site}, pluck="name")

	def test_an_old_log_with_a_summary_is_deleted(self):
		self.create_log(days_ago=40)
		self.create_summary(days_ago=40)

		cleanup_old_logs()

		self.assertEqual(self.logs_left(), [])

	def test_a_log_of_the_last_30_days_is_kept(self):
		log = self.create_log(days_ago=29)
		self.create_summary(days_ago=29)

		cleanup_old_logs()

		self.assertEqual(self.logs_left(), [log])

	def test_an_old_log_without_a_summary_is_kept(self):
		log = self.create_log(days_ago=40)
		# The summary of another week, and the summary of the same week for another site.
		self.create_summary(days_ago=80)
		other_site = self.create_site()
		self.create_summary(days_ago=40, site=other_site)

		cleanup_old_logs()

		self.assertEqual(self.logs_left(), [log])

	def test_only_the_days_before_the_last_30_are_deleted_from_a_week(self):
		"""A log from exactly 30 days back is kept: the week that holds that day is cut in two."""
		old = [self.create_log(days_ago=days) for days in range(30, 37)]
		recent = [self.create_log(days_ago=days) for days in range(23, 30)]
		self.create_summary(days_ago=30)
		self.create_summary(days_ago=36)
		self.create_summary(days_ago=23)

		cleanup_old_logs()

		self.assertEqual(sorted(self.logs_left()), sorted([*recent, old[0]]))

	def test_the_logs_are_deleted_in_batches(self):
		for _ in range(5):
			self.create_log(days_ago=40)
		self.create_summary(days_ago=40)

		with patch.object(log_module, "BATCH_SIZE", 2):
			cleanup_old_logs()

		self.assertEqual(self.logs_left(), [])
		# Batches of 2, 2 and 1: each is committed, so no batch holds its rows for long.
		self.assertEqual(self.commit.call_count, 3)

	def test_the_cleanup_stops_when_its_time_is_up(self):
		"""What is left is deleted the next night."""
		for _ in range(5):
			self.create_log(days_ago=40)
		self.create_summary(days_ago=40)

		with patch.object(log_module, "BATCH_SIZE", 2), patch.object(log_module, "MAX_SECONDS", 0):
			cleanup_old_logs()

		self.assertEqual(len(self.logs_left()), 3)

	def test_the_logs_of_other_sites_and_weeks_are_deleted_too(self):
		other_site = self.create_site()
		self.create_log(days_ago=40)
		self.create_log(days_ago=75)
		self.create_log(days_ago=40, site=other_site)
		for days_ago, site in ((40, self.site), (75, self.site), (40, other_site)):
			self.create_summary(days_ago=days_ago, site=site)

		cleanup_old_logs()

		self.assertEqual(self.logs_left(), [])
		self.assertEqual(self.logs_left(other_site), [])

	def test_a_failure_is_not_hidden(self):
		"""The scheduler marks a job that raises as failed and keeps its traceback."""
		self.create_log(days_ago=40)
		self.create_summary(days_ago=40)

		with patch.object(frappe.db, "delete", side_effect=frappe.QueryTimeoutError), self.assertRaises(
			frappe.QueryTimeoutError
		):
			cleanup_old_logs()

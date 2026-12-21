# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, getdate

from raven_cloud.raven_cloud.doctype.rc_push_notification_log.rc_push_notification_log import (
	RCPushNotificationLog,
)
from raven_cloud.raven_cloud.doctype.rc_push_notification_weekly_summary.rc_push_notification_weekly_summary import (
	LOG,
	SUMMARY,
	_get_week_range,
)
from raven_cloud.utils import log_clearing


class TestClearOldLogs(IntegrationTestCase):
	"""Each night Frappe clears the logs with its own: those older than the days in Log Settings are
	deleted, once their week has a summary for the site. The error log's tests cover how a night
	deletes: in batches, and for a short time only."""

	def setUp(self):
		super().setUp()
		self.site = self.create_site()
		# Frappe commits when the logs are cleared. The test keeps its rows in one transaction instead.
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
				"doctype": LOG,
				"user": "Administrator",
				"site": site or self.site,
				"number_of_messages": 1,
				"number_of_tokens": 1,
			}
		).insert(ignore_permissions=True)
		# Noon, so that a log is never on the edge of its day.
		created_on = get_datetime(add_days(getdate(), -days_ago)).replace(hour=12)
		frappe.db.set_value(LOG, log.name, "creation", created_on, update_modified=False)
		return log.name

	def create_summary(self, days_ago: int, site: str | None = None) -> None:
		"""The summary of the week that the day is in. Two days of a test can be in one week."""
		week_start, week_end = _get_week_range(add_days(getdate(), -days_ago))
		site = site or self.site
		if frappe.db.exists(SUMMARY, {"site": site, "week_start_date": week_start}):
			return
		frappe.get_doc(
			{
				"doctype": SUMMARY,
				"site": site,
				"week_start_date": week_start,
				"week_end_date": week_end,
			}
		).insert(ignore_permissions=True)

	def logs_left(self, site: str | None = None) -> list[str]:
		return frappe.get_all(LOG, {"site": site or self.site}, pluck="name")

	def test_an_old_log_with_a_summary_is_deleted(self):
		self.create_log(days_ago=40)
		self.create_summary(days_ago=40)

		RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [])

	def test_an_old_log_without_a_summary_is_kept(self):
		log = self.create_log(days_ago=40)
		# The summary of another week, and the summary of the same week for another site.
		self.create_summary(days_ago=80)
		other_site = self.create_site()
		self.create_summary(days_ago=40, site=other_site)

		RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [log])

	def test_only_the_days_before_the_last_30_are_deleted_from_a_week(self):
		"""A log from exactly 30 days back is kept: the week that holds that day is cut in two."""
		old = [self.create_log(days_ago=days) for days in range(30, 37)]
		recent = [self.create_log(days_ago=days) for days in range(23, 30)]
		self.create_summary(days_ago=30)
		self.create_summary(days_ago=36)
		self.create_summary(days_ago=23)

		RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(sorted(self.logs_left()), sorted([*recent, old[0]]))

	def test_the_logs_of_other_sites_and_weeks_are_deleted_too(self):
		other_site = self.create_site()
		self.create_log(days_ago=40)
		self.create_log(days_ago=75)
		self.create_log(days_ago=40, site=other_site)
		for days_ago, site in ((40, self.site), (75, self.site), (40, other_site)):
			self.create_summary(days_ago=days_ago, site=site)

		RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [])
		self.assertEqual(self.logs_left(other_site), [])

	def test_a_night_that_runs_out_of_time_leaves_the_later_weeks_to_the_next_night(self):
		self.create_log(days_ago=75)
		later = self.create_log(days_ago=40)
		self.create_summary(days_ago=75)
		self.create_summary(days_ago=40)

		with patch.object(log_clearing, "MAX_SECONDS", 0):
			RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(self.logs_left(), [later])

	def test_only_the_weeks_that_still_hold_old_logs_are_looked_at(self):
		"""The summaries grow by a week every week. A night's work must not grow with them."""
		self.create_log(days_ago=40)
		for days_ago in (40, 75, 110):
			self.create_summary(days_ago=days_ago)

		with patch.object(log_clearing, "delete_in_batches", wraps=log_clearing.delete_in_batches) as delete:
			RCPushNotificationLog.clear_old_logs(days=30)

		self.assertEqual(delete.call_count, 1)
		self.assertEqual(self.logs_left(), [])

	def test_the_days_to_keep_are_the_ones_given(self):
		"""Log Settings holds the days, and whoever manages the site can change them there."""
		kept = self.create_log(days_ago=12)
		self.create_log(days_ago=18)
		self.create_summary(days_ago=12)
		self.create_summary(days_ago=18)

		RCPushNotificationLog.clear_old_logs(days=14)

		self.assertEqual(self.logs_left(), [kept])

	def test_frappe_clears_the_logs_with_its_own(self):
		"""The hook adds the logs to Log Settings with 30 days, and Frappe's nightly clean-up deletes
		them and commits."""
		old = self.create_log(days_ago=40)
		kept = self.create_log(days_ago=29)
		self.create_summary(days_ago=40)
		self.create_summary(days_ago=29)
		frappe.client_cache.delete_value("app_hooks")
		settings = frappe.get_doc("Log Settings")
		settings.logs_to_clear = []

		settings.add_default_logtypes()
		# Only these logs: the test clears no other log of the site.
		settings.logs_to_clear = [entry for entry in settings.logs_to_clear if entry.ref_doctype == LOG]
		self.assertEqual([entry.days for entry in settings.logs_to_clear], [30])
		settings.clear_logs()

		self.assertNotIn(old, self.logs_left())
		self.assertEqual(self.logs_left(), [kept])
		self.commit.assert_called_once()

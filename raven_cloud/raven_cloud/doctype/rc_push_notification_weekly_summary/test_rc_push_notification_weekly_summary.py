# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and Contributors
# See license.txt

from unittest.mock import call, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, getdate, now_datetime

from raven_cloud.raven_cloud.doctype.rc_push_notification_weekly_summary.rc_push_notification_weekly_summary import (
	LOG,
	SUMMARY,
	_get_week_range,
	aggregate_weekly_logs,
	summarise_week,
	trigger_weekly_aggregation,
)


class TestAggregateWeeklyLogs(IntegrationTestCase):
	"""Each Sunday, every finished week that has logs gets a summary for each of its sites. A week
	that an earlier run missed is made up, because the nightly cleanup deletes only summarised logs."""

	def setUp(self):
		super().setUp()
		# Logs that are already on the test site would get summaries too.
		frappe.db.delete(LOG)
		self.site = self.create_site()
		# Each week is a job of its own, which Frappe commits. Here a queued job runs at once.
		for patcher in (
			patch.object(frappe, "enqueue", autospec=True, side_effect=lambda job, week_start, **queue: job(week_start)),
			patch.object(frappe.db, "commit"),
		):
			setattr(self, patcher.attribute, patcher.start())
			self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def create_site(self) -> str:
		site = f"rc-summary-{frappe.generate_hash(length=8)}.test"
		frappe.get_doc({"doctype": "RC Site", "site": site}).insert(ignore_permissions=True)
		return site

	def create_log(self, created_on, site: str | None = None, messages: int = 1, tokens: int = 1) -> None:
		log = frappe.get_doc(
			{
				"doctype": LOG,
				"user": "Administrator",
				"site": site or self.site,
				"number_of_messages": messages,
				"number_of_tokens": tokens,
				"success_tokens": tokens,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(LOG, log.name, "creation", created_on, update_modified=False)

	def week(self, weeks_ago: int) -> tuple:
		"""The first and last day of a week. Week 1 is the last finished week."""
		return _get_week_range(add_days(getdate(), -7 * weeks_ago))

	def midweek(self, weeks_ago: int):
		"""Noon on the fourth day of the week, so that a log is never on the edge of its week."""
		return get_datetime(add_days(self.week(weeks_ago)[0], 3)).replace(hour=12)

	def summary(self, weeks_ago: int, site: str | None = None):
		return frappe.db.get_value(
			SUMMARY,
			{"site": site or self.site, "week_start_date": self.week(weeks_ago)[0]},
			["week_end_date", "logs_processed", "total_messages", "total_tokens", "total_success_tokens"],
			as_dict=True,
		)

	def test_last_week_gets_a_summary_for_each_site(self):
		other_site = self.create_site()
		self.create_log(self.midweek(1), messages=2, tokens=5)
		self.create_log(self.midweek(1), messages=1, tokens=3)
		self.create_log(self.midweek(1), site=other_site)

		aggregate_weekly_logs()

		self.assertEqual(
			self.summary(1),
			{
				"week_end_date": self.week(1)[1],
				"logs_processed": 2,
				"total_messages": 3,
				"total_tokens": 8,
				"total_success_tokens": 8,
			},
		)
		self.assertEqual(self.summary(1, other_site).logs_processed, 1)

	def test_a_week_that_an_earlier_run_missed_gets_its_summary(self):
		self.create_log(self.midweek(12))
		self.create_log(self.midweek(3))
		self.create_log(self.midweek(1))

		aggregate_weekly_logs()

		for weeks_ago in (12, 3, 1):
			self.assertEqual(self.summary(weeks_ago).logs_processed, 1, weeks_ago)

	def test_a_week_with_a_summary_keeps_it(self):
		# The cleanup has deleted most logs of a summarised week, so counting again would be wrong.
		week_start, week_end = self.week(5)
		frappe.get_doc(
			{
				"doctype": SUMMARY,
				"site": self.site,
				"week_start_date": week_start,
				"week_end_date": week_end,
				"logs_processed": 40,
				"total_messages": 90,
			}
		).insert(ignore_permissions=True)
		self.create_log(self.midweek(5))

		aggregate_weekly_logs()

		self.assertEqual(self.summary(5).logs_processed, 40)
		self.assertEqual(self.summary(5).total_messages, 90)
		self.assertEqual(frappe.db.count(SUMMARY, {"site": self.site}), 1)

	def test_a_site_without_a_summary_gets_one_in_a_week_other_sites_have(self):
		other_site = self.create_site()
		week_start, week_end = self.week(2)
		frappe.get_doc(
			{"doctype": SUMMARY, "site": other_site, "week_start_date": week_start, "week_end_date": week_end}
		).insert(ignore_permissions=True)
		self.create_log(self.midweek(2))

		aggregate_weekly_logs()

		self.assertEqual(self.summary(2).logs_processed, 1)

	def test_the_week_that_is_still_running_gets_no_summary(self):
		self.create_log(get_datetime())

		aggregate_weekly_logs()

		self.assertIsNone(self.summary(0))

	def test_a_week_runs_from_its_first_moment_to_its_last(self):
		week_start, week_end = self.week(2)
		self.create_log(get_datetime(week_start))
		self.create_log(get_datetime(week_end).replace(hour=23, minute=59, second=59))
		self.create_log(get_datetime(add_days(week_end, 1)), messages=7)

		aggregate_weekly_logs()

		self.assertEqual(self.summary(2).logs_processed, 2)
		self.assertEqual(self.summary(1).total_messages, 7)

	def test_logs_of_a_site_that_is_gone_are_passed_over(self):
		gone = self.create_site()
		self.create_log(self.midweek(1), site=gone)
		self.create_log(self.midweek(1))
		frappe.db.delete("RC Site", {"name": gone})

		aggregate_weekly_logs()

		self.assertEqual(self.summary(1).logs_processed, 1)
		self.assertFalse(frappe.db.exists(SUMMARY, {"site": gone}))

	def test_the_run_queues_a_job_for_each_week_that_holds_logs_and_does_no_more(self):
		"""Not for the week between them, which has no logs, nor for the week that is still running."""
		self.create_log(now_datetime())
		self.create_log(self.midweek(3))
		self.create_log(self.midweek(1))
		self.enqueue.side_effect = None

		aggregate_weekly_logs()

		self.assertEqual(
			self.enqueue.call_args_list,
			[
				call(
					summarise_week,
					queue="long",
					job_id=f"rc-weekly-summary-{week_start}",
					deduplicate=True,
					week_start=week_start,
				)
				for week_start in (self.week(3)[0], self.week(1)[0])
			],
		)
		self.assertEqual(frappe.db.count(SUMMARY, {"site": self.site}), 0)
		# Frappe commits a job when it ends. The code never commits.
		self.commit.assert_not_called()

	def test_nothing_happens_without_logs(self):
		aggregate_weekly_logs()

		self.assertEqual(frappe.db.count(SUMMARY, {"site": self.site}), 0)

	def test_a_system_manager_can_count_one_week_again(self):
		self.create_log(self.midweek(2), messages=4)
		aggregate_weekly_logs()
		self.create_log(self.midweek(2), messages=6)

		result = trigger_weekly_aggregation(reference_date=str(self.week(2)[0]))

		self.assertEqual(self.summary(2).total_messages, 10)
		self.assertEqual(result["updated"], 1)
		self.assertEqual(result["week_start_date"], self.week(2)[0])

	def test_a_recount_is_started_by_a_post_request_only(self):
		"""A GET request needs no CSRF token, so a link could start one."""
		methods = frappe.allowed_http_methods_for_whitelisted_func[trigger_weekly_aggregation]

		self.assertEqual(list(methods), ["POST"])

	def test_a_week_that_is_still_running_cannot_be_counted_by_hand(self):
		"""Its summary would hold a part of the week, and no later run would complete it."""
		self.create_log(now_datetime())

		with self.assertRaises(frappe.ValidationError):
			trigger_weekly_aggregation(reference_date=str(getdate()))

		self.assertEqual(frappe.db.count(SUMMARY, {"site": self.site}), 0)

	def test_a_recount_keeps_a_summary_whose_logs_were_cleared_since(self):
		"""What is left of the week is less than the week."""
		self.create_log(self.midweek(2), messages=4)
		self.create_log(self.midweek(2), messages=6)
		aggregate_weekly_logs()
		frappe.db.delete(LOG, {"site": self.site, "number_of_messages": 6})

		result = trigger_weekly_aggregation(reference_date=str(self.week(2)[0]))

		self.assertEqual(self.summary(2).total_messages, 10)
		self.assertEqual((result["updated"], result["skipped"]), (0, 1))

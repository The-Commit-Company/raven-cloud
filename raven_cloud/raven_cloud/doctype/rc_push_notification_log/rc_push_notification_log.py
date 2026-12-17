# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

import time

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, getdate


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

	pass


KEEP_DAYS = 30
BATCH_SIZE = 2000
# The long queue stops a job after 25 minutes. The cleanup stops itself before that.
MAX_SECONDS = 15 * 60


def cleanup_old_logs():
    """Delete the logs older than 30 days whose week has a summary for their site. Runs each night.

    The logs are deleted a batch at a time and each batch is committed, so rows are locked only
    briefly and the sends of that night can still write their logs. A night that runs out of time
    leaves the rest to the next night. An error is raised, so the scheduler marks the job failed."""
    cutoff = get_datetime(add_to_date(getdate(), days=-KEEP_DAYS))
    stop_at = time.monotonic() + MAX_SECONDS

    for (week_start, week_end), sites in get_summarised_weeks(cutoff).items():
        # The week that holds the cutoff is deleted up to the cutoff only.
        before = min(get_datetime(add_to_date(week_end, days=1)), cutoff)
        while True:
            logs = frappe.get_all(
                "RC Push Notification Log",
                filters=[
                    ["creation", ">=", get_datetime(week_start)],
                    ["creation", "<", before],
                    ["site", "in", sites],
                ],
                pluck="name",
                order_by="creation asc",
                limit=BATCH_SIZE,
            )
            if not logs:
                break

            frappe.db.delete("RC Push Notification Log", {"name": ("in", logs)})
            frappe.db.commit()

            if time.monotonic() >= stop_at:
                return
            if len(logs) < BATCH_SIZE:
                break


def get_summarised_weeks(cutoff) -> dict[tuple, list[str]]:
    """The sites that have a summary, for each week that starts before the cutoff. Oldest first."""
    summaries = frappe.get_all(
        "RC Push Notification Weekly Summary",
        filters={"week_start_date": ("<", cutoff), "week_end_date": ("is", "set"), "site": ("is", "set")},
        fields=["site", "week_start_date", "week_end_date"],
        order_by="week_start_date asc",
    )
    weeks = {}
    for summary in summaries:
        weeks.setdefault((summary.week_start_date, summary.week_end_date), []).append(summary.site)
    return weeks

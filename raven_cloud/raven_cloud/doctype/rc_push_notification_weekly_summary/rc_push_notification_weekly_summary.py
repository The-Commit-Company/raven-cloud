# Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce, Count, Date, Sum
from frappe.utils import (
    add_days,
    add_to_date,
    get_first_day_of_week,
    get_last_day_of_week,
    getdate,
    now_datetime,
)

SUMMARY = "RC Push Notification Weekly Summary"
LOG = "RC Push Notification Log"


class RCPushNotificationWeeklySummary(Document):
    # begin: auto-generated types
    # ruff: noqa

    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        aggregated_on: DF.Datetime | None
        logs_processed: DF.Int
        site: DF.Link | None
        total_failed_tokens: DF.Int
        total_messages: DF.Int
        total_success_tokens: DF.Int
        total_tokens: DF.Int
        week_end_date: DF.Date | None
        week_start_date: DF.Date | None
    # ruff: noqa
    # end: auto-generated types
    pass


def _get_week_range(reference_date=None):
    """The first and last day of the week that holds the date. Without a date, of the last finished week."""
    reference_date = getdate(reference_date or add_to_date(getdate(), days=-7))
    return (
        getdate(get_first_day_of_week(reference_date)),
        getdate(get_last_day_of_week(reference_date)),
    )


def get_weeks_with_logs(before) -> list[tuple]:
    """The first and last day of each week that holds a log from before the time. Oldest first.

    Read from the index on creation alone. The work of the weekly and the nightly job follows
    these weeks, so it does not grow with the weeks that have passed."""
    log = frappe.qb.DocType(LOG)
    days = frappe.qb.from_(log).select(Date(log.creation)).distinct().where(log.creation < before).run(pluck=True)
    return sorted({_get_week_range(day) for day in days})


def aggregate_weekly_logs() -> None:
    """Queue a job for every finished week that holds logs. Runs each Sunday.

    Not for last week alone, so a week that an earlier run missed is made up. The nightly cleanup
    deletes only summarised logs, so without that the logs of a missed week would stay for good.

    A week is a job of its own, so Frappe commits it by itself, tries it again when the database is
    busy, and marks only that week failed when it fails."""
    _, last_week_end = _get_week_range()
    for week_start, _ in get_weeks_with_logs(before=add_days(last_week_end, 1)):
        frappe.enqueue(
            summarise_week,
            queue="long",
            job_id=f"rc-weekly-summary-{week_start}",
            deduplicate=True,
            week_start=week_start,
        )


def summarise_week(week_start, count_again: bool = False) -> dict:
    """Create the week's summary for each site that has logs in it and no summary yet. One job.

    A summary that exists is left as it is, because the cleanup may have deleted logs of its week
    since. It is counted again only when a System Manager asks for that week."""
    week_start, week_end = _get_week_range(week_start)
    stats = {
        "week_start_date": week_start,
        "week_end_date": week_end,
        "sites_with_logs": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
    }

    # A range of creation, not DATE(creation), so that the index on creation is used.
    log = frappe.qb.DocType(LOG)
    totals_by_site = (
        frappe.qb.from_(log)
        .select(
            log.site,
            Count("*").as_("logs_processed"),
            Sum(log.number_of_messages).as_("total_messages"),
            Sum(log.number_of_tokens).as_("total_tokens"),
            Sum(Coalesce(log.success_tokens, 0)).as_("total_success_tokens"),
            Sum(Coalesce(log.failed_tokens, 0)).as_("total_failed_tokens"),
        )
        .where((log.creation >= week_start) & (log.creation < add_days(week_end, 1)))
        .groupby(log.site)
        .run(as_dict=True)
    )
    stats["sites_with_logs"] = len(totals_by_site)
    if not totals_by_site:
        return stats

    sites = [row.site for row in totals_by_site]
    registered = set(frappe.get_all("RC Site", filters={"name": ("in", sites)}, pluck="name"))
    summaries = dict(
        frappe.get_all(SUMMARY, filters={"week_start_date": week_start}, fields=["site", "name"], as_list=True)
    )

    for row in totals_by_site:
        site = row.pop("site")
        if site not in registered:
            # A summary links to its site, so the logs of a site that is gone get none.
            stats["skipped"] += 1
            continue

        totals = {field: value or 0 for field, value in row.items()}
        if site not in summaries:
            frappe.get_doc(
                {
                    "doctype": SUMMARY,
                    "site": site,
                    "week_start_date": week_start,
                    "week_end_date": week_end,
                    "aggregated_on": now_datetime(),
                    **totals,
                }
            ).insert()
            stats["created"] += 1
        elif count_again:
            summary = frappe.get_doc(SUMMARY, summaries[site])
            if totals["logs_processed"] < summary.logs_processed:
                # The cleanup has deleted logs of the week since. What is left is less than the week.
                stats["skipped"] += 1
                continue
            summary.update({"aggregated_on": now_datetime(), **totals}).save()
            stats["updated"] += 1

    return stats


@frappe.whitelist(methods=["POST"])
def trigger_weekly_aggregation(reference_date: str | None = None) -> dict:
    """Count the week of the date again for every site, and return what was done."""
    frappe.only_for("System Manager")
    week_start, week_end = _get_week_range(reference_date)
    if week_end >= getdate():
        # Its summary would hold a part of the week, and the weekly run leaves a summary as it is.
        frappe.throw(frappe._("The week of {0} has not ended yet.").format(week_start))
    return summarise_week(week_start, count_again=True)

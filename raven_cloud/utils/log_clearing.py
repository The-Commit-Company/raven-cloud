"""What the push logs share when Frappe clears them each night.

The hook `default_log_clearing_doctypes` puts both log types in Log Settings. Each night Frappe calls
`clear_old_logs` of each type with the days set there, and commits when it returns. Until that commit
the deleted rows stay locked, and a send whose log lands beside one of them waits. So a night deletes
a batch at a time and by ID, and stops when its time is up. The next night goes on from there. An
error is raised, so the scheduler marks Frappe's clean-up job failed."""

import time
from datetime import datetime

import frappe
from frappe.utils import add_to_date, get_datetime, getdate

BATCH_SIZE = 2000
# How long one night may hold its deleted rows locked, for each log type. A write that waits on
# them fails after the database's lock wait limit, which is 50 seconds on prod. Prod deletes about
# 10,000 push logs a second.
MAX_SECONDS = 20


def get_cutoff(days: int) -> datetime:
	"""The start of the day that many days ago. Logs from before it are old."""
	return get_datetime(add_to_date(getdate(), days=-days))


def stop_time() -> float:
	"""When a cleanup that starts now has to stop, on the clock of `time.monotonic`."""
	return time.monotonic() + MAX_SECONDS


def delete_in_batches(doctype: str, filters: list, stop_at: float) -> bool:
	"""Delete the rows that match, oldest first. False when the time was up before the end.

	Each batch is read from where the last one ended. The rows deleted so far stay in the index
	until Frappe commits, and a batch that started at the oldest row again would read past all
	of them: for 200,000 rows that is 26 seconds against 6."""
	after = []
	while True:
		rows = frappe.get_all(
			doctype,
			filters=filters + after,
			fields=["name", "creation"],
			order_by="creation asc",
			limit=BATCH_SIZE,
			as_list=True,
		)
		if not rows:
			return True

		frappe.db.delete(doctype, {"name": ("in", [name for name, creation in rows])})

		if time.monotonic() >= stop_at:
			return False
		if len(rows) < BATCH_SIZE:
			return True
		# Not ">": more rows than a batch holds can have the same time.
		after = [["creation", ">=", rows[-1][1]]]

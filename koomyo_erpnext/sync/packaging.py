"""Packaging used by orders: Pizza Box, sachets, napkins, spoons.

Koomyo writes packaging as separate stock movements with reason `packaging` (negative when an order takes it,
positive when a cancel gives it back), `reference_id` the order id. They are NOT in `GET /stock-usage`, in the
`stock.usage_daily` event or in an order's `order_deduction` movements, and no event announces them, so neither
Stock Deduction mode (Daily, Per Order) books them: left alone, the packaging Items' stock would only ever go up.

So they are polled: `GET /stock-movements?kind=system&reason=packaging&created_after=<position>`. Each order's
packaging in one poll becomes one Event Log row (`koomyo.packaging`), so it can be seen, retried and rehearsed
like any other event, and is booked as one Stock Entry: a Material Issue for what the order took (to the Cost of
Goods Sold Account, like the ingredients) or a Material Receipt, at Koomyo's cost, for what a cancel gave back.

Never twice: an event's id is the order and a fingerprint of its movement ids (a poll that reads the same movements
again makes the same event), and a movement already booked by an earlier event is left out, so a later extra
movement for the same order books only itself. A movement dated before the Warehouse's opening stock date is
skipped, as for every other stock event. Switch: Book Packaging Used (Sync Stock tab), off by default.
"""

import hashlib
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import flt, get_datetime

from koomyo_erpnext.client import KoomyoClient
from koomyo_erpnext.exceptions import Fatal, KoomyoAPIError, Skipped
from koomyo_erpnext.sync.common import find_existing, money
from koomyo_erpnext.sync.events import enqueue_processing, handles, store_event
from koomyo_erpnext.sync.stock import (
	STOCK_SCOPES,
	account_setting,
	add_line,
	check_opening_date,
	location_warehouse,
	new_stock_entry,
	submit_entry,
)

TYPE = "koomyo.packaging"
REASON = "packaging"
# Read a little before the saved position: a movement written a moment after one already read is not missed.
OVERLAP = timedelta(minutes=5)


def fingerprint(ids: list[str]) -> str:
	return hashlib.sha1("|".join(sorted(ids)).encode()).hexdigest()[:12]


def packaging_movements(rows) -> list[dict]:
	"""Only real packaging movements: a list that ignored the filters would otherwise book sales and receipts."""
	return [
		m
		for m in rows
		if m.get("reason") == REASON and m.get("id") and m.get("reference_id") and m.get("ingredient_id")
	]


def group_by_order(movements: list[dict]) -> dict[tuple[str, bool], list[dict]]:
	"""{(order id, is a give-back): its movements}: what an order took and what a cancel gave back are separate entries."""
	groups: dict[tuple[str, bool], list[dict]] = {}
	for movement in movements:
		change = money(movement.get("quantity_change"), "quantity_change")
		if change == 0:
			continue
		groups.setdefault((movement["reference_id"], change > 0), []).append(movement)
	return groups


def event_for(connection, order_id: str, restore: bool, movements: list[dict]) -> dict:
	ids = [m["id"] for m in movements]
	newest = max((m.get("created_at") or "" for m in movements), default="")
	return {
		"id": f"packaging:{order_id}:{'restore' if restore else 'used'}:{fingerprint(ids)}",
		"type": TYPE,
		"seq": 0,
		"tenant_id": connection.tenant_id,
		"created": newest,
		"business_date": movements[0].get("business_date"),
		"branch_id": (movements[0].get("location") or {}).get("id"),
		"entity": {"type": "order", "id": order_id},
		"data": {"order_id": order_id, "restore": restore, "movements": movements},
	}


# ------------------------------------------------------------------ the poll


def sync_packaging(connection_name: str, client: KoomyoClient | None = None) -> dict:
	"""Read the packaging movements since the saved position and queue one event per order (and direction)."""
	connection = frappe.get_doc("Koomyo Connection", connection_name)
	summary = {"read": 0, "queued": 0, "skipped_old": 0}
	if not (
		connection.enabled
		and connection.sync_stock
		and connection.get("sync_packaging")
		and connection.tenant_id
	):
		return summary
	if connection.status == "Needs Re-sync":
		return summary
	start = connection.get("packaging_cursor") or (
		f"{connection.stock_start_date}T00:00:00Z" if connection.stock_start_date else None
	)
	if not start:
		return summary  # without an opening stock date there is no safe place to begin
	since = (get_datetime(start.replace("Z", "+00:00")) - OVERLAP).strftime("%Y-%m-%dT%H:%M:%SZ")
	client = client or KoomyoClient.for_connection(connection)
	rows = []
	try:
		for row in client.iter_list(
			"/stock-movements", {"kind": "system", "reason": REASON, "created_after": since, "limit": 500}
		):
			summary["read"] += 1
			rows.append(row)
	except KoomyoAPIError as e:
		summary["error"] = str(e)[:300]
		return summary
	movements = packaging_movements(rows)
	newest = connection.get("packaging_cursor")
	for (order_id, restore), group in group_by_order(movements).items():
		_name, created = store_event(connection, event_for(connection, order_id, restore, group), "Feed")
		summary["queued"] += 1 if created else 0
	for movement in movements:
		at = movement.get("created_at")
		if at and (
			not newest
			or get_datetime(at.replace("Z", "+00:00")) > get_datetime(newest.replace("Z", "+00:00"))
		):
			newest = at
	if newest and newest != connection.get("packaging_cursor"):
		connection.db_set("packaging_cursor", newest, update_modified=False)
	frappe.db.commit()
	if summary["queued"]:
		enqueue_processing(connection_name)
	return summary


# ------------------------------------------------------------------ the booking


def already_booked(connection, movement_id: str) -> bool:
	"""This movement is in an earlier Done event of the same connection (so it is never booked twice)."""
	return bool(
		frappe.db.exists(
			"Koomyo Event Log",
			{
				"connection": connection.name,
				"event_type": TYPE,
				"status": "Done",
				"payload": ("like", f'%"id": "{movement_id}"%'),  # exactly this id, not "m10" for "m1"
			},
		)
	)


def order_facts(connection, order_id: str) -> dict:
	"""The order's readable number and business day, from its invoice when it is booked here."""
	row = frappe.db.get_value(
		"Sales Invoice",
		{"koomyo_connection": connection.name, "koomyo_id": order_id, "is_return": 0, "docstatus": 1},
		["koomyo_number", "koomyo_business_day"],
		as_dict=True,
	)
	return row or frappe._dict()


@handles(TYPE, switch="sync_packaging", scopes=STOCK_SCOPES)
def on_packaging(event: dict, connection):
	data = event["data"]
	order_id, restore = data.get("order_id"), bool(data.get("restore"))
	movements = packaging_movements(data.get("movements") or [])
	if not order_id or not movements:
		raise Fatal(_("Koomyo sent packaging with no order or no movements."))
	koomyo_id = event["id"]
	existing = find_existing("Stock Entry", connection, koomyo_id)
	if existing:
		return ("Stock Entry", existing)
	movements = [m for m in movements if not already_booked(connection, m["id"])]
	if not movements:
		raise Skipped(_("The packaging of order {0} was already booked.").format(order_id))
	check_opening_date(connection, {"business_date": movements[0].get("business_date")})

	cogs = account_setting(connection, "cogs_account", _("Cost of Goods Sold Account"))
	totals: dict[tuple, dict] = {}
	for movement in movements:
		warehouse, branch = location_warehouse(
			connection, movement.get("location"), (movement.get("location") or {}).get("id")
		)
		line = totals.setdefault(
			(movement["ingredient_id"], warehouse),
			{"line": movement, "warehouse": warehouse, "branch": branch, "qty": 0},
		)
		line["qty"] += money(movement.get("quantity_change"), "quantity_change")

	facts = order_facts(connection, order_id)
	record = {
		"business_date": movements[0].get("business_date"),
		"created_at": movements[0].get("created_at"),
		"number": facts.get("koomyo_number"),
		"business_day": str(facts.koomyo_business_day) if facts.get("koomyo_business_day") else None,
	}
	entry = new_stock_entry(
		connection,
		"Material Receipt" if restore else "Material Issue",
		record,
		koomyo_id,
		(movements[0].get("location") or {}).get("id"),
	)
	entry.remarks = _("Koomyo order {0}: packaging {1}.").format(
		facts.get("koomyo_number") or order_id, _("put back after cancelling") if restore else _("used")
	)
	for line in totals.values():
		qty = line["qty"] if restore else -line["qty"]  # what an order takes is a negative change
		if qty <= 0:
			continue
		if restore:
			add_line(
				entry,
				connection,
				line["line"],
				flt(str(qty), 6),
				target=line["warehouse"],
				rate_text=line["line"].get("unit_cost"),
				expense=cogs,
				branch=line["branch"],
			)
		else:
			add_line(
				entry,
				connection,
				line["line"],
				flt(str(qty), 6),
				source=line["warehouse"],
				expense=cogs,
				branch=line["branch"],
			)
	return submit_entry(entry, _("The order's packaging movements net to nothing."))

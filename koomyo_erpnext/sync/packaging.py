"""Packaging used by orders: Pizza Box, sachets, napkins, spoons (event `stock.packaging_used`).

Docs: events/stock#stockpackaging_used, OpenAPI GET /stock-usage (`packaging`, `packaging_total_cost`).

Koomyo sends one `stock.packaging_used` event when an order takes packaging (`kind: used`) or gives it back
(`kind: returned`, a cancel), with extra events for boxes added by hand. Its lines are always positive. Packaging is not
in the food totals of `GET /stock-usage` or `stock.usage_daily` (its own `packaging` section there), nor in an order's
`order_deduction` movements. Koomyo's rule: use either this event or the daily packaging section, never both. The
events feed is the record, so this event covers downtime too; the daily section is therefore left alone.

Each event is one Stock Entry: a Material Issue for `used` (to the Cost of Goods Sold Account, like the ingredients),
a Material Receipt at Koomyo's cost for `returned`. The Stock Entry carries the order's Koomyo Number. A replay of the
event changes nothing, and Retry books it once a missing mapping (a unit, a Warehouse) exists. A packaging event dated
before the Opening Stock Date is skipped, as for every other stock event. Switch: Book Packaging Used, off by default.
"""

import frappe
from frappe import _
from frappe.utils import flt

from koomyo_erpnext.exceptions import Fatal, Skipped
from koomyo_erpnext.sync.common import find_existing, money
from koomyo_erpnext.sync.events import handles
from koomyo_erpnext.sync.stock import (
	STOCK_SCOPES,
	account_setting,
	add_line,
	check_opening_date,
	location_warehouse,
	new_stock_entry,
	submit_entry,
)

TYPE = "stock.packaging_used"
KINDS = ("used", "returned")


def order_day(connection, order_id: str):
	"""The order's business day from its invoice, when it is booked here (never worked out)."""
	return frappe.db.get_value(
		"Sales Invoice",
		{"koomyo_connection": connection.name, "koomyo_id": order_id, "is_return": 0, "docstatus": 1},
		"koomyo_business_day",
	)


@handles(TYPE, switch="sync_packaging", scopes=STOCK_SCOPES)
def on_packaging_used(event: dict, connection):
	data = event["data"]
	if data.get("object") != "packaging_use" or not data.get("order_id"):
		raise Fatal(_("Koomyo sent something that is not a packaging use."))
	kind = data.get("kind")
	if kind not in KINDS:
		raise Fatal(_("Koomyo sent packaging of the kind {0!r}.").format(kind))
	restore = kind == "returned"
	koomyo_id = f"packaging:{event['id']}"
	existing = find_existing("Stock Entry", connection, koomyo_id)
	if existing:
		return ("Stock Entry", existing)
	lines = [line for line in data.get("lines") or [] if line.get("ingredient_id")]
	if not lines:
		raise Skipped(_("Koomyo sent no packaging lines for order {0}.").format(data.get("order_number")))
	check_opening_date(connection, {"business_date": event.get("business_date")})

	cogs = account_setting(connection, "cogs_account", _("Cost of Goods Sold Account"))
	warehouse, branch = location_warehouse(connection, data.get("location"), data.get("branch_id"))
	day = order_day(connection, data["order_id"])
	record = {
		"business_date": event.get("business_date"),
		"created_at": event.get("created"),
		"number": data.get("order_number"),
		"business_day": str(day) if day else None,
	}
	entry = new_stock_entry(
		connection,
		"Material Receipt" if restore else "Material Issue",
		record,
		koomyo_id,
		data.get("branch_id"),
	)
	entry.remarks = _("Koomyo order {0}: packaging {1}.").format(
		data.get("order_number") or data["order_id"],
		_("put back after cancelling") if restore else _("used"),
	)
	totals: dict[str, dict] = {}
	for line in lines:
		qty = money(line.get("quantity"), "quantity")
		if qty < 0:
			raise Fatal(
				_("Packaging line {0} has a negative quantity: Koomyo's lines are always positive.").format(
					line.get("ingredient")
				)
			)
		total = totals.setdefault(line["ingredient_id"], {"line": line, "qty": 0})
		total["qty"] += qty
	for total in totals.values():
		if total["qty"] <= 0:
			continue
		qty = flt(str(total["qty"]), 6)
		if restore:
			add_line(
				entry,
				connection,
				total["line"],
				qty,
				target=warehouse,
				rate_text=total["line"].get("unit_cost"),
				expense=cogs,
				branch=branch,
			)
		else:
			add_line(entry, connection, total["line"], qty, source=warehouse, expense=cogs, branch=branch)
	return submit_entry(entry, _("The order's packaging nets to nothing."))

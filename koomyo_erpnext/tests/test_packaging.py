"""Packaging used by orders: read from the stock movements (reason `packaging`) and booked once per order.

Koomyo does not put packaging in the daily usage, in the per-order deductions or in an event, so it is polled.
Figures follow the live Pizza Flex order the Koomyo side described (Pizza Box 4, Ketchup Sachet 8, all in pcs).
"""

from decimal import Decimal as D

import frappe

from koomyo_erpnext.sync import events, packaging
from koomyo_erpnext.tests.test_order_stock import ORDER, movement, paid
from koomyo_erpnext.tests.test_stock import KITCHEN, STORES, StockTestCase, adjustment

BOX = "7a1d2c3b-0000-4000-8000-0000000000c1"
SACHET = "7a1d2c3b-0000-4000-8000-0000000000c2"


class PackagingCase(StockTestCase):
	def setUp(self):
		super().setUp()
		self.fake_a.add_ingredient(BOX, "Pizza Box Regular", "pcs", "20.0000")
		self.fake_a.add_ingredient(SACHET, "Ketchup Sachet", "pcs", "2.0000")
		self.conn_a.reload()
		self.conn_a.update({"sync_packaging": 1, "stock_start_date": "2026-10-01"})
		self.conn_a.save()
		self.conn_a.db_set("packaging_cursor", None)
		self.conn_a.reload()
		# opening stock of the packaging, so an issue never meets an empty shelf
		self.assertEqual(
			self.book(adjustment(1, "100.0000", ingredient=BOX, unit_cost="20.0000")).status, "Done"
		)
		self.assertEqual(
			self.book(adjustment(2, "100.0000", ingredient=SACHET, unit_cost="2.0000")).status, "Done"
		)
		self.fake_a.lists["/stock-movements"] = [
			movement("p1", BOX, "-4.0000", reason="packaging", cost="20.0000"),
			movement("p2", SACHET, "-8.0000", reason="packaging", cost="2.0000"),
			movement("s1", KITCHEN, "-1.0000", reason="order_deduction"),  # a sales deduction: not packaging
		]

	def poll(self):
		with self.koomyo():
			summary = packaging.sync_packaging(self.conn_a.name)
			events.process_pending(self.conn_a.name)
		return summary

	def logs(self, status=None):
		filters = {"connection": self.conn_a.name, "event_type": packaging.TYPE}
		if status:
			filters["status"] = status
		return frappe.get_all(
			"Koomyo Event Log",
			filters=filters,
			fields=["name", "status", "error_class", "message", "reference_name"],
			order_by="creation",
		)

	def entries(self):
		return frappe.get_all(
			"Stock Entry",
			filters={
				"koomyo_connection": self.conn_a.name,
				"koomyo_id": ("like", "packaging:%"),
				"docstatus": 1,
			},
			fields=["name", "purpose", "koomyo_number"],
			order_by="creation",
		)

	def lines(self, entry):
		return {
			frappe.db.get_value("Item", r.item_code, "koomyo_id"): D(str(r.qty))
			for r in frappe.get_doc("Stock Entry", entry).items
		}


class TestPackaging(PackagingCase):
	def test_an_orders_packaging_is_one_material_issue_and_nothing_else_is_booked(self):
		before = (self.qty(STORES, BOX), self.qty(STORES, SACHET), self.qty(STORES, KITCHEN))
		summary = self.poll()
		self.assertEqual((summary["read"], summary["queued"]), (2, 1), "the sales movement is not packaging")
		(log,) = self.logs()
		self.assertEqual(log.status, "Done", (log.message,))
		(entry,) = self.entries()
		self.assertEqual(entry.purpose, "Material Issue")
		self.assertEqual(self.lines(entry.name), {BOX: D("4"), SACHET: D("8")})
		self.assertEqual(log.reference_name, entry.name)
		self.assertEqual(
			(self.qty(STORES, BOX), self.qty(STORES, SACHET), self.qty(STORES, KITCHEN)),
			(before[0] - 4, before[1] - 8, before[2]),
		)
		# the issue goes to the Cost of Goods Sold Account, like the ingredients
		self.assertEqual(
			frappe.db.get_value("Stock Entry Detail", {"parent": entry.name}, "expense_account"),
			self.conn_a.cogs_account,
		)

	def test_reading_the_same_movements_again_books_nothing_more(self):
		self.poll()
		again = self.poll()
		self.assertEqual(again["queued"], 0)
		self.assertEqual(len(self.entries()), 1)
		self.assertEqual(len(self.logs()), 1)

	def test_a_cancel_gives_the_packaging_back_as_a_material_receipt_at_koomyos_cost(self):
		self.poll()
		self.fake_a.lists["/stock-movements"].append(
			movement("p3", BOX, "2.0000", reason="packaging", cost="20.0000", at="2026-10-12T17:30:00Z")
		)
		before = self.qty(STORES, BOX)
		self.poll()
		receipt = [e for e in self.entries() if e.purpose == "Material Receipt"]
		self.assertEqual(len(receipt), 1)
		self.assertEqual(self.lines(receipt[0].name), {BOX: D("2")})
		self.assertEqual(self.qty(STORES, BOX), before + 2)
		(row,) = frappe.get_doc("Stock Entry", receipt[0].name).items
		self.assertEqual(D(str(row.basic_rate)), D("20.00"))

	def test_a_later_extra_movement_for_the_same_order_books_only_itself(self):
		self.poll()
		self.fake_a.lists["/stock-movements"].append(
			movement("p4", BOX, "-1.0000", reason="packaging", cost="20.0000", at="2026-10-12T17:00:00Z")
		)
		before = self.qty(STORES, BOX)
		self.poll()  # the overlap reads p1 and p2 again: they are not booked a second time
		issues = [e for e in self.entries() if e.purpose == "Material Issue"]
		self.assertEqual(len(issues), 2)
		self.assertEqual(self.lines(issues[1].name), {BOX: D("1")})
		self.assertEqual(self.qty(STORES, BOX), before - 1)

	def test_the_entry_carries_the_orders_number_and_day_when_its_invoice_is_booked(self):
		self.assertEqual(self.book(paid()).status, "Done")
		invoice = frappe.db.get_value(
			"Sales Invoice", {"koomyo_connection": self.conn_a.name, "koomyo_id": ORDER}, "koomyo_number"
		)
		self.poll()
		(entry,) = self.entries()
		self.assertEqual(entry.koomyo_number, invoice)
		remarks = frappe.db.get_value("Stock Entry", entry.name, "remarks")
		self.assertIn("packaging used", remarks)
		self.assertIn(invoice, remarks)

	def test_nothing_before_the_opening_stock_date_is_read_or_booked(self):
		self.conn_a.reload()
		self.conn_a.stock_start_date = "2026-10-20"
		self.conn_a.save()
		self.conn_a.db_set("packaging_cursor", None)
		# written on 12 Oct: before the start, so it is not even read
		self.fake_a.lists["/stock-movements"] = [
			movement("old1", BOX, "-4.0000", reason="packaging", cost="20.0000")
		]
		summary = self.poll()
		self.assertEqual((summary["read"], summary["queued"]), (0, 0))
		self.assertEqual((self.logs(), self.entries()), ([], []))
		# written after the start but for a business day before it: read, and skipped with the reason
		self.fake_a.lists["/stock-movements"] = [
			movement("old2", BOX, "-4.0000", reason="packaging", cost="20.0000", at="2026-10-21T10:00:00Z")
		]
		self.poll()
		(log,) = self.logs()
		self.assertEqual(log.status, "Skipped")
		self.assertEqual(self.entries(), [])

	def test_the_switch_off_reads_and_books_nothing(self):
		self.conn_a.reload()
		self.conn_a.sync_packaging = 0
		self.conn_a.save()
		self.fake_a.calls.clear()
		summary = self.poll()
		self.assertEqual((summary["read"], summary["queued"]), (0, 0))
		self.assertFalse([c for c in self.fake_a.calls if c["path"] == "/stock-movements"])
		self.assertEqual(self.entries(), [])

	def test_a_unit_not_on_the_map_fails_needing_a_mapping_and_books_on_retry(self):
		odd = "7a1d2c3b-0000-4000-8000-0000000000c9"
		self.fake_a.add_ingredient(odd, "Odd Box", "furlong", "1.0000")
		self.fake_a.lists["/stock-movements"] = [
			movement("odd1", odd, "-3.0000", reason="packaging", cost="1.0000", order_id="odd-order")
		]
		self.poll()
		(log,) = self.logs()
		self.assertEqual((log.status, log.error_class), ("Failed", "NeedsMapping"))
		self.assertIn("furlong", log.message)
		self.assertEqual(self.entries(), [])
		self.conn_a.reload()
		self.conn_a.append("uom_map", {"koomyo_unit": "furlong", "uom": "Nos"})
		self.conn_a.save()
		from koomyo_erpnext.koomyo_erpnext.doctype.koomyo_event_log.koomyo_event_log import retry

		retry([log.name])
		with self.koomyo():
			events.process_pending(self.conn_a.name)
		self.assertEqual(frappe.db.get_value("Koomyo Event Log", log.name, "status"), "Done")
		self.assertEqual(len(self.entries()), 1)

	def test_a_list_that_ignores_the_filters_never_books_sales_or_receipts(self):
		rows = [
			movement("g1", KITCHEN, "-9.0000", reason="order_deduction"),
			movement("g2", KITCHEN, "9.0000", reason="po_received", order_id="po-1"),
			movement("g3", BOX, "-1.0000", reason="packaging", cost="20.0000", order_id="only-this"),
		]
		self.assertEqual([m["id"] for m in packaging.packaging_movements(rows)], ["g3"])

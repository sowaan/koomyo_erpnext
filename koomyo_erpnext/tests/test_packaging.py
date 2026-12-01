"""Packaging used by orders: the `stock.packaging_used` event becomes one Stock Entry per order.

The event shape is the one the local Koomyo sends (data.object `packaging_use`, kind used or returned, positive
quantities, unit and unit cost per line); the lines are the live Pizza Flex order Koomyo described (Pizza Box 4,
Ketchup Sachet 8). Packaging is booked from this event only: never from the daily usage's packaging section.
"""

import copy
from decimal import Decimal as D

import frappe

from koomyo_erpnext.sync import events, packaging
from koomyo_erpnext.tests.helpers import TENANT_A
from koomyo_erpnext.tests.test_order_stock import ORDER, paid
from koomyo_erpnext.tests.test_stock import KITCHEN, STORES, StockTestCase, adjustment

BOX = "7a1d2c3b-0000-4000-8000-0000000000c1"
SACHET = "7a1d2c3b-0000-4000-8000-0000000000c2"
BRANCH = "90000000-0000-4000-8000-000000000001"


def line(ingredient_id, name, qty, cost):
	return {
		"ingredient_id": ingredient_id,
		"ingredient": name,
		"quantity": qty,
		"unit": "pcs",
		"unit_cost": cost,
		"cost": "0.00",
	}


def packaging_event(seq, kind="used", order_id=ORDER, lines=None, day="2026-10-12", eid=None, **data):
	body = {
		"object": "packaging_use",
		"kind": kind,
		"order_id": order_id,
		"order_number": "ORD-TRB-20261012-0015",
		"branch_id": BRANCH,
		"currency": "PKR",
		"source": "rule",
		"total_cost": "0.00",
		"lines": lines
		if lines is not None
		else [
			line(BOX, "Pizza Box Regular", "4.0000", "20.0000"),
			line(SACHET, "Ketchup Sachet", "8.0000", "2.0000"),
		],
		**data,
	}
	return {
		"id": eid or f"evt-pack-{seq}",
		"object": "event",
		"type": "stock.packaging_used",
		"seq": seq,
		"tenant_id": TENANT_A,
		"created": f"{day}T17:00:00Z",
		"business_date": day,
		"branch_id": BRANCH,
		"entity": {"type": "order", "id": order_id},
		"data": body,
	}


class PackagingCase(StockTestCase):
	def setUp(self):
		super().setUp()
		self.fake_a.add_ingredient(BOX, "Pizza Box Regular", "pcs", "20.0000")
		self.fake_a.add_ingredient(SACHET, "Ketchup Sachet", "pcs", "2.0000")
		self.conn_a.reload()
		self.conn_a.update({"sync_packaging": 1, "stock_start_date": "2026-10-01"})
		self.conn_a.save()
		self.conn_a.reload()
		self.assertEqual(
			self.book(adjustment(1, "100.0000", ingredient=BOX, unit_cost="20.0000")).status, "Done"
		)
		self.assertEqual(
			self.book(adjustment(2, "100.0000", ingredient=SACHET, unit_cost="2.0000")).status, "Done"
		)

	def entries(self):
		return frappe.get_all(
			"Stock Entry",
			filters={
				"koomyo_connection": self.conn_a.name,
				"koomyo_id": ("like", "packaging:%"),
				"docstatus": 1,
			},
			fields=["name", "purpose", "koomyo_number", "koomyo_business_day"],
			order_by="creation",
		)

	def lines(self, entry):
		return {
			frappe.db.get_value("Item", r.item_code, "koomyo_id"): D(str(r.qty))
			for r in frappe.get_doc("Stock Entry", entry).items
		}


class TestPackaging(PackagingCase):
	def test_an_orders_packaging_is_one_material_issue_at_the_orders_number(self):
		before = (self.qty(STORES, BOX), self.qty(STORES, SACHET))
		log = self.book(packaging_event(10))
		self.assertEqual(log.status, "Done", (log.message, (log.error or "")[-300:]))
		(entry,) = self.entries()
		self.assertEqual((entry.purpose, entry.koomyo_number), ("Material Issue", "ORD-TRB-20261012-0015"))
		self.assertEqual(self.lines(entry.name), {BOX: D("4"), SACHET: D("8")})
		self.assertEqual(log.reference_name, entry.name)
		self.assertEqual((self.qty(STORES, BOX), self.qty(STORES, SACHET)), (before[0] - 4, before[1] - 8))
		self.assertEqual(
			frappe.db.get_value("Stock Entry Detail", {"parent": entry.name}, "expense_account"),
			self.conn_a.cogs_account,
			"to the Cost of Goods Sold Account, like the ingredients",
		)

	def test_a_replay_of_the_event_changes_nothing(self):
		self.book(packaging_event(10))
		again = packaging_event(10)  # the same event again (feed after webhook)
		self.assertEqual(self.book(again).status, "Done")
		self.assertEqual(len(self.entries()), 1)
		self.assertEqual(self.qty(STORES, BOX), D("96"))

	def test_a_cancel_gives_the_packaging_back_as_a_material_receipt_at_koomyos_cost(self):
		self.book(packaging_event(10))
		before = self.qty(STORES, BOX)
		returned = packaging_event(
			11, kind="returned", lines=[line(BOX, "Pizza Box Regular", "2.0000", "20.0000")]
		)
		self.assertEqual(self.book(returned).status, "Done")
		receipt = [e for e in self.entries() if e.purpose == "Material Receipt"]
		self.assertEqual(len(receipt), 1)
		self.assertEqual(self.lines(receipt[0].name), {BOX: D("2")})
		self.assertEqual(self.qty(STORES, BOX), before + 2)
		(row,) = frappe.get_doc("Stock Entry", receipt[0].name).items
		self.assertEqual(D(str(row.basic_rate)), D("20.00"))

	def test_boxes_added_by_hand_are_their_own_event_and_their_own_entry(self):
		self.book(packaging_event(10))
		extra = packaging_event(
			12, lines=[line(BOX, "Pizza Box Regular", "1.0000", "20.0000")], source="manual"
		)
		self.assertEqual(self.book(extra).status, "Done")
		issues = [e for e in self.entries() if e.purpose == "Material Issue"]
		self.assertEqual([self.lines(e.name) for e in issues], [{BOX: D("4"), SACHET: D("8")}, {BOX: D("1")}])

	def test_the_entry_carries_the_orders_business_day_when_its_invoice_is_booked(self):
		invoice = paid()
		invoice["data"]["business_day"] = "2026-10-11"
		self.assertEqual(self.book(invoice).status, "Done")
		self.book(packaging_event(20))
		(entry,) = self.entries()
		self.assertEqual(str(entry.koomyo_business_day), "2026-10-11")

	def test_an_event_before_the_opening_stock_date_is_skipped_with_the_reason(self):
		self.conn_a.reload()
		self.conn_a.stock_start_date = "2026-10-20"
		self.conn_a.save()
		log = self.book(packaging_event(10, day="2026-10-12"))
		self.assertEqual(log.status, "Skipped")
		self.assertEqual(self.entries(), [])

	def test_the_switch_off_leaves_the_event_alone(self):
		self.conn_a.reload()
		self.conn_a.sync_packaging = 0
		self.conn_a.save()
		log = self.book(packaging_event(10))
		self.assertEqual(log.status, "Skipped")
		self.assertEqual(self.entries(), [])

	def test_a_unit_not_on_the_map_fails_needing_a_mapping_and_books_on_retry(self):
		odd = "7a1d2c3b-0000-4000-8000-0000000000c9"
		self.fake_a.add_ingredient(odd, "Odd Box", "furlong", "1.0000")
		bad = packaging_event(10, lines=[{**line(odd, "Odd Box", "3.0000", "1.0000"), "unit": "furlong"}])
		log = self.book(bad)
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

	def test_a_bad_kind_a_negative_line_and_an_empty_event_are_refused_or_skipped(self):
		self.assertEqual(self.book(packaging_event(10, kind="stolen")).error_class, "Fatal")
		negative = packaging_event(11, lines=[line(BOX, "Pizza Box Regular", "-4.0000", "20.0000")])
		self.assertEqual(self.book(negative).error_class, "Fatal")
		self.assertEqual(self.book(packaging_event(12, lines=[])).status, "Skipped")
		self.assertEqual(self.entries(), [])


class TestDailyUsageLeavesPackagingAlone(StockTestCase):
	def test_the_daily_packaging_section_is_never_booked_so_packaging_is_not_counted_twice(self):
		from koomyo_erpnext.tests.fake_koomyo import load_fixture

		self.conn_a.reload()
		self.conn_a.update({"sync_packaging": 1, "stock_start_date": "2026-10-01"})
		self.conn_a.save()
		usage = load_fixture("event_stock_usage_daily") | {"tenant_id": TENANT_A}
		usage = copy.deepcopy(usage)
		usage["data"]["packaging"] = [line(BOX, "Pizza Box Regular", "4.0000", "20.0000")]
		usage["data"]["packaging_total_cost"] = "80.00"
		self.fake_a.add_ingredient(BOX, "Pizza Box Regular", "pcs", "20.0000")
		log = self.book(usage)
		self.assertIn(log.status, ("Done", "Skipped"), log.message)
		self.assertFalse(frappe.db.exists("Item", {"koomyo_id": BOX, "koomyo_connection": self.conn_a.name}))
		for entry in frappe.get_all(
			"Stock Entry",
			filters={"koomyo_connection": self.conn_a.name, "koomyo_id": ("like", "usage:%")},
			pluck="name",
		):
			items = {
				frappe.db.get_value("Item", r.item_code, "koomyo_id")
				for r in frappe.get_doc("Stock Entry", entry).items
			}
			self.assertNotIn(BOX, items)

	def test_a_branch_that_used_only_packaging_has_no_food_lines_and_books_nothing(self):
		from koomyo_erpnext.tests.fake_koomyo import load_fixture

		self.conn_a.reload()
		self.conn_a.update({"sync_packaging": 1, "stock_start_date": "2026-10-01"})
		self.conn_a.save()
		usage = copy.deepcopy(load_fixture("event_stock_usage_daily") | {"tenant_id": TENANT_A})
		usage["data"].update(
			{
				"lines": [],
				"total_cost": "0.00",
				"orders": 0,
				"packaging": [line(BOX, "Pizza Box Regular", "4.0000", "20.0000")],
				"packaging_total_cost": "80.00",
			}
		)
		self.assertEqual(self.book(usage).status, "Skipped")

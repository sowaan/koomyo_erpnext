"""order.paid -> submitted Sales Invoice + one Payment Entry per payment.

Docs: docs.koomyo.com/events/sales, /guides/erp-sales, /conventions#how-an-orders-totals-add-up,
OpenAPI schemas Order, OrderLine, OrderPayment.

The invoice reproduces Koomyo's numbers exactly; nothing is recomputed:

- lines: one per non-voided order line at Koomyo's `list_price` (options included) with the
  line's discount shown as a discount amount, so the rate is `net_price`; every line adds up
  to Koomyo's `net_price` and the lines to `items_subtotal` (see sync/discounts.py).
- `discount` + `voucher_discount` -> the invoice Discount Amount (on Net Total), each discount
  source on its own account from the connection's Discount Map.
- taxes and charges are "Actual" rows with Koomyo's amounts: tax (Tax Map account),
  delivery fee, channel markup, and the payment-method discount (negative) or surcharge.
- tax-inclusive prices: the tax is moved out of income with a negative row on the income
  account, so revenue = base - tax and the tax account gets exactly `tax`.
- rounding is off (disable_rounded_total), and the posted grand total must equal
  Koomyo's `amount_due` to the cent or nothing is saved.
"""

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import escape_html

from koomyo_erpnext.exceptions import Fatal, NeedsMapping, Retryable, Skipped
from koomyo_erpnext.sync import channels, cod, discounts
from koomyo_erpnext.sync.common import (
	branch_row,
	cents,
	check_company,
	doc_money,
	find_existing,
	local_time,
	money,
	payment_row,
	posting_date,
	setting,
	stamp,
	tax_account,
	to_field,
)
from koomyo_erpnext.sync.events import handles
from koomyo_erpnext.sync.items import menu_item

SALES_SCOPES = ("orders.read", "catalog.read")


@handles("order.paid", switch="sync_sales", scopes=SALES_SCOPES)
def on_order_paid(event: dict, connection):
	return book_order(event["data"], connection, timezone=event.get("timezone"))


@handles("order.cancelled", switch="sync_sales", scopes=SALES_SCOPES)
def on_order_cancelled(event: dict, connection):
	"""The money went back with refund.created (sent first). Here we only note it on the invoice."""
	order = event["data"]
	invoice = find_existing("Sales Invoice", connection, order["id"])
	if not invoice:
		raise Retryable(_("The Sales Invoice for order {0} is not booked yet.").format(order.get("number")))
	note = _("Cancelled in Koomyo on {0}. Reason: {1}").format(
		order.get("cancelled_at") or "-", order.get("cancel_reason") or "-"
	)
	if not frappe.db.exists(
		"Comment", {"reference_doctype": "Sales Invoice", "reference_name": invoice, "content": note}
	):
		frappe.get_doc("Sales Invoice", invoice).add_comment("Comment", note)
	return ("Sales Invoice", invoice)


def book_order(order: dict, connection, timezone: str | None = None):
	"""Create (once) the Sales Invoice and Payment Entries of a paid Koomyo order."""
	if order.get("object") != "order" or not order.get("id"):
		raise Fatal(_("Koomyo sent something that is not an order."))

	existing = find_existing("Sales Invoice", connection, order["id"])
	if existing:
		return ("Sales Invoice", existing)

	payment = order.get("payment") or {}
	if payment.get("status") != "paid":
		raise Skipped(
			_("Order {0} is not paid (payment status {1}).").format(
				order.get("number"), payment.get("status")
			)
		)

	company_currency = frappe.get_cached_value("Company", connection.company, "default_currency")
	if order.get("currency") != company_currency:
		raise Fatal(
			_(
				"Order {0} is in {1} but Company {2} works in {3}. This app does not convert currencies."
			).format(order.get("number"), order.get("currency"), connection.company, company_currency)
		)

	branch = branch_row(connection, order.get("branch_id"))
	amounts = order.get("amounts") or {}
	a = {
		key: money(amounts.get(key), f"amounts.{key}")
		for key in (
			"items_subtotal",
			"discount",
			"voucher_discount",
			"channel_markup",
			"delivery_fee",
			"tax",
			"payment_discount",
			"amount_due",
			"amount_paid",
		)
	}
	inclusive = amounts.get("prices_include_tax")
	if not isinstance(inclusive, bool):
		raise Fatal(_("Koomyo sent prices_include_tax as {0!r}.").format(inclusive))
	# The POS fee (a branch that reports to SRB) and the packaging charge are inside `total`; an older Koomyo that
	# does not send them means none (docs: conventions#how-the-total-is-built).
	a["pos_fee"] = money(amounts.get("pos_fee") or "0.00", "amounts.pos_fee")
	a["packaging_charge"] = money(amounts.get("packaging_charge") or "0.00", "amounts.packaging_charge")
	packaging_taxed = bool(amounts.get("packaging_taxed"))

	expected_due = (
		a["items_subtotal"]
		- a["discount"]
		- a["voucher_discount"]
		+ a["pos_fee"]
		+ a["packaging_charge"]
		+ (Decimal(0) if inclusive else a["tax"])
		+ a["channel_markup"]
		+ a["delivery_fee"]
		- a["payment_discount"]
	)
	if expected_due != a["amount_due"]:
		raise Fatal(
			_(
				"Order {0}: Koomyo's amounts do not add up ({1} computed, {2} due). Nothing was booked."
			).format(order.get("number"), expected_due, a["amount_due"])
		)

	income_account = setting(connection, "income_account", _("Income Account"))
	check_company(connection, "Account", income_account, _("Income Account"))
	cost_center = branch.cost_center

	channel = channels.channel_of(order)
	party = channels.party_for(connection, channel) if channel else None  # the partner owes this sale

	invoice = frappe.new_doc("Sales Invoice")
	invoice.update(
		{
			"company": connection.company,
			"customer": party.customer if party else order_customer(connection, order),
			"posting_date": posting_date(order),
			"set_posting_time": 1,
			"currency": company_currency,
			"conversion_rate": 1,
			"selling_price_list": setting(connection, "price_list", _("Selling Price List")),
			"price_list_currency": company_currency,
			"plc_conversion_rate": 1,
			"ignore_pricing_rule": 1,
			"update_stock": 0,
			"disable_rounded_total": 1,
			"cost_center": cost_center,
			"po_no": (order.get("number") or "")[:140],
			"remarks": _("Koomyo order {0}").format(order.get("number")),
		}
	)
	invoice.due_date = invoice.posting_date
	time = local_time(order.get("paid_at") or order.get("created_at"), timezone or connection.koomyo_timezone)
	if time:
		invoice.posting_time = time
	stamp(
		invoice,
		connection,
		order["id"],
		order.get("branch_id"),
		number=order.get("number"),
		business_day=order.get("business_day"),
	)
	note_srb(invoice, order)
	if amounts.get("tax_rate") not in (None, ""):
		invoice.koomyo_tax_rate = str(amounts["tax_rate"])[:140]
	if party:
		invoice.debit_to = party.receivable_account
		invoice.koomyo_channel = channel.get("code") or party.channel_code

	book = discounts.DiscountBook(connection)
	lines_total = Decimal(0)
	lines_list_total = Decimal(0)
	for line in order.get("items") or []:
		if line.get("voided"):
			continue
		net, listed = add_order_line(invoice, connection, line, income_account, cost_center, book)
		lines_total += net
		lines_list_total += listed
	if lines_total != a["items_subtotal"]:
		raise Fatal(
			_(
				"Order {0}: the lines add up to {1} but Koomyo's items subtotal is {2}. Nothing was booked."
			).format(order.get("number"), lines_total, a["items_subtotal"])
		)
	if not invoice.items:
		raise Skipped(_("Order {0} has no lines that were not voided.").format(order.get("number")))
	if amounts.get("items_list_total") is not None and amounts.get("discount_total") is not None:
		# conventions: items_list_total - discount_total = items_subtotal - discount - voucher_discount
		list_total = money(amounts["items_list_total"], "amounts.items_list_total")
		discount_total = money(amounts["discount_total"], "amounts.discount_total")
		if lines_list_total == list_total and list_total - discount_total != (
			a["items_subtotal"] - a["discount"] - a["voucher_discount"]
		):
			raise Fatal(
				_("Order {0}: Koomyo's discount totals do not add up. Nothing was booked.").format(
					order.get("number")
				)
			)

	discounts.order_discount(connection, order, a, book, invoice)
	if book.used() and not discounts.accounting_is_on():
		raise NeedsMapping(
			_(
				"Order {0} has a discount, but Selling Settings has 'Enable Discount Accounting for Selling' off. Switch it on, then press Retry."
			).format(order.get("number"))
		)
	if book.notes:
		invoice.remarks = invoice.remarks + " | " + " ".join(book.notes)

	def charge(account, amount: Decimal, description: str):
		if amount:
			invoice.append(
				"taxes",
				{
					"charge_type": "Actual",
					"account_head": account,
					"cost_center": cost_center,
					"description": description,
					"tax_amount": to_field(amount),
				},
			)

	# With tax inside the prices, the tax is taken out of the income that earned it: the items' share from sales,
	# the fee's and the taxed packaging's share from their own accounts, so every account holds its exact net.
	fee_tax = packaging_tax = Decimal(0)
	if inclusive and a["tax"]:
		base = (
			a["items_subtotal"]
			- a["discount"]
			- a["voucher_discount"]
			+ a["pos_fee"]
			+ (a["packaging_charge"] if packaging_taxed else 0)
		)
		if base > 0:
			fee_tax = cents(a["tax"] * a["pos_fee"] / base)
			packaging_tax = cents(a["tax"] * a["packaging_charge"] / base) if packaging_taxed else Decimal(0)
	if a["tax"]:
		account = tax_account(connection, amounts.get("tax_rate"), order.get("branch_id"))
		if inclusive:
			charge(income_account, -(a["tax"] - fee_tax - packaging_tax), _("Tax included in prices"))
		charge(account, a["tax"], _("Sales tax {0}%").format(amounts.get("tax_rate")))
	if a["pos_fee"]:
		charge(
			account_setting(connection, "pos_fee_account", _("POS Fee Account")),
			a["pos_fee"] - fee_tax,
			_("POS fee"),
		)
	if a["packaging_charge"]:
		charge(
			account_setting(connection, "packaging_account", _("Packaging Charge Account")),
			a["packaging_charge"] - packaging_tax,
			_("Packaging charge"),
		)
	if a["delivery_fee"]:
		charge(
			account_setting(connection, "delivery_fee_account", _("Delivery Fee Account")),
			a["delivery_fee"],
			_("Delivery fee"),
		)
	if a["channel_markup"]:
		charge(
			account_setting(connection, "channel_markup_account", _("Channel Markup Account")),
			a["channel_markup"],
			_("Channel markup"),
		)
	if a["payment_discount"]:
		discount_block = order.get("discount") if isinstance(order.get("discount"), dict) else {}
		label = discount_block.get("payment_label")
		charge(
			account_setting(connection, "payment_adjustment_account", _("Payment Method Discount Account")),
			-a["payment_discount"],
			label
			or (_("Payment method discount") if a["payment_discount"] > 0 else _("Payment method charge")),
		)

	invoice.insert(ignore_permissions=True)
	if doc_money(invoice.grand_total) != a["amount_due"]:
		raise Fatal(
			_("Order {0}: ERPNext computed {1} but Koomyo says {2} is due. Nothing was booked.").format(
				order.get("number"), invoice.grand_total, a["amount_due"]
			)
		)
	invoice.submit()
	discounts.reclass_entry(connection, invoice, order, book, cost_center)

	if party:
		# The partner pays later: no cash or bank payment now, the commission comes off the receivable.
		check_payments_total(order, a["amount_paid"])
		channels.book_commission(connection, invoice, order, channel, party)
	else:
		book_payments(invoice, order, connection, a["amount_paid"])
		cod.book_cod(invoice, order, connection, a)
	return ("Sales Invoice", invoice.name)


def add_order_line(
	invoice, connection, line: dict, income_account: str, cost_center: str, book
) -> tuple[Decimal, Decimal]:
	"""Append the invoice row(s) of one order line; returns (net price, list total)."""
	rows, net, listed = discounts.line_rows(connection, line, book)
	item_code = menu_item(connection, line)
	label = line.get("name") or item_code
	if line.get("size"):
		label = f"{label} ({line['size']})"
	# Every modifier and combo choice is noted on the line, free ones too ("No onion").
	chosen = [m.get("name") for m in line.get("modifiers") or []] + [
		c.get("name") for c in line.get("combo_selections") or []
	]
	chosen = [escape_html(n) for n in chosen if n]
	description = escape_html(label) + (" — " + ", ".join(chosen) if chosen else "")
	includes = fixed_contents(line)
	if includes:
		description += " — " + _("Includes: {0}").format(includes)
	if line.get("list_price") is None:
		description += " — " + _("price before discount not recorded by Koomyo")

	for row in rows:
		row.update(
			{
				"koomyo_line_id": line.get("id"),
				"item_code": item_code,
				"item_name": label[:140],
				"description": description,
				"income_account": income_account,
				"cost_center": cost_center,
			}
		)
		if not row["rate"] and "discount_percentage" not in row:
			# ERPNext fills a rate of 0 from the Item's price list; a 100% discount keeps it at 0.
			row["discount_percentage"] = 100
		invoice.append("items", row)
	return net, listed


def note_srb(doc, order: dict):
	"""The SRB tax invoice number and verification link, when the order has them (never required, never trusted).

	`srb` is null for orders SRB does not cover. The number and link are null until SRB accepts the invoice, so an
	`order.paid` event can still say `pending`; the order is read again to get them.
	"""
	srb = order.get("srb")
	if not isinstance(srb, dict):
		return
	number, link, status = srb.get("number"), srb.get("qr_link"), srb.get("status")
	if isinstance(number, str):
		doc.koomyo_srb_number = number[:140]
	if isinstance(link, str) and link.startswith("https://"):
		doc.koomyo_srb_link = link[:140]
	if isinstance(status, str):
		doc.koomyo_srb_status = status[:140]


def fixed_contents(line: dict) -> str:
	"""What a fixed deal contains (`combo_includes`), as plain text: "Pizza (Small) x1, Cola x2".

	The list is kept on the order by Koomyo, so a later edit of the deal does not change an old order. It is
	only written on the line (the deal is one invoice row at Koomyo's price); stock is Koomyo's own deduction.
	"""
	parts = []
	for item in line.get("combo_includes") or []:
		if not isinstance(item, dict) or not item.get("name"):
			continue
		size = f" ({item['size']})" if item.get("size") else ""
		parts.append(escape_html(f"{item['name']}{size} x{item.get('quantity') or 1}"))
	return ", ".join(parts)


def order_customer(connection, order: dict) -> str:
	"""A customer synced from Koomyo for this connection, else the walk-in customer."""
	customer = order.get("customer") or {}
	if isinstance(customer, dict) and customer.get("id"):
		existing = find_existing("Customer", connection, customer["id"])
		if existing:
			return existing
	return setting(connection, "walk_in_customer", _("Walk-in Customer"))


def account_setting(connection, fieldname: str, label: str) -> str:
	account = setting(connection, fieldname, label)
	check_company(connection, "Account", account, label)
	return account


def check_payments_total(order: dict, amount_paid: Decimal) -> Decimal:
	payments = (order.get("payment") or {}).get("payments") or []
	total = sum((money(p.get("amount"), "payment amount") for p in payments), Decimal(0))
	if total != amount_paid:
		raise Fatal(
			_("Order {0}: the payments add up to {1} but Koomyo's amount paid is {2}.").format(
				order.get("number"), total, amount_paid
			)
		)
	return total


def book_payments(invoice, order: dict, connection, amount_paid: Decimal):
	payments = (order.get("payment") or {}).get("payments") or []
	total = check_payments_total(order, amount_paid)
	if total > doc_money(invoice.grand_total):
		raise Fatal(_("Order {0}: more was paid than the invoice total.").format(order.get("number")))
	for p in payments:
		amount = money(p.get("amount"), "payment amount")
		if amount <= 0:
			continue
		if not p.get("id"):
			raise Fatal(_("Order {0} has a payment without an id.").format(order.get("number")))
		if find_existing("Payment Entry", connection, p["id"]):
			continue
		make_payment_entry(
			invoice, connection, p["id"], p.get("method"), amount, p.get("reference") or order.get("number")
		)


def make_payment_entry(
	invoice, connection, koomyo_id: str, method: str | None, amount: Decimal, reference: str | None
):
	"""One Payment Entry against `invoice` (a sale, or a credit note when amount is paid out)."""
	from koomyo_erpnext.compat import payment_entry_for

	row = payment_row(connection, method)
	is_refund = bool(invoice.is_return)
	pe = payment_entry_for(
		"Sales Invoice",
		invoice.name,
		party_amount=None if is_refund else to_field(amount),
		bank_account=row.account,
		bank_amount=None if is_refund else to_field(amount),
	)
	pe.posting_date = invoice.posting_date
	pe.reference_date = invoice.posting_date
	pe.reference_no = (reference or invoice.name)[:140]
	pe.mode_of_payment = row.mode_of_payment
	pe.cost_center = invoice.cost_center
	stamp(
		pe,
		connection,
		koomyo_id,
		invoice.koomyo_branch,
		number=invoice.get("koomyo_number"),
		business_day=invoice.get("koomyo_business_day"),
	)
	if row.get("is_default"):
		pe.custom_remarks = 1  # else ERPNext writes its own remarks over this
		pe.remarks = _(
			"Koomyo payment method {0!r} was not in the Payment Map: booked to the Default Mode of Payment."
		).format(method)

	fee_percent = Decimal(str(row.fee_percent or 0))
	if fee_percent and not is_refund:
		from koomyo_erpnext.sync.common import cents

		fee = cents(amount * fee_percent / 100)
		if fee:
			pe.append(
				"deductions",
				{
					"account": row.fee_account,
					"cost_center": invoice.cost_center,
					"amount": to_field(fee),
					"description": _("{0} fee {1}%").format(row.mode_of_payment, row.fee_percent),
				},
			)
			# ERPNext (same currency): the bank gets paid_amount, the customer is credited with
			# paid_amount + deductions, which must equal the amount allocated to the invoice.
			pe.paid_amount = pe.received_amount = to_field(amount - fee)
			pe.base_paid_amount = pe.base_received_amount = pe.paid_amount
	pe.insert(ignore_permissions=True)
	pe.submit()
	return pe

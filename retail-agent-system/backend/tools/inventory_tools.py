import re
import time
from datetime import datetime, timezone
from typing import Optional
from agents import function_tool
from ..database import SessionLocal
from ..pricing import sync_product_price_changes
from ..search_utils import MAX_SEARCH_RESULTS, normalize_search_text, product_search_filter, text_search_filter
from ..tax import PAYMENT_METHODS, normalize_payment_method, sst_rate, tax_label
from ..models.product import Product
from ..models.supplier import Supplier
from ..models.purchase_order import PurchaseOrder, PurchaseOrderStatus
from ..models.invoice import Invoice, InvoiceItem, InvoiceStatus
from ..models.sale import Sale
from ..models.notification import Notification, NotificationType
from ..tools.email_tools import send_vendor_email, send_single_email

BUDGET_THRESHOLD = 100_000

VALID_CATEGORIES = (
    "Beauty",
    "Books",
    "Clothing",
    "Electronics",
    "Groceries",
    "Home & Kitchen",
    "Personal Care",
    "Sports",
)

_CATEGORY_ALIASES = {
    **{c.lower(): c for c in VALID_CATEGORIES},
    "clothes": "Clothing",
    "home kitchen": "Home & Kitchen",
    "home and kitchen": "Home & Kitchen",
    "household": "Home & Kitchen",
    "household & cleaning": "Home & Kitchen",
    "household and cleaning": "Home & Kitchen",
    "grocery": "Groceries",
    "food": "Groceries",
    "food & beverages": "Groceries",
    "food and beverages": "Groceries",
}

_PHONE_ONLY_RE = re.compile(r"^[\d\s+\-()]{7,20}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_category(category: str) -> Optional[str]:
    """Map a category string to one of the 8 official store categories, or None if invalid."""
    key = " ".join(category.strip().lower().split())
    return _CATEGORY_ALIASES.get(key)


def _validate_email(email: Optional[str]) -> Optional[str]:
    """Return an error message if a non-empty email is malformed, else None."""
    if not email or not email.strip():
        return None
    cleaned = email.strip()
    if not _EMAIL_RE.fullmatch(cleaned):
        return (
            f"Invalid email address '{cleaned}'. Please provide a valid email address "
            f"(e.g. name@example.com) — nothing was saved."
        )
    return None


def _split_phone_and_contact(
    phone: Optional[str],
    contact: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """If a phone number was passed into supplier_contact (e.g. 'Contact 0317...'), move it to supplier_phone."""
    clean_phone = phone.strip() if phone and phone.strip() else None
    clean_contact = contact.strip() if contact and contact.strip() else None
    if clean_contact and not clean_phone and _PHONE_ONLY_RE.fullmatch(clean_contact):
        clean_phone = clean_contact
        clean_contact = None
    return clean_phone, clean_contact


def _db():
    return SessionLocal()


@function_tool
def check_stock(product_id: int) -> str:
    """Check current stock level of a product by its ID."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        status = "LOW STOCK" if product.quantity <= product.reorder_level else "OK"
        return (
            f"Product: {product.name} (SKU: {product.sku})\n"
            f"Category: {product.category}\n"
            f"Quantity: {product.quantity} units\n"
            f"Reorder Level: {product.reorder_level}\n"
            f"Status: {status}"
        )
    finally:
        db.close()


@function_tool
def update_stock(product_id: int, quantity_change: int) -> str:
    """Update stock level of a product. Use positive value to add stock, negative to deduct."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        old_qty = product.quantity
        new_qty = old_qty + quantity_change
        if new_qty < 0:
            return f"Cannot deduct {abs(quantity_change)} units — only {old_qty} in stock."
        product.quantity = new_qty
        db.commit()
        action = "Added" if quantity_change > 0 else "Deducted"
        return (
            f"{action} {abs(quantity_change)} units for {product.name}.\n"
            f"Stock: {old_qty} → {new_qty} units."
        )
    finally:
        db.close()


@function_tool
def get_low_stock_alerts(threshold: Optional[int] = None, limit: int = 25) -> str:
    """Get products that are at or below their reorder level (or a custom threshold). Shows up to `limit` lowest-stock items (max 50) along with the total count."""
    db = _db()
    try:
        query = db.query(Product).filter(Product.is_active == True)
        if threshold is not None:
            query = query.filter(Product.quantity <= threshold)
        else:
            query = query.filter(Product.quantity <= Product.reorder_level)
        products = query.order_by(Product.quantity.asc()).all()
        if not products:
            return "No low stock alerts. All products are sufficiently stocked."
        capped = min(max(limit, 1), 50)
        shown = products[:capped]
        lines = [f"LOW STOCK ALERTS ({len(products)} products):"]
        for p in shown:
            lines.append(f"- {p.name} (SKU: {p.sku}): {p.quantity} units (Reorder Level: {p.reorder_level})")
        if len(products) > len(shown):
            lines.append(
                f"...and {len(products) - len(shown)} more low-stock products. "
                f"Use search_product_by_name to check a specific item."
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def add_product(
    name: str,
    sku: str,
    category: str,
    price: float,
    cost_price: float,
    quantity: int = 0,
    reorder_level: int = 10,
    supplier: Optional[str] = None,
    supplier_email: Optional[str] = None,
    supplier_phone: Optional[str] = None,
    supplier_contact: Optional[str] = None,
) -> str:
    """Add a new product to the inventory.
    - category: MUST be one of Beauty, Books, Clothing, Electronics, Groceries, Home & Kitchen, Personal Care, Sports.
    - quantity: Current on-hand stock ONLY (default 0). For a brand-new product being ordered via a purchase order, leave quantity=0 and call create_purchase_order separately.
    - If supplier_email, supplier_phone, or supplier_contact are provided alongside supplier name, the supplier record is automatically created or updated in the suppliers table."""
    canonical_cat = _normalize_category(category)
    if not canonical_cat:
        return (
            f"Invalid category '{category}'. "
            f"Category must be one of: {', '.join(VALID_CATEGORIES)}."
        )
    if price <= 0 or cost_price <= 0:
        return "Both selling price and cost price must be greater than zero."
    if quantity < 0:
        return "Initial quantity cannot be negative."

    clean_phone, clean_contact = _split_phone_and_contact(supplier_phone, supplier_contact)
    clean_email = supplier_email.strip() if supplier_email and supplier_email.strip() else None
    email_err = _validate_email(clean_email)
    if email_err:
        return email_err

    db = _db()
    try:
        if db.query(Product).filter(Product.sku == sku).first():
            return f"Product with SKU '{sku}' already exists."

        # Create or update supplier record if supplier name is provided
        supplier_note = ""
        if supplier and supplier.strip():
            sup_name = supplier.strip()
            existing = db.query(Supplier).filter(
                Supplier.name.ilike(sup_name),
            ).first()
            if existing:
                if not existing.is_active:
                    existing.is_active = True
                if clean_email:
                    existing.email = clean_email
                if clean_phone:
                    existing.phone = clean_phone
                if clean_contact:
                    existing.contact_person = clean_contact
                supplier = existing.name
                if clean_email or clean_phone or clean_contact:
                    supplier_note = f"Supplier '{existing.name}' record updated."
            elif clean_email or clean_phone or clean_contact:
                new_supplier = Supplier(
                    name=sup_name,
                    email=clean_email or "",
                    phone=clean_phone,
                    contact_person=clean_contact,
                    is_active=True,
                )
                db.add(new_supplier)
                supplier = sup_name
                supplier_note = f"Supplier '{sup_name}' added to suppliers table."

        product = Product(
            name=name.strip(), sku=sku.strip(), category=canonical_cat,
            price=price, cost_price=cost_price,
            quantity=quantity, reorder_level=reorder_level,
            supplier=supplier,
        )
        db.add(product)
        db.commit()
        db.refresh(product)

        result = (
            f"Product Added Successfully:\n"
            f"Product  : {product.name} (ID: {product.id})\n"
            f"SKU      : {product.sku}\n"
            f"Category : {product.category}\n"
            f"Price    : Rs.{price:,.0f}\n"
            f"Cost     : Rs.{cost_price:,.0f}\n"
            f"Stock    : {quantity} units\n"
            f"Supplier : {supplier or 'Not specified'}"
        )
        if supplier_note:
            result += f"\n{supplier_note}"
        return result
    finally:
        db.close()


@function_tool
def create_purchase_order(product_id: int, quantity: int) -> str:
    """Create a purchase order for restocking a product. Auto-approves and emails vendor if total is under Rs.100,000. Requires manager approval above that."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."

        # Duplicate check — skip if open PO exists for this product today
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        existing = db.query(PurchaseOrder).filter(
            PurchaseOrder.product_id == product_id,
            PurchaseOrder.status.in_([
                PurchaseOrderStatus.pending,
                PurchaseOrderStatus.approved,
                PurchaseOrderStatus.sent_to_vendor,
            ]),
            PurchaseOrder.created_at >= today_start,
        ).first()
        if existing:
            return (
                f"Purchase Order Already Exists (not duplicated):\n"
                f"Order Number : {existing.order_number}\n"
                f"Product      : {product.name}\n"
                f"Quantity     : {existing.quantity} units\n"
                f"Total Cost   : Rs.{existing.total_cost:,.0f}\n"
                f"Status       : {existing.status.value.upper()}"
            )

        # A purchase order is what we pay the supplier, so use cost_price.
        # Using product.price (the selling price) inflated POs by the margin.
        unit_cost = product.cost_price
        total_cost = unit_cost * quantity
        order_number = f"PO-{product_id}-{time.strftime('%Y%m%d%H%M%S')}"

        # Auto-link supplier
        supplier_id = None
        supplier_obj = None
        if product.supplier:
            sup = db.query(Supplier).filter(
                Supplier.name.ilike(f"%{product.supplier}%"),
                Supplier.is_active == True,
            ).first()
            if sup:
                supplier_id = sup.id
                supplier_obj = sup

        po = PurchaseOrder(
            order_number=order_number,
            product_id=product_id,
            supplier_id=supplier_id,
            quantity=quantity,
            unit_cost=unit_cost,
            total_cost=total_cost,
            supplier=product.supplier,
        )
        db.add(po)
        db.flush()

        if total_cost <= BUDGET_THRESHOLD:
            # Auto-approve and email vendor
            email_sent = False
            if supplier_obj and supplier_obj.email:
                email_sent = send_vendor_email(supplier_obj, po)
                if email_sent:
                    po.status = PurchaseOrderStatus.sent_to_vendor
                    approval_note = f"Auto-approved & email sent to {supplier_obj.name} ({supplier_obj.email})"
                else:
                    po.status = PurchaseOrderStatus.approved
                    approval_note = f"Auto-approved but EMAIL FAILED for {supplier_obj.name} ({supplier_obj.email}) — check SMTP credentials on Render"
            else:
                po.status = PurchaseOrderStatus.approved
                approval_note = "Auto-approved (no supplier email on record — send manually)"

            db.add(Notification(
                type=NotificationType.purchase_order,
                title="Purchase Order Auto-Approved",
                message=f"PO {order_number} for {product.name} — {approval_note}",
                reference_id=product_id,
                reference_type="product",
            ))
            db.commit()
            return (
                f"Purchase Order Created & Auto-Approved:\n"
                f"Order Number : {order_number}\n"
                f"Product      : {product.name} (SKU: {product.sku})\n"
                f"Supplier     : {product.supplier or 'Not specified'}{' (linked)' if supplier_id else ''}\n"
                f"Quantity     : {quantity} units\n"
                f"Unit Cost    : Rs.{unit_cost:,.0f}\n"
                f"Total Cost   : Rs.{total_cost:,.0f}\n"
                f"Status       : {po.status.value.upper()}\n"
                f"Approval     : {approval_note}"
            )
        else:
            # Over budget — leave pending for manager
            db.add(Notification(
                type=NotificationType.purchase_order,
                title="Purchase Order Pending — Manager Approval Required",
                message=f"PO {order_number} for Rs.{total_cost:,.0f} exceeds Rs.100,000. Manager approval required.",
                reference_id=product_id,
                reference_type="product",
            ))
            db.commit()
            return (
                f"Purchase Order Created — Manager Approval Required:\n"
                f"Order Number : {order_number}\n"
                f"Product      : {product.name} (SKU: {product.sku})\n"
                f"Supplier     : {product.supplier or 'Not specified'}{' (linked)' if supplier_id else ''}\n"
                f"Quantity     : {quantity} units\n"
                f"Unit Cost    : Rs.{unit_cost:,.0f}\n"
                f"Total Cost   : Rs.{total_cost:,.0f}\n"
                f"Status       : PENDING APPROVAL\n"
                f"Note         : Total exceeds Rs.100,000 — go to Purchase Orders page to approve."
            )
    except Exception as e:
        db.rollback()
        return f"Failed to create purchase order: {str(e)}"
    finally:
        db.close()


@function_tool
def search_product_by_name(name: str) -> str:
    """Search active products by name or SKU (case-insensitive). Every word must
    appear in the name or SKU, in any order, so "loreal serum" and "BEAU-001" both
    work. Returns matching products with their IDs so you can use them in other tools."""
    term = normalize_search_text(name)
    if not term:
        return "Please provide a product name or SKU to search for."

    db = _db()
    try:
        active = db.query(Product).filter(Product.is_active == True)

        # An exact SKU is unambiguous, so return just that product.
        products = active.filter(Product.sku.ilike(term)).all()
        if not products:
            products = (
                active.filter(product_search_filter(Product, term))
                .order_by(Product.name)
                .limit(MAX_SEARCH_RESULTS + 1)
                .all()
            )

        if not products:
            return f"No active products found matching '{term}'."

        truncated = len(products) > MAX_SEARCH_RESULTS
        products = products[:MAX_SEARCH_RESULTS]
        lines = [f"Products matching '{term}' ({len(products)}{'+' if truncated else ''} found):"]
        for p in products:
            status = "LOW STOCK" if p.quantity <= p.reorder_level else "OK"
            lines.append(
                f"- ID: {p.id} | [{p.sku}] {p.name} | Category: {p.category} | "
                f"Stock: {p.quantity} units | Reorder Level: {p.reorder_level} | "
                f"Cost: Rs.{p.cost_price:,.0f} | Status: {status}"
            )
        if truncated:
            lines.append(f"Showing the first {MAX_SEARCH_RESULTS}. Ask the user for a more specific name.")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def receive_purchase_order(
    product_id: int,
    quantity_received: int,
    excess_action: Optional[str] = None,
) -> str:
    """Mark a purchase order as received and update product stock.
    - excess_action: only required on over-delivery. Pass 'approve' to accept all units, 'reject' to accept only PO quantity.
    Use this when the user says goods/stock/order has arrived or been received."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."

        # Only accept POs that have been sent to vendor — pending/approved are not eligible
        po = (
            db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.product_id == product_id,
                PurchaseOrder.status == PurchaseOrderStatus.sent_to_vendor,
            )
            .order_by(PurchaseOrder.created_at.desc())
            .first()
        )

        if not po:
            return (
                f"No active Purchase Order found for {product.name} with status 'Sent to Vendor'.\n"
                f"Goods can only be received against a purchase order that has already been sent to the vendor.\n"
                f"Please create a purchase order first, wait for it to be sent to vendor, then mark it received."
            )

        diff = quantity_received - po.quantity

        # Over-delivery: ask manager for approval before updating stock
        if diff > 0 and excess_action is None:
            return (
                f"Over-Delivery Detected — Manager Approval Required:\n"
                f"Product        : {product.name} (SKU: {product.sku})\n"
                f"PO Quantity    : {po.quantity} units\n"
                f"Qty Received   : {quantity_received} units\n"
                f"Excess         : +{diff} units\n\n"
                f"Please confirm:\n"
                f"  - APPROVE: accept all {quantity_received} units (excess added to stock)\n"
                f"  - REJECT:  accept only {po.quantity} units (excess {diff} units returned/ignored)"
            )

        # Determine final quantity to add to stock
        if diff > 0 and excess_action == "reject":
            final_qty = po.quantity
            resolution = f"Excess {diff} units rejected — only PO quantity ({po.quantity}) accepted."
        else:
            final_qty = quantity_received
            resolution = (
                f"Excess {diff} units approved — full {quantity_received} units added to stock."
                if diff > 0 else ""
            )

        # Short delivery warning
        short_note = ""
        if diff < 0:
            short_note = (
                f"\nWARNING — Short delivery: {abs(diff)} units missing from PO ({po.order_number}).\n"
                f"Should I send a short delivery notification email to the supplier? (yes/no)"
            )

        # Update stock
        old_qty = product.quantity
        product.quantity = old_qty + final_qty
        po.status = PurchaseOrderStatus.received

        db.add(Notification(
            type=NotificationType.purchase_order,
            title="Stock Received",
            message=f"Received {final_qty} units of {product.name} (PO qty: {po.quantity}). Stock: {old_qty} → {product.quantity}",
            reference_id=product_id,
            reference_type="product",
        ))
        db.commit()

        return (
            f"Order Received — All Updated:\n"
            f"Product        : {product.name} (SKU: {product.sku})\n"
            f"PO Quantity    : {po.quantity} units\n"
            f"Qty Received   : {final_qty} units\n"
            f"Stock          : {old_qty} → {product.quantity} units\n"
            f"Purchase Order : {po.order_number} → RECEIVED\n"
            f"{resolution}{short_note}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to process received order: {str(e)}"
    finally:
        db.close()


@function_tool
def sell_product(
    product_id: int,
    quantity: int,
    payment_method: str = "Cash",
    customer_id: Optional[int] = None,
) -> str:
    """Process a sale: deducts stock and creates a paid invoice + sale record.
    Payment methods: Cash, Card, EasyPaisa, JazzCash, Bank Transfer.
    Sales tax (SST) depends on the payment method: cash is taxed at the cash
    rate, card and digital payments at the lower digital rate."""
    method = normalize_payment_method(payment_method)
    if method is None:
        return (
            f"Unknown payment method '{payment_method}'. "
            f"Use one of: {', '.join(PAYMENT_METHODS)}. No sale was made."
        )
    db = _db()
    try:
        # Before any change, so a bad SST_RATE_* setting stops the sale cleanly
        rate = sst_rate(method)
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        if product.quantity < quantity:
            return (
                f"Insufficient stock. Only {product.quantity} units of {product.name} available. "
                f"Cannot sell {quantity} units."
            )

        # Deduct stock
        old_qty = product.quantity
        product.quantity = old_qty - quantity

        # Tax is stored on the invoice, so a later rate change never alters this sale
        total_amount = product.price * quantity
        tax = round(total_amount * rate, 2)
        net_amount = round(total_amount + tax, 2)
        profit = round((product.price - product.cost_price) * quantity, 2)

        # Create Invoice
        invoice_number = f"INV-{time.strftime('%Y%m%d%H%M%S')}-{product_id}"
        invoice = Invoice(
            invoice_number=invoice_number,
            customer_id=customer_id,
            total_amount=round(total_amount, 2),
            discount=0.0,
            tax=tax,
            net_amount=net_amount,
            status=InvoiceStatus.paid,
            payment_method=method,
        )
        db.add(invoice)
        db.flush()

        # Create InvoiceItem
        db.add(InvoiceItem(
            invoice_id=invoice.id,
            product_id=product_id,
            quantity=quantity,
            unit_price=product.price,
            subtotal=round(total_amount, 2),
        ))

        # Create Sale record (for accounting/reporting)
        db.add(Sale(
            product_id=product_id,
            quantity_sold=quantity,
            revenue=round(total_amount, 2),
            profit=profit,
            category=product.category,
        ))

        db.commit()

        low_stock_warning = ""
        if product.quantity <= product.reorder_level:
            low_stock_warning = f"\nWARNING: Stock is now low ({product.quantity} units). Consider creating a purchase order."

        return (
            f"Sale Processed Successfully:\n"
            f"Invoice       : {invoice_number}\n"
            f"Product       : {product.name} (SKU: {product.sku})\n"
            f"Quantity Sold : {quantity} units\n"
            f"Unit Price    : Rs.{product.price:,.0f}\n"
            f"Total Amount  : Rs.{total_amount:,.0f}\n"
            f"{tax_label(rate, method)} : Rs.{tax:,.0f}\n"
            f"Net Amount    : Rs.{net_amount:,.0f}\n"
            f"Payment       : {method}\n"
            f"Stock         : {old_qty} → {product.quantity} units\n"
            f"Status        : PAID"
            f"{low_stock_warning}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to process sale: {str(e)}"
    finally:
        db.close()


@function_tool
def update_price(product_id: int, new_price: float) -> str:
    """Update the base selling price of a product. Use when supplier cost changes or market price adjustment is needed."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        if new_price <= 0:
            return "Price must be greater than zero."
        if new_price < product.cost_price:
            return (
                f"Cannot set price to Rs.{new_price:,.0f} — below cost price Rs.{product.cost_price:,.0f}. "
                f"Minimum selling price must be above cost."
            )
        old_price = product.price
        product.price = new_price
        synced = sync_product_price_changes(db, product)
        db.commit()
        change_pct = ((new_price - old_price) / old_price) * 100
        notes = []
        if synced["promos_updated"]:
            notes.append(f"{synced['promos_updated']} active promotion(s) recalculated.")
        if synced["promos_expired"]:
            notes.append(f"{synced['promos_expired']} promotion(s) auto-expired (would fall below cost).")
        extra = ("\nSync      : " + " ".join(notes)) if notes else ""
        return (
            f"Price Updated: {product.name}\n"
            f"Old Price : Rs.{old_price:,.0f}\n"
            f"New Price : Rs.{new_price:,.0f}\n"
            f"Change    : {change_pct:+.1f}%{extra}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to update price: {str(e)}"
    finally:
        db.close()


@function_tool
def update_product_supplier(
    product_id: int,
    supplier_name: str,
    supplier_email: Optional[str] = None,
    supplier_phone: Optional[str] = None,
    supplier_contact: Optional[str] = None,
    supplier_address: Optional[str] = None,
) -> str:
    """Update the supplier for an existing product.
    Automatically links to an existing supplier record (updating any provided contact details)
    or creates a new supplier record in the suppliers table if one does not exist."""
    clean_name = supplier_name.strip()
    if not clean_name:
        return "Supplier name cannot be empty."

    email_err = _validate_email(supplier_email)
    if email_err:
        return email_err

    clean_phone, clean_contact = _split_phone_and_contact(supplier_phone, supplier_contact)

    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."

        existing = db.query(Supplier).filter(Supplier.name.ilike(clean_name)).first()
        if existing:
            updated_fields = []
            if not existing.is_active:
                existing.is_active = True
                updated_fields.append("reactivated")
            if supplier_email and supplier_email.strip():
                existing.email = supplier_email.strip()
                updated_fields.append("email")
            if clean_phone:
                existing.phone = clean_phone
                updated_fields.append("phone")
            if clean_contact:
                existing.contact_person = clean_contact
                updated_fields.append("contact person")
            if supplier_address and supplier_address.strip():
                existing.address = supplier_address.strip()
                updated_fields.append("address")
            canonical_name = existing.name
            has_email = bool(existing.email and existing.email.strip())
            if updated_fields:
                supplier_note = f"Linked to existing supplier '{existing.name}' (updated: {', '.join(updated_fields)})."
            else:
                supplier_note = f"Linked to existing supplier '{existing.name}'."
        else:
            clean_email = (supplier_email or "").strip()
            new_supplier = Supplier(
                name=clean_name,
                email=clean_email,
                phone=clean_phone,
                contact_person=clean_contact,
                address=supplier_address.strip() if supplier_address and supplier_address.strip() else None,
                is_active=True,
            )
            db.add(new_supplier)
            canonical_name = clean_name
            has_email = bool(clean_email)
            supplier_note = f"New supplier '{clean_name}' added to suppliers table."

        old_supplier = product.supplier or "Not specified"
        product.supplier = canonical_name
        db.commit()

        result = (
            f"Supplier Updated Successfully:\n"
            f"Product      : {product.name} (SKU: {product.sku})\n"
            f"Old Supplier : {old_supplier}\n"
            f"New Supplier : {canonical_name}\n"
            f"Supplier Info: {supplier_note}"
        )
        if not has_email:
            result += "\nNote         : No email on file for this supplier — future purchase orders will not be emailed until a supplier email is added."
        return result
    except Exception as e:
        db.rollback()
        return f"Failed to update supplier: {str(e)}"
    finally:
        db.close()


@function_tool
def notify_supplier_short_delivery(product_id: int, po_number: str, quantity_ordered: int, quantity_received: int) -> str:
    """Send a short delivery notification email to the supplier when received quantity is less than ordered."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."

        # Find supplier
        supplier = None
        if product.supplier:
            supplier = db.query(Supplier).filter(
                Supplier.name.ilike(f"%{product.supplier}%"),
                Supplier.is_active == True,
            ).first()

        if not supplier or not supplier.email:
            return (
                f"Cannot send email — no supplier email found for {product.name}. "
                f"Please contact the supplier manually regarding short delivery on {po_number}."
            )

        missing = quantity_ordered - quantity_received
        contact = supplier.contact_person or supplier.name
        subject = f"Short Delivery Alert — {po_number}"
        body = f"""Dear {contact},

We are writing to inform you of a short delivery against the following Purchase Order.

----------------------------------------
  SHORT DELIVERY NOTICE: {po_number}
----------------------------------------

  Product          : {product.name} (SKU: {product.sku})
  Quantity Ordered : {quantity_ordered} units
  Quantity Received: {quantity_received} units
  Units Missing    : {missing} units

----------------------------------------

Please arrange to ship the remaining {missing} units at your earliest convenience,
or contact us to discuss an alternative resolution.

Regards,
Retail Management System
"""
        ok, err = send_single_email(supplier.email, subject, body)
        if not ok:
            return f"Failed to send email to {supplier.name} ({supplier.email}): {err}"

        db.add(Notification(
            type=NotificationType.purchase_order,
            title="Short Delivery — Supplier Notified",
            message=f"Supplier {supplier.name} notified about {missing} missing units on {po_number}.",
            reference_id=product_id,
            reference_type="product",
        ))
        db.commit()

        return (
            f"Supplier Notified Successfully:\n"
            f"Supplier  : {supplier.name}\n"
            f"Email     : {supplier.email}\n"
            f"PO Number : {po_number}\n"
            f"Missing   : {missing} units\n"
            f"Status    : Email sent"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to notify supplier: {str(e)}"
    finally:
        db.close()


@function_tool
def list_products_by_category(category: str, limit: int = 25) -> str:
    """List active products in a given category (shows up to `limit` items, max 50, plus total count)."""
    db = _db()
    try:
        products = db.query(Product).filter(
            Product.category.ilike(category.strip()), Product.is_active == True
        ).order_by(Product.name).all()
        if not products:
            return f"No products found in category '{category}'."
        capped = min(max(limit, 1), 50)
        shown = products[:capped]
        lines = [f"Products in '{category}' ({len(products)} total):"]
        for p in shown:
            lines.append(f"- [{p.sku}] {p.name} | Price: Rs.{p.price:,.0f} | Stock: {p.quantity}")
        if len(products) > len(shown):
            lines.append(
                f"Showing {len(shown)} of {len(products)} products. "
                f"Use search_product_by_name to find a specific product."
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def list_purchase_orders(
    status: Optional[str] = None,
    product_name: Optional[str] = None,
    limit: int = 20,
) -> str:
    """List purchase orders, optionally filtered by status ('pending', 'approved', 'sent_to_vendor', 'received', 'rejected', or 'open') and/or product name. Returns PO IDs for approval, rejection, or receiving."""
    db = _db()
    try:
        query = db.query(PurchaseOrder)
        status_label = "all"
        if status and status.strip().lower() != "all":
            normalized = status.strip().lower().replace(" ", "_").replace("-", "_")
            if normalized == "open":
                query = query.filter(PurchaseOrder.status.in_([
                    PurchaseOrderStatus.pending,
                    PurchaseOrderStatus.approved,
                    PurchaseOrderStatus.sent_to_vendor,
                ]))
                status_label = "open"
            else:
                try:
                    enum_status = PurchaseOrderStatus(normalized)
                except ValueError:
                    valid = ", ".join(s.value for s in PurchaseOrderStatus) + ", open"
                    return f"Invalid status '{status}'. Use one of: {valid}."
                query = query.filter(PurchaseOrder.status == enum_status)
                status_label = enum_status.value

        if product_name and product_name.strip():
            term = normalize_search_text(product_name)
            query = query.join(Product, PurchaseOrder.product_id == Product.id).filter(
                product_search_filter(Product, term)
            )

        capped = min(max(limit, 1), 50)
        pos = query.order_by(PurchaseOrder.created_at.desc()).limit(capped).all()
        if not pos:
            extra = f" matching '{product_name}'" if product_name else ""
            return f"No purchase orders found (status: {status_label}{extra})."

        lines = [f"Purchase Orders ({len(pos)} shown | filter: {status_label}):"]
        for po in pos:
            prod = db.query(Product).filter(Product.id == po.product_id).first()
            prod_label = f"{prod.name} [{prod.sku}]" if prod else f"Product #{po.product_id}"
            date_str = po.created_at.strftime("%Y-%m-%d") if po.created_at else "N/A"
            lines.append(
                f"- PO ID {po.id} | {po.order_number} | {prod_label} | Qty: {po.quantity} | "
                f"Total: Rs.{po.total_cost:,.0f} | Supplier: {po.supplier or 'N/A'} | "
                f"Status: {po.status.value.upper()} | Date: {date_str}"
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def list_suppliers(search: Optional[str] = None) -> str:
    """List active suppliers with contact details, optionally filtered by name, email, or contact person."""
    db = _db()
    try:
        query = db.query(Supplier).filter(Supplier.is_active == True)
        if search and search.strip():
            term = normalize_search_text(search)
            if term:
                query = query.filter(
                    text_search_filter([Supplier.name, Supplier.email, Supplier.contact_person], term)
                )
        suppliers = query.order_by(Supplier.name).limit(50).all()
        if not suppliers:
            if search:
                return f"No active suppliers found matching '{search}'."
            return "No active suppliers found."

        lines = [f"Active Suppliers ({len(suppliers)} found):"]
        for s in suppliers:
            email_info = s.email if s.email and s.email.strip() else "No email on file"
            contact_info = s.contact_person or "N/A"
            phone_info = s.phone or "N/A"
            lines.append(
                f"- ID {s.id}: {s.name} | Contact: {contact_info} | Phone: {phone_info} | Email: {email_info}"
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def update_product_details(
    product_id: int,
    cost_price: Optional[float] = None,
    reorder_level: Optional[int] = None,
    category: Optional[str] = None,
) -> str:
    """Update an existing product's cost_price, reorder_level, and/or category.
    Use update_price for selling price changes and update_product_supplier for supplier changes."""
    if cost_price is None and reorder_level is None and not (category and category.strip()):
        return "Provide at least one field to update: cost_price, reorder_level, or category."
    if cost_price is not None and cost_price <= 0:
        return "Cost price must be greater than zero."
    if reorder_level is not None and reorder_level < 0:
        return "Reorder level cannot be negative."

    canonical_cat = None
    if category and category.strip():
        canonical_cat = _normalize_category(category)
        if not canonical_cat:
            return (
                f"Invalid category '{category}'. "
                f"Category must be one of: {', '.join(VALID_CATEGORIES)}."
            )

    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."

        changes = []
        warning = ""
        if cost_price is not None:
            old_cost = product.cost_price
            product.cost_price = cost_price
            changes.append(f"Cost Price    : Rs.{old_cost:,.0f} → Rs.{cost_price:,.0f}")
            if cost_price > product.price:
                warning = (
                    f"\nWARNING: New cost price (Rs.{cost_price:,.0f}) is above current selling price "
                    f"(Rs.{product.price:,.0f}). Consider raising the selling price with update_price."
                )
        if reorder_level is not None:
            old_reorder = product.reorder_level
            product.reorder_level = reorder_level
            changes.append(f"Reorder Level : {old_reorder} → {reorder_level} units")
        if canonical_cat:
            old_cat = product.category
            product.category = canonical_cat
            changes.append(f"Category      : {old_cat} → {canonical_cat}")

        sync_note = ""
        if cost_price is not None:
            synced = sync_product_price_changes(db, product)
            parts = []
            if synced["pos_updated"]:
                parts.append(f"{synced['pos_updated']} pending PO(s) recalculated")
            if synced["promos_expired"]:
                parts.append(f"{synced['promos_expired']} promotion(s) expired (below new cost)")
            if parts:
                sync_note = "\nSync          : " + "; ".join(parts)

        db.commit()
        return (
            f"Product Updated: {product.name} (SKU: {product.sku})\n"
            + "\n".join(changes)
            + sync_note
            + warning
        )
    except Exception as e:
        db.rollback()
        return f"Failed to update product details: {str(e)}"
    finally:
        db.close()


@function_tool
def send_purchase_order_email(po_id: int) -> str:
    """Send (or resend) the Purchase Order PDF email to the supplier for an approved or sent_to_vendor PO."""
    db = _db()
    try:
        po = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
        if not po:
            return f"Purchase Order with ID {po_id} not found."
        if po.status == PurchaseOrderStatus.pending:
            return f"PO {po.order_number} is still PENDING approval (Rs.{po.total_cost:,.0f}). It must be approved before emailing the supplier."
        if po.status in (PurchaseOrderStatus.rejected, PurchaseOrderStatus.received):
            return f"Cannot email PO {po.order_number} because its status is '{po.status.value}'."

        supplier = db.query(Supplier).filter(Supplier.id == po.supplier_id).first() if po.supplier_id else None
        if not supplier and po.supplier:
            supplier = db.query(Supplier).filter(
                Supplier.name.ilike(f"%{po.supplier}%"),
                Supplier.is_active == True,
            ).first()
            if supplier:
                po.supplier_id = supplier.id

        if not supplier or not supplier.email or not supplier.email.strip():
            return (
                f"Cannot send PO email for {po.order_number} — no email address is on file for supplier "
                f"'{po.supplier or 'Unknown'}'. Update the supplier's email first."
            )

        ok = send_vendor_email(supplier, po)
        if not ok:
            return f"Failed to email PO {po.order_number} to {supplier.name} ({supplier.email}) — check Brevo API settings."

        po.status = PurchaseOrderStatus.sent_to_vendor
        db.add(Notification(
            type=NotificationType.purchase_order,
            title="Vendor Email Sent",
            message=f"PO {po.order_number} emailed to {supplier.name} ({supplier.email}).",
            reference_id=po.id,
            reference_type="purchase_order",
        ))
        db.commit()
        return (
            f"Purchase Order Email Sent:\n"
            f"Order Number : {po.order_number}\n"
            f"Supplier     : {supplier.name} ({supplier.email})\n"
            f"Quantity     : {po.quantity} units\n"
            f"Total Cost   : Rs.{po.total_cost:,.0f}\n"
            f"Status       : SENT_TO_VENDOR"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to send PO email: {str(e)}"
    finally:
        db.close()

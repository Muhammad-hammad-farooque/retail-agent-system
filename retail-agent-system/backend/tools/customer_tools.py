import logging
import re
import time
from typing import Optional
from agents import function_tool
from ..database import SessionLocal
from ..models.customer import Customer
from ..models.invoice import Invoice, InvoiceStatus
from ..models.complaint import Complaint, ComplaintStatus
from ..models.notification import Notification, NotificationType
from ..tools.email_tools import send_complaint_resolution_email
from ..rag.pipeline import rag_pipeline

logger = logging.getLogger(__name__)


def _db():
    return SessionLocal()


@function_tool
def get_customer_info(customer_id: int) -> str:
    """Get customer profile information by customer ID."""
    db = _db()
    try:
        customer = db.query(Customer).filter(Customer.id == customer_id).first()
        if not customer:
            return f"Customer with ID {customer_id} not found."
        phone_masked = f"****{customer.phone[-4:]}" if customer.phone and len(customer.phone) >= 4 else "N/A"
        address_masked = customer.address[:10] + "..." if customer.address else "N/A"
        return (
            f"Customer Profile:\n"
            f"ID: {customer.id}\n"
            f"Name: {customer.name}\n"
            f"Email: {customer.email}\n"
            f"Phone: {phone_masked}\n"
            f"Address: {address_masked}\n"
            f"Loyalty Points: {customer.loyalty_points}\n"
            f"Total Spent: Rs.{customer.total_spent:,.0f}\n"
            f"Status: {'Active' if customer.is_active else 'Inactive'}"
        )
    finally:
        db.close()


@function_tool
def get_order_history(customer_id: int, limit: int = 10) -> str:
    """Get recent order/invoice history for a customer."""
    db = _db()
    try:
        customer = db.query(Customer).filter(Customer.id == customer_id).first()
        if not customer:
            return f"Customer with ID {customer_id} not found."
        invoices = (
            db.query(Invoice)
            .filter(Invoice.customer_id == customer_id)
            .order_by(Invoice.created_at.desc())
            .limit(limit)
            .all()
        )
        if not invoices:
            return f"No orders found for customer {customer.name}."
        lines = [f"Order History for {customer.name} (last {len(invoices)} orders):"]
        for inv in invoices:
            lines.append(
                f"  [{inv.invoice_number}] {inv.created_at.strftime('%Y-%m-%d')} | "
                f"Rs.{inv.net_amount:,.0f} | {inv.status.value.upper()} | {inv.payment_method or 'N/A'}"
            )
        total = sum(i.net_amount for i in invoices if i.status == InvoiceStatus.paid)
        lines.append(f"\nTotal Paid (shown): Rs.{total:,.0f}")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def update_loyalty_points(customer_id: int, points_change: int) -> str:
    """Add or deduct loyalty points for a customer. Use negative value to deduct."""
    db = _db()
    try:
        customer = db.query(Customer).filter(Customer.id == customer_id).first()
        if not customer:
            return f"Customer with ID {customer_id} not found."
        old_points = customer.loyalty_points
        new_points = old_points + points_change
        if new_points < 0:
            return f"Cannot deduct {abs(points_change)} points — customer only has {old_points} points."
        customer.loyalty_points = new_points
        db.commit()
        action = "Added" if points_change > 0 else "Deducted"
        return f"{action} {abs(points_change)} loyalty points for {customer.name}. Balance: {old_points} → {new_points} points."
    finally:
        db.close()


def _phone_digits(phone: str) -> str:
    """Last 10 digits, so 0300-1234567, +92 300 1234567 and 923001234567 all compare equal."""
    return re.sub(r"\D", "", phone or "")[-10:]


@function_tool
def find_customer(query: str) -> str:
    """Find customers by ID (e.g. "45" or "#45"), phone number (any format) or name (partial match)."""
    db = _db()
    try:
        text = query.strip()
        digits = re.sub(r"\D", "", text)
        if re.fullmatch(r"(?:id\s*)?#?\s*\d{1,6}", text, re.IGNORECASE):
            customers = db.query(Customer).filter(Customer.id == int(digits)).all()
        elif len(digits) >= 7:
            wanted = _phone_digits(digits)
            customers = [
                c for c in db.query(Customer).filter(Customer.phone.isnot(None)).all()
                if _phone_digits(c.phone) == wanted
            ]
        else:
            customers = db.query(Customer).filter(Customer.name.ilike(f"%{text}%")).limit(10).all()
        if not customers:
            return f"No customers found matching '{query}'."
        lines = [f"Customers matching '{query}':"]
        for c in customers[:10]:
            phone = f"****{_phone_digits(c.phone)[-4:]}" if c.phone else "no phone"
            lines.append(f"  ID {c.id}: {c.name} | Phone: {phone} | Points: {c.loyalty_points}")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def search_faq(query: str) -> str:
    """Search the store FAQ knowledge base for answers to customer questions. Uses semantic search."""
    try:
        chunks = rag_pipeline.search(query, top_k=3)
    except Exception:
        # Say so plainly: the agent would otherwise read this as "no such policy"
        logger.exception("FAQ search failed")
        return ("FAQ SEARCH UNAVAILABLE: the knowledge base could not be searched because of a "
                "technical error. Tell the customer you cannot look up store policies right now, "
                "and do not guess the policy.")
    if not chunks:
        return "No relevant FAQ information found. Please contact customer support directly."
    lines = [f"FAQ Results for: '{query}'"]
    for i, chunk in enumerate(chunks, 1):
        lines.append(f"\n[{i}] (relevance: {chunk['relevance_score']:.2f})")
        lines.append(chunk["content"])
    return "\n".join(lines)


@function_tool
def handle_complaint(customer_id: int, complaint: str) -> str:
    """Log and acknowledge a customer complaint."""
    db = _db()
    try:
        customer = db.query(Customer).filter(Customer.id == customer_id).first()
        name = customer.name if customer else f"Customer #{customer_id}"
        reference = f"COMP-{customer_id}-{time.strftime('%Y%m%d%H%M%S')}"
        record = Complaint(
            customer_id=customer_id,
            complaint=complaint,
            reference=reference,
        )
        db.add(record)
        notif = Notification(
            type=NotificationType.complaint,
            title="New Customer Complaint",
            message=f"{name}: {complaint[:100]}",
            reference_id=customer_id,
            reference_type="customer",
        )
        db.add(notif)
        db.commit()
        return (
            f"Complaint Registered for {name}:\n"
            f"Issue: {complaint}\n"
            f"Status: RECEIVED\n"
            f"Resolution: Our team will contact you within 24 hours.\n"
            f"Reference: {reference}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to register complaint: {str(e)}"
    finally:
        db.close()


@function_tool
def list_complaints(
    status: Optional[str] = None,
    customer_id: Optional[int] = None,
    reference: Optional[str] = None,
    limit: int = 20,
) -> str:
    """List customer complaints, optionally filtered by status ('received', 'in_progress', 'resolved', or 'open'), customer_id, or reference number (COMP-...)."""
    db = _db()
    try:
        query = db.query(Complaint)
        status_label = "all"
        if status and status.strip().lower() != "all":
            normalized = status.strip().lower().replace(" ", "_").replace("-", "_")
            if normalized == "open":
                query = query.filter(Complaint.status.in_([
                    ComplaintStatus.received,
                    ComplaintStatus.in_progress,
                ]))
                status_label = "open"
            else:
                try:
                    enum_status = ComplaintStatus(normalized)
                except ValueError:
                    valid = ", ".join(s.value for s in ComplaintStatus) + ", open"
                    return f"Invalid status '{status}'. Use one of: {valid}."
                query = query.filter(Complaint.status == enum_status)
                status_label = enum_status.value

        if customer_id is not None:
            query = query.filter(Complaint.customer_id == customer_id)
        if reference and reference.strip():
            query = query.filter(Complaint.reference.ilike(f"%{reference.strip()}%"))

        capped = min(max(limit, 1), 50)
        complaints = query.order_by(Complaint.created_at.desc()).limit(capped).all()
        if not complaints:
            return f"No complaints found (status: {status_label})."

        lines = [f"Customer Complaints ({len(complaints)} shown | filter: {status_label}):"]
        for c in complaints:
            customer = db.query(Customer).filter(Customer.id == c.customer_id).first()
            cust_name = customer.name if customer else f"Customer #{c.customer_id}"
            date_str = c.created_at.strftime("%Y-%m-%d") if c.created_at else "N/A"
            lines.append(
                f"- ID {c.id} | {c.reference} | {cust_name} (ID {c.customer_id}) | "
                f"Status: {c.status.value.upper()} | {date_str} | Issue: {c.complaint}"
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def update_complaint_status(reference_or_id: str, status: str) -> str:
    """Update the status of a complaint by reference number (e.g. 'COMP-12-...') or complaint ID.
    Valid statuses: 'received', 'in_progress', 'resolved'. Marking a complaint as 'resolved' automatically emails the customer."""
    normalized = status.strip().lower().replace(" ", "_").replace("-", "_")
    try:
        new_status = ComplaintStatus(normalized)
    except ValueError:
        valid = ", ".join(s.value for s in ComplaintStatus)
        return f"Invalid status '{status}'. Use one of: {valid}."

    target = reference_or_id.strip()
    db = _db()
    try:
        if re.fullmatch(r"#?\d+", target):
            complaint = db.query(Complaint).filter(Complaint.id == int(target.lstrip("#"))).first()
        else:
            complaint = db.query(Complaint).filter(Complaint.reference.ilike(target)).first()

        if not complaint:
            return f"Complaint '{reference_or_id}' not found."

        old_status = complaint.status.value
        complaint.status = new_status
        email_note = ""

        if new_status == ComplaintStatus.resolved:
            customer = db.query(Customer).filter(Customer.id == complaint.customer_id).first()
            if customer:
                email_sent = send_complaint_resolution_email(customer, complaint)
                email_note = (
                    f"Resolution email sent to {customer.name}."
                    if email_sent else "No resolution email sent (no email on file or email service error)."
                )
                db.add(Notification(
                    type=NotificationType.complaint,
                    title="Complaint Resolved",
                    message=f"Complaint {complaint.reference} resolved. {email_note}",
                    reference_id=complaint.id,
                    reference_type="complaint",
                ))

        db.commit()
        result = (
            f"Complaint Status Updated:\n"
            f"Reference  : {complaint.reference}\n"
            f"Status     : {old_status.upper()} → {new_status.value.upper()}"
        )
        if email_note:
            result += f"\nEmail      : {email_note}"
        return result
    except Exception as e:
        db.rollback()
        return f"Failed to update complaint status: {str(e)}"
    finally:
        db.close()

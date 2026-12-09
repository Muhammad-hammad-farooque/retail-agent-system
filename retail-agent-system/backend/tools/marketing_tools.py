import os
from typing import Optional
from datetime import datetime, timedelta, timezone
from sqlalchemy import func
from agents import function_tool
from ..database import SessionLocal
from ..pricing import sync_product_price_changes
from ..models.product import Product
from ..models.sale import Sale
from ..models.promotion import Promotion, PromotionStatus
from ..models.customer import Customer
from ..models.notification import Notification, NotificationType
from ..tools.email_tools import send_single_email


def _db():
    return SessionLocal()


@function_tool
def get_sales_trends(days: int = 30, category: Optional[str] = None) -> str:
    """Get daily sales trends for the past N days, optionally filtered by category."""
    db = _db()
    try:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        query = db.query(
            func.date(Sale.sale_date).label("date"),
            func.sum(Sale.revenue).label("revenue"),
            func.sum(Sale.quantity_sold).label("units"),
        ).filter(Sale.sale_date >= since)
        if category:
            query = query.filter(Sale.category == category)
        results = query.group_by(func.date(Sale.sale_date)).order_by(func.date(Sale.sale_date)).all()

        if not results:
            return "No sales data found for this period."

        total_rev = sum(r.revenue for r in results)
        avg_daily = total_rev / days
        lines = [f"Sales Trends — Last {days} days{' | ' + category if category else ''}:"]
        lines.append(f"Total Revenue: Rs.{total_rev:,.0f} | Avg Daily: Rs.{avg_daily:,.0f}")
        lines.append("\nDaily Breakdown (last 7 days):")
        for row in results[-7:]:
            lines.append(f"  {row.date}: Rs.{row.revenue:,.0f} | {row.units} units")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def get_top_products(limit: int = 5, days: int = 30) -> str:
    """Get top-performing products by revenue for marketing focus."""
    db = _db()
    try:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        results = (
            db.query(Sale.product_id, func.sum(Sale.revenue).label("revenue"), func.sum(Sale.quantity_sold).label("units"))
            .filter(Sale.sale_date >= since)
            .group_by(Sale.product_id)
            .order_by(func.sum(Sale.revenue).desc())
            .limit(limit)
            .all()
        )
        if not results:
            return "No product sales data available."
        lines = [f"Top {limit} Products for Marketing (Last {days} days):"]
        for pid, revenue, units in results:
            product = db.query(Product).filter(Product.id == pid).first()
            name = product.name if product else f"Product #{pid}"
            category = product.category if product else "Unknown"
            lines.append(f"  {name} ({category}): Rs.{revenue:,.0f} | {units} units")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def update_price(product_id: int, new_price: float) -> str:
    """Update the selling price of a product."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        if new_price <= 0:
            return "Price must be greater than zero."
        if new_price < product.cost_price:
            return (
                f"Warning: New price Rs.{new_price:,.0f} is below cost price Rs.{product.cost_price:,.0f}. "
                f"This will result in a loss. Price NOT updated."
            )
        old_price = product.price
        product.price = new_price
        sync_product_price_changes(db, product)
        db.commit()
        change_pct = ((new_price - old_price) / old_price) * 100
        return (
            f"Price updated for {product.name}:\n"
            f"Old Price: Rs.{old_price:,.0f}\n"
            f"New Price: Rs.{new_price:,.0f}\n"
            f"Change: {change_pct:+.1f}%"
        )
    finally:
        db.close()


@function_tool
def create_promotion(product_id: int, discount_pct: float, start_date: str, end_date: str) -> str:
    """Create a promotional discount for a product (discount_pct: 0-100)."""
    db = _db()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return f"Product with ID {product_id} not found."
        if not (0 < discount_pct <= 70):
            return "Discount must be between 1% and 70%."
        discounted_price = product.price * (1 - discount_pct / 100)
        if discounted_price < product.cost_price:
            return (
                f"Discount of {discount_pct}% would price the product below cost. "
                f"Maximum allowed discount: {((product.price - product.cost_price) / product.price * 100):.1f}%"
            )
        promo = Promotion(
            product_id=product_id,
            discount_pct=discount_pct,
            original_price=product.price,
            promo_price=discounted_price,
            start_date=start_date,
            end_date=end_date,
        )
        db.add(promo)
        notif = Notification(
            type=NotificationType.promotion,
            title="New Promotion Created",
            message=f"{discount_pct}% off on {product.name} from {start_date} to {end_date}",
            reference_id=product_id,
            reference_type="product",
        )
        db.add(notif)
        db.commit()
        return (
            f"Promotion Created:\n"
            f"Product: {product.name}\n"
            f"Discount: {discount_pct}%\n"
            f"Original Price: Rs.{product.price:,.0f}\n"
            f"Promo Price: Rs.{discounted_price:,.0f}\n"
            f"Valid: {start_date} to {end_date}\n"
            f"Status: ACTIVE"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to create promotion: {str(e)}"
    finally:
        db.close()


@function_tool
def create_category_promotion(category: str, discount_pct: float, start_date: str, end_date: str) -> str:
    """Create a promotional discount for ALL products in a category at once.
    Use this when the user wants to apply a discount to an entire category (e.g. all Clothing items).
    discount_pct: 0-70. Products where the discount would go below cost price get the maximum safe discount instead."""
    db = _db()
    try:
        products = db.query(Product).filter(
            Product.category.ilike(f"%{category}%"),
            Product.is_active == True,
        ).all()

        if not products:
            return f"No active products found in category '{category}'."

        if not (0 < discount_pct <= 70):
            return "Discount must be between 1% and 70%."

        created = []
        skipped = []

        for product in products:
            effective_discount = discount_pct
            discounted_price = product.price * (1 - effective_discount / 100)

            if discounted_price < product.cost_price:
                max_safe = ((product.price - product.cost_price) / product.price) * 100
                if max_safe <= 0:
                    skipped.append(f"{product.name} (no margin)")
                    continue
                effective_discount = round(max_safe * 0.95, 1)
                discounted_price = product.price * (1 - effective_discount / 100)

            promo = Promotion(
                product_id=product.id,
                discount_pct=effective_discount,
                original_price=product.price,
                promo_price=discounted_price,
                start_date=start_date,
                end_date=end_date,
            )
            db.add(promo)
            created.append(f"  {product.name}: {effective_discount}% off  Rs.{product.price:,.0f} -> Rs.{discounted_price:,.0f}")

        if created:
            db.add(Notification(
                type=NotificationType.promotion,
                title=f"Category Promotion: {category}",
                message=f"{discount_pct}% off on all {category} items from {start_date} to {end_date}. {len(created)} products included.",
                reference_id=None,
                reference_type="category",
            ))
            db.commit()

        lines = [
            f"Category Promotion Created: {category}",
            f"Requested Discount : {discount_pct}%",
            f"Valid              : {start_date} to {end_date}",
            f"Products Created   : {len(created)}",
        ]
        if created:
            lines.append("\nProducts included:")
            lines.extend(created[:25])
            if len(created) > 25:
                lines.append(f"  ...and {len(created) - 25} more products.")
        if skipped:
            lines.append(f"\nSkipped ({len(skipped)} products — zero margin):")
            lines.extend(f"  {s}" for s in skipped[:15])
            if len(skipped) > 15:
                lines.append(f"  ...and {len(skipped) - 15} more.")

        return "\n".join(lines)

    except Exception as e:
        db.rollback()
        return f"Failed to create category promotion: {str(e)}"
    finally:
        db.close()


@function_tool
def send_promotional_email(
    subject: str,
    message: str,
    min_loyalty_points: int = 0,
    customer_name: Optional[str] = None,
    top_n: Optional[int] = None,
) -> str:
    """Send a promotional email to customers.
    - customer_name: send to a specific customer only (partial name match, e.g. 'ahmed ali')
    - top_n: send to the top N customers ranked by loyalty points and total spent (e.g. 20 for 'top 20 customers')
    - min_loyalty_points: filter by loyalty points (e.g. 500 for VIP only). Ignored if customer_name is set.
    - Leave all at default to send to all customers."""
    if top_n is not None and top_n <= 0:
        return "top_n must be greater than zero."
    db = _db()
    try:
        query = db.query(Customer).filter(
            Customer.is_active == True,
            Customer.email.isnot(None),
        )

        if customer_name:
            query = query.filter(Customer.name.ilike(f"%{customer_name}%"))
        else:
            query = query.filter(Customer.loyalty_points >= min_loyalty_points).order_by(
                Customer.loyalty_points.desc(),
                Customer.total_spent.desc(),
            )
            if top_n is not None:
                query = query.limit(top_n)

        customers = query.all()

        if not customers:
            if customer_name:
                return f"No customer found matching '{customer_name}' with an email address on file."
            return f"No customers found with loyalty points >= {min_loyalty_points}."

        sent = 0
        failed = 0
        errors = []
        for customer in customers:
            personalized_body = f"Dear {customer.name},\n\n{message}\n\nYour Loyalty Points: {customer.loyalty_points}\n\nRegards,\nRetail Store Team"
            ok, err = send_single_email(customer.email, subject, personalized_body)
            if ok:
                sent += 1
            else:
                failed += 1
                errors.append(f"  {customer.name} ({customer.email}): {err}")

        if customer_name:
            target_label = f"Customer: {customer_name}"
        elif top_n is not None and min_loyalty_points > 0:
            target_label = f"Top {top_n} Customers (Loyalty Points >= {min_loyalty_points})"
        elif top_n is not None:
            target_label = f"Top {top_n} Customers"
        else:
            target_label = f"Loyalty Points >= {min_loyalty_points}"

        db.add(Notification(
            type=NotificationType.promotion,
            title="Promotional Email Campaign Sent",
            message=f"Email '{subject}' sent to {sent} customers ({target_label}). Failed: {failed}.",
            reference_id=None,
            reference_type="marketing",
        ))
        db.commit()

        result = (
            f"Promotional Email Campaign:\n"
            f"Subject        : {subject}\n"
            f"Target         : {target_label}\n"
            f"Total Customers: {len(customers)}\n"
            f"Emails Sent    : {sent}\n"
            f"Failed         : {failed}\n"
            f"Status         : {'SUCCESS' if failed == 0 else ('FAILED' if sent == 0 else 'PARTIAL')}"
        )
        if errors:
            result += "\n\nFailure Reasons:\n" + "\n".join(errors)
        return result
    except Exception as e:
        db.rollback()
        return f"Failed to send promotional emails: {str(e)}"
    finally:
        db.close()


@function_tool
def send_promotional_sms(
    message: str,
    min_loyalty_points: int = 0,
    top_n: Optional[int] = None,
) -> str:
    """Send a promotional SMS to customers via Twilio. Optionally filter by minimum loyalty points or top_n customers (ranked by loyalty points and total spent). Use defaults to send to all customers."""
    if top_n is not None and top_n <= 0:
        return "top_n must be greater than zero."
    account_sid = os.getenv("TWILIO_ACCOUNT_SID")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    from_number = os.getenv("TWILIO_PHONE_NUMBER")

    if not account_sid or not auth_token or not from_number:
        return "Twilio credentials not configured. Add TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_PHONE_NUMBER to your .env file."

    try:
        from twilio.rest import Client
        client = Client(account_sid, auth_token)
    except ImportError:
        return "Twilio package not installed. Run: pip install twilio"

    db = _db()
    try:
        query = db.query(Customer).filter(
            Customer.is_active == True,
            Customer.phone != None,
            Customer.loyalty_points >= min_loyalty_points,
        ).order_by(
            Customer.loyalty_points.desc(),
            Customer.total_spent.desc(),
        )
        if top_n is not None:
            query = query.limit(top_n)
        customers = query.all()

        if not customers:
            return f"No customers found with phone numbers and loyalty points >= {min_loyalty_points}."

        sent = 0
        failed = 0
        for customer in customers:
            try:
                client.messages.create(
                    body=f"Hi {customer.name}! {message}",
                    from_=from_number,
                    to=customer.phone,
                )
                sent += 1
            except Exception:
                failed += 1

        if top_n is not None and min_loyalty_points > 0:
            target_label = f"Top {top_n} Customers (Loyalty Points >= {min_loyalty_points})"
        elif top_n is not None:
            target_label = f"Top {top_n} Customers"
        else:
            target_label = f"Loyalty Points >= {min_loyalty_points}"

        db.add(Notification(
            type=NotificationType.promotion,
            title="Promotional SMS Campaign Sent",
            message=f"SMS sent to {sent} customers ({target_label}). Failed: {failed}.",
            reference_id=None,
            reference_type="marketing",
        ))
        db.commit()

        return (
            f"Promotional SMS Campaign:\n"
            f"Target Filter  : {target_label}\n"
            f"Total Customers: {len(customers)}\n"
            f"SMS Sent       : {sent}\n"
            f"Failed         : {failed}\n"
            f"Status         : {'SUCCESS' if failed == 0 else 'PARTIAL'}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to send promotional SMS: {str(e)}"
    finally:
        db.close()


@function_tool
def generate_marketing_report() -> str:
    """Generate a comprehensive marketing performance report."""
    db = _db()
    try:
        now = datetime.now(timezone.utc)
        last_30 = now - timedelta(days=30)
        last_7 = now - timedelta(days=7)

        rev_30 = db.query(func.sum(Sale.revenue)).filter(Sale.sale_date >= last_30).scalar() or 0
        rev_7 = db.query(func.sum(Sale.revenue)).filter(Sale.sale_date >= last_7).scalar() or 0

        top_cat = (
            db.query(Sale.category, func.sum(Sale.revenue).label("rev"))
            .filter(Sale.sale_date >= last_30)
            .group_by(Sale.category)
            .order_by(func.sum(Sale.revenue).desc())
            .first()
        )

        low_margin = (
            db.query(Product)
            .filter(Product.is_active == True)
            .all()
        )
        low_margin_products = [p for p in low_margin if p.cost_price > 0 and ((p.price - p.cost_price) / p.price) < 0.15]

        lines = [
            "=== MARKETING PERFORMANCE REPORT ===",
            f"Generated: {now.strftime('%Y-%m-%d %H:%M')}",
            "",
            f"Revenue Last 7 Days:  Rs.{rev_7:,.0f}",
            f"Revenue Last 30 Days: Rs.{rev_30:,.0f}",
            f"Best Category: {top_cat[0] if top_cat else 'N/A'} (Rs.{top_cat[1]:,.0f})" if top_cat else "Best Category: N/A",
            "",
            f"Low Margin Products ({len(low_margin_products)} items < 15% margin):",
        ]
        for p in low_margin_products[:5]:
            margin = ((p.price - p.cost_price) / p.price) * 100
            lines.append(f"  - {p.name}: {margin:.1f}% margin")

        lines.append("\nRecommendation: Focus promotions on top category and review low-margin products.")
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def list_promotions(
    status: str = "active",
    category: Optional[str] = None,
    limit: int = 25,
) -> str:
    """List store promotions, filtered by status ('active', 'expired', 'cancelled', or 'all') and optional product category."""
    db = _db()
    try:
        query = db.query(Promotion).join(Product, Promotion.product_id == Product.id)
        status_label = "all"
        if status and status.strip().lower() != "all":
            normalized = status.strip().lower()
            try:
                enum_status = PromotionStatus(normalized)
            except ValueError:
                valid = ", ".join(s.value for s in PromotionStatus) + ", all"
                return f"Invalid status '{status}'. Use one of: {valid}."
            query = query.filter(Promotion.status == enum_status)
            status_label = enum_status.value

        if category and category.strip():
            query = query.filter(Product.category.ilike(f"%{category.strip()}%"))

        capped = min(max(limit, 1), 50)
        promos = query.order_by(Promotion.created_at.desc()).limit(capped).all()
        if not promos:
            extra = f" in category '{category}'" if category else ""
            return f"No promotions found (status: {status_label}{extra})."

        lines = [f"Promotions ({len(promos)} shown | filter: {status_label}):"]
        for p in promos:
            prod = p.product
            prod_label = f"{prod.name} [{prod.sku}] ({prod.category})" if prod else f"Product #{p.product_id}"
            lines.append(
                f"- Promo ID {p.id} | {prod_label} | {p.discount_pct:.0f}% off "
                f"(Rs.{p.original_price:,.0f} → Rs.{p.promo_price:,.0f}) | "
                f"{p.start_date} to {p.end_date} | Status: {p.status.value.upper()}"
            )
        return "\n".join(lines)
    finally:
        db.close()


@function_tool
def update_promotion_status(promo_id: int, status: str) -> str:
    """Update a promotion's status to 'active', 'expired', or 'cancelled'."""
    normalized = status.strip().lower()
    try:
        new_status = PromotionStatus(normalized)
    except ValueError:
        valid = ", ".join(s.value for s in PromotionStatus)
        return f"Invalid status '{status}'. Use one of: {valid}."

    db = _db()
    try:
        promo = db.query(Promotion).filter(Promotion.id == promo_id).first()
        if not promo:
            return f"Promotion with ID {promo_id} not found."

        old_status = promo.status.value
        promo.status = new_status
        prod_name = promo.product.name if promo.product else f"Product #{promo.product_id}"
        db.commit()
        return (
            f"Promotion Updated:\n"
            f"Promo ID : {promo.id}\n"
            f"Product  : {prod_name}\n"
            f"Discount : {promo.discount_pct:.0f}%\n"
            f"Status   : {old_status.upper()} → {new_status.value.upper()}"
        )
    except Exception as e:
        db.rollback()
        return f"Failed to update promotion status: {str(e)}"
    finally:
        db.close()


@function_tool
def get_slow_moving_products(
    days: int = 30,
    limit: int = 10,
    category: Optional[str] = None,
) -> str:
    """Find active, in-stock products with the lowest sales volume (including zero sales) over the past N days, to target for promotions."""
    db = _db()
    try:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        sales_subq = (
            db.query(
                Sale.product_id.label("product_id"),
                func.sum(Sale.quantity_sold).label("units_sold"),
                func.sum(Sale.revenue).label("revenue"),
            )
            .filter(Sale.sale_date >= since)
            .group_by(Sale.product_id)
            .subquery()
        )

        units_expr = func.coalesce(sales_subq.c.units_sold, 0)
        rev_expr = func.coalesce(sales_subq.c.revenue, 0.0)

        query = (
            db.query(Product, units_expr.label("units_sold"), rev_expr.label("revenue"))
            .outerjoin(sales_subq, Product.id == sales_subq.c.product_id)
            .filter(Product.is_active == True, Product.quantity > 0)
        )
        if category and category.strip():
            query = query.filter(Product.category.ilike(f"%{category.strip()}%"))

        capped = min(max(limit, 1), 25)
        rows = query.order_by(units_expr.asc(), Product.quantity.desc()).limit(capped).all()
        if not rows:
            extra = f" in category '{category}'" if category else ""
            return f"No active in-stock products found{extra}."

        lines = [f"Slow-Moving Products (Last {days} days{' | ' + category if category else ''}):"]
        for product, units_sold, revenue in rows:
            margin = ((product.price - product.cost_price) / product.price * 100) if product.price > 0 else 0.0
            lines.append(
                f"- ID {product.id} | [{product.sku}] {product.name} ({product.category}) | "
                f"Sold: {int(units_sold)} units (Rs.{revenue:,.0f}) | Stock: {product.quantity} | "
                f"Price: Rs.{product.price:,.0f} (Margin: {margin:.1f}%)"
            )
        return "\n".join(lines)
    finally:
        db.close()

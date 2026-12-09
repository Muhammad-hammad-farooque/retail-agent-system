"""Shared price/cost synchronization helpers.

Whenever a product's selling `price` or purchase `cost_price` changes (from the
Inventory UI, REST API, or an AI agent tool), downstream open records stay
consistent without mutating historical closed invoices or past sales:
  - Active promotions on that product recalculate `original_price` and `promo_price`.
    Any active promotion that would now sell below `cost_price` is automatically
    expired with a notification.
  - Pending (unapproved) purchase orders on that product recalculate `unit_cost`
    and `total_cost` from the updated `cost_price`.
"""
from sqlalchemy.orm import Session

from .models.notification import Notification, NotificationType
from .models.product import Product
from .models.promotion import Promotion, PromotionStatus
from .models.purchase_order import PurchaseOrder, PurchaseOrderStatus


def sync_product_price_changes(db: Session, product: Product) -> dict[str, int]:
    """Propagate a product's updated price/cost_price to open promotions and pending POs."""
    promos_updated = 0
    promos_expired = 0
    pos_updated = 0

    active_promos = (
        db.query(Promotion)
        .filter(
            Promotion.product_id == product.id,
            Promotion.status == PromotionStatus.active,
        )
        .all()
    )
    for promo in active_promos:
        new_promo_price = round(product.price * (1 - promo.discount_pct / 100.0), 2)
        promo.original_price = product.price
        promo.promo_price = new_promo_price
        if new_promo_price < product.cost_price:
            promo.status = PromotionStatus.expired
            promos_expired += 1
            db.add(Notification(
                type=NotificationType.promotion,
                title="Promotion Expired (Below Cost)",
                message=(
                    f"{promo.discount_pct:.0f}% promotion on {product.name} was automatically expired "
                    f"because new promo price (Rs.{new_promo_price:,.0f}) fell below cost price (Rs.{product.cost_price:,.0f})."
                ),
                reference_id=product.id,
                reference_type="product",
            ))
        else:
            promos_updated += 1

    pending_pos = (
        db.query(PurchaseOrder)
        .filter(
            PurchaseOrder.product_id == product.id,
            PurchaseOrder.status == PurchaseOrderStatus.pending,
        )
        .all()
    )
    for po in pending_pos:
        if po.unit_cost != product.cost_price:
            po.unit_cost = product.cost_price
            po.total_cost = round(product.cost_price * po.quantity, 2)
            pos_updated += 1

    return {
        "promos_updated": promos_updated,
        "promos_expired": promos_expired,
        "pos_updated": pos_updated,
    }

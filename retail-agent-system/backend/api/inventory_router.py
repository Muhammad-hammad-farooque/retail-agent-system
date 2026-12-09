from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from typing import List, Optional

from ..database import get_db
from ..models.product import Product
from ..models.user import User
from ..schemas.product import ProductCreate, ProductOut, ProductUpdate
from ..auth.jwt_handler import get_current_user
from ..pricing import sync_product_price_changes
from ..search_utils import normalize_search_text, product_search_filter

router = APIRouter(prefix="/inventory", tags=["inventory"])


@router.get("/products", response_model=List[ProductOut])
def get_all_products(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    category: Optional[str] = None,
    search: Optional[str] = Query(None, description="Match against product name or SKU"),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    query = db.query(Product).filter(Product.is_active == True)
    if category:
        query = query.filter(Product.category == category)
    if search:
        term = normalize_search_text(search)
        if term:
            query = query.filter(product_search_filter(Product, term))
    # Order explicitly: without it, paging can repeat or skip rows.
    return query.order_by(Product.name).offset(skip).limit(limit).all()


@router.get("/critical", response_model=List[ProductOut])
def get_critical_stock(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Products where quantity <= reorder_level."""
    return (
        db.query(Product)
        .filter(Product.is_active == True, Product.quantity <= Product.reorder_level)
        .order_by(Product.quantity.asc())
        .all()
    )


@router.get("/products/{product_id}", response_model=ProductOut)
def get_product(product_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.post("/products", response_model=ProductOut, status_code=status.HTTP_201_CREATED)
def add_product(
    payload: ProductCreate,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    if payload.price <= 0 or payload.cost_price <= 0:
        raise HTTPException(status_code=400, detail="Price and cost price must be greater than zero")
    if payload.price < payload.cost_price:
        raise HTTPException(status_code=400, detail="Selling price cannot be below cost price")
    if db.query(Product).filter(Product.sku == payload.sku).first():
        raise HTTPException(status_code=400, detail="SKU already exists")
    product = Product(**payload.model_dump())
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


@router.patch("/products/{product_id}", response_model=ProductOut)
def update_product(
    product_id: int,
    payload: ProductUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    updates = payload.model_dump(exclude_none=True)
    new_price = updates.get("price", product.price)
    new_cost = updates.get("cost_price", product.cost_price)
    if new_price <= 0 or new_cost <= 0:
        raise HTTPException(status_code=400, detail="Price and cost price must be greater than zero")
    if new_price < new_cost:
        raise HTTPException(status_code=400, detail="Selling price cannot be below cost price")
    if "quantity" in updates and updates["quantity"] < 0:
        raise HTTPException(status_code=400, detail="Stock quantity cannot be negative")

    price_or_cost_changed = ("price" in updates and updates["price"] != product.price) or (
        "cost_price" in updates and updates["cost_price"] != product.cost_price
    )
    for field, value in updates.items():
        setattr(product, field, value)
    if price_or_cost_changed:
        sync_product_price_changes(db, product)
    db.commit()
    db.refresh(product)
    return product

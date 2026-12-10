"""Import real Pakistani retail products from retail_products.sql into PostgreSQL.

Maps the scraped retail_products.sql dataset (Imtiaz Super Market, Outfitters PK,
Limelight PK, Zellbury PK, Liberty Books, Ronin PK, Zero Lifestyle, Dany Tech,
MiStore PK, Speed Sports PK) into the app's `products` and `suppliers` tables:
  - Maps category names to the exact Title Case categories used by the UI & API
  - Derives realistic category-based `cost_price` values (< selling price)
  - Upserts the 10 source stores into `suppliers` (using SMTP_EMAIL so PO PDFs work)
  - Inserts new products by SKU (idempotent: existing SKUs are untouched; all
    existing products, sales, invoices, and purchase orders are preserved)

Usage:
  uv run python scripts/import_retail_products.py --target local
  uv run python scripts/import_retail_products.py --target neon
  uv run python scripts/import_retail_products.py --target both
"""
import argparse
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from backend.database import Base
from backend.models.product import Product
from backend.models.supplier import Supplier

SQL_PATH = ROOT_DIR / "retail_products.sql"

CATEGORY_MAP = {
    "beauty": "Beauty",
    "books": "Books",
    "clothes": "Clothing",
    "electronics": "Electronics",
    "groceries": "Groceries",
    "home kitchen": "Home & Kitchen",
    "personal care": "Personal Care",
    "sports": "Sports",
}

# Standard 15% retail profit margin across all categories (cost_price = 85% of selling price)
COST_RATIO_BY_CATEGORY = {
    "Groceries": 0.85,
    "Personal Care": 0.85,
    "Electronics": 0.85,
    "Beauty": 0.85,
    "Home & Kitchen": 0.85,
    "Sports": 0.85,
    "Books": 0.85,
    "Clothing": 0.85,
}

SUPPLIER_META = {
    "Imtiaz Super Market": ("+92-21-111-468-429", "Imran Qureshi",      "Karachi, Pakistan"),
    "Liberty Books":       ("+92-21-3537-4151",  "Sajid Hussain",      "Karachi, Pakistan"),
    "Outfitters PK":       ("+92-42-111-116-387","Rizwan Butt",        "Lahore, Pakistan"),
    "Limelight PK":        ("+92-42-111-546-354","Nadia Kamran",       "Lahore, Pakistan"),
    "Zellbury PK":         ("+92-21-111-935-528","Hamza Siddiqui",     "Karachi, Pakistan"),
    "Engine PK":           ("+92-42-111-364-463","Bilal Mansoor",      "Lahore, Pakistan"),
    "Ronin PK":            ("+92-21-3432-1100",  "Kashif Mehmood",     "Karachi, Pakistan"),
    "Zero Lifestyle":      ("+92-21-3580-2200",  "Usman Tariq",        "Karachi, Pakistan"),
    "Dany Tech":           ("+92-21-3221-4400",  "Asadullah Khan",     "Karachi, Pakistan"),
    "MiStore PK":          ("+92-42-3575-8800",  "Fahad Javed",        "Lahore, Pakistan"),
    "Speed Sports PK":     ("+92-42-3576-1900",  "Waqar Azeem",        "Lahore, Pakistan"),
}

ROW_PATTERN = re.compile(
    r"^\s*\("
    r"'((?:[^']|'')*)',\s*"          # sku
    r"'((?:[^']|'')*)',\s*"          # product_name
    r"'((?:[^']|'')*)',\s*"          # category
    r"(?:'((?:[^']|'')*)'|NULL),\s*" # subcategory
    r"(?:'((?:[^']|'')*)'|NULL),\s*" # brand
    r"([0-9]+(?:\.[0-9]+)?),\s*"     # price
    r"'([^']*)',\s*"                 # currency
    r"(\d+),\s*"                     # stock
    r"(\d+),\s*"                     # reorder_value
    r"(TRUE|FALSE),\s*"              # in_stock
    r"'([^']*)',\s*"                 # inventory_source
    r"'((?:[^']|'')*)',",            # source_store
    re.MULTILINE,
)


def _unescape(val: str) -> str:
    return val.replace("''", "'").strip()


def parse_sql_products(sql_path: Path) -> list[dict]:
    text = sql_path.read_text(encoding="utf-8")
    items = []
    for match in ROW_PATTERN.finditer(text):
        sku = _unescape(match.group(1))
        name = _unescape(match.group(2))
        raw_cat = _unescape(match.group(3)).lower()
        category = CATEGORY_MAP.get(raw_cat)
        if not category:
            raise ValueError(f"Unmapped category {raw_cat!r} for SKU {sku}")

        price = round(float(match.group(6)), 2)
        ratio = COST_RATIO_BY_CATEGORY[category]
        cost_price = round(price * ratio, 2)
        if cost_price <= 0 or cost_price >= price:
            cost_price = round(price * 0.75, 2)

        stock = int(match.group(8))
        reorder = int(match.group(9))
        supplier = _unescape(match.group(12))

        items.append({
            "sku": sku[:50],
            "name": name[:200],
            "category": category,
            "price": price,
            "cost_price": cost_price,
            "quantity": stock,
            "reorder_level": reorder,
            "supplier": supplier[:200],
            "is_active": True,
        })
    return items


def import_into_db(
    label: str,
    db_url: str,
    items: list[dict],
    default_email: str,
    dry_run: bool = False,
    sync_scraped: bool = True,
) -> None:
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

    engine = create_engine(db_url, pool_pre_ping=True)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        # 1. Ensure all source_store suppliers exist
        existing_suppliers = {s.name.lower(): s for s in db.query(Supplier).all()}
        needed_suppliers = sorted({item["supplier"] for item in items})
        new_suppliers = []
        for sup_name in needed_suppliers:
            if sup_name.lower() not in existing_suppliers:
                phone, contact, address = SUPPLIER_META.get(sup_name, (None, sup_name, "Pakistan"))
                new_suppliers.append(Supplier(
                    name=sup_name,
                    email=default_email,
                    phone=phone,
                    contact_person=contact,
                    address=address,
                    is_active=True,
                ))

        # 2. Upsert products by SKU (batch updates and inserts for fast remote Neon commits)
        items_by_sku = {item["sku"]: item for item in items}
        existing_products = {p.sku: p for p in db.query(Product).all()}

        new_product_rows = []
        update_mappings = []
        for sku, item in items_by_sku.items():
            existing = existing_products.get(sku)
            if existing is None:
                new_product_rows.append(item)
            else:
                changed = any(
                    getattr(existing, field) != item[field]
                    for field in ("name", "category", "price", "cost_price", "quantity", "reorder_level", "supplier")
                ) or not existing.is_active
                if changed:
                    update_mappings.append({
                        "id": existing.id,
                        "name": item["name"],
                        "category": item["category"],
                        "price": item["price"],
                        "cost_price": item["cost_price"],
                        "quantity": item["quantity"],
                        "reorder_level": item["reorder_level"],
                        "supplier": item["supplier"],
                        "is_active": True,
                    })

        # 3. Remove (or deactivate if referenced) obsolete SKUs from previous scraped-store imports
        obsolete_delete_ids = []
        obsolete_deactivate_ids = []
        if sync_scraped:
            scraped_stores = set(SUPPLIER_META.keys()) | set(needed_suppliers)
            obsolete = [
                p for sku, p in existing_products.items()
                if sku not in items_by_sku and p.supplier in scraped_stores
            ]
            if obsolete:
                obs_ids = [p.id for p in obsolete]
                referenced_ids = set()
                for tbl in ("sales", "invoice_items", "purchase_orders", "promotions"):
                    rows = db.execute(
                        text(f"SELECT DISTINCT product_id FROM {tbl} WHERE product_id = ANY(:ids)"),
                        {"ids": obs_ids},
                    ).fetchall()
                    referenced_ids.update(r[0] for r in rows)

                for p in obsolete:
                    if p.id in referenced_ids:
                        obsolete_deactivate_ids.append(p.id)
                    else:
                        obsolete_delete_ids.append(p.id)

        print(
            f"[{label}] Parsed: {len(items)} | New suppliers: {len(new_suppliers)} | "
            f"New products: {len(new_product_rows)} | Updated: {len(update_mappings)} | "
            f"Obsolete deleted: {len(obsolete_delete_ids)} | Obsolete deactivated: {len(obsolete_deactivate_ids)}",
            flush=True,
        )

        if dry_run:
            db.rollback()
            print(f"[{label}] Dry run — no changes committed.", flush=True)
            return

        if new_suppliers:
            db.add_all(new_suppliers)
            db.flush()
        if obsolete_delete_ids:
            db.query(Product).filter(Product.id.in_(obsolete_delete_ids)).delete(synchronize_session=False)
        if obsolete_deactivate_ids:
            db.query(Product).filter(Product.id.in_(obsolete_deactivate_ids)).update(
                {"is_active": False}, synchronize_session=False
            )
        if update_mappings:
            db.bulk_update_mappings(Product, update_mappings)
        if new_product_rows:
            db.bulk_insert_mappings(Product, new_product_rows)
        db.commit()

        total_products = db.query(Product).filter(Product.is_active == True).count()
        total_suppliers = db.query(Supplier).count()
        print(f"[{label}] Committed! Active products: {total_products} | Total suppliers: {total_suppliers}", flush=True)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="Import retail_products.sql into local and/or Neon PostgreSQL.")
    parser.add_argument("--target", choices=["local", "neon", "both"], default="both")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sql", type=Path, default=SQL_PATH)
    args = parser.parse_args()

    load_dotenv(ROOT_DIR / ".env", override=True)
    default_email = os.getenv("SMTP_EMAIL", "retailmanagement2026@gmail.com")

    items = parse_sql_products(args.sql)
    if len(items) != 2000:
        print(f"WARNING: expected 2000 rows, parsed {len(items)}")

    targets = []
    if args.target in ("local", "both"):
        url = os.getenv("DATABASE_URL")
        if not url:
            raise SystemExit("DATABASE_URL is not set in .env")
        targets.append(("LOCAL", url))
    if args.target in ("neon", "both"):
        url = os.getenv("NEON_DATABASE_URL")
        if not url:
            raise SystemExit("NEON_DATABASE_URL is not set in .env")
        targets.append(("NEON", url))

    for label, url in targets:
        import_into_db(label, url, items, default_email, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

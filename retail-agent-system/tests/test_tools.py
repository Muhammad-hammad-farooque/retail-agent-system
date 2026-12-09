"""Unit tests for all agent tools using SQLite in-memory DB."""
import pytest
from unittest.mock import patch, MagicMock

from tests.helpers import call_tool


class TestInventoryTools:

    def test_check_stock_found(self, sample_product):
        with patch("backend.tools.inventory_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.inventory_tools import check_stock
            result = call_tool(check_stock, sample_product.id)

            assert "Test Samsung TV" in result
            assert "15" in result
            assert "OK" in result

    def test_check_stock_not_found(self, db):
        with patch("backend.tools.inventory_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = None
            mock_session.return_value = mock_db

            from backend.tools.inventory_tools import check_stock
            result = call_tool(check_stock, 9999)
            assert "not found" in result.lower()

    def test_low_stock_alert_shows_critical(self, low_stock_product):
        with patch("backend.tools.inventory_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.filter.return_value.order_by.return_value.all.return_value = [low_stock_product]
            mock_session.return_value = mock_db

            from backend.tools.inventory_tools import get_low_stock_alerts
            result = call_tool(get_low_stock_alerts)
            assert "LOW STOCK" in result

    def test_update_stock_negative_blocked(self, sample_product):
        with patch("backend.tools.inventory_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.inventory_tools import update_stock
            result = call_tool(update_stock, sample_product.id, -999)
            assert "Cannot deduct" in result

    def test_create_purchase_order(self, sample_product):
        with patch("backend.tools.inventory_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            # Lookups in order: the product, an open PO today (none), the linked supplier (none)
            mock_db.query.return_value.filter.return_value.first.side_effect = [sample_product, None, None]
            mock_session.return_value = mock_db

            from backend.tools.inventory_tools import create_purchase_order
            result = call_tool(create_purchase_order, sample_product.id, 50)
            assert "Purchase Order" in result
            assert "PENDING APPROVAL" in result
            assert "Rs." in result

    def test_update_product_supplier_creates_supplier_and_links_po(self, db, sample_product):
        from backend.models.product import Product
        from backend.models.supplier import Supplier
        from backend.models.purchase_order import PurchaseOrder
        from tests.conftest import TestingSessionLocal

        with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.inventory_tools import update_product_supplier, create_purchase_order

            result = call_tool(
                update_product_supplier,
                sample_product.id,
                "Karachi Traders",
                None,
                "03172489885",
            )
            assert "Supplier Updated Successfully" in result
            assert "Samsung Pakistan" in result
            assert "Karachi Traders" in result
            assert "No email on file" in result

            # Subsequent PO should link to the new supplier, not the old one
            po_result = call_tool(create_purchase_order, sample_product.id, 1)
            assert "Karachi Traders (linked)" in po_result
            assert "Samsung Pakistan" not in po_result

        db.expire_all()
        updated_product = db.query(Product).filter(Product.id == sample_product.id).first()
        assert updated_product.supplier == "Karachi Traders"
        sup = db.query(Supplier).filter(Supplier.name == "Karachi Traders").first()
        assert sup is not None
        assert sup.phone == "03172489885"

        # Clean up created PO and supplier
        db.query(PurchaseOrder).filter(PurchaseOrder.product_id == sample_product.id).delete()
        db.delete(sup)
        db.commit()

    def test_update_product_supplier_updates_existing_supplier(self, db, sample_product):
        from backend.models.supplier import Supplier
        from tests.conftest import TestingSessionLocal

        existing = Supplier(name="Lahore Wholesale", email="old@lahore.pk", phone="03001111111")
        db.add(existing)
        db.commit()

        try:
            with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.inventory_tools import update_product_supplier
                result = call_tool(
                    update_product_supplier,
                    sample_product.id,
                    "lahore wholesale",
                    "sales@lahore.pk",
                    "03009999999",
                )
                assert "Supplier Updated Successfully" in result
                assert "Linked to existing supplier 'Lahore Wholesale'" in result
                assert "No email on file" not in result

            db.expire_all()
            refreshed = db.query(Supplier).filter(Supplier.id == existing.id).first()
            assert refreshed.email == "sales@lahore.pk"
            assert refreshed.phone == "03009999999"
        finally:
            db.delete(db.query(Supplier).filter(Supplier.id == existing.id).first())
            db.commit()

    def test_update_product_supplier_missing_product(self, db):
        from tests.conftest import TestingSessionLocal

        with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.inventory_tools import update_product_supplier
            result = call_tool(update_product_supplier, 99999, "Karachi Traders")
            assert "not found" in result.lower()

    def test_list_purchase_orders_filters_by_status_and_product(self, db, sample_product):
        from backend.models.purchase_order import PurchaseOrder, PurchaseOrderStatus
        from tests.conftest import TestingSessionLocal

        po_pending = PurchaseOrder(
            order_number="PO-TEST-PENDING",
            product_id=sample_product.id,
            quantity=10,
            unit_cost=65000.0,
            total_cost=650000.0,
            supplier="Samsung Pakistan",
            status=PurchaseOrderStatus.pending,
        )
        po_received = PurchaseOrder(
            order_number="PO-TEST-RECEIVED",
            product_id=sample_product.id,
            quantity=5,
            unit_cost=65000.0,
            total_cost=325000.0,
            supplier="Samsung Pakistan",
            status=PurchaseOrderStatus.received,
        )
        db.add_all([po_pending, po_received])
        db.commit()

        try:
            with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.inventory_tools import list_purchase_orders

                open_res = call_tool(list_purchase_orders, "open", "Samsung")
                assert "PO-TEST-PENDING" in open_res
                assert "PO-TEST-RECEIVED" not in open_res
                assert f"PO ID {po_pending.id}" in open_res

                invalid_res = call_tool(list_purchase_orders, "bogus")
                assert "Invalid status" in invalid_res
        finally:
            db.query(PurchaseOrder).filter(PurchaseOrder.order_number.in_(["PO-TEST-PENDING", "PO-TEST-RECEIVED"])).delete()
            db.commit()

    def test_list_suppliers_and_search(self, db):
        from backend.models.supplier import Supplier
        from tests.conftest import TestingSessionLocal

        s1 = Supplier(name="Alpha Distributors", email="alpha@dist.pk", phone="03001112222", contact_person="Kamran")
        s2 = Supplier(name="Beta Foods", email="", phone="03003334444")
        db.add_all([s1, s2])
        db.commit()

        try:
            with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.inventory_tools import list_suppliers
                res = call_tool(list_suppliers, "Alpha")
                assert "Alpha Distributors" in res
                assert "Beta Foods" not in res

                all_res = call_tool(list_suppliers)
                assert "Beta Foods" in all_res
                assert "No email on file" in all_res
        finally:
            db.query(Supplier).filter(Supplier.name.in_(["Alpha Distributors", "Beta Foods"])).delete()
            db.commit()

    def test_update_product_details_cost_and_reorder(self, db, sample_product):
        from backend.models.product import Product
        from tests.conftest import TestingSessionLocal

        with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.inventory_tools import update_product_details
            res = call_tool(update_product_details, sample_product.id, 90000.0, 12, "Home & Kitchen")
            assert "Product Updated" in res
            assert "90,000" in res
            assert "12 units" in res
            assert "WARNING: New cost price" in res

            invalid = call_tool(update_product_details, sample_product.id, None, None, "Random Junk")
            assert "Invalid category" in invalid

        db.expire_all()
        refreshed = db.query(Product).filter(Product.id == sample_product.id).first()
        assert refreshed.cost_price == 90000.0
        assert refreshed.reorder_level == 12
        assert refreshed.category == "Home & Kitchen"

    def test_add_product_defaults_zero_qty_normalizes_category_and_splits_phone(self, db):
        from backend.models.product import Product
        from backend.models.supplier import Supplier
        from tests.conftest import TestingSessionLocal

        try:
            with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.inventory_tools import add_product

                # Invalid random category is rejected
                bad = call_tool(add_product, "Test Detergent", "TEST-SURF-01", "Random Category", 160.0, 150.0)
                assert "Invalid category" in bad

                # Malformed supplier email (missing '@') is rejected before saving anything
                bad_email = call_tool(
                    add_product,
                    "Bunus Serf 1kg",
                    "TEST-SURF-01",
                    "Groceries",
                    160.0,
                    150.0,
                    0,
                    10,
                    "Ansari Test Traders",
                    "muhammadshayan02kgmail.com",
                )
                assert "Invalid email address" in bad_email
                assert db.query(Product).filter(Product.sku == "TEST-SURF-01").first() is None
                assert db.query(Supplier).filter(Supplier.name == "Ansari Test Traders").first() is None

                # Valid alias normalizes, quantity defaults to 0, phone in supplier_contact moves to phone
                ok = call_tool(
                    add_product,
                    "Bunus Serf 1kg",
                    "TEST-SURF-01",
                    "Household & Cleaning",
                    160.0,
                    150.0,
                    0,
                    10,
                    "Karachi Test Traders",
                    "vendor@test.pk",
                    None,
                    "03172689775",
                )
                assert "Product Added Successfully" in ok
                assert "Category : Home & Kitchen" in ok
                assert "Stock    : 0 units" in ok

            db.expire_all()
            prod = db.query(Product).filter(Product.sku == "TEST-SURF-01").first()
            sup = db.query(Supplier).filter(Supplier.name == "Karachi Test Traders").first()
            assert prod is not None and prod.quantity == 0 and prod.category == "Home & Kitchen"
            assert sup is not None and sup.phone == "03172689775" and sup.contact_person is None
        finally:
            db.query(Product).filter(Product.sku == "TEST-SURF-01").delete()
            db.query(Supplier).filter(Supplier.name == "Karachi Test Traders").delete()
            db.commit()

    def test_send_purchase_order_email(self, db, sample_product):
        from backend.models.supplier import Supplier
        from backend.models.purchase_order import PurchaseOrder, PurchaseOrderStatus
        from tests.conftest import TestingSessionLocal

        sup = Supplier(name="Email Test Vendor", email="vendor@example.com", phone="03001234567")
        db.add(sup)
        db.flush()
        po = PurchaseOrder(
            order_number="PO-EMAIL-TEST",
            product_id=sample_product.id,
            supplier_id=sup.id,
            quantity=10,
            unit_cost=150.0,
            total_cost=1500.0,
            supplier=sup.name,
            status=PurchaseOrderStatus.approved,
        )
        db.add(po)
        db.commit()

        try:
            with patch("backend.tools.inventory_tools.SessionLocal", TestingSessionLocal), \
                 patch("backend.tools.inventory_tools.send_vendor_email", return_value=True) as mock_send:
                from backend.tools.inventory_tools import send_purchase_order_email
                res = call_tool(send_purchase_order_email, po.id)
                assert "Purchase Order Email Sent" in res
                assert "SENT_TO_VENDOR" in res
                mock_send.assert_called_once()
        finally:
            db.query(PurchaseOrder).filter(PurchaseOrder.order_number == "PO-EMAIL-TEST").delete()
            db.query(Supplier).filter(Supplier.name == "Email Test Vendor").delete()
            db.commit()


class TestAccountingTools:

    def test_financial_summary_returns_string(self):
        with patch("backend.tools.accounting_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.filter.return_value.all.return_value = []
            mock_session.return_value = mock_db

            from backend.tools.accounting_tools import get_financial_summary
            result = call_tool(get_financial_summary)
            assert "Financial Summary" in result

    def test_profit_loss_returns_string(self):
        with patch("backend.tools.accounting_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.all.return_value = []
            mock_session.return_value = mock_db

            from backend.tools.accounting_tools import calculate_profit_loss
            result = call_tool(calculate_profit_loss, 30)
            assert "Profit & Loss" in result

    def test_revenue_by_category_no_data(self):
        with patch("backend.tools.accounting_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.group_by.return_value.order_by.return_value.all.return_value = []
            mock_session.return_value = mock_db

            from backend.tools.accounting_tools import get_revenue_by_category
            result = call_tool(get_revenue_by_category)
            assert "No sales data" in result


class TestCustomerTools:

    def test_get_customer_info_masks_phone(self, sample_customer):
        with patch("backend.tools.customer_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_customer
            mock_session.return_value = mock_db

            from backend.tools.customer_tools import get_customer_info
            result = call_tool(get_customer_info, sample_customer.id)
            assert "03001234567" not in result
            assert "4567" in result

    def test_get_customer_info_masks_address(self, sample_customer):
        with patch("backend.tools.customer_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_customer
            mock_session.return_value = mock_db

            from backend.tools.customer_tools import get_customer_info
            result = call_tool(get_customer_info, sample_customer.id)
            assert "House 5, Street 3, Lahore" not in result

    def test_update_loyalty_points_success(self, sample_customer):
        with patch("backend.tools.customer_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_customer
            mock_session.return_value = mock_db

            from backend.tools.customer_tools import update_loyalty_points
            result = call_tool(update_loyalty_points, sample_customer.id, 100)
            assert "Added" in result
            assert "100" in result

    def test_update_loyalty_points_insufficient(self, sample_customer):
        with patch("backend.tools.customer_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_customer
            mock_session.return_value = mock_db

            from backend.tools.customer_tools import update_loyalty_points
            result = call_tool(update_loyalty_points, sample_customer.id, -99999)
            assert "Cannot deduct" in result

    def test_handle_complaint_returns_reference(self, sample_customer):
        with patch("backend.tools.customer_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_customer
            mock_session.return_value = mock_db

            from backend.tools.customer_tools import handle_complaint
            result = call_tool(handle_complaint, sample_customer.id, "Product was damaged")
            assert "COMP-" in result
            assert "RECEIVED" in result


    @pytest.mark.parametrize("query", ["Test Cust", "0300-1234567", "+92 300 1234567", "923001234567"])
    def test_find_customer_by_name_or_phone(self, sample_customer, query):
        from tests.conftest import TestingSessionLocal
        with patch("backend.tools.customer_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.customer_tools import find_customer
            result = call_tool(find_customer, query)
            assert f"ID {sample_customer.id}: Test Customer" in result
            assert "****4567" in result
            assert "03001234567" not in result

    def test_find_customer_by_id(self, sample_customer):
        from tests.conftest import TestingSessionLocal
        with patch("backend.tools.customer_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.customer_tools import find_customer
            assert "Test Customer" in call_tool(find_customer, f"#{sample_customer.id}")

    def test_find_customer_no_match(self, sample_customer):
        from tests.conftest import TestingSessionLocal
        with patch("backend.tools.customer_tools.SessionLocal", TestingSessionLocal):
            from backend.tools.customer_tools import find_customer
            assert "No customers found" in call_tool(find_customer, "0311-9999999")

    def test_list_and_resolve_complaint(self, db, sample_customer):
        from backend.models.complaint import Complaint, ComplaintStatus
        from tests.conftest import TestingSessionLocal

        comp = Complaint(
            customer_id=sample_customer.id,
            complaint="Broken kettle lid",
            reference="COMP-TEST-99999",
            status=ComplaintStatus.received,
        )
        db.add(comp)
        db.commit()

        try:
            with patch("backend.tools.customer_tools.SessionLocal", TestingSessionLocal), \
                 patch("backend.tools.customer_tools.send_complaint_resolution_email", return_value=True) as mock_email:
                from backend.tools.customer_tools import list_complaints, update_complaint_status

                listed = call_tool(list_complaints, "open", sample_customer.id)
                assert "COMP-TEST-99999" in listed
                assert "Broken kettle lid" in listed

                updated = call_tool(update_complaint_status, "COMP-TEST-99999", "resolved")
                assert "RECEIVED → RESOLVED" in updated
                assert "Resolution email sent" in updated
                mock_email.assert_called_once()

                after_open = call_tool(list_complaints, "open", sample_customer.id)
                assert "COMP-TEST-99999" not in after_open
        finally:
            db.query(Complaint).filter(Complaint.reference == "COMP-TEST-99999").delete()
            db.commit()


class TestMarketingTools:

    def test_update_price_below_cost_blocked(self, sample_product):
        with patch("backend.tools.marketing_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.marketing_tools import update_price
            result = call_tool(update_price, sample_product.id, 100.0)
            assert "below cost" in result.lower()
            assert "NOT updated" in result

    def test_update_price_success(self, sample_product):
        with patch("backend.tools.marketing_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.marketing_tools import update_price
            result = call_tool(update_price, sample_product.id, 90000.0)
            assert "Price updated" in result

    def test_create_promotion_excess_discount_blocked(self, sample_product):
        with patch("backend.tools.marketing_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.marketing_tools import create_promotion
            result = call_tool(create_promotion, sample_product.id, 95.0, "2026-05-01", "2026-05-31")
            assert "between 1% and 70%" in result

    def test_create_promotion_below_cost_blocked(self, sample_product):
        with patch("backend.tools.marketing_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.marketing_tools import create_promotion
            # price 85,000 / cost 65,000 -> max discount 23.5%
            result = call_tool(create_promotion, sample_product.id, 30.0, "2026-05-01", "2026-05-31")
            assert "below cost" in result.lower()
            assert "Maximum allowed" in result

    def test_create_promotion_valid(self, sample_product):
        with patch("backend.tools.marketing_tools.SessionLocal") as mock_session:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = sample_product
            mock_session.return_value = mock_db

            from backend.tools.marketing_tools import create_promotion
            result = call_tool(create_promotion, sample_product.id, 10.0, "2026-05-01", "2026-05-31")
            assert "Promotion Created" in result
            assert "ACTIVE" in result

    def test_send_promotional_email_top_n_orders_and_limits(self, db):
        from backend.models.customer import Customer
        from tests.conftest import TestingSessionLocal

        c1 = Customer(name="Low Customer", email="low@test.com", loyalty_points=50, total_spent=1000.0, is_active=True)
        c2 = Customer(name="Top Customer", email="top@test.com", loyalty_points=900, total_spent=50000.0, is_active=True)
        c3 = Customer(name="Mid Customer", email="mid@test.com", loyalty_points=400, total_spent=20000.0, is_active=True)
        db.add_all([c1, c2, c3])
        db.commit()

        sent_to = []

        def fake_send(to_email, subject, body):
            sent_to.append(to_email)
            return True, ""

        with patch("backend.tools.marketing_tools.SessionLocal", TestingSessionLocal), \
             patch("backend.tools.marketing_tools.send_single_email", side_effect=fake_send):
            from backend.tools.marketing_tools import send_promotional_email
            result = call_tool(
                send_promotional_email,
                "20% Off Clothes",
                "Enjoy 20% flat discount on clothes!",
                0,
                None,
                2,
            )

        assert sent_to == ["top@test.com", "mid@test.com"]
        assert "Top 2 Customers" in result
        assert "Emails Sent    : 2" in result
        assert "Status         : SUCCESS" in result

    def test_list_and_cancel_promotion(self, db, sample_product):
        from backend.models.promotion import Promotion, PromotionStatus
        from tests.conftest import TestingSessionLocal

        promo = Promotion(
            product_id=sample_product.id,
            discount_pct=15.0,
            original_price=85000.0,
            promo_price=72250.0,
            start_date="2026-12-01",
            end_date="2026-12-31",
            status=PromotionStatus.active,
        )
        db.add(promo)
        db.commit()

        try:
            with patch("backend.tools.marketing_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.marketing_tools import list_promotions, update_promotion_status

                active_res = call_tool(list_promotions, "active", "Electronics")
                assert f"Promo ID {promo.id}" in active_res
                assert "Test Samsung TV" in active_res

                cancel_res = call_tool(update_promotion_status, promo.id, "cancelled")
                assert "ACTIVE → CANCELLED" in cancel_res

                after_res = call_tool(list_promotions, "active", "Electronics")
                assert f"Promo ID {promo.id}" not in after_res
        finally:
            db.query(Promotion).filter(Promotion.id == promo.id).delete()
            db.commit()

    def test_get_slow_moving_products_surfaces_unsold_stock(self, db, sample_product, low_stock_product):
        from backend.models.sale import Sale
        from tests.conftest import TestingSessionLocal

        # Give low_stock_product high sales; sample_product has 0 sales
        sale = Sale(
            product_id=low_stock_product.id,
            quantity_sold=50,
            revenue=25000.0,
            profit=10000.0,
            category=low_stock_product.category,
        )
        db.add(sale)
        db.commit()

        try:
            with patch("backend.tools.marketing_tools.SessionLocal", TestingSessionLocal):
                from backend.tools.marketing_tools import get_slow_moving_products
                res = call_tool(get_slow_moving_products, 30, 5)
                assert "Slow-Moving Products" in res
                # Unsold sample_product must rank before fast-selling low_stock_product
                assert res.index("Test Samsung TV") < res.index("Low Stock Item")
                assert "Sold: 0 units" in res
        finally:
            db.delete(sale)
            db.commit()

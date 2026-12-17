import unittest
from datetime import date, datetime

from flask import Flask

from app.ai.tools_procurement import tool_get_open_purchase_orders
from app.models.database import (
    DeliverySchedule,
    Material,
    PartDrawingMapping,
    PurchaseOrder,
    User,
    db,
)


class AiOpenPurchaseOrdersTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(self.app)

        with self.app.app_context():
            db.create_all()
            buyer = User(
                id='B01',
                username='buyer01',
                full_name='測試採購員',
                role='buyer',
            )
            material = Material(
                material_id='080200546603',
                description='測試主軸',
            )
            po = PurchaseOrder(
                po_number='4500000001',
                material_id='080200546603',
                description='測試主軸',
                buyer_id='B01',
                purchase_group='B01',
                supplier='測試供應商',
                ordered_quantity=10,
                outstanding_quantity=5,
                status='pending',
            )
            schedule = DeliverySchedule(
                material_id='080200546603',
                po_number='4500000001',
                expected_date=date(2026, 12, 20),
                quantity=3,
                status='pending',
                updated_at=datetime(2026, 12, 18, 10, 0, 0),
            )
            mapping = PartDrawingMapping(
                part_number='0802005466',
                drawing_number='D-TEST-001',
            )
            db.session.add_all([buyer, material, po, schedule, mapping])
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def test_open_purchase_orders_returns_page_and_filters(self):
        with self.app.app_context():
            result = tool_get_open_purchase_orders(
                buyer_id='B01',
                search='080200546603',
                date_start='2026-12-18',
                date_end='2026-12-18',
                page=1,
                per_page=100,
            )

        self.assertEqual(result['總筆數'], 1)
        self.assertEqual(result['回傳筆數'], 1)
        self.assertFalse(result['truncated'])
        self.assertTrue(result['complete'])
        row = result['未結採購單清單'][0]
        self.assertEqual(row['採購單號'], '4500000001')
        self.assertEqual(row['採購人員'], '測試採購員')
        self.assertEqual(row['圖號'], 'D-TEST-001')
        self.assertEqual(row['未結數量'], 5)
        self.assertEqual(row['分批交期'][0]['交貨數量'], 3)

    def test_open_purchase_orders_date_filter_excludes_other_dates(self):
        with self.app.app_context():
            result = tool_get_open_purchase_orders(
                date_start='2026-12-19',
                date_end='2026-12-19',
            )

        self.assertEqual(result['總筆數'], 0)
        self.assertEqual(result['未結採購單清單'], [])

    def test_open_purchase_orders_rejects_invalid_pagination(self):
        with self.app.app_context():
            result = tool_get_open_purchase_orders(page=0, per_page=201)

        self.assertIn('error', result)


if __name__ == '__main__':
    unittest.main()

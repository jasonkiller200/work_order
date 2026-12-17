import unittest
from unittest.mock import patch

from flask import Flask

from app.ai.tools_admin import (
    tool_get_admin_analytics,
    tool_get_component_requirements,
    tool_get_part_drawing_mappings,
    tool_get_users,
)
from app.controllers.auth_controller import auth_bp
from app.controllers.page_controller import page_bp
from app.models.database import (
    ComponentRequirement,
    PartDrawingMapping,
    User,
    db,
)


class AiAdminToolsTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        self.app.secret_key = 'test'
        db.init_app(self.app)

        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                ComponentRequirement(
                    material_id='080200546603',
                    base_material_id='0802005466',
                    description='測試組件',
                    note='測試備註',
                ),
                PartDrawingMapping(
                    part_number='0802005466',
                    drawing_number='D-TEST-001',
                ),
                User(
                    id='B01',
                    username='buyer01',
                    password_hash='not-returned',
                    full_name='測試採購員',
                    department='採購',
                    role='buyer',
                    is_active=True,
                ),
            ])
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def test_admin_db_tools_return_safe_fields(self):
        with self.app.app_context():
            components = tool_get_component_requirements(search='080200546603')
            drawings = tool_get_part_drawing_mappings(search='D-TEST')
            users = tool_get_users(search='buyer01')

        self.assertEqual(components['成品組件需求'][0]['物料編號'], '080200546603')
        self.assertEqual(drawings['品號圖號對照'][0]['圖號'], 'D-TEST-001')
        self.assertEqual(users['使用者清單'][0]['帳號'], 'buyer01')
        self.assertNotIn('password_hash', users['使用者清單'][0])

    def test_admin_analytics_removes_sensitive_fields(self):
        with patch(
            'app.ai.tools_admin.analytics_store.get_recent',
            return_value=[{
                'ip': '192.168.1.1',
                'visitor_id': 'visitor-1',
                'user_agent': 'test-agent',
                'page': '/procurement',
                'is_bot': False,
            }],
        ):
            result = tool_get_admin_analytics(section='recent', limit=10)

        row = result['資料'][0]
        self.assertNotIn('ip', row)
        self.assertNotIn('visitor_id', row)
        self.assertNotIn('user_agent', row)
        self.assertEqual(row['page'], '/procurement')

    def test_login_sets_admin_role(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(page_bp)
        app.register_blueprint(auth_bp)

        with app.test_client() as client:
            response = client.post('/login', data={
                'username': 'admin',
                'password': 'password123',
            })
            with client.session_transaction() as session:
                role = session.get('role')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(role, 'admin')


if __name__ == '__main__':
    unittest.main()

import importlib
import os
import unittest

from flask import Flask

from app.config import settings
from app.controllers.api_controller import api_bp
from app.utils.decorators import api_login_required


class ApiSecurityTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop('SECRET_KEY', None)
        importlib.reload(settings)

    def test_secret_key_uses_environment_value(self):
        os.environ['SECRET_KEY'] = 'test-secret-key'
        importlib.reload(settings)
        self.assertEqual(settings.Config.SECRET_KEY, 'test-secret-key')

    def test_secret_key_falls_back_to_random_value(self):
        os.environ.pop('SECRET_KEY', None)
        importlib.reload(settings)
        self.assertNotEqual(settings.Config.SECRET_KEY, 'your_super_secret_key')
        self.assertEqual(len(settings.Config.SECRET_KEY), 64)

    def test_api_login_required_returns_json_401(self):
        app = Flask(__name__)
        app.secret_key = 'test'

        @app.route('/protected')
        @api_login_required
        def protected():
            return {'success': True}

        response = app.test_client().get('/protected')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()['success'], False)

    def test_api_login_required_allows_logged_in_session(self):
        app = Flask(__name__)
        app.secret_key = 'test'

        @app.route('/protected')
        @api_login_required
        def protected():
            return {'success': True}

        with app.test_client() as client:
            with client.session_transaction() as session:
                session['logged_in'] = True
            response = client.get('/protected')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['success'], True)

    def test_mutating_api_routes_are_protected(self):
        app = Flask(__name__)
        app.register_blueprint(api_bp)

        expected = {
            'api.add_part_drawing',
            'api.batch_add_part_drawing',
            'api.update_part_drawing',
            'api.delete_part_drawing',
            'api.toggle_substitute_notification',
            'api.create_component_requirement',
            'api.update_component_requirement',
            'api.delete_component_requirement',
            'api.batch_import_component_requirements',
        }

        protected = set()
        for rule in app.url_map.iter_rules():
            if rule.endpoint.startswith('api.') and rule.methods & {'POST', 'PUT', 'DELETE'}:
                view = app.view_functions[rule.endpoint]
                if getattr(view, '_api_login_required', False):
                    protected.add(rule.endpoint)

        self.assertTrue(expected.issubset(protected))
        self.assertNotIn('api.update_buyer', protected)
        self.assertNotIn('api.save_delivery', protected)
        self.assertNotIn('api.update_delivery', protected)
        self.assertNotIn('api.delete_delivery', protected)
        self.assertNotIn('api.clear_overdue_delivery', protected)
        self.assertNotIn('api.batch_clear_overdue_deliveries', protected)
        self.assertNotIn('api.sync_delivery_to_excel', protected)


if __name__ == '__main__':
    unittest.main()

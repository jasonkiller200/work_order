import unittest
import os
from datetime import datetime
from unittest.mock import patch

from app.ai.service import TOOL_DISPATCH, TOOL_HANDLERS
from app.ai.guards import _verify_answer_entities
from app.ai.tool_registry import (
    ADMIN_TOOL_NAMES,
    OPENAI_TOOLS_SCHEMA,
    VLLM_TOOL_SPECS,
    build_tool_dispatch,
    get_vllm_tools_schema,
    is_admin_tool_allowed,
    is_tool_allowed,
)


class AiToolRegistryTests(unittest.TestCase):
    def test_schema_and_dispatch_share_registry_names(self):
        schema_names = [item['function']['name'] for item in OPENAI_TOOLS_SCHEMA]
        registry_names = [
            spec.name
            for spec in VLLM_TOOL_SPECS
            if not spec.admin
        ]

        self.assertEqual(schema_names, registry_names)
        self.assertTrue(set(registry_names).issubset(set(TOOL_DISPATCH)))
        self.assertTrue(ADMIN_TOOL_NAMES.issubset(set(TOOL_DISPATCH)))

    def test_dispatch_preserves_defaults_and_boolean_conversion(self):
        calls = []

        def handler(**kwargs):
            calls.append(kwargs)
            return kwargs

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)

        result = dispatch['search_orders_by_spec']({
            'spec_keyword': 'CTS',
            'exclude': 'false',
        })

        self.assertEqual(result['spec_keyword'], 'CTS')
        self.assertIsNone(result['value_keyword'])
        self.assertIs(result['exclude'], True)
        self.assertEqual(
            dispatch['get_shortage_summary']({})['dashboard_type'],
            'main',
        )

    def test_actual_handler_map_contains_every_registry_handler(self):
        handler_names = {spec.handler_name for spec in VLLM_TOOL_SPECS}
        self.assertEqual(handler_names, set(TOOL_HANDLERS))

    def test_admin_schema_is_not_public(self):
        public_names = {
            item['function']['name']
            for item in get_vllm_tools_schema(is_admin=False)
        }
        admin_names = {
            item['function']['name']
            for item in get_vllm_tools_schema(is_admin=True)
        }

        self.assertEqual(ADMIN_TOOL_NAMES, {
            'get_component_requirements',
            'get_part_drawing_mappings',
            'get_users',
            'get_admin_analytics',
        })
        self.assertTrue(ADMIN_TOOL_NAMES.isdisjoint(public_names))
        self.assertTrue(ADMIN_TOOL_NAMES.issubset(admin_names))
        self.assertTrue(is_admin_tool_allowed('get_users', True))
        self.assertFalse(is_admin_tool_allowed('get_users', False))

    def test_tool_feature_flag_filters_schema_and_guard(self):
        with patch.dict(
            os.environ,
            {'AI_TOOL_FLAGS': 'get_open_purchase_orders,get_allocated_shortage'},
        ):
            public_names = {
                item['function']['name']
                for item in get_vllm_tools_schema(is_admin=False)
            }
            self.assertEqual(
                public_names,
                {'get_open_purchase_orders', 'get_allocated_shortage'},
            )
            self.assertTrue(is_tool_allowed('get_open_purchase_orders', False))
            self.assertFalse(is_tool_allowed('get_work_order_statistics', False))

    def test_dispatch_attaches_source_freshness_and_completeness(self):
        def handler(**kwargs):
            return {'value': kwargs['material_id']}

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        result = dispatch['get_material_detail']({'material_id': '080200546603'})

        self.assertEqual(result['source'], 'cache')
        self.assertEqual(result['sources'], ['cache', 'db'])
        self.assertEqual(result['freshness'], 'fresh')
        self.assertTrue(result['truncated'])
        self.assertFalse(result['complete'])
        self.assertIsNone(result['error_code'])

    def test_dispatch_marks_error_as_unknown_and_incomplete(self):
        def handler(**kwargs):
            return {'error': '資料尚未載入'}

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        result = dispatch['get_shortage_summary']({})

        self.assertEqual(result['freshness'], 'unknown')
        self.assertFalse(result['complete'])
        self.assertEqual(result['error_code'], 'tool_error')

    def test_dispatch_marks_snapshot_as_stale(self):
        def handler(**kwargs):
            return {'value': 1}

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        snapshot_meta = {
            'source': 'snapshot',
            'as_of': '2026-12-17T21:00:00',
            'freshness': 'stale',
        }

        with patch(
            'app.ai.tool_registry._get_cache_source_metadata',
            return_value=snapshot_meta,
        ):
            result = dispatch['get_shortage_summary']({})

        self.assertEqual(result['source'], 'snapshot')
        self.assertEqual(result['as_of'], snapshot_meta['as_of'])
        self.assertEqual(result['freshness'], 'stale')

    def test_dispatch_marks_db_source(self):
        def handler(**kwargs):
            return {'items': []}

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        result = dispatch['get_open_purchase_orders']({})

        self.assertEqual(result['source'], 'db')
        self.assertEqual(result['sources'], ['db'])
        self.assertEqual(result['freshness'], 'fresh')

    def test_dispatch_preserves_external_stale_metadata(self):
        def handler(**kwargs):
            return {
                'source': 'external',
                'sources': ['external', 'db'],
                'as_of': '2026-12-17T20:00:00',
                'freshness': 'stale',
                'truncated': False,
                'complete': True,
            }

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        result = dispatch['get_allocated_shortage']({})

        self.assertEqual(result['source'], 'external')
        self.assertEqual(result['sources'], ['external', 'db'])
        self.assertEqual(result['as_of'], '2026-12-17T20:00:00')
        self.assertEqual(result['freshness'], 'stale')

    def test_dispatch_normalizes_datetime_values(self):
        def handler(**kwargs):
            return {
                'details': [{
                    '需求日期': datetime(2026, 12, 20, 10, 30),
                }],
            }

        handlers = {
            spec.handler_name: handler
            for spec in VLLM_TOOL_SPECS
        }
        dispatch = build_tool_dispatch(handlers)
        result = dispatch['get_work_order_shortage_details']({})

        self.assertEqual(
            result['details'][0]['需求日期'],
            '2026-12-20T10:30:00',
        )

    def test_answer_verification_serializes_datetime_evidence(self):
        evidence = [{
            'name': 'get_order_specs',
            'args': {'order_id': '100003884'},
            'result': {
                '工單號碼': '100003884',
                '生產結束': datetime(2027, 1, 12),
            },
        }]

        violations = _verify_answer_entities(
            '工單 100003884 出貨日 2027-01-12',
            evidence,
            '工單 100003884 出貨日',
        )

        self.assertEqual(violations, [])


if __name__ == '__main__':
    unittest.main()

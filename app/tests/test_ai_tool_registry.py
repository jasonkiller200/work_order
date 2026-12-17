import unittest
from unittest.mock import patch

from app.ai.service import TOOL_DISPATCH, TOOL_HANDLERS
from app.ai.tool_registry import (
    OPENAI_TOOLS_SCHEMA,
    VLLM_TOOL_SPECS,
    build_tool_dispatch,
)


class AiToolRegistryTests(unittest.TestCase):
    def test_schema_and_dispatch_share_registry_names(self):
        schema_names = [item['function']['name'] for item in OPENAI_TOOLS_SCHEMA]
        registry_names = [spec.name for spec in VLLM_TOOL_SPECS]

        self.assertEqual(schema_names, registry_names)
        self.assertEqual(set(registry_names), set(TOOL_DISPATCH))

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


if __name__ == '__main__':
    unittest.main()

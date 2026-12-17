import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.ai.tools_procurement import tool_get_allocated_shortage


class AiAllocatedShortageTests(unittest.TestCase):
    def test_allocated_shortage_filters_type_and_attaches_buyer(self):
        payload = {
            'shortage_materials': [
                {
                    'material_number': '080200546603',
                    'item_name': '測試主軸',
                    'total_shortage': 3,
                    'orders': ['200007170', '100003884'],
                    'estimated_arrival_date': '2026-12-20',
                },
                {
                    'material_number': '080200546604',
                    'item_name': '測試主軸二',
                    'total_shortage': 1,
                    'orders': ['100003900'],
                    'estimated_arrival_date': '',
                },
            ],
        }
        fetch_state = {
            'payload': payload,
            'as_of': '2026-12-17T21:00:00',
            'freshness': 'fresh',
            'stale': False,
        }
        buyer_query = SimpleNamespace(
            filter_by=lambda **kwargs: SimpleNamespace(
                all=lambda: [SimpleNamespace(id='B01', full_name='測試採購員')]
            )
        )
        material_query = SimpleNamespace(
            filter=lambda *args: SimpleNamespace(
                all=lambda: [
                    SimpleNamespace(
                        buyer_id='B01',
                        base_material_id='0802005466',
                    )
                ]
            )
        )

        user_model = SimpleNamespace(query=buyer_query)
        material_model = SimpleNamespace(
            buyer_id=SimpleNamespace(isnot=lambda value: 'condition'),
            query=material_query,
        )

        with patch(
            'app.ai.tools_procurement._fetch_allocated_shortage_cached',
            return_value=fetch_state,
        ), patch(
            'app.ai.tools_procurement.User',
            user_model,
        ), patch(
            'app.ai.tools_procurement.Material',
            material_model,
        ):
            result = tool_get_allocated_shortage(
                order_type='semi',
                search='200007170',
                page=1,
                per_page=100,
            )

        self.assertEqual(result['總筆數'], 1)
        row = result['已撥缺料清單'][0]
        self.assertEqual(row['orders'], ['200007170'])
        self.assertEqual(row['buyer'], '測試採購員')
        self.assertEqual(result['freshness'], 'fresh')
        self.assertEqual(result['source'], 'external')

    def test_allocated_shortage_returns_stale_metadata(self):
        fetch_state = {
            'payload': {'shortage_materials': []},
            'as_of': '2026-12-17T20:00:00',
            'freshness': 'stale',
            'stale': True,
            'warning': '使用最近一次成功快取',
        }

        user_model = SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **kwargs: SimpleNamespace(all=lambda: [])
            )
        )
        material_model = SimpleNamespace(
            buyer_id=SimpleNamespace(isnot=lambda value: 'condition'),
            query=SimpleNamespace(
                filter=lambda *args: SimpleNamespace(all=lambda: [])
            )
        )

        with patch(
            'app.ai.tools_procurement._fetch_allocated_shortage_cached',
            return_value=fetch_state,
        ), patch(
            'app.ai.tools_procurement.User',
            user_model,
        ), patch(
            'app.ai.tools_procurement.Material',
            material_model,
        ):
            result = tool_get_allocated_shortage()

        self.assertEqual(result['freshness'], 'stale')
        self.assertEqual(result['as_of'], '2026-12-17T20:00:00')
        self.assertTrue(result['complete'])


if __name__ == '__main__':
    unittest.main()

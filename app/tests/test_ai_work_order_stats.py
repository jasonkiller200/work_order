import unittest
from unittest.mock import patch

from app.ai.tools_order_mes import (
    tool_get_work_order_shortage_details,
    tool_get_work_order_statistics,
)


class AiWorkOrderStatsTests(unittest.TestCase):
    def test_work_order_statistics_filters_factory_and_paginates(self):
        service_result = {
            'data': [
                {'工單號碼': '100003884', '廠別': '一廠', '缺料筆數': 2},
                {'工單號碼': '100003900', '廠別': '三廠', '缺料筆數': 1},
                {'工單號碼': '100003901', '廠別': '一廠', '缺料筆數': 3},
            ],
            'total': 3,
            'page': 1,
            'per_page': 10000,
            'total_pages': 1,
        }

        with patch(
            'app.services.work_order_stats_service.WorkOrderStatsService.get_work_order_statistics',
            return_value=service_result,
        ) as mock_get:
            result = tool_get_work_order_statistics(
                order_type='finished',
                factory='一廠',
                page=1,
                per_page=1,
            )

        self.assertEqual(result['總筆數'], 2)
        self.assertEqual(result['回傳筆數'], 1)
        self.assertEqual(result['工單統計清單'][0]['工單號碼'], '100003884')
        self.assertTrue(result['truncated'])
        self.assertFalse(result['complete'])
        mock_get.assert_called_once_with(
            page=1,
            per_page=10000,
            search='',
            sort_by='生產開始',
            sort_order='asc',
            order_type='finished',
        )

    def test_work_order_shortage_details_counts_shortage_rows(self):
        details = [
            {'物料': '080200546603', '是否缺料': True},
            {'物料': '080200546604', '是否缺料': False},
        ]

        with patch(
            'app.services.work_order_stats_service.WorkOrderStatsService.get_order_shortage_details',
            return_value=details,
        ) as mock_get:
            result = tool_get_work_order_shortage_details(
                order_id='100003884',
                order_type='finished',
                filter_components=True,
            )

        self.assertEqual(result['缺料筆數'], 1)
        self.assertEqual(result['物料總筆數'], 2)
        self.assertTrue(result['complete'])
        mock_get.assert_called_once_with(
            '100003884',
            order_type='finished',
            filter_components=True,
        )

    def test_work_order_statistics_rejects_invalid_type(self):
        result = tool_get_work_order_statistics(order_type='unknown')
        self.assertIn('error', result)


if __name__ == '__main__':
    unittest.main()

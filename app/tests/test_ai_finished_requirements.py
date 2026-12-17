import unittest
from unittest.mock import patch

from app.ai.tools_order_mes import tool_get_finished_work_order_requirements


class AiFinishedRequirementsTests(unittest.TestCase):
    def test_finished_requirements_combines_summary_and_components(self):
        data = {
            'order_summary_map': {
                '100003884': {
                    '下單客戶名稱': '測試客戶',
                    '訂單號碼': '1100214940',
                    '物料說明': 'MVP-10 機頭',
                    '生產開始': '2026-12-01',
                    '生產結束': '2027-01-12',
                    '廠別': '一廠',
                },
            },
        }
        details = [
            {'物料': '080200546603', '是否缺料': True},
            {'物料': '080200546604', '是否缺料': False},
        ]

        with patch(
            'app.ai.tools_order_mes._get_cache_or_snapshot',
            return_value=data,
        ), patch(
            'app.ai.tools_order_mes.tool_get_work_order_shortage_details',
            return_value={
                '缺料筆數': 1,
                '物料總筆數': 2,
                '缺料明細': details,
            },
        ) as mock_details:
            result = tool_get_finished_work_order_requirements(
                '100003884',
                filter_components=True,
            )

        self.assertEqual(result['工單基本資訊']['客戶'], '測試客戶')
        self.assertEqual(result['工單基本資訊']['機型'], 'MVP-10 機頭')
        self.assertEqual(result['組件物料總筆數'], 2)
        self.assertEqual(result['組件缺料筆數'], 1)
        self.assertEqual(result['組件充足筆數'], 1)
        self.assertEqual(result['組件充足率'], 50)
        self.assertEqual(result['組件物料需求'], details)
        mock_details.assert_called_once_with(
            '100003884',
            order_type='finished',
            filter_components=True,
        )

    def test_finished_requirements_rejects_non_finished_order(self):
        result = tool_get_finished_work_order_requirements('200007170')
        self.assertIn('error', result)


if __name__ == '__main__':
    unittest.main()

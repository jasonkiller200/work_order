import unittest
from unittest.mock import patch

from app.ai.tools_order_mes import tool_get_order_specs


class AiOrderDetailsTests(unittest.TestCase):
    def test_order_specs_includes_note_version_outsource_and_material_details(self):
        data = {
            'specs_map': {
                '100003884': [{
                    '特性說明': 'CTS',
                    '特性值': '有',
                    '值說明': '中心出水',
                    '內部特性號碼': 'C001',
                }],
            },
            'order_summary_map': {
                '100003884': {
                    '下單客戶名稱': '測試客戶',
                    '物料說明': 'MVP-10 機頭',
                    '機械外包': '機械外包商',
                    '電控外包': '電控外包商',
                    '噴漆外包': '噴漆外包商',
                    '鏟花外包': '鏟花外包商',
                    '捆包外包': '捆包外包商',
                },
            },
            'order_details_map': {
                '100003884': [{
                    '物料': '080200546603',
                    '物料說明': '測試主軸',
                    '需求數量 (EINHEIT)': 4,
                    '領料數量 (EINHEIT)': 1,
                    '未結數量 (EINHEIT)': 3,
                    '需求日期': '2026-12-20',
                    'unrestricted_stock': 1,
                    'inspection_stock': 0,
                    'order_shortage': 2,
                }],
            },
        }
        note_cache = {
            '100003884': {
                'note': '測試訂單備註',
                'version': 'V2',
            },
        }

        with patch(
            'app.ai.tools_order_mes._get_cache_or_snapshot',
            return_value=data,
        ), patch(
            'app.ai.tools_order_mes._fetch_mes_orders_cached',
            return_value={'rows': [], 'sync': {}},
        ), patch(
            'app.ai.tools_order_mes._get_semi_finished_correspondence',
            return_value=[],
        ), patch(
            'app.ai.tools_order_mes.cache_manager.get_order_note_cache',
            return_value=note_cache,
        ):
            result = tool_get_order_specs('100003884')

        basic = result['工單基本資訊']
        self.assertEqual(basic['訂單備註'], '測試訂單備註')
        self.assertEqual(basic['規格版本'], 'V2')
        self.assertEqual(basic['噴漆外包'], '噴漆外包商')
        self.assertEqual(basic['鏟花外包'], '鏟花外包商')
        self.assertEqual(basic['捆包外包'], '捆包外包商')
        self.assertEqual(result['物料需求總筆數'], 1)
        self.assertEqual(
            result['物料需求明細_前25筆'][0]['物料'],
            '080200546603',
        )
        self.assertEqual(
            result['物料需求明細_前25筆'][0]['訂單缺料'],
            2,
        )


if __name__ == '__main__':
    unittest.main()

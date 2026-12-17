from unittest.mock import patch

from flask import Flask

from app.controllers.api_controller import get_order_info
from app.services.work_order_stats_service import WorkOrderStatsService


def test_semi_order_info_returns_customer_from_corresponding_finished():
    app = Flask(__name__)
    semi_table = {
        '200007170': {
            '品名': 'MVP-8 主軸頭',
            '對應成品': '100003884',
            '機型': 'MVP-8',
            '成品出貨日': '2026-12-21',
        },
        '630007170': {
            '品名': 'MVP-8 主軸頭',
            '對應成品': '100003884',
            '機型': 'MVP-8',
            '成品出貨日': '2026-12-21',
        },
    }
    current_data = {
        'order_summary_map': {
            '100003884': {'下單客戶名稱': '測試客戶甲'}
        }
    }

    with app.app_context(), \
            patch.object(WorkOrderStatsService, '_load_semi_finished_table',
                         return_value=semi_table), \
            patch('app.controllers.api_controller.cache_manager.get_current_data',
                  return_value=current_data):
        responses = [
            get_order_info.__wrapped__('200007170'),
            get_order_info.__wrapped__('630007170'),
        ]

    assert [response.get_json()['customer'] for response in responses] == [
        '測試客戶甲',
        '測試客戶甲',
    ]

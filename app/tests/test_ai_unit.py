# -*- coding: utf-8 -*-
"""AI 助手單元回歸測試——Step 0 安全網（2026-11-13 固化）

涵蓋 11/12 防幻覺批次＋11/13 對應半品/成品工單的核心行為：
輸入端守衛（防串單/預查釘死/歷史去污）、輸出端窄白名單驗證、
決定性數據卡、雙語同義詞、8 支唯讀 Tools（合成快取 fixture，不依賴 5002 活數據）。

作為 app/ai/ 模組化重構（docs/AI助手功能規劃.md §11）的回歸基線：
重構前必須全綠，重構後必須全綠。

執行：
    C:/app/order/venv/Scripts/python.exe app/tests/test_ai_unit.py
exit code 0 = 全綠。
"""
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from app import ai_controller as ac  # noqa: E402
from app.services.work_order_stats_service import WorkOrderStatsService  # noqa: E402
from app.ai import guards as _g, tools_order_mes as _tome, tools_procurement as _tp  # noqa: E402

PASS = 0
FAIL = 0
FAILURES = []


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  ✓ {name}')
    else:
        FAIL += 1
        FAILURES.append(name)
        print(f'  ✗ {name}  {detail}')


# ---------------------------------------------------------------------------
# 合成 fixtures（決定性，與活數據無關）
# ---------------------------------------------------------------------------
CACHE = {
    'materials_dashboard': [
        {'物料': '080200546603', '物料說明': '測試主軸 A', '採購人員': '陳一',
         'shortage_within_30_days': True, 'is_all_shortage': False, 'current_shortage': 2,
         'no_delivery': True, 'is_delivery_delayed': False, 'is_overdue_demand': False,
         'is_today_arrival': False, 'is_due_soon': False,
         'unrestricted_stock': 0, 'inspection_stock': 1, 'on_order_stock': 0, 'projected_shortage': 2,
         'total_demand': 3, 'earliest_demand_date': '2026-11-20',
         'delivery_date': None, 'delivery_qty': None, '_computed_delay_days': 0,
         'first_shortage_order': '100003884', 'finished_shipment_date': '2026-12-21'},
        {'物料': '080200546604', '物料說明': '測試主軸 B', '採購人員': '林二',
         'shortage_within_30_days': False, 'is_all_shortage': True, 'current_shortage': 5,
         'no_delivery': False, 'is_delivery_delayed': True, 'is_overdue_demand': True,
         'is_today_arrival': False, 'is_due_soon': True,
         'unrestricted_stock': 0, 'inspection_stock': 0, 'on_order_stock': 0, 'projected_shortage': 5,
         'total_demand': 8, 'earliest_demand_date': '2026-11-10',
         'delivery_date': '2026-11-25', 'delivery_qty': 3, '_computed_delay_days': 5,
         'first_shortage_order': '100003884', 'finished_shipment_date': '2026-12-21'},
    ],
    'finished_dashboard': [
        {'物料': '080100000001', '物料說明': '測試成品', '採購人員': '陳一',
         'shortage_within_30_days': False, 'is_all_shortage': False, 'current_shortage': 1,
         'no_delivery': False, 'is_delivery_delayed': False, 'is_overdue_demand': False,
         'is_today_arrival': False, 'is_due_soon': False,
         'unrestricted_stock': 2, 'inspection_stock': 0, 'on_order_stock': 0, 'projected_shortage': 1,
         'total_demand': 3, 'earliest_demand_date': '2026-12-01',
         'delivery_date': '2026-12-05', 'delivery_qty': 1, '_computed_delay_days': 0,
         'first_shortage_order': '100003900', 'finished_shipment_date': '2026-12-21'},
    ],
    'demand_details_map': {
        '080200546603': [
            {'訂單': '100003884', '需求日期': '2026-11-20', '未結數量 (EINHEIT)': 2, 'remaining_stock': 0},
            {'訂單': '100003900', '需求日期': '2026-11-15', '未結數量 (EINHEIT)': 1, 'remaining_stock': 0},
        ],
    },
    'finished_demand_details_map': {},
    'order_summary_map': {
        '100003884': {'下單客戶名稱': '測試客戶甲', '物料說明': 'MVP-10 機頭', '生產結束': '2026-12-21'},
        '100003900': {'下單客戶名稱': '測試客戶乙', '物料說明': 'MVP-8 機頭', '生產結束': '2026-11-30'},
    },
    'specs_map': {
        '100003884': [
            {'特性說明': '主軸功率', '特性值': '7.5KW', '值說明': '', '內部特性號碼': 'P001'},
            {'特性說明': 'CTS 中心出水', '特性值': '有', '值說明': 'CTS', '內部特性號碼': 'C001'},
        ],
        '100003900': [
            {'特性說明': '主軸功率', '特性值': '5.5KW', '值說明': '', '內部特性號碼': 'P001'},
        ],
    },
    'order_details_map': {
        '100003884': [
            {'物料': '080200546603', '物料說明': '測試主軸 A', 'order_shortage': 2, '需求日期': '2026-11-20'},
        ],
    },
}

SEMI_TABLE = {
    '200007170': {'品名': 'MVP-8 主軸頭 D15K', '對應成品': '100003884', '機型': 'MVP-8', '成品出貨日': '2026-12-21', '在半品總表': True},
    '200007174': {'品名': 'D10K 主軸', '對應成品': '100003884', '機型': 'MVP-8', '成品出貨日': '2026-12-21', '在半品總表': True},
}

MES_PAYLOAD = {'rows': [
    {'work_order_no_display': '100003884', 'work_order_no': '100003884', 'plant': '一廠',
     'machine_model': 'MVP-10', 'customer_name': '測試客戶甲', 'order_no': '1100214940',
     'order_ship_date': '2026-12-21', 'standard_process': 'A>B>C', 'current_process': 'B',
     'process_progress': 'On Time', 'abnormal_count': 0, 'shortage_count': 0, 'machine_location': '1C06'},
    {'work_order_no_display': '100003900', 'work_order_no': '100003900', 'plant': '三廠',
     'machine_model': 'MVP-8', 'customer_name': '測試客戶乙', 'order_no': '1100215000',
     'order_ship_date': '2026-11-30', 'standard_process': 'A>B', 'current_process': 'B',
     'process_progress': 'Delay(2)', 'abnormal_count': 1, 'shortage_count': 2, 'machine_location': '3A11'},
], 'sync': {'last_sync': '2026-11-13 12:00:00'}}


def install_cache():
    """把 tool 層的資料源換成合成 fixture（快取／MES／半品總表）。

    2026-11-13 模組化後各子模組持有自己的本地綁定，patch facade (ac) 不作用於
    子模組內部呼叫——必須 patch 名稱被查閱的來源模組（斷言不變、僅 patch 目標移動）。
    """
    for _m in (_tp, _tome):
        _m._get_cache_or_snapshot = lambda: CACHE
    ac._get_cache_or_snapshot = lambda: CACHE
    _tome._fetch_mes_orders_cached = lambda ttl_sec=60: MES_PAYLOAD
    ac._fetch_mes_orders_cached = lambda ttl_sec=60: MES_PAYLOAD
    WorkOrderStatsService._load_semi_finished_table = classmethod(lambda cls: SEMI_TABLE)


install_cache()

SPEC_RES = {
    '工單號碼': '100003884',
    '工單基本資訊': {'客戶': '測試客戶甲', '機型': 'MVP-10', '出貨日': '2026-12-21'},
    'MES生產追蹤狀態': {'目前製程': 'B', '機台位置': '1C06'},
    '規格明細': [
        {'特性說明': '主軸功率', '特性值': '7.5KW', '值說明': ''},
        {'特性說明': 'CTS 中心出水', '特性值': '有', '值說明': 'CTS'},
    ],
    '工單缺料料號明細': [
        {'物料': '080200546603', '物料說明': '測試主軸 A', '缺料總量': 2, '需求行數': 1, '最早需求日': '2026-11-20'},
    ],
}

MES_RES = {
    'MES全廠統計摘要': {'全廠追蹤工單總數': 2, '各廠區工單數': {'一廠': 1, '三廠': 1},
                      '製程Delay延遲工單數': 1, '製程OnTime準時工單數': 1,
                      '有異況工單數_abnormal': 1, '有缺料工單數_shortage': 1},
    'MES工單明細_前15筆': [{'工單號碼': '100003884', '廠區': '一廠', '機型': 'MVP-10', '客戶': '測試客戶甲', '訂單編號': '1100214940', '預出貨日': '2026-12-21', '標準製程': 'A>B>C', '目前製程': 'B', '製程進度': 'On Time', '製程延遲天數': 0, '異況數': 0, 'MES缺料數': 0, '機台位置': '1C06'}],
    '符合條件工單總筆數': 1,
    'MES最後同步時間': '2026-11-13 12:00:00',
}

TODAY = time.strftime('%Y-%m-%d')

# ---------------------------------------------------------------------------
print('A. 輸出端窄白名單驗證 _verify_answer_entities')
ev_ok = [{'name': 'get_order_specs', 'result': {'工單號碼': '100003884', '採購單號': '4200000123', '出貨日': '2026-12-21'}}]
check('A1 工單號在 evidence 內 → 通過', ac._verify_answer_entities('工單 100003884 的規格如下', ev_ok, '') == [])
_a2_v = ac._verify_answer_entities('工單 100003562 缺料', ev_ok, '')
check('A2 工單號不在 evidence 內 → 違規', len(_a2_v) == 1 and any('100003562' in v for v in _a2_v))
check('A3 PO 號在 evidence 內 → 通過', ac._verify_answer_entities('採購單 4200000123 已下', ev_ok, '') == [])
check('A4 PO 號不在 evidence 內 → 違規', len(ac._verify_answer_entities('採購單 4999999999 已下', ev_ok, '')) == 1)
check('A5 今日日期永遠允許', ac._verify_answer_entities(f'今天 {TODAY} 交貨', ev_ok, '') == [])
check('A6 日期在 evidence 內 → 通過', ac._verify_answer_entities('2026-12-21 出貨', ev_ok, '') == [])
check('A7 捏造日期 → 違規', len(ac._verify_answer_entities('2025-01-02 交貨', ev_ok, '')) == 1)
check('A8 無實體純數字 → 通過', ac._verify_answer_entities('總共 15 項，延遲 3 天', ev_ok, '') == [])
check('A9 空回覆 → 通過', ac._verify_answer_entities('', ev_ok, '') == [])
check('A10 10 碼數字不誤判為 9 碼工單號', ac._verify_answer_entities('1000038841 這個 10 碼數字', ev_ok, '') == [])

# ---------------------------------------------------------------------------
print('B. 防串單守衛 _order_confusion_guard_error')
b1 = ac._order_confusion_guard_error('100003884 規格', 'get_order_specs', {'order_id': '100003562'})
check('B1 問 A 單呼叫 B 單 → 攔截', b1 is not None and '100003884' in b1 and '100003562' in b1)
check('B2 問 A 單呼叫 A 單 → 放行', ac._order_confusion_guard_error('100003884 規格', 'get_order_specs', {'order_id': '100003884'}) is None)
check('B3 多單比較題呼叫任一一單 → 放行', ac._order_confusion_guard_error('100003884 和 100003562 比較', 'get_order_specs', {'order_id': '100003562'}) is None)
check('B4 問題無工單號 → 不攔截', ac._order_confusion_guard_error('有缺料嗎', 'get_order_specs', {'order_id': '100003884'}) is None)
b5 = ac._order_confusion_guard_error('100003884 查一下', 'search_procurement', {'keyword': '100003562'})
check('B5 search_procurement keyword 串單 → 攔截', b5 is not None)
b6 = ac._order_confusion_guard_error('100003884 在 MES', 'query_mes_orders', {'keyword': '100003562'})
check('B6 query_mes_orders keyword 串單 → 攔截', b6 is not None)
check('B7 無 order_id 參數 → 不攔截', ac._order_confusion_guard_error('100003884 規格', 'get_order_specs', {}) is None)
b8 = ac._order_confusion_guard_error('100003884 查一下', 'search_procurement', {'keyword': '工單 100003562'})
check('B8 前綴「工單 」不構成繞過（11/12 補的洞）', b8 is not None)
check('B9 空問題 → 不攔截', ac._order_confusion_guard_error('', 'get_order_specs', {'order_id': '100003562'}) is None)

# ---------------------------------------------------------------------------
print('C. 歷史去污 _sanitize_history_for_llm')
hist_long = [
    {'role': 'user', 'content': '100003562 規格'},
    {'role': 'assistant', 'content': 'X' * 400},
]
c1 = ac._sanitize_history_for_llm('100003884 規格', hist_long)
check('C1 本句新單號＋歷史長回覆 → 折疊', c1[1]['content'] != 'X' * 400)
check('C2 折疊後為系統提示', '系統歷史紀錄' in c1[1]['content'])
c3 = ac._sanitize_history_for_llm('100003884 規格', [{'role': 'user', 'content': '100003562'}, {'role': 'assistant', 'content': 'ok'}])
check('C3 歷史短回覆保留', c3[1]['content'] == 'ok')
c4 = ac._sanitize_history_for_llm('那它的缺料有哪些？', hist_long)
check('C4 無單號追問 → 歷史原樣保留', c4[1]['content'] == 'X' * 400)
check('C5 空歷史 → 原樣回傳', ac._sanitize_history_for_llm('100003884', []) == [])
check('C6 空問題 → 原樣回傳', ac._sanitize_history_for_llm(None, hist_long) is hist_long)
c7 = ac._sanitize_history_for_llm('100003884', [{'role': 'user', 'content': '100003562 規格'}])
check('C7 user 訊息不被折疊', c7[0]['content'] == '100003562 規格')

# ---------------------------------------------------------------------------
print('D. 預查釘死覆寫 _apply_pre_query_pinning')
d1a, d1b = ac._apply_pre_query_pinning('get_order_specs', {'order_id': '100003562'}, '100003884')
check('D1 不同單號 → 強制覆寫', d1b is True and d1a['order_id'] == '100003884')
check('D2 相同單號 → 不覆寫', ac._apply_pre_query_pinning('get_order_specs', {'order_id': '100003884'}, '100003884') == ({'order_id': '100003884'}, False))
check('D3 非 get_order_specs → 不覆寫', ac._apply_pre_query_pinning('search_procurement', {'keyword': '100003562'}, '100003884')[1] is False)
check('D4 無預查單號 → 不覆寫', ac._apply_pre_query_pinning('get_order_specs', {'order_id': '100003562'}, None)[1] is False)
check('D5 無 order_id 參數 → 不覆寫', ac._apply_pre_query_pinning('get_order_specs', {}, '100003884')[1] is False)

# ---------------------------------------------------------------------------
print('E. 預查 _pre_query_order')
_orig_specs = _g.tool_get_order_specs
_g.tool_get_order_specs = lambda order_id: {'工單號碼': order_id}
e1 = ac._pre_query_order('100003884 規格')
check('E1 單一工單號 → 回 (單號, 結果)', e1 == ('100003884', {'工單號碼': '100003884'}))
check('E2 多單比較題 → (None, None)', ac._pre_query_order('100003884 和 100003562 比較') == (None, None))
_g.tool_get_order_specs = lambda order_id: 1 / 0
check('E3 查詢異常 → (None, None)（不炸）', ac._pre_query_order('100003884 規格') == (None, None))
_g.tool_get_order_specs = _orig_specs

# ---------------------------------------------------------------------------
print('F. 決定性數據卡')
check('F1 md cell 轉義 |', ac._md_escape_cell('a|b') == 'a\\|b')
check('F2 md cell 換行→<br>、None→空', ac._md_escape_cell('x\ny') == 'x<br>y' and ac._md_escape_cell(None) == '')
f3 = ac._md_table(['A', 'B'], [[1, 2]]).split('\n')
check('F3 md 表格結構', len(f3) == 3 and f3[0] == '| A | B |' and f3[2] == '| 1 | 2 |')
f4 = ac._render_deterministic_order_card(SPEC_RES, '100003884', 'zh')
check('F4 裸單號→工單卡含基本/MES/規格/缺料四段', all(k in f4 for k in ('工單基本資訊', 'MES 生產追蹤狀態', '規格明細', '工單缺料料號')))
f5 = ac._render_deterministic_order_card(SPEC_RES, '100003884 有CTS嗎', 'zh')
check('F5 提問關鍵字命中項置頂（僅列 CTS）', 'CTS 中心出水' in f5 and '依提問關鍵字篩選' in f5 and '主軸功率' not in f5)
specs20 = [{'特性說明': f'特性{i:02d}', '特性值': f'V{i}', '值說明': ''} for i in range(1, 21)]
f6 = ac._render_deterministic_order_card({'工單號碼': '100003884', '規格明細': specs20, '工單缺料料號明細': []}, '100003884 的規格', 'zh')
check('F6 >15 項規格 → 僅列前 15', '僅列前 15 項' in f6 and '特性20' not in f6)
f7 = ac._render_deterministic_order_card({'工單號碼': '100003884', '規格明細': [], '工單缺料料號明細': []}, 'x', 'zh')
check('F7 無缺料 → 無缺料', '無缺料' in f7)
check('F8 空工單號 → 空字串', ac._render_deterministic_order_card({'工單號碼': ''}, 'x') == '')
f9 = ac._render_deterministic_order_card(SPEC_RES, '100003884', 'en')
f9_specs = ac._render_deterministic_order_card(SPEC_RES, '100003884 specs', 'en')
check('F9 英文版（裸單號全量／specs 只含規格）',
      'Verified System Data' in f9 and 'Order Basic Info' in f9
      and 'Specifications' in f9_specs and 'Order Basic Info' not in f9_specs)
f10 = ac._render_deterministic_mes_card(MES_RES, 'MES 全廠', 'zh')
check('F10 MES 卡含統計+明細+同步時間', all(k in f10 for k in ('MES 全廠統計', '100003884', '2026-11-13 12:00:00')))
f11 = ac._render_deterministic_mes_card({'符合條件工單總筆數': 0, 'MES工單明細': []}, 'x', 'zh')
check('F11 MES 無工單 → 提示', '無符合條件的工單' in f11)
f12 = ac._deterministic_cards_text([
    {'name': 'get_order_specs', 'result': SPEC_RES},
    {'name': 'query_mes_orders', 'result': MES_RES},
    {'name': 'get_material_detail', 'result': {'error': 'x'}},
    {'name': 'unknown_tool', 'result': {}},
], '100003884 MES', 'zh')
check('F12 cards_text 兩卡＋跳過 error/未知 tool', '工單 100003884' in f12 and 'MES 生產看板' in f12 and f12.count('###') == 2)
check('F13 空 evidence → 空字串', ac._deterministic_cards_text([], 'x') == '')
f14 = ac._render_deterministic_order_card(SPEC_RES, '100003884 有沒有 CTS', 'zh')
check('F14 提問 CTS → 只含規格區塊',
      '規格明細' in f14 and all(k not in f14 for k in ('工單基本資訊', 'MES 生產追蹤狀態', '工單缺料料號')))
f15 = ac._render_deterministic_order_card(SPEC_RES, '100003884 缺什麼料', 'zh')
check('F15 提問缺料 → 只含缺料區塊',
      '工單缺料料號' in f15 and all(k not in f15 for k in ('工單基本資訊', 'MES 生產追蹤狀態', '規格明細')))
f16 = ac._render_deterministic_order_card(SPEC_RES, '100003884 目前製程', 'zh')
check('F16 提問目前製程 → 只含 MES 區塊',
      'MES 生產追蹤狀態' in f16 and all(k not in f16 for k in ('工單基本資訊', '規格明細', '工單缺料料號')))
f17 = ac._render_deterministic_order_card(SPEC_RES, '100003884 客戶是誰', 'zh')
check('F17 提問客戶 → 只含基本資訊',
      '工單基本資訊' in f17 and all(k not in f17 for k in ('MES 生產追蹤狀態', '規格明細', '工單缺料料號')))
_spec_with_corr = {
    **SPEC_RES,
    '對應半品工單': [{'半品工單': '200001111', '品名': '半品A', '機型': 'MVP-10', '成品出貨日': '2026-12-21'}],
}
f18 = ac._render_deterministic_order_card(_spec_with_corr, '100003884 對應半品', 'zh')
check('F18 對應工單 gate（有對應資料→只含對應區塊）',
      '對應半品工單' in f18 and all(k not in f18 for k in ('工單基本資訊', 'MES 生產追蹤狀態', '規格明細', '工單缺料料號')))
f19 = ac._render_deterministic_order_card(SPEC_RES, '100003884 對應半品', 'zh')
check('F19 對應工單 gate（無對應資料→fallback 全量卡）',
      all(k in f19 for k in ('工單基本資訊', 'MES 生產追蹤狀態', '規格明細', '工單缺料料號')))
f20a = ac._render_deterministic_order_card(SPEC_RES, '100003884 噴漆', 'zh')
f20b = ac._render_deterministic_order_card(SPEC_RES, '100003884 客戶跟缺料', 'zh')
check('F20 重複詞歸 MES 勿雙掛＆多區塊並存',
      'MES 生產追蹤狀態' in f20a and '規格明細' not in f20a
      and '工單基本資訊' in f20b and '工單缺料料號' in f20b
      and 'MES 生產追蹤狀態' not in f20b and '規格明細' not in f20b)
f21 = ac._render_deterministic_mes_card(MES_RES, '100003884 進度', 'zh')
check('F21 MES 卡含單號 → 略過全廠統計保留明細',
      'MES 全廠統計' not in f21 and 'MES 工單明細' in f21 and '100003884' in f21)

# ---------------------------------------------------------------------------
print('G. Prompt 與雙語')
g1 = ac.get_system_prompt('zh')
check('G1 中文 system prompt 含零臆測鐵律', len(g1) > 100 and '零臆測' in g1)
g2 = ac.get_system_prompt('en')
check('G2 英文 system prompt', len(g2) > 100 and g2 != g1 and 'tool' in g2.lower())
g3 = ac._expand_bilingual_keywords('SPINDLE')
check('G3 spindle → 主軸 同義詞擴展', '主軸' in g3 and 'SPINDLE' in g3)
g4 = ac._expand_bilingual_keywords('CTS')
check('G4 CTS → 中心出水 同義詞擴展', '中心出水' in g4)
check('G5 未知關鍵字 → 原樣（大寫）', ac._expand_bilingual_keywords('XYZZY123') == ['XYZZY123'])
g5p, g5t = ac._build_cli_stateless_prompt('100003884 規格', [])
check('G6 CLI prompt 注入總覽+工單規格+提問', all(k in g5p for k in ('即時採購儀表板總覽', '100003884', '100003884 規格'))
      and {'name': 'get_order_specs', 'args': {'order_id': '100003884'}} in g5t)
g6p, g6t = ac._build_cli_stateless_prompt('那它的缺料呢', [
    {'role': 'user', 'content': '100003884 規格'},
    {'role': 'assistant', 'content': 'ok'},
])
check('G7 無單號追問 → 從歷史繼承工單號', {'name': 'get_order_specs', 'args': {'order_id': '100003884'}} in g6t)

# ---------------------------------------------------------------------------
print('H. 8 支 Tools（合成快取）')
h1 = ac.tool_get_shortage_summary('main')
check('H1 半品儀表板 2 筆', h1['統計摘要']['需求物料總筆數'] == 2)
check('H2 總缺料 2 項', h1['統計摘要']['總缺料項目數'] == 2)
check('H3 緊急排序：逾期欠料優先', h1['前15筆緊急缺料明細'][0]['物料'] == '080200546604')
h4 = ac.tool_get_shortage_summary('main', buyer='陳一')
check('H4 採購員過濾', h4['統計摘要']['需求物料總筆數'] == 1)
h5 = ac.tool_get_shortage_summary('finished')
check('H5 成品儀表板獨立範圍', h5['統計摘要']['需求物料總筆數'] == 1)
h6 = ac.tool_get_material_detail('080200546603')
check('H6 物料明細：需求 2 行、按需求日排序', h6['物料'] == '080200546603'
      and h6['需求總筆數'] == 2 and h6['工單需求明細_前25筆'][0]['需求日期'] == '2026-11-15')
h7 = ac.tool_get_material_detail('0802005466')
check('H7 前綴模糊匹配', h7.get('物料') == '080200546603')
check('H8 查無物料 → error', 'error' in ac.tool_get_material_detail('9999999999999'))
h9 = ac.tool_get_order_specs('100003884')
check('H9 工單規格：2 項規格＋基本資訊＋MES 狀態', h9.get('工單號碼') == '100003884'
      and len(h9.get('規格明細', [])) == 2 and '工單基本資訊' in h9
      and h9.get('MES生產追蹤狀態', {}).get('機台位置') == '1C06')
check('H10 成品工單 → 對應半品工單 list（11/13 新功能）',
      h9.get('對應半品工單') == [{'半品工單': '200007170', '品名': 'MVP-8 主軸頭 D15K', '機型': 'MVP-8', '成品出貨日': '2026-12-21'},
                                 {'半品工單': '200007174', '品名': 'D10K 主軸', '機型': 'MVP-8', '成品出貨日': '2026-12-21'}])
h11 = ac.tool_get_order_specs('200007170')
check('H11 半品工單（無規格）→ error 仍帶對應成品', 'error' in h11
      and h11.get('對應成品工單', {}).get('對應成品') == '100003884')
h12 = ac.tool_get_order_specs('299999999')
check('H12 查無半品 → 預備用料訊息', h12.get('對應成品工單') == '此半品工單不在半品總表（可能為預備用料），查無對應成品')
h13 = ac.tool_search_orders_by_spec('CTS')
check('H13 規格正向篩選 CTS → 100003884', h13['符合條件工單總數'] == 1
      and h13['符合工單列表_前50筆'][0]['工單號碼'] == '100003884')
h14 = ac.tool_search_orders_by_spec('CTS', exclude=True)
check('H14 規格反向排除 CTS → 100003900', h14['符合條件工單總數'] == 1
      and h14['符合工單列表_前50筆'][0]['工單號碼'] == '100003900')
h15 = ac.tool_query_mes_orders(plant='三廠')
check('H15 MES 廠區過濾（三廠 1 單）', h15.get('符合條件工單總筆數') == 1)
h16 = ac.tool_query_mes_orders(status_filter='delayed')
check('H16 MES 狀態過濾（Delay 1 單）', h16.get('符合條件工單總筆數') == 1)
h17 = ac.tool_query_mes_orders(keyword='1C06')
check('H17 MES 位置關鍵字（1C06 1 單）', h17.get('符合條件工單總筆數') == 1)
h18 = ac.tool_get_inspection_list()
check('H18 品檢中清單：1 筆（inspection_stock>0）', h18['品檢中物料總筆數'] == 1
      and h18['品檢中物料明細_前30筆'][0]['物料'] == '080200546603')
check('H19 品檢中：採購員過濾（林二 0 筆）', ac.tool_get_inspection_list(buyer='林二')['品檢中物料總筆數'] == 0)
_ins_cache = {'materials_dashboard': [
    {'物料': '080200000001', '物料說明': '品檢逾期', '採購人員': '陳一', 'inspection_stock': 2,
     'unrestricted_stock': 0, 'total_demand': 10, 'current_shortage': 8,
     'earliest_demand_date': '2026-11-25', 'delivery_date': '2026-11-20',
     'is_overdue_demand': True, 'is_delivery_delayed': False, 'no_delivery': False,
     'shortage_within_30_days': True, 'first_shortage_order': '100003884',
     'finished_shipment_date': None},
    {'物料': '080200000002', '物料說明': '品檢30日無交期', '採購人員': '陳一', 'inspection_stock': 5,
     'unrestricted_stock': 0, 'total_demand': 6, 'current_shortage': 1,
     'earliest_demand_date': '2026-11-30', 'delivery_date': None,
     'is_overdue_demand': False, 'is_delivery_delayed': False, 'no_delivery': True,
     'shortage_within_30_days': True, 'first_shortage_order': '100003884',
     'finished_shipment_date': None},
    {'物料': '080200000003', '物料說明': '品檢一般', '採購人員': '林二', 'inspection_stock': 1,
     'unrestricted_stock': 0, 'total_demand': 4, 'current_shortage': 3,
     'earliest_demand_date': '2026-11-12', 'delivery_date': '2026-12-01',
     'is_overdue_demand': False, 'is_delivery_delayed': False, 'no_delivery': False,
     'shortage_within_30_days': False, 'first_shortage_order': '100003900',
     'finished_shipment_date': None},
], 'finished_dashboard': []}
_tp._get_cache_or_snapshot = lambda: _ins_cache
h20 = ac.tool_get_inspection_list()
check('H20 品檢中：急迫排序 逾期>30日無交期>一般',
      [r['物料'] for r in h20['品檢中物料明細_前30筆']] == ['080200000001', '080200000002', '080200000003'])
install_cache()

# ---------------------------------------------------------------------------
print('I. 缺料聚合 _aggregate_shortage_by_material')
i1 = ac._aggregate_shortage_by_material([
    {'物料': '080200546603', '物料說明': '測試主軸 A', 'order_shortage': 2, '需求日期': '2026-11-20'},
    {'物料': '080200546603', '物料說明': '測試主軸 A', 'order_shortage': 3, '需求日期': '2026-11-10'},
    {'物料': '080200546604', '物料說明': '測試主軸 B', 'order_shortage': 1, '需求日期': '2026-11-15'},
    {'物料': '080200546605', '物料說明': '不該算', 'order_shortage': 0, '需求日期': '2026-11-01'},
])
check('I1 同料號聚合：總量/行數/最早日', len(i1) == 2
      and i1[0]['物料'] == '080200546603' and i1[0]['缺料總量'] == 5
      and i1[0]['需求行數'] == 2 and i1[0]['最早需求日'] == '2026-11-10')
check('I2 空清單 → 空', ac._aggregate_shortage_by_material([]) == [])

# ---------------------------------------------------------------------------
print('J. 結構 smoke')
check('J1 ai_bp 有 10 支路由', len(ac.ai_bp.deferred_functions) == 10)
_j2_names = {t['function']['name'] for t in ac.OPENAI_TOOLS_SCHEMA}
check('J2 OPENAI_TOOLS_SCHEMA 13 支 tool 齊全', _j2_names == {
    'get_shortage_summary', 'get_material_detail', 'get_two_week_list', 'get_inspection_list',
    'search_procurement', 'get_open_purchase_orders', 'get_allocated_shortage',
    'get_work_order_statistics', 'get_work_order_shortage_details',
    'get_finished_work_order_requirements', 'get_order_specs',
    'search_orders_by_spec', 'query_mes_orders'})
_j2_desc = next(t['function']['description'] for t in ac.OPENAI_TOOLS_SCHEMA if t['function']['name'] == 'get_order_specs')
check('J3 get_order_specs 描述含對應半品/成品工單（11/13）', '對應半品' in _j2_desc and '對應成品' in _j2_desc)

# ---------------------------------------------------------------------------
print()
print(f'=== 結果：{PASS} 通過 / {FAIL} 失敗（共 {PASS + FAIL} 項）===')
if FAILURES:
    print('失敗項目：')
    for f in FAILURES:
        print(f'  - {f}')
if __name__ == '__main__':
    sys.exit(1 if FAIL else 0)
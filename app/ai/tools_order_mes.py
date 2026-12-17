# -*- coding: utf-8 -*-
"""AI 助手訂單/MES Tools 模組（2026-11-13 自 ai_controller.py 單體拆出）

工單規格/規格搜尋/MES 查詢 3 支唯讀 tools＋MES 快取＋半品總表對應 helper。
"""
from app.ai.config import *  # noqa: F401,F403
from app.ai.config import _get_cache_or_snapshot
from app.ai.prompts import _expand_bilingual_keywords
from app.ai.tools_procurement import _aggregate_shortage_by_material


DEFAULT_MES_API_URL = 'http://192.168.6.119:5009/api/mes/orders?auto_sync=1&plant=all&search='
_mes_cache_lock = threading.Lock()
_mes_cache_state = {
    'ts': 0.0,
    'data': None,
}


def _fetch_mes_orders_cached(ttl_sec: int = 60) -> dict:
    """從 :5009 MES 服務拉取最新工單追蹤資料，並快取 60 秒避免重複請求"""
    now = time.time()
    with _mes_cache_lock:
        if _mes_cache_state['data'] is not None and (now - _mes_cache_state['ts']) < ttl_sec:
            return _mes_cache_state['data']

    try:
        resp = requests.get(DEFAULT_MES_API_URL, timeout=5)
        resp.raise_for_status()
        payload = resp.json()
        with _mes_cache_lock:
            _mes_cache_state['ts'] = now
            _mes_cache_state['data'] = payload
        return payload
    except Exception as e:
        app_logger.warning(f'讀取 MES API (:5009) 失敗: {e}')
        with _mes_cache_lock:
            if _mes_cache_state['data'] is not None:
                return _mes_cache_state['data']
        return {'error': f'無法連線至 MES 服務 (192.168.6.119:5009): {e}', 'rows': [], 'count': 0}



def _get_semi_finished_correspondence(oid: str):
    """半品總表（與工單統計頁同源，5 分鐘快取）：成品工單號碼 ↔ 半品工單號碼對應。

    1 開頭（成品）-> list [{'半品工單','品名','機型','成品出貨日'}, ...]（可能為空 list）
    2/6 開頭（半品）-> dict {'對應成品','機型','成品出貨日'}；不在半品總表回 None
    載入失敗 -> 警示字串（truthy）
    """
    try:
        from app.services.work_order_stats_service import WorkOrderStatsService
        semi_map = WorkOrderStatsService._load_semi_finished_table() or {}
    except Exception as e:
        app_logger.warning(f'半品總表對應載入失敗: {e}')
        return '⚠️ 半品總表載入失敗，無法查詢對應'

    if oid.startswith('1'):
        rows = [
            {
                '半品工單': sid,
                '品名': info.get('品名', ''),
                '機型': info.get('機型', ''),
                '成品出貨日': info.get('成品出貨日', ''),
            }
            for sid, info in semi_map.items()
            if info.get('對應成品') == oid
        ]
        rows.sort(key=lambda r: r['半品工單'])
        return rows
    if oid.startswith('2') or oid.startswith('6'):
        info = semi_map.get(oid)
        if not info:
            return None
        return {
            '對應成品': info.get('對應成品', ''),
            '機型': info.get('機型', ''),
            '成品出貨日': info.get('成品出貨日', ''),
        }
    return None


def tool_get_order_specs(order_id: str) -> dict:
    """
    5. 單筆訂單規格查詢（直接讀取記憶體 specs_map 與 order_summary_map，零磁碟 I/O）
    Args:
        order_id: 9 碼工單號碼（如 '100003884'）
    """
    oid = re.sub(r'\D', '', str(order_id or '').strip())
    if not oid:
        return {'error': '請提供有效的工單號碼（例如 100003884）'}

    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    specs_map = data.get('specs_map') or {}
    order_summary_map = data.get('order_summary_map') or {}
    order_details_map = data.get('order_details_map') or {}

    raw_specs = specs_map.get(oid, [])
    summary_info = order_summary_map.get(oid, {})
    order_mats = order_details_map.get(oid, [])
    note_cache = cache_manager.get_order_note_cache()
    note_info = note_cache.get(oid, {})

    # 同步查詢 MES 看板即時狀態（若該工單在 MES 看板中）
    mes_info = None
    mes_payload = _fetch_mes_orders_cached()
    for m_row in (mes_payload.get('rows') or []):
        wo_disp = str(m_row.get('work_order_no_display') or '').strip()
        wo_full = str(m_row.get('work_order_no') or '').strip().lstrip('0')
        if oid in (wo_disp, wo_full):
            mes_info = {
                '廠區': m_row.get('plant') or '-',
                '機型': m_row.get('machine_model') or '-',
                '客戶': m_row.get('customer_name') or '-',
                '訂單編號': m_row.get('order_no') or '-',
                '預出貨日': m_row.get('order_ship_date') or '-',
                '標準製程': m_row.get('standard_process') or '尚未排入標準製程',
                '目前製程': m_row.get('current_process') or '尚未開工/無目前製程',
                '製程進度': m_row.get('process_progress') or '無進度狀態',
                '異況數': int(m_row.get('abnormal_count') or 0),
                'MES缺料數': int(m_row.get('shortage_count') or 0),
                '機台位置': m_row.get('machine_location') or '未標示位置',
            }
            break

    if not raw_specs and not summary_info and not order_mats and not mes_info:
        err = {'error': f'在目前快取與 MES 看板中找不到工單 {oid} 的規格或工單資料'}
        # 半品工單（2/6 開頭）通常無規格/看板資料，對應成品仍從半品總表查到
        if oid.startswith('2') or oid.startswith('6'):
            corr = _get_semi_finished_correspondence(oid)
            err['對應成品工單'] = corr if corr else '此半品工單不在半品總表（可能為預備用料），查無對應成品'
        return err

    formatted_specs = [
        {
            '特性說明': s.get('特性說明', ''),
            '特性值': s.get('特性值', ''),
            '值說明': s.get('值說明', ''),
            '內部特性號碼': s.get('內部特性號碼', ''),
        }
        for s in raw_specs
    ]

    # 缺料需求行按料號聚合（與工單總表「缺料筆數」口徑一致：同料號多行需求只算 1 筆）
    shortage_mats = _aggregate_shortage_by_material(order_mats)

    material_details = [
        {
            '物料': m.get('物料', ''),
            '物料說明': m.get('物料說明', ''),
            '需求數量': m.get('需求數量 (EINHEIT)', 0),
            '領料數量': m.get('領料數量 (EINHEIT)', 0),
            '未結數量': m.get('未結數量 (EINHEIT)', 0),
            '需求日期': m.get('需求日期', ''),
            '未限制庫存': m.get('unrestricted_stock', 0),
            '品檢中庫存': m.get('inspection_stock', 0),
            '訂單缺料': m.get('order_shortage', 0),
        }
        for m in order_mats
    ]
    material_details.sort(key=lambda x: (str(x.get('需求日期') or '9999-12-31'), str(x.get('物料') or '')))

    result = {
        '工單號碼': oid,
        '工單基本資訊': {
            '客戶名稱': summary_info.get('下單客戶名稱') or (mes_info or {}).get('客戶', ''),
            '訂單號碼': summary_info.get('訂單號碼') or (mes_info or {}).get('訂單編號', ''),
            '機型品號': summary_info.get('物料品號', ''),
            '機型說明': summary_info.get('物料說明') or (mes_info or {}).get('機型', ''),
            '生產開始': summary_info.get('生產開始', ''),
            '生產結束_出貨日': summary_info.get('生產結束') or (mes_info or {}).get('預出貨日', ''),
            '廠別': summary_info.get('廠別') or (mes_info or {}).get('廠區', ''),
            '機械外包': summary_info.get('機械外包', ''),
            '電控外包': summary_info.get('電控外包', ''),
            '噴漆外包': summary_info.get('噴漆外包', ''),
            '鏟花外包': summary_info.get('鏟花外包', ''),
            '捆包外包': summary_info.get('捆包外包', ''),
            '訂單備註': note_info.get('note') or '',
            '規格版本': note_info.get('version') or '',
        },
        'MES生產追蹤狀態': mes_info or '此工單目前不在 MES 追蹤看板中',
        '規格特性總數': len(formatted_specs),
        '規格明細': formatted_specs,
        '工單缺料項數': len(shortage_mats),
        '缺料統計口徑': '按料號去重（與工單總表「缺料筆數」一致；同料號多行需求只算 1 筆）',
        '工單缺料料號明細': shortage_mats,
        '物料需求總筆數': len(material_details),
        '物料需求明細_前25筆': material_details[:25],
    }

    # 對應工單（半品總表，與工單統計頁同源；5 分鐘快取）
    corr = _get_semi_finished_correspondence(oid)
    if oid.startswith('1'):
        result['對應半品工單'] = corr if corr else '半品總表目前未記錄此成品工單的對應半品工單'
    elif oid.startswith('2') or oid.startswith('6'):
        result['對應成品工單'] = corr if corr else '此半品工單不在半品總表（可能為預備用料），查無對應成品'
    return result


def tool_get_work_order_statistics(
    order_type: str = 'semi',
    search: str = '',
    sort_by: str = '',
    sort_order: str = 'asc',
    factory: str = '',
    page: int = 1,
    per_page: int = 50,
) -> dict:
    """查詢半品／成品工單統計列表（來源：cache + 半品總表）。"""
    order_type = (order_type or 'semi').strip().lower()
    if order_type not in ('semi', 'finished'):
        return {'error': 'order_type 必須為 semi 或 finished'}

    try:
        page = int(page)
        per_page = int(per_page)
    except (TypeError, ValueError):
        return {'error': 'page 與 per_page 必須是整數'}

    if page < 1 or per_page < 1 or per_page > 200:
        return {'error': 'page 必須 >= 1；per_page 必須介於 1 到 200'}

    sort_order = (sort_order or 'asc').strip().lower()
    if sort_order not in ('asc', 'desc'):
        return {'error': 'sort_order 必須為 asc 或 desc'}

    if not sort_by:
        sort_by = '生產開始' if order_type == 'finished' else '需求日期'

    factory = (factory or '').strip()
    if factory and order_type != 'finished':
        return {'error': 'factory 篩選只適用成品工單'}
    if factory not in ('', '一廠', '三廠'):
        return {'error': 'factory 必須為 一廠、三廠 或空字串'}

    from app.services.work_order_stats_service import WorkOrderStatsService

    result = WorkOrderStatsService.get_work_order_statistics(
        page=1,
        per_page=10000,
        search=(search or '').strip(),
        sort_by=sort_by,
        sort_order=sort_order,
        order_type=order_type,
    )
    rows = result.get('data') or []
    if factory:
        rows = [row for row in rows if row.get('廠別') == factory]

    total = len(rows)
    total_pages = (total + per_page - 1) // per_page if total else 0
    start = (page - 1) * per_page
    page_rows = rows[start:start + per_page]
    complete_source = result.get('total', 0) <= len(result.get('data') or [])
    complete = complete_source and (start + len(page_rows) >= total)

    return {
        '篩選條件': {
            '工單類型': order_type,
            '關鍵字': (search or '').strip(),
            '排序欄位': sort_by,
            '排序方向': sort_order,
            '廠別': factory,
        },
        '目前頁': page,
        '每頁筆數': per_page,
        '總頁數': total_pages,
        '總筆數': total,
        '回傳筆數': len(page_rows),
        '工單統計清單': page_rows,
        'truncated': not complete,
        'complete': complete,
    }


def tool_get_work_order_shortage_details(
    order_id: str,
    order_type: str = 'semi',
    filter_components: bool = False,
) -> dict:
    """查詢指定工單的缺料明細（來源：cache + DB 交期排程）。"""
    oid = str(order_id or '').strip()
    if not oid:
        return {'error': '請提供工單號碼'}

    order_type = (order_type or 'semi').strip().lower()
    if order_type not in ('semi', 'finished'):
        return {'error': 'order_type 必須為 semi 或 finished'}

    from app.services.work_order_stats_service import WorkOrderStatsService

    details = WorkOrderStatsService.get_order_shortage_details(
        oid,
        order_type=order_type,
        filter_components=bool(filter_components),
    )
    shortage_count = len([
        item for item in details
        if item.get('是否缺料')
    ])
    return {
        '工單號碼': oid,
        '工單類型': order_type,
        '缺料筆數': shortage_count,
        '物料總筆數': len(details),
        '缺料明細': details,
        'truncated': False,
        'complete': True,
    }


def tool_get_finished_work_order_requirements(
    order_id: str,
    filter_components: bool = True,
) -> dict:
    """查詢成品工單基本資訊與組件物料需求（來源：cache + DB）。"""
    oid = re.sub(r'\D', '', str(order_id or '').strip())
    if not oid or not oid.startswith('1'):
        return {'error': '請提供1開頭的成品工單號碼'}

    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    summary_info = (data.get('order_summary_map') or {}).get(oid, {})
    detail_result = tool_get_work_order_shortage_details(
        oid,
        order_type='finished',
        filter_components=bool(filter_components),
    )
    if detail_result.get('error'):
        return detail_result

    details = detail_result.get('缺料明細') or []
    total = len(details)
    shortage_count = detail_result.get('缺料筆數', 0)
    satisfy_count = total - shortage_count
    satisfy_ratio = round(satisfy_count / total * 100) if total else 100

    if not summary_info and not details:
        return {'error': f'找不到成品工單 {oid} 的基本資訊或組件需求'}

    return {
        '工單號碼': oid,
        '工單基本資訊': {
            '客戶': summary_info.get('下單客戶名稱', ''),
            '訂單號碼': summary_info.get('訂單號碼', ''),
            '機型': summary_info.get('物料說明', ''),
            '生產開始': summary_info.get('生產開始', ''),
            '成品出貨日': summary_info.get('生產結束', ''),
            '廠別': summary_info.get('廠別', ''),
        },
        '組件物料總筆數': total,
        '組件缺料筆數': shortage_count,
        '組件充足筆數': satisfy_count,
        '組件充足率': satisfy_ratio,
        '組件物料需求': details,
        'truncated': False,
        'complete': True,
    }


def tool_search_orders_by_spec(spec_keyword: str, value_keyword: str = None, exclude: bool = False) -> dict:
    """
    6. 反向/條件規格篩選（取代向量 RAG，直接於記憶體對 specs_map 結構化過濾）
    Args:
        spec_keyword: 特性說明/名稱關鍵字（如 'CTS'、'主軸'、'控制器'、'刀庫'）
        value_keyword: 選填，特性值或值說明關鍵字（如 '7.5KW'、'FANUC'、'24T'）
        exclude: 若為 True，則找出「沒有該特性」或「該特性為無/不帶/不符合 value_keyword」的工單
    """
    s_kw = (spec_keyword or '').strip().upper()
    v_kw = (value_keyword or '').strip().upper()
    if not s_kw and not v_kw:
        return {'error': '請至少提供 spec_keyword（特性關鍵字）或 value_keyword（規格值關鍵字）'}

    s_kw_candidates = _expand_bilingual_keywords(s_kw) if s_kw else []
    v_kw_candidates = _expand_bilingual_keywords(v_kw) if v_kw else []

    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    specs_map = data.get('specs_map') or {}
    order_summary_map = data.get('order_summary_map') or {}

    negative_markers = {'無', '否', '不附', '不帶', 'NONE', 'NO', 'N/A', 'WITHOUT', '0', '標準(無)'}
    matched_orders = []

    for oid, specs in specs_map.items():
        # 找出該工單中符合 spec_keyword 的特性列
        candidate_rows = []
        for row in specs:
            desc_text = f"{row.get('特性說明', '')} {row.get('內部特性號碼', '')}".upper()
            val_text = f"{row.get('特性值', '')} {row.get('值說明', '')}".upper()
            if not s_kw_candidates or any(k in desc_text or k in val_text for k in s_kw_candidates):
                candidate_rows.append((row, val_text))

        has_positive_match = False
        matched_row_summary = []

        for row, val_text in candidate_rows:
            v_desc = str(row.get('值說明', '')).strip()
            v_code = str(row.get('特性值', '')).strip()
            is_neg_value = (
                v_desc.upper() in negative_markers
                or v_code.upper() in negative_markers
                or v_desc.startswith('無')
                or v_desc.startswith('不附')
                or v_desc.startswith('不帶')
            )
            if v_kw_candidates:
                if any(vk in val_text for vk in v_kw_candidates):
                    has_positive_match = True
                    matched_row_summary.append(f"{row.get('特性說明', '')}: {v_code} ({v_desc})")
            else:
                if not is_neg_value:
                    has_positive_match = True
                    matched_row_summary.append(f"{row.get('特性說明', '')}: {v_code} ({v_desc})")
                elif exclude:
                    matched_row_summary.append(f"{row.get('特性說明', '')}: {v_code} ({v_desc})")

        should_include = (not has_positive_match) if exclude else has_positive_match
        if should_include:
            s_info = order_summary_map.get(str(oid), {})
            matched_orders.append({
                '工單號碼': oid,
                '客戶名稱': s_info.get('下單客戶名稱', ''),
                '機型說明': s_info.get('物料說明', ''),
                '生產結束_出貨日': s_info.get('生產結束', ''),
                '匹配規格說明': matched_row_summary[:5] if matched_row_summary else (['無此特性項目'] if exclude else []),
            })

    matched_orders.sort(key=lambda x: (x.get('生產結束_出貨日') or '9999-12-31', x['工單號碼']))

    return {
        '特性關鍵字': spec_keyword,
        '規格值關鍵字': value_keyword or '',
        '反向排除模式_exclude': bool(exclude),
        '搜尋工單母體數': len(specs_map),
        '符合條件工單總數': len(matched_orders),
        '符合工單列表_前50筆': matched_orders[:50],
    }


def tool_query_mes_orders(plant: str = 'all', keyword: str = None, status_filter: str = 'all') -> dict:
    """
    7. MES 生產管理看板即時查詢（來源：http://192.168.6.119:5009/api/mes/orders）
    查詢廠內一廠/三廠各工單的目前製程、標準製程、製程進度（On Time / Delay(天數)）、異況數、MES 缺料數與機台位置。
    Args:
        plant: 廠區篩選 ('all'=全部, '一廠', '三廠')
        keyword: 選填，搜尋關鍵字（工單號碼、訂單編號、客戶名稱、機型、目前製程如「噴漆」「品管」、或機台位置如「1C06」）
        status_filter: 狀態過濾 ('all'=全部, 'delayed'=製程Delay延遲, 'abnormal'=有異況 abnormal_count>0, 'shortage'=有缺料 shortage_count>0, 'on_time'=準時 On Time)
    """
    mes_payload = _fetch_mes_orders_cached()
    if mes_payload.get('error') and not mes_payload.get('rows'):
        return {'error': mes_payload['error']}

    all_rows = mes_payload.get('rows') or []
    sync_info = mes_payload.get('sync') or {}

    # 廠區正規化（相容英文 Plant 1 / Plant 3）
    p_norm = (plant or 'all').strip()
    if p_norm.upper() in ('1', 'PLANT 1', 'PLANT1', 'FACTORY 1'):
        p_norm = '一廠'
    elif p_norm.upper() in ('3', 'PLANT 3', 'PLANT3', 'FACTORY 3'):
        p_norm = '三廠'
    elif p_norm.lower() in ('all', '', '全部'):
        p_norm = 'all'

    kw = (keyword or '').strip()
    kw_candidates = _expand_bilingual_keywords(kw) if kw else []
    sf = (status_filter or 'all').strip().lower()

    # 全域統計（不受過濾影響，方便回答整體概況）
    plant_counts = {}
    total_delayed = 0
    total_on_time = 0
    total_abnormal = 0
    total_shortage = 0
    for r in all_rows:
        p = r.get('plant') or '未分類'
        plant_counts[p] = plant_counts.get(p, 0) + 1
        prog = str(r.get('process_progress') or '')
        if prog.upper().startswith('DELAY'):
            total_delayed += 1
        elif prog.upper() == 'ON TIME':
            total_on_time += 1
        if int(r.get('abnormal_count') or 0) > 0:
            total_abnormal += 1
        if int(r.get('shortage_count') or 0) > 0:
            total_shortage += 1

    def _parse_delay_days(prog_str: str) -> int:
        m = re.search(r'delay\s*\(\s*(\d+)\s*\)', str(prog_str or ''), flags=re.IGNORECASE)
        return int(m.group(1)) if m else 0

    filtered = []
    for r in all_rows:
        if p_norm != 'all' and r.get('plant') != p_norm:
            continue

        prog = str(r.get('process_progress') or '')
        abn = int(r.get('abnormal_count') or 0)
        shrt = int(r.get('shortage_count') or 0)
        delay_days = _parse_delay_days(prog)

        if sf == 'delayed' and not prog.upper().startswith('DELAY'):
            continue
        elif sf == 'abnormal' and abn <= 0:
            continue
        elif sf == 'shortage' and shrt <= 0:
            continue
        elif sf == 'on_time' and prog.upper() != 'ON TIME':
            continue

        if kw_candidates:
            haystack = ' '.join([
                str(r.get('work_order_no_display') or ''),
                str(r.get('work_order_no') or ''),
                str(r.get('machine_model') or ''),
                str(r.get('customer_name') or ''),
                str(r.get('order_no') or ''),
                str(r.get('plant') or ''),
                str(r.get('standard_process') or ''),
                str(r.get('current_process') or ''),
                prog,
                str(r.get('machine_location') or ''),
            ]).upper()
            if not any(k in haystack for k in kw_candidates):
                continue

        filtered.append({
            '工單號碼': r.get('work_order_no_display') or r.get('work_order_no') or '',
            '廠區': r.get('plant') or '',
            '機型': r.get('machine_model') or '',
            '客戶': r.get('customer_name') or '',
            '訂單編號': r.get('order_no') or '',
            '預出貨日': r.get('order_ship_date') or '-',
            '標準製程': r.get('standard_process') or '-',
            '目前製程': r.get('current_process') or '-',
            '製程進度': prog or '-',
            '製程延遲天數': delay_days,
            '異況數': abn,
            'MES缺料數': shrt,
            '機台位置': r.get('machine_location') or '-',
        })

    # 排序：優先排有異況、延遲天數高、有缺料、預出貨日早的工單
    filtered.sort(
        key=lambda x: (
            -x['製程延遲天數'],
            -x['異況數'],
            -x['MES缺料數'],
            x['預出貨日'] if x['預出貨日'] != '-' else '9999-12-31',
        )
    )

    limit_n = 40 if kw else 25
    return {
        'MES最後同步時間': sync_info.get('last_synced_at') or '未知',
        'MES全廠統計摘要': {
            '全廠追蹤工單總數': len(all_rows),
            '各廠區工單數': plant_counts,
            '製程Delay延遲工單數': total_delayed,
            '製程OnTime準時工單數': total_on_time,
            '有異況工單數_abnormal': total_abnormal,
            '有缺料工單數_shortage': total_shortage,
        },
        '查詢條件': {
            'plant': p_norm,
            'keyword': kw or '無',
            'status_filter': sf,
        },
        '符合條件工單總筆數': len(filtered),
        f'MES工單明細_前{limit_n}筆': filtered[:limit_n],
    }


# ---------------------------------------------------------------------------
# OpenAI / vLLM Function Calling Schema 定義
# ---------------------------------------------------------------------------

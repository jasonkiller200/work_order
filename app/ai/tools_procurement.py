# -*- coding: utf-8 -*-
"""AI 助手採購 Tools 模組（2026-11-13 自 ai_controller.py 單體拆出）

4 支唯讀採購 tools（讀 cache_manager 雙緩衝快取）＋缺料聚合 helper。
"""
from app.ai.config import *  # noqa: F401,F403
from app.ai.config import _get_cache_or_snapshot
from app.models.database import User
from app.ai.prompts import _expand_bilingual_keywords


def tool_get_shortage_summary(dashboard_type: str = 'main', buyer: str = None) -> dict:
    """
    1. 缺料/延遲總覽
    Args:
        dashboard_type: 'main' (半品/主採購儀表板，預設) 或 'finished' (成品儀表板) 或 'both'
        buyer: 選填，指定採購人員姓名篩選（如 '陳○○'）
    """
    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '目前系統快取資料尚未載入完成，請稍後再試。'}

    targets = []
    if dashboard_type in ('main', 'both', None, ''):
        targets.extend(data.get('materials_dashboard', []))
    if dashboard_type in ('finished', 'both'):
        targets.extend(data.get('finished_dashboard', []))

    buyer_kw = (buyer or '').strip()
    if buyer_kw:
        targets = [m for m in targets if buyer_kw in str(m.get('採購人員', ''))]

    total_items = len(targets)
    shortage_30_days = [m for m in targets if m.get('shortage_within_30_days')]
    all_shortage = [m for m in targets if m.get('is_all_shortage') or float(m.get('current_shortage', 0) or 0) > 0]
    no_delivery = [m for m in targets if m.get('no_delivery')]
    delivery_delayed = [m for m in targets if m.get('is_delivery_delayed')]
    overdue_demand = [m for m in targets if m.get('is_overdue_demand')]
    today_arrival = [m for m in targets if m.get('is_today_arrival')]
    due_soon = [m for m in targets if m.get('is_due_soon')]

    # 依採購人員統計缺料與無交期筆數
    buyer_stats = {}
    for m in all_shortage:
        b_name = str(m.get('採購人員') or '未指派').strip() or '未指派'
        st = buyer_stats.setdefault(b_name, {'shortage_count': 0, 'no_delivery_count': 0, 'delayed_count': 0, 'overdue_count': 0})
        st['shortage_count'] += 1
        if m.get('no_delivery'):
            st['no_delivery_count'] += 1
        if m.get('is_delivery_delayed'):
            st['delayed_count'] += 1
        if m.get('is_overdue_demand'):
            st['overdue_count'] += 1

    # 取出前 15 筆最緊急的缺料項目（優先：逾期欠料 > 30日內缺料且無交期 > 交貨延期）
    urgent_candidates = sorted(
        all_shortage,
        key=lambda m: (
            0 if m.get('is_overdue_demand') else 1,
            0 if m.get('no_delivery') else 1,
            0 if m.get('is_delivery_delayed') else 1,
            str(m.get('earliest_demand_date') or '9999-12-31'),
        ),
    )[:15]

    urgent_list = [
        {
            '物料': m.get('物料'),
            '物料說明': m.get('物料說明'),
            '採購人員': m.get('採購人員') or '未指派',
            '現有庫存': float(m.get('unrestricted_stock', 0) or 0) + float(m.get('inspection_stock', 0) or 0),
            '總需求': float(m.get('total_demand', 0) or 0),
            '目前缺料數': float(m.get('current_shortage', 0) or 0),
            '最早需求日': m.get('earliest_demand_date') or '-',
            '預計交期': m.get('delivery_date') or '無交期',
            '交期數量': m.get('delivery_qty'),
            '延遲天數': m.get('_computed_delay_days', 0),
            '首筆缺料工單': m.get('first_shortage_order') or '-',
            '對應成品出貨日': m.get('finished_shipment_date') or '-',
        }
        for m in urgent_candidates
    ]

    return {
        '快取更新時間': cache_manager.get_last_update_time() or '未知',
        '查詢範圍': dashboard_type or 'main',
        '篩選採購員': buyer_kw or '全部',
        '統計摘要': {
            '需求物料總筆數': total_items,
            '總缺料項目數': len(all_shortage),
            '30日內缺料數': len(shortage_30_days),
            '無交期項目數': len(no_delivery),
            '交貨延期項目數': len(delivery_delayed),
            '需求逾期欠料數': len(overdue_demand),
            '今日預計到貨數': len(today_arrival),
            '7日內即將到貨數': len(due_soon),
        },
        '各採購人員統計': buyer_stats,
        '前15筆緊急缺料明細': urgent_list,
    }


def tool_get_inspection_list(buyer: str = None) -> dict:
    """
    5. 品檢中物料清單（品檢中/品質檢驗中庫存 > 0 的料），依缺料緊急度排序
    Args:
        buyer: 選填，採購人員姓名關鍵字篩選（如 'buyer3'）
    """
    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    materials = []
    seen = set()
    for m in (data.get('materials_dashboard') or []) + (data.get('finished_dashboard') or []):
        mat_id = str(m.get('物料', '')).strip()
        if not mat_id or mat_id in seen:
            continue
        seen.add(mat_id)
        if float(m.get('inspection_stock', 0) or 0) > 0:
            materials.append(m)

    buyer_kw = (buyer or '').strip()
    if buyer_kw:
        materials = [m for m in materials if buyer_kw in str(m.get('採購人員', ''))]

    # 緊急度：逾期欠料 > 30日內缺料且無交期 > 交貨延期 > 最早需求日
    materials.sort(key=lambda m: (
        0 if m.get('is_overdue_demand') else 1,
        0 if (m.get('no_delivery') and m.get('shortage_within_30_days')) else 1,
        0 if m.get('is_delivery_delayed') else 1,
        str(m.get('earliest_demand_date') or '9999-12-31'),
    ))

    rows = [
        {
            '物料': m.get('物料'),
            '物料說明': m.get('物料說明'),
            '採購人員': m.get('採購人員') or '未指派',
            '品檢中': float(m.get('inspection_stock', 0) or 0),
            '未限制庫存': float(m.get('unrestricted_stock', 0) or 0),
            '總需求': float(m.get('total_demand', 0) or 0),
            '目前缺料數': float(m.get('current_shortage', 0) or 0),
            '最早需求日': m.get('earliest_demand_date') or '-',
            '預計交期': m.get('delivery_date') or '無交期',
            '逾期欠料': bool(m.get('is_overdue_demand')),
            '交貨延期': bool(m.get('is_delivery_delayed')),
            '首筆缺料工單': m.get('first_shortage_order') or '-',
            '對應成品出貨日': m.get('finished_shipment_date') or '-',
        }
        for m in materials
    ]
    return {
        '快取更新時間': cache_manager.get_last_update_time() or '未知',
        '品檢中物料總筆數': len(materials),
        '篩選採購員': buyer_kw or '全部',
        '品檢中物料明細_前30筆': rows[:30],
    }


def tool_get_material_detail(material_id: str) -> dict:
    """
    2. 單一物料完整明細（庫存、缺料工單需求、採購單 PO、分批交期、替代品）
    Args:
        material_id: 物料品號（支援完整品號或前 10 碼模糊匹配）
    """
    mat_kw = (material_id or '').strip()
    if not mat_kw:
        return {'error': '請提供 material_id（物料品號）'}

    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    all_dash = (data.get('materials_dashboard') or []) + (data.get('finished_dashboard') or [])
    inv_dict = data.get('inventory_dict') or {}

    # 精確匹配優先，否則前綴/包含匹配
    matched_mat = None
    for m in all_dash:
        if str(m.get('物料', '')).strip() == mat_kw:
            matched_mat = m
            break
    if not matched_mat:
        for m in all_dash:
            if mat_kw.upper() in str(m.get('物料', '')).upper():
                matched_mat = m
                break

    exact_id = str(matched_mat.get('物料')).strip() if matched_mat else mat_kw
    inv_info = inv_dict.get(exact_id) or matched_mat or {}

    # 需求明細（合併半品與成品）
    demands_main = (data.get('demand_details_map') or {}).get(exact_id, [])
    demands_fin = (data.get('finished_demand_details_map') or {}).get(exact_id, [])
    demands = [
        {
            '訂單': d.get('訂單'),
            '需求日期': d.get('需求日期'),
            '未結數量': d.get('未結數量 (EINHEIT)'),
            '配賦後剩餘庫存': d.get('remaining_stock'),
        }
        for d in (demands_main + demands_fin)
        if float(d.get('未結數量 (EINHEIT)', 0) or 0) > 0
    ]
    demands.sort(key=lambda x: x.get('需求日期') or '9999-12-31')

    # DB 分批交期與未結採購單
    schedules_out = []
    pos_out = []
    drawing_number = matched_mat.get('drawing_number') if matched_mat else None
    try:
        schedules = (
            DeliverySchedule.query.filter(
                DeliverySchedule.material_id == exact_id,
                DeliverySchedule.status.notin_(['completed', 'cancelled']),
            )
            .order_by(DeliverySchedule.expected_date)
            .all()
        )
        schedules_out = [
            {
                '預計交期': s.expected_date.strftime('%Y-%m-%d') if hasattr(s.expected_date, 'strftime') else str(s.expected_date),
                '交貨數量': float(s.quantity or 0),
                '已收數量': float(s.received_quantity or 0),
                '採購單號': s.po_number or '',
                '供應商': s.supplier or '',
                '備註': s.notes or '',
                '狀態': s.status,
            }
            for s in schedules
        ]

        pos = (
            PurchaseOrder.query.filter(
                PurchaseOrder.material_id == exact_id,
                PurchaseOrder.status.notin_(['completed', 'cancelled']),
                PurchaseOrder.outstanding_quantity > 0,
            )
            .order_by(PurchaseOrder.updated_delivery_date)
            .limit(20)
            .all()
        )
        pos_out = [
            {
                '採購單號': p.po_number,
                '供應商': p.supplier or '',
                '訂購數量': float(p.ordered_quantity or 0),
                '未交數量': float(p.outstanding_quantity or 0),
                '原定交期': p.original_delivery_date.strftime('%Y-%m-%d') if p.original_delivery_date else '',
                '更新交期': p.updated_delivery_date.strftime('%Y-%m-%d') if p.updated_delivery_date else '',
            }
            for p in pos
        ]

        if not drawing_number:
            prefix = exact_id[:10] if len(exact_id) >= 10 else exact_id
            dm = PartDrawingMapping.query.filter(PartDrawingMapping.part_number.like(f'{prefix}%')).first()
            if dm:
                drawing_number = dm.drawing_number
    except Exception as e:
        app_logger.warning(f'查詢物料 {exact_id} DB 交期/PO 失敗: {e}')

    # 替代品（同前 10 碼）
    base_prefix = exact_id[:10] if len(exact_id) >= 10 else exact_id
    substitutes = []
    for item in data.get('inventory_data') or []:
        cand_id = str(item.get('物料', '')).strip()
        if cand_id and cand_id != exact_id and cand_id[:10] == base_prefix:
            substitutes.append({
                '替代物料': cand_id,
                '物料說明': item.get('物料說明', ''),
                '未限制庫存': float(item.get('未限制', 0) or 0),
                '品檢中庫存': float(item.get('品質檢驗中', 0) or 0),
            })

    if not matched_mat and not inv_info and not demands and not pos_out:
        return {'error': f'找不到物料 {mat_kw} 的相關庫存或需求資料'}

    return {
        '物料': exact_id,
        '物料說明': (matched_mat or {}).get('物料說明') or inv_info.get('物料說明') or '',
        '圖號': drawing_number or '',
        '採購人員': (matched_mat or {}).get('採購人員') or '',
        '庫存摘要': {
            '未限制庫存': float((matched_mat or {}).get('unrestricted_stock', inv_info.get('未限制', 0)) or 0),
            '品質檢驗中': float((matched_mat or {}).get('inspection_stock', inv_info.get('品質檢驗中', 0)) or 0),
            '在途採購量': float((matched_mat or {}).get('on_order_stock', 0) or 0),
            '目前缺料數': float((matched_mat or {}).get('current_shortage', 0) or 0),
            '預計缺料數(扣在途)': float((matched_mat or {}).get('projected_shortage', 0) or 0),
        },
        '狀態標籤': {
            '是否缺料': bool((matched_mat or {}).get('is_all_shortage')),
            '無交期': bool((matched_mat or {}).get('no_delivery')),
            '交貨延期': bool((matched_mat or {}).get('is_delivery_delayed')),
            '延遲天數': int((matched_mat or {}).get('_computed_delay_days', 0) or 0),
            '需求逾期欠料': bool((matched_mat or {}).get('is_overdue_demand')),
            '首筆缺料工單': (matched_mat or {}).get('first_shortage_order') or '',
            '對應成品工單': (matched_mat or {}).get('finished_order_id') or '',
            '對應成品出貨日': (matched_mat or {}).get('finished_shipment_date') or '',
        },
        '分批交期排程': schedules_out,
        '未結採購單_PO': pos_out,
        '工單需求明細_前25筆': demands[:25],
        '需求總筆數': len(demands),
        '同前10碼替代品': substitutes[:10],
    }


def tool_get_two_week_list(buyer: str = None) -> dict:
    """
    3. 兩週內到期/交貨延期/逾期未交清單
    Args:
        buyer: 選填，採購人員姓名篩選
    """
    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    today = get_taiwan_time().date()
    two_weeks_later = today + timedelta(days=14)
    buyer_kw = (buyer or '').strip()

    materials = (data.get('materials_dashboard') or []) + (data.get('finished_dashboard') or [])
    seen = set()
    delayed_items = []
    two_week_arrivals = []
    urgent_no_delivery = []

    for m in materials:
        mat_id = m.get('物料')
        if not mat_id or mat_id in seen:
            continue
        if buyer_kw and buyer_kw not in str(m.get('採購人員', '')):
            continue
        seen.add(mat_id)

        del_date_str = m.get('delivery_date')
        del_date = None
        if del_date_str:
            try:
                del_date = datetime.strptime(str(del_date_str)[:10], '%Y-%m-%d').date()
            except ValueError:
                pass

        row_info = {
            '物料': mat_id,
            '物料說明': m.get('物料說明', ''),
            '採購人員': m.get('採購人員') or '未指派',
            '目前缺料數': float(m.get('current_shortage', 0) or 0),
            '最早需求日': m.get('earliest_demand_date') or '-',
            '預計交期': del_date_str or '無交期',
            '交期數量': m.get('delivery_qty'),
            '延遲天數': int(m.get('_computed_delay_days', 0) or 0),
            '首筆缺料工單': m.get('first_shortage_order') or '-',
            '成品出貨日': m.get('finished_shipment_date') or '-',
        }

        if m.get('is_delivery_delayed') or m.get('is_overdue_demand'):
            delayed_items.append(row_info)
        if del_date and today <= del_date <= two_weeks_later:
            two_week_arrivals.append(row_info)
        if m.get('no_delivery') and m.get('shortage_within_30_days'):
            urgent_no_delivery.append(row_info)

    delayed_items.sort(key=lambda x: (-x['延遲天數'], x['最早需求日']))
    two_week_arrivals.sort(key=lambda x: x['預計交期'])
    urgent_no_delivery.sort(key=lambda x: x['最早需求日'])

    return {
        '基準日期': today.strftime('%Y-%m-%d'),
        '兩週截止日': two_weeks_later.strftime('%Y-%m-%d'),
        '篩選採購員': buyer_kw or '全部',
        '交貨延期與逾期欠料筆數': len(delayed_items),
        '交貨延期與逾期明細_前30筆': delayed_items[:30],
        '未來兩週內預計到貨筆數': len(two_week_arrivals),
        '未來兩週內預計到貨明細_前30筆': two_week_arrivals[:30],
        '30日內缺料但無交期筆數': len(urgent_no_delivery),
        '30日內缺料無交期明細_前20筆': urgent_no_delivery[:20],
    }


# 中英雙語常用工業/規格詞彙自動擴展對照（方便外籍同仁以英文關鍵字搜尋中文 SAP 資料）

def tool_search_procurement(keyword: str) -> dict:
    """
    4. 跨物料/品名/圖號/工單/客戶/採購員關鍵字搜尋（支援中英雙語同義詞匹配）
    Args:
        keyword: 搜尋關鍵字（如品號、品名如 '軸承'/'bearing'、工單號、客戶名、採購員姓名）
    """
    kw = (keyword or '').strip()
    if not kw:
        return {'error': '請輸入搜尋關鍵字'}

    data = _get_cache_or_snapshot()
    if not data:
        return {'error': '系統快取尚未載入'}

    kw_candidates = _expand_bilingual_keywords(kw)
    matched_materials = []
    seen_mat = set()

    for m in (data.get('materials_dashboard') or []) + (data.get('finished_dashboard') or []):
        mat_id = str(m.get('物料', '')).strip()
        if not mat_id or mat_id in seen_mat:
            continue
        haystack = ' '.join([
            mat_id,
            str(m.get('物料說明', '')),
            str(m.get('採購人員', '')),
            str(m.get('drawing_number', '')),
            str(m.get('first_shortage_order', '')),
            str(m.get('finished_order_id', '')),
        ]).upper()
        if any(k in haystack for k in kw_candidates):
            seen_mat.add(mat_id)
            matched_materials.append({
                '物料': mat_id,
                '物料說明': m.get('物料說明', ''),
                '圖號': m.get('drawing_number', ''),
                '採購人員': m.get('採購人員', ''),
                '現有庫存': float(m.get('unrestricted_stock', 0) or 0) + float(m.get('inspection_stock', 0) or 0),
                '目前缺料數': float(m.get('current_shortage', 0) or 0),
                '最早需求日': m.get('earliest_demand_date') or '-',
                '預計交期': m.get('delivery_date') or '無交期',
                '首筆缺料工單': m.get('first_shortage_order') or '-',
            })

    # 搜尋工單總表摘要 (order_summary_map) 與工單缺料 (order_details_map)
    order_summary_map = data.get('order_summary_map') or {}
    order_details_map = data.get('order_details_map') or {}
    matched_orders = []
    for order_no, info in order_summary_map.items():
        haystack = ' '.join([
            str(order_no),
            str(info.get('訂單號碼', '')),
            str(info.get('下單客戶名稱', '')),
            str(info.get('物料品號', '')),
            str(info.get('物料說明', '')),
            str(info.get('廠別', '')),
        ]).upper()
        if any(k in haystack for k in kw_candidates):
            order_mats = order_details_map.get(str(order_no), [])
            shortage_mats = _aggregate_shortage_by_material(order_mats)
            matched_orders.append({
                '工單號碼': order_no,
                '客戶名稱': info.get('下單客戶名稱', ''),
                '機型品號': info.get('物料品號', ''),
                '機型說明': info.get('物料說明', ''),
                '生產開始': info.get('生產開始', ''),
                '生產結束_出貨日': info.get('生產結束', ''),
                '廠別': info.get('廠別', ''),
                '該工單缺料項數': len(shortage_mats),
                '缺料料號明細': shortage_mats,
            })

    # 若 keyword 本身是工單號但不在 order_summary_map，也檢查 order_details_map
    if kw in order_details_map and not any(o['工單號碼'] == kw for o in matched_orders):
        order_mats = order_details_map.get(kw, [])
        shortage_mats = _aggregate_shortage_by_material(order_mats)
        matched_orders.append({
            '工單號碼': kw,
            '該工單總用料項數': len(order_mats),
            '該工單缺料項數': len(shortage_mats),
            '缺料料號明細': shortage_mats,
        })

    return {
        '搜尋關鍵字': kw,
        '符合條件物料筆數': len(matched_materials),
        '物料結果_前25筆': matched_materials[:25],
        '符合條件工單筆數': len(matched_orders),
        '工單結果_前20筆': matched_orders[:20],
    }


def tool_get_open_purchase_orders(
    buyer_id: str = '',
    date_start: str = '',
    date_end: str = '',
    search: str = '',
    page: int = 1,
    per_page: int = 100,
) -> dict:
    """查詢未結案採購單清單（來源：SQLite PurchaseOrder/DeliverySchedule）。"""
    try:
        page = int(page)
        per_page = int(per_page)
    except (TypeError, ValueError):
        return {'error': 'page 與 per_page 必須是整數'}

    if page < 1 or per_page < 1 or per_page > 200:
        return {'error': 'page 必須 >= 1；per_page 必須介於 1 到 200'}

    buyer_id = (buyer_id or '').strip()
    date_start = (date_start or '').strip()
    date_end = (date_end or '').strip()
    search = (search or '').strip()

    query = PurchaseOrder.query.filter(
        PurchaseOrder.status.notin_(['completed', 'cancelled'])
    )

    if buyer_id:
        query = query.filter(PurchaseOrder.purchase_group == buyer_id)

    if date_start or date_end:
        schedule_subquery = db.session.query(DeliverySchedule.po_number).filter(
            DeliverySchedule.updated_at.isnot(None),
            DeliverySchedule.po_number.isnot(None),
        )
        try:
            if date_start:
                start_date = datetime.strptime(date_start, '%Y-%m-%d')
                schedule_subquery = schedule_subquery.filter(
                    DeliverySchedule.updated_at >= start_date
                )
            if date_end:
                end_date = datetime.strptime(date_end, '%Y-%m-%d') + timedelta(days=1)
                schedule_subquery = schedule_subquery.filter(
                    DeliverySchedule.updated_at < end_date
                )
        except ValueError:
            return {'error': 'date_start/date_end 格式必須為 YYYY-MM-DD'}

        query = query.filter(PurchaseOrder.po_number.in_(schedule_subquery))

    if search:
        query = query.filter(
            db.or_(
                PurchaseOrder.po_number.like(f'%{search}%'),
                PurchaseOrder.material_id.like(f'%{search}%'),
            )
        )

    query = query.options(
        db.joinedload(PurchaseOrder.buyer),
        db.joinedload(PurchaseOrder.material),
        db.joinedload(PurchaseOrder.delivery_schedules),
    )
    pagination = query.order_by(PurchaseOrder.updated_at.desc()).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )

    material_ids = [po.material_id for po in pagination.items]
    base_ids = list({m[:10] for m in material_ids if m})
    drawing_map = {}
    if base_ids:
        drawings = PartDrawingMapping.query.filter(
            PartDrawingMapping.part_number.in_(base_ids)
        ).all()
        drawing_map = {d.part_number: d.drawing_number for d in drawings}

    purchase_groups = list({
        po.purchase_group
        for po in pagination.items
        if po.purchase_group
    })
    user_map = {}
    if purchase_groups:
        users = User.query.filter(User.id.in_(purchase_groups)).all()
        user_map = {u.id: u.full_name or u.username for u in users}

    results = []
    for po in pagination.items:
        schedules = [
            {
                '預計交期': s.expected_date.strftime('%Y-%m-%d') if s.expected_date else '',
                '交貨數量': float(s.quantity or 0),
                '狀態': s.status,
                '維護時間': s.updated_at.strftime('%Y-%m-%d %H:%M:%S') if s.updated_at else '',
            }
            for s in sorted(
                po.delivery_schedules,
                key=lambda item: (
                    item.expected_date or datetime.max.date(),
                    item.updated_at or datetime.min,
                ),
            )
            if s.status not in ['completed', 'cancelled']
        ]
        latest_schedule_update = max(
            (
                s.updated_at
                for s in po.delivery_schedules
                if s.status not in ['completed', 'cancelled'] and s.updated_at
            ),
            default=None,
        )
        base_id = po.material_id[:10] if po.material_id else ''
        results.append({
            '採購單號': po.po_number,
            '物料品號': po.material_id,
            '圖號': drawing_map.get(base_id, ''),
            '物料說明': po.description or (po.material.description if po.material else ''),
            '採購人員ID': po.buyer_id or '',
            '採購人員': user_map.get(po.purchase_group, ''),
            '供應商': po.supplier or '',
            '訂購數量': float(po.ordered_quantity or 0),
            '未結數量': float(po.outstanding_quantity or 0),
            '原定交期': po.original_delivery_date.strftime('%Y-%m-%d') if po.original_delivery_date else '',
            '更新交期': po.updated_delivery_date.strftime('%Y-%m-%d') if po.updated_delivery_date else '',
            '狀態': po.status,
            '分批交期': schedules,
            '維護時間': latest_schedule_update.strftime('%Y-%m-%d %H:%M:%S') if latest_schedule_update else '',
        })

    returned = len(results)
    total = pagination.total
    truncated = returned < total
    return {
        '篩選條件': {
            '採購人員ID': buyer_id,
            '維護日期起日': date_start,
            '維護日期迄日': date_end,
            '關鍵字': search,
        },
        '目前頁': page,
        '每頁筆數': per_page,
        '總頁數': pagination.pages,
        '總筆數': total,
        '回傳筆數': returned,
        '未結採購單清單': results,
        'truncated': truncated,
        'complete': not truncated,
    }



def _aggregate_shortage_by_material(order_mats: list) -> list:
    """缺料需求行按料號聚合（與工單總表「缺料筆數」口徑一致：同料號多行需求只算 1 筆）。
    回傳依最早需求日排序的料號清單，每筆含缺料總量／需求行數／最早需求日。
    """
    by_mat = {}
    for om in order_mats:
        if float(om.get('order_shortage', 0) or 0) <= 0:
            continue
        mat = om.get('物料')
        entry = by_mat.setdefault(mat, {
            '物料': mat,
            '物料說明': om.get('物料說明'),
            '缺料總量': 0.0,
            '需求行數': 0,
            '最早需求日': None,
        })
        entry['缺料總量'] += float(om.get('order_shortage', 0) or 0)
        entry['需求行數'] += 1
        d = str(om.get('需求日期', ''))[:10]
        if d and (entry['最早需求日'] is None or d < entry['最早需求日']):
            entry['最早需求日'] = d
    out = sorted(by_mat.values(), key=lambda e: (e['最早需求日'] or 'zzzz', str(e['物料'])))
    for e in out:
        q = e['缺料總量']
        e['缺料總量'] = int(q) if float(q).is_integer() else q
    return out



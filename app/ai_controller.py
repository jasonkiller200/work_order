# -*- coding: utf-8 -*-
"""
AI 採購與訂單規格助手控制器 (app/ai_controller.py)

支援三引擎架構：
1. vllm_local（預設）：區網 Qwen3.8-27B (http://192.168.7.22:8001/v1)，原生 Function Calling、支援併發
2. cli：本機 Antigravity CLI (agy.exe) 免金鑰 OAuth 模式，stateless 快照重注入 + 全域鎖
3. sdk：Gemini API Key 模式（設定金鑰後啟用）

資料原則：
- 不做向量 RAG（資料每 15 分鐘動態變動）
- 6 支唯讀 Python Tools 直接查詢 cache_manager 雙緩衝記憶體快取與唯讀 DB，零 P 碟磁碟 I/O
"""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests
from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for

from app.config import Config
from app.models.database import (
    AiConfig,
    AiMessage,
    AiSession,
    DeliverySchedule,
    PartDrawingMapping,
    PurchaseOrder,
    db,
)
from app.services.cache_service import cache_manager
from app.services.traffic_service import TrafficService
from app.utils.decorators import login_required
from app.utils.helpers import get_taiwan_time

app_logger = logging.getLogger(__name__)

# Feature flag：輸出端窄白名單驗證（違規→重生成→降級為數據卡）。
# 設環境變數 AI_ANSWER_VERIFY=0 重啟即一鍵關閉（決定性數據卡不受影響）。
ANSWER_VERIFY_ENABLED = os.environ.get('AI_ANSWER_VERIFY', '1') != '0'

# ---------------------------------------------------------------------------
# Windows 背景程序防彈黑窗 Monkeypatch (藍本模式 6)
# ---------------------------------------------------------------------------
if os.name == 'nt' and not getattr(subprocess.Popen, '_create_no_window_patched', False):
    _orig_popen_init = subprocess.Popen.__init__
    _CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)

    def _patched_popen_init(self, *args, **kwargs):
        if 'creationflags' not in kwargs or kwargs['creationflags'] is None:
            kwargs['creationflags'] = _CREATE_NO_WINDOW
        else:
            kwargs['creationflags'] |= _CREATE_NO_WINDOW
        _orig_popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _patched_popen_init
    subprocess.Popen._create_no_window_patched = True


# ---------------------------------------------------------------------------
# 常數與設定預設值
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
AI_EMPTY_WORKDIR = _PROJECT_ROOT / 'scratch' / 'ai_chat_ws'
AI_EMPTY_WORKDIR.mkdir(parents=True, exist_ok=True)

DEFAULT_AGY_PATH = r'C:\Users\ralf\AppData\Local\agy\bin\agy.exe'
DEFAULT_VLLM_BASE_URL = 'http://192.168.7.22:8001/v1'
DEFAULT_VLLM_MODEL = '/home/jason/models/Qwen3.8-27B-AWQ-INT4'
DEFAULT_CLI_MODEL = 'gemini-3.8-flash'
DEFAULT_SDK_MODEL = 'gemini-2.5-flash'
DEFAULT_ENGINE_MODE = 'vllm_local'

# agy 為單實例共享 CLI（與 Hermes bot 共用），加全域鎖避免同時呼叫衝突
_agy_lock = threading.Lock()


def _resolve_agy_bin() -> str:
    if os.path.isfile(DEFAULT_AGY_PATH):
        return DEFAULT_AGY_PATH
    found = shutil.which('agy')
    return found or DEFAULT_AGY_PATH


def get_visitor_id() -> str:
    """取得每台瀏覽器專屬的識別碼（優先複用 365 天 pv_vid cookie，並同步至 session 確保首個請求前後一致）"""
    if 'ai_visitor_id' in session and session['ai_visitor_id']:
        return session['ai_visitor_id']
    vid = request.cookies.get(Config.PV_COOKIE_NAME)
    if vid and len(vid) <= 64:
        session['ai_visitor_id'] = vid
        return vid
    new_vid = str(uuid.uuid4())
    session['ai_visitor_id'] = new_vid
    return new_vid


def get_client_ip() -> str:
    """取得呼叫端的真實 IP 位址（優先讀取反向代理 X-Forwarded-For）"""
    fwd = request.headers.get('X-Forwarded-For', '')
    if fwd:
        first_ip = fwd.split(',')[0].strip()
        if first_ip:
            return first_ip[:64]
    return (request.remote_addr or 'unknown')[:64]


# ---------------------------------------------------------------------------
# 6 支唯讀採購與訂單規格 Tools（直連 cache_manager 記憶體快取與唯讀 DB）
# ---------------------------------------------------------------------------

def _get_cache_or_snapshot() -> dict:
    """優先取線上雙緩衝記憶體快取；若剛啟動尚未載入完，嘗試讀最新 snapshot 檔作為唯讀備援"""
    data = cache_manager.get_current_data()
    if data:
        return data
    snap_dir = _PROJECT_ROOT / 'snapshots'
    if snap_dir.is_dir():
        snaps = sorted(snap_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        for snap in snaps[:1]:
            try:
                with open(snap, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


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
BILINGUAL_SYNONYMS = {
    'SPINDLE': ['SPINDLE', '主軸'],
    'CONTROLLER': ['CONTROLLER', '控制器', '電控'],
    'CTS': ['CTS', '中心出水', '高壓冷卻'],
    'COOLANT': ['COOLANT', '冷卻', '出水', '水箱'],
    'MAGAZINE': ['MAGAZINE', '刀庫', 'ATC'],
    'ATC': ['ATC', '刀庫', '換刀'],
    'BEARING': ['BEARING', '軸承', '培林'],
    'MOTOR': ['MOTOR', '馬達', '電機'],
    'SCREW': ['SCREW', 'BALLSCREW', '螺桿', '導螺桿'],
    'BALLSCREW': ['BALLSCREW', '螺桿', '滾珠螺桿'],
    'GUIDEWAY': ['GUIDEWAY', 'LINEAR', '滑軌', '線軌', '軌道'],
    'LINEAR': ['LINEAR', '線軌', '滑軌'],
    'CHIP': ['CHIP', 'CONVEYOR', '排屑', '捲屑'],
    'CONVEYOR': ['CONVEYOR', '排屑機', '排屑'],
    'ROTARY': ['ROTARY', '分度盤', '第四軸', '五軸'],
    'CHUCK': ['CHUCK', '夾頭', '筒夾'],
    'CASTING': ['CASTING', '鑄件', '底座', '立柱', '鞍座', '工作台'],
    'COVER': ['COVER', '鈑金', '護罩', '伸縮護罩'],
    'GEARBOX': ['GEARBOX', '齒輪箱', '減速機'],
    'TRANSFORMER': ['TRANSFORMER', '變壓器'],
    'PUMP': ['PUMP', '幫浦', '泵浦', '油泵', '水泵'],
    'PAINTING': ['PAINTING', 'PAINT', '噴漆'],
    'QC': ['QC', 'INSPECTION', '品管', '覆驗', '檢驗'],
    'PLANT 1': ['PLANT 1', 'PLANT1', '一廠'],
    'PLANT 3': ['PLANT 3', 'PLANT3', '三廠'],
}

# MES 看板短期記憶體快取（來源：http://192.168.6.119:5009/api/mes/orders，TTL 60 秒）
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


def _expand_bilingual_keywords(kw: str) -> list[str]:
    """將輸入的英/中關鍵字擴展為同義詞陣列（大寫）"""
    u = (kw or '').strip().upper()
    if not u:
        return []
    result = [u]
    for eng_key, syns in BILINGUAL_SYNONYMS.items():
        if eng_key in u or any(s.upper() in u for s in syns):
            for s in syns:
                su = s.upper()
                if su not in result:
                    result.append(su)
    return result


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


def _order_confusion_guard_error(user_message: str, fn_name: str, parsed_args: dict):
    """防工單混淆守衛：目前問題若明確含 9 碼工單號，tool call 的工單號必須與之相符。

    防止模型在連續兩題相似提問時誤抄上一輪工單號（例如先問 100003884、
    再問 100003562，卻又呼叫 get_order_specs('100003884')），導致用錯工單資料作答。
    偵測到不符時回傳錯誤訊息（讓模型以正確工單號重新呼叫）；無需攔截時回傳 None。
    """
    if not user_message:
        return None
    asked = set(re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str(user_message)))
    if not asked:
        return None
    # 從參數任意位置抽取工單號（原版 fullmatch 只接受純單號字串，
    # keyword 帶「工單 」前綴/後綴會整個放過——2026-11 多 agent 審查發現的繞過洞）
    called_ids = []
    if fn_name == 'get_order_specs':
        called_ids = re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str((parsed_args or {}).get('order_id') or ''))
    elif fn_name in ('search_procurement', 'query_mes_orders'):
        called_ids = re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str((parsed_args or {}).get('keyword') or ''))
    if not called_ids:
        return None
    # 呼叫的工單號只要有一個落在問題集合即放行（涵蓋多單比較題）
    if any(cid in asked for cid in called_ids):
        return None
    target = '/'.join(sorted(asked))
    called_disp = '/'.join(sorted(set(called_ids)))
    return (
        f'工單號不符：使用者本次詢問的是工單 {target}，但您呼叫了 {called_disp}。'
        f'您可能誤抄了上一輪的工單號，請勿以 {called_disp} 的資料作答，'
        f'請以正確工單號重新呼叫 {fn_name}。'
    )


def _sanitize_history_for_llm(user_message: str, history_messages: list) -> list:
    """歷史去污：本句含 9 碼工單號時，把過去的長回覆（表格/數值）折疊為一行提示。

    防止連續相似提問時模型抄襲上一輪數據（in-context contamination，
    2026-11 串單事故根因：上一輪 assistant 的完整規格表被原樣塞進 context）。
    無單號的追問（如「那它的缺料有哪些？」）保留原歷史以銜接上下文。
    只影響送給模型的 context，不改 DB 與前端歷史顯示。
    """
    if not history_messages or not user_message:
        return history_messages
    if not re.search(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str(user_message)):
        return history_messages
    note = ('[系統歷史紀錄：先前查詢已回答。本次提問涉及新工單，請嚴格根據本輪工具資料作答，'
            '勿引用歷史回覆中的任何工單號、數值或規格。]')
    return [
        {'role': hm.get('role'), 'content': note}
        if hm.get('role') == 'assistant' and len(str(hm.get('content') or '')) > 300
        else hm
        for hm in history_messages
    ]


def _pre_query_order(user_message: str) -> tuple:
    """預查釘死：問題含「單一」9 碼工單號時，後端直接預查該單規格/MES/缺料。

    回傳 (工單號, 工具結果)；無單一工單號（含多單比較題）或查詢失敗回傳 (None, None)。
    """
    asked = list(dict.fromkeys(re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str(user_message or ''))))
    if len(asked) != 1:
        return None, None
    try:
        return asked[0], tool_get_order_specs(order_id=asked[0])
    except Exception:
        return None, None


def _apply_pre_query_pinning(fn_name: str, parsed_args: dict, pre_query_oid: str) -> tuple:
    """預查釘死：本題已預查單一工單時，把 get_order_specs 的 order_id 強制覆寫為該單號。

    回傳 (parsed_args, 是否發生覆寫)。
    """
    if not pre_query_oid or fn_name != 'get_order_specs':
        return parsed_args, False
    called_oid = re.sub(r'\D', '', str((parsed_args or {}).get('order_id') or ''))
    if called_oid and called_oid != pre_query_oid:
        pinned = dict(parsed_args)
        pinned['order_id'] = pre_query_oid
        return pinned, True
    return parsed_args, False


def _md_escape_cell(value) -> str:
    """Markdown 表格 cell 轉義：| 與換行。"""
    return str(value if value is not None else '').replace('|', '\\|').replace('\n', '<br>')


def _md_table(columns: list, rows: list) -> str:
    """組 Markdown 表格（cell 已轉義）。"""
    lines = [
        '| ' + ' | '.join(_md_escape_cell(c) for c in columns) + ' |',
        '|' + '|'.join([' --- '] * len(columns)) + '|',
    ]
    for r in rows:
        lines.append('| ' + ' | '.join(_md_escape_cell(c) for c in r) + ' |')
    return '\n'.join(lines)


def _render_deterministic_order_card(spec_res: dict, user_message: str, lang: str = 'zh') -> str:
    """決定性數據卡：直接把 get_order_specs 結果渲染成 Markdown 表格（事實不經模型嘴巴）。"""
    oid = spec_res.get('工單號碼', '')
    if not oid:
        return ''
    is_en = str(lang or '').lower().startswith('en')
    T = {
        'zh': dict(title='系統核對數據', basic='工單基本資訊', mes='MES 生產追蹤狀態', mes_str='MES 狀態',
                   specs='規格明細', spec_cols=['特性說明', '特性值', '值說明'],
                   sh='工單缺料料號', sh_cols=['物料', '物料說明', '缺料總量', '需求行數', '最早需求日'],
                   none='無缺料', src='資料來源：SAP 系統快取（15 分鐘更新）＋ MES 看板（60 秒更新）',
                   filtered='（依提問關鍵字篩選；此單共 {n} 項規格特性）', head='（共 {n} 項，僅列前 15 項）',
                   semi_corr='對應半品工單', semi_corr_cols=['半品工單', '品名', '機型', '成品出貨日'],
                   fin_corr='對應成品工單', fin_corr_cols=['對應成品', '機型', '成品出貨日']),
        'en': dict(title='Verified System Data', basic='Order Basic Info', mes='MES Production Status', mes_str='MES Status',
                   specs='Specifications', spec_cols=['Spec', 'Value', 'Note'],
                   sh='Shortage Parts', sh_cols=['Material', 'Description', 'Short Qty', 'Req. Lines', 'Earliest Date'],
                   none='No shortage', src='Source: SAP cache (15-min refresh) + MES board (60-sec refresh)',
                   filtered='(filtered by question keywords; this order has {n} specs in total)', head='({n} in total, first 15 shown)',
                   semi_corr='Corresponding Semi-finished WOs', semi_corr_cols=['Semi WO', 'Item', 'Model', 'Ship Date'],
                   fin_corr='Corresponding Finished WO', fin_corr_cols=['Finished WO', 'Model', 'Ship Date']),
    }['en' if is_en else 'zh']

    parts = []
    # 1. 基本資訊
    basic = spec_res.get('工單基本資訊') or {}
    rows = [[k, v] for k, v in basic.items() if str(v or '').strip()]
    if rows:
        parts.append(f'**{T["basic"]}**\n' + _md_table(['項目' if not is_en else 'Item', '值' if not is_en else 'Value'], rows))
    # 1.5 對應工單（半品總表）
    corr_semi = spec_res.get('對應半品工單')
    if isinstance(corr_semi, list) and corr_semi:
        crows = [[x.get('半品工單', ''), x.get('品名', ''), x.get('機型', ''), x.get('成品出貨日', '')] for x in corr_semi]
        parts.append(f'**{T["semi_corr"]}**\n' + _md_table(T['semi_corr_cols'], crows))
    elif isinstance(corr_semi, str) and corr_semi.strip():
        parts.append(f'**{T["semi_corr"]}**：{_md_escape_cell(corr_semi)}')
    corr_fin = spec_res.get('對應成品工單')
    if isinstance(corr_fin, dict):
        frows = [[corr_fin.get('對應成品', ''), corr_fin.get('機型', ''), corr_fin.get('成品出貨日', '')]]
        parts.append(f'**{T["fin_corr"]}**\n' + _md_table(T['fin_corr_cols'], frows))
    elif isinstance(corr_fin, str) and corr_fin.strip():
        parts.append(f'**{T["fin_corr"]}**：{_md_escape_cell(corr_fin)}')
    # 2. MES 狀態
    mes = spec_res.get('MES生產追蹤狀態')
    if isinstance(mes, dict):
        mrows = [[k, v] for k, v in mes.items() if str(v or '').strip()]
        if mrows:
            parts.append(f'**{T["mes"]}**\n' + _md_table(['項目' if not is_en else 'Item', '值' if not is_en else 'Value'], mrows))
    elif str(mes or '').strip():
        parts.append(f'**{T["mes_str"]}**：{_md_escape_cell(mes)}')
    # 3. 規格明細（提問關鍵字命中的項置頂；未命中列前 15）
    specs = spec_res.get('規格明細') or []
    if specs:
        q_toks = re.findall(r'[A-Za-z0-9]{3,}|[\u4e00-\u9fff]{2,}', str(user_message or '').upper())
        matched = [s for s in specs
                   if any(t in f"{s.get('特性說明', '')}{s.get('特性值', '')}{s.get('值說明', '')}".upper() for t in q_toks)]
        if matched and len(matched) < len(specs):
            shown, note = matched, T['filtered'].format(n=len(specs))
        else:
            shown, note = specs[:15], (T['head'].format(n=len(specs)) if len(specs) > 15 else '')
        srows = [[s.get('特性說明', ''), s.get('特性值', ''), s.get('值說明', '')] for s in shown]
        parts.append(f'**{T["specs"]}**\n' + _md_table(T['spec_cols'], srows) + note)
    # 4. 缺料明細（全列，按料號去重口徑）
    sh = spec_res.get('工單缺料料號明細') or []
    if sh:
        hrows = [[s.get('物料', ''), s.get('物料說明', ''), s.get('缺料總量', 0), s.get('需求行數', 0), s.get('最早需求日', '')] for s in sh]
        parts.append(f'**{T["sh"]}（{len(sh)} 項，按料號去重）**\n' + _md_table(T['sh_cols'], hrows))
    else:
        parts.append(f'**{T["sh"]}**：{T["none"]}')

    return (f'### 📌 {T["title"]}｜工單 {oid}\n' + '\n\n'.join(parts) + f'\n> {T["src"]}')


def _render_deterministic_mes_card(mes_res: dict, user_message: str, lang: str = 'zh') -> str:
    """決定性數據卡：直接把 query_mes_orders 結果渲染成 Markdown 表格。"""
    is_en = str(lang or '').lower().startswith('en')
    T = {
        'zh': dict(title='系統核對數據', stats='MES 全廠統計', detail='MES 工單明細',
                   cols=['工單號碼', '廠區', '機型', '客戶', '預出貨日', '目前製程', '製程進度', '異況數', 'MES缺料數', '機台位置'],
                   total_total='全廠追蹤工單總數', total_plant='各廠區工單數', total_delay='Delay 延遲工單數',
                   total_ontime='OnTime 準時工單數', total_abn='有異況工單數', total_shrt='有缺料工單數',
                   none='無符合條件的工單', head='（符合 {total} 筆，僅列前 {n} 筆）', only='（共 {total} 筆）',
                   src='資料來源：MES 看板（最後同步 {t}）'),
        'en': dict(title='Verified System Data', stats='MES Plant Summary', detail='MES Order List',
                   cols=['Order', 'Plant', 'Model', 'Customer', 'Ship Date', 'Current Process', 'Progress', 'Abnormal', 'Shortage', 'Location'],
                   total_total='Total Tracked Orders', total_plant='Orders by Plant', total_delay='Delayed Orders',
                   total_ontime='On-Time Orders', total_abn='Abnormal Orders', total_shrt='Shortage Orders',
                   none='No matching orders', head='({total} matched, first {n} shown)', only='({total} in total)',
                   src='Source: MES board (last sync {t})'),
    }['en' if is_en else 'zh']

    detail_key = next((k for k in mes_res if str(k).startswith('MES工單明細')), None)
    details = (mes_res.get(detail_key) or []) if detail_key else []
    stats = mes_res.get('MES全廠統計摘要') or {}
    total = mes_res.get('符合條件工單總筆數', 0)

    parts = []
    if stats:
        plant_counts = stats.get('各廠區工單數') or {}
        srows = [
            [T['total_total'], stats.get('全廠追蹤工單總數', 0)],
            [T['total_plant'], ' / '.join(f'{k} {v}' for k, v in plant_counts.items())],
            [T['total_delay'], stats.get('製程Delay延遲工單數', 0)],
            [T['total_ontime'], stats.get('製程OnTime準時工單數', 0)],
            [T['total_abn'], stats.get('有異況工單數_abnormal', 0)],
            [T['total_shrt'], stats.get('有缺料工單數_shortage', 0)],
        ]
        parts.append(f'**{T["stats"]}**\n' + _md_table(['項目' if not is_en else 'Item', '值' if not is_en else 'Value'], srows))
    src_cols = ['工單號碼', '廠區', '機型', '客戶', '預出貨日', '目前製程', '製程進度', '異況數', 'MES缺料數', '機台位置']
    rows = [[r.get(c, '') for c in src_cols] for r in details[:15]]
    if rows:
        note = T['head'].format(total=total, n=len(rows)) if total > len(rows) else (T['only'].format(total=total) if total else '')
        parts.append(f'**{T["detail"]}**\n' + _md_table(T['cols'], rows) + note)
    else:
        parts.append(f'**{T["detail"]}**：{T["none"]}')

    sync = mes_res.get('MES最後同步時間', '')
    return (f'### 📌 {T["title"]}｜MES 生產看板\n' + '\n\n'.join(parts)
            + (f'\n> {T["src"].format(t=_md_escape_cell(sync))}' if sync else ''))


def _deterministic_cards_text(evidence: list, user_message: str, lang: str = 'zh') -> str:
    """由本輪工具快照（evidence）產生決定性數據卡文字；無可渲染結果回空字串。"""
    cards = []
    for ev in (evidence or []):
        name = ev.get('name')
        res = ev.get('result')
        if not isinstance(res, dict) or 'error' in res:
            continue
        if name == 'get_order_specs':
            card = _render_deterministic_order_card(res, user_message, lang)
        elif name == 'query_mes_orders':
            card = _render_deterministic_mes_card(res, user_message, lang)
        else:
            continue
        if card:
            cards.append(card)
    return '\n\n'.join(cards)


def _verify_answer_entities(reply_text: str, evidence: list, user_message: str) -> list:
    """窄白名單後置守衛：只驗 3 類高識別度實體——9 碼工單號、10 碼 PO（4xxxx）、YYYY-MM-DD 日期。

    比對基準＝本輪工具快照（evidence）∪ 使用者本句 ∪ 今日日期（模型可能合理提及「今天」）。
    不驗一般數字（加總/百分比/千分位/單位轉換會誤殺）；回傳違規清單（空＝通過）。
    """
    if not reply_text:
        return []
    blob_parts = [str(user_message or ''), time.strftime('%Y-%m-%d')]
    for ev in (evidence or []):
        if isinstance(ev.get('result'), (dict, list)):
            blob_parts.append(json.dumps(ev.get('result'), ensure_ascii=False))
    blob = '\n'.join(blob_parts)

    violations = []
    for oid in set(re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', reply_text)):
        if oid not in blob:
            violations.append(f'9碼工單號 {oid} 不在本輪工具資料中')
    for po in set(re.findall(r'(?<![0-9A-Za-z])4\d{9}(?![0-9A-Za-z])', reply_text)):
        if po not in blob:
            violations.append(f'採購單號 {po} 不在本輪工具資料中')
    for d in set(re.findall(r'(?<![0-9A-Za-z])(20\d{2}-[01]\d-[0-3]\d)(?![0-9A-Za-z])', reply_text)):
        if d not in blob:
            violations.append(f'日期 {d} 不在本輪工具資料中')
    return violations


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
        },
        'MES生產追蹤狀態': mes_info or '此工單目前不在 MES 追蹤看板中',
        '規格特性總數': len(formatted_specs),
        '規格明細': formatted_specs,
        '工單缺料項數': len(shortage_mats),
        '缺料統計口徑': '按料號去重（與工單總表「缺料筆數」一致；同料號多行需求只算 1 筆）',
        '工單缺料料號明細': shortage_mats,
    }

    # 對應工單（半品總表，與工單統計頁同源；5 分鐘快取）
    corr = _get_semi_finished_correspondence(oid)
    if oid.startswith('1'):
        result['對應半品工單'] = corr if corr else '半品總表目前未記錄此成品工單的對應半品工單'
    elif oid.startswith('2') or oid.startswith('6'):
        result['對應成品工單'] = corr if corr else '此半品工單不在半品總表（可能為預備用料），查無對應成品'
    return result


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
OPENAI_TOOLS_SCHEMA = [
    {
        'type': 'function',
        'function': {
            'name': 'get_shortage_summary',
            'description': '取得採購缺料與延遲總覽（總缺料、30日內缺料、無交期、交貨延期、需求逾期欠料、各採購人員統計與前15筆最緊急缺料明細）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'dashboard_type': {
                        'type': 'string',
                        'enum': ['main', 'finished', 'both'],
                        'description': "儀表板類型：'main'=半品/主採購儀表板(預設)、'finished'=成品儀表板、'both'=兩者合併",
                    },
                    'buyer': {
                        'type': 'string',
                        'description': '選填，採購人員姓名關鍵字（例如：陳、林）',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_material_detail',
            'description': '查詢單一物料品號的完整明細（庫存、目前缺料、分批預計交期、未結採購單 PO、缺料工單需求明細、同前10碼替代品）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'material_id': {
                        'type': 'string',
                        'description': '物料品號（完整品號或前10碼）',
                    },
                },
                'required': ['material_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_two_week_list',
            'description': '查詢未來兩週內預計到貨清單、交貨延期清單、以及30日內缺料但尚未填寫交期的清單。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'buyer': {
                        'type': 'string',
                        'description': '選填，依採購人員姓名篩選',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_procurement',
            'description': '依關鍵字跨物料（品號、品名、圖號、採購員）與工單（工單號、客戶名稱、機型）進行搜尋。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'keyword': {
                        'type': 'string',
                        'description': '搜尋關鍵字（品號、品名、工單號碼、客戶名稱或採購人員）',
                    },
                },
                'required': ['keyword'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_order_specs',
            'description': '依9碼工單號碼查詢該工單的完整訂單規格（特性說明、特性值、值說明）、MES生產追蹤狀態（製程、位置、異況）、客戶、機型、出貨日、該工單缺料項目，以及對應半品工單（成品工單）/對應成品工單（半品工單）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_id': {
                        'type': 'string',
                        'description': '9碼工單號碼，例如 100003884',
                    },
                },
                'required': ['order_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_orders_by_spec',
            'description': '依訂單規格特性正反向篩選工單（例如：「哪些工單沒有 CTS」、「列出所有 7.5KW 主軸的工單」）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'spec_keyword': {
                        'type': 'string',
                        'description': '規格特性關鍵字，如 CTS、主軸、控制器、刀庫、冷卻',
                    },
                    'value_keyword': {
                        'type': 'string',
                        'description': '選填，規格特性值關鍵字，如 7.5KW、FANUC、24T',
                    },
                    'exclude': {
                        'type': 'boolean',
                        'description': '若為 true，代表反向查詢「沒有該特性 / 不含該規格值」的工單；預設為 false',
                    },
                },
                'required': ['spec_keyword'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'query_mes_orders',
            'description': '查詢 MES 生產管理看板（一廠/三廠工單的標準製程、目前製程、製程進度 On Time / Delay、異況數、MES缺料數、機台位置）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'plant': {
                        'type': 'string',
                        'enum': ['all', '一廠', '三廠'],
                        'description': "廠區篩選：'all'=全部(預設)、'一廠'、'三廠'",
                    },
                    'keyword': {
                        'type': 'string',
                        'description': '選填，搜尋關鍵字（工單號碼、訂單號、客戶、機型、製程如「噴漆」「品管」、或機台位置如「1C06」）',
                    },
                    'status_filter': {
                        'type': 'string',
                        'enum': ['all', 'delayed', 'abnormal', 'shortage', 'on_time'],
                        'description': "狀態篩選：'all'=全部(預設)、'delayed'=製程Delay延遲、'abnormal'=有異況(異況>0)、'shortage'=MES缺料>0、'on_time'=準時",
                    },
                },
            },
        },
    },
]

TOOL_DISPATCH = {
    'get_shortage_summary': lambda args: tool_get_shortage_summary(
        dashboard_type=args.get('dashboard_type', 'main'),
        buyer=args.get('buyer'),
    ),
    'get_material_detail': lambda args: tool_get_material_detail(
        material_id=args.get('material_id', ''),
    ),
    'get_two_week_list': lambda args: tool_get_two_week_list(
        buyer=args.get('buyer'),
    ),
    'search_procurement': lambda args: tool_search_procurement(
        keyword=args.get('keyword', ''),
    ),
    'get_order_specs': lambda args: tool_get_order_specs(
        order_id=args.get('order_id', ''),
    ),
    'search_orders_by_spec': lambda args: tool_search_orders_by_spec(
        spec_keyword=args.get('spec_keyword', ''),
        value_keyword=args.get('value_keyword'),
        exclude=bool(args.get('exclude', False)),
    ),
    'query_mes_orders': lambda args: tool_query_mes_orders(
        plant=args.get('plant', 'all'),
        keyword=args.get('keyword'),
        status_filter=args.get('status_filter', 'all'),
    ),
}


# ---------------------------------------------------------------------------
# System Prompt 與 CLI Stateless 快照建構器（支援中/英雙語切換＋嚴格防幻覺鐵律）
# ---------------------------------------------------------------------------
BASE_SYSTEM_PROMPT_ZH = """你是哈特佛（Hartford / 協鴻工業）「生產資訊中心 - 採購、工單規格與 MES 生產管理儀表板」內建的 AI 助手（Hartford AI）。
請嚴格遵守以下【零臆測／有憑有據鐵律（Zero Hallucination Policy）】：
1. 一律使用**繁體中文**回答，語氣專業、清晰、精準，善用 Markdown 表格或條列呈現數據。
2. **強制先查工具、有數據才能回答**：回答任何採購缺料、交期、兩週清單、物料明細、訂單規格或 MES 生產進度問題時，**必須先呼叫工具查詢最新即時數據**。你輸出的每一個工單號、品號、數量、日期、客戶、製程名稱、機台位置與百分比，**必須 100% 逐字來自工具回傳的 JSON 數據**。
3. **查無欄位或查無資料時必須直說，嚴禁腦補或編造**：
   - 若工具回傳「找不到」或空陣列，必須明確回答「目前系統快取／看板查無此工單或物料資料」。
   - 若使用者詢問的細項**不在工具回傳的 JSON 欄位中**（例如：詢問「前製程到哪 / 歷史製程紀錄 / 某站預計完工時間 / 異常原因細項」，但 MES 工具僅提供 `標準製程`、`目前製程`、`製程進度`、`異況數`、`MES缺料數`、`機台位置`），**必須老實回答：「系統目前僅記錄［現有欄位內容］，並無［所問細項］的詳細資料」**，絕對禁止自行推算、猜測或編造任何製程步驟與數據！
4. **工單號必須以「本句問題」為準（防串單）**：若使用者當前的問題**明確寫出 9 碼工單號**，工具呼叫的工單號**一律使用本句的工單號**——即使上一題提問非常相似（例如剛問完 `100003884`，使用者接著問 `100003562`），也**絕對不得沿用上一輪的工單號或其回傳資料**，必須以新工單號重新查詢。只有當本句**沒有**工單號、屬於追問（如「那目前生產進度？」「前製程到哪？」）時，才銜接上下文最近討論的工單號查詢。
5. 延遲定義：`預計到貨日 (expected_date) − 第一筆開始缺料的需求日 (demand_date)`；若無交期且有缺料則標示為「無交期」。
6. 工具選用指引：
   - 詢問某張 9 碼工單（如 `100003884`）的規格、主軸、控制器、CTS、對應半品/成品工單，或該單狀態 → 呼叫 `get_order_specs`。
   - 詢問「哪些工單有/沒有某規格」（如「哪些單沒有 CTS」、「列出 7.5KW 主軸工單」）→ 呼叫 `search_orders_by_spec`（若問「沒有」請設 `exclude=true`）。
   - 詢問 **MES 生產管理看板**（如一廠/三廠工單、目前製程、標準製程、製程進度 Delay/On Time、異況、機台位置）→ 呼叫 `query_mes_orders`。
"""

BASE_SYSTEM_PROMPT_EN = """You are **Hartford AI**, the built-in AI Assistant for the Hartford (She Hong Industrial) "Production Information Center - Procurement, Work Order Spec & MES Dashboard".
Please strictly follow this **Zero Hallucination & Strict Grounding Policy**:
1. **Always respond in clear, professional English.** Even if the raw database/SAP/MES data returned by tools contains Traditional Chinese (such as material descriptions, characteristic names, process names, machine locations, customer names, or buyer names), **translate the meanings, table headers, and explanations into natural English** while keeping part numbers, PO numbers, and 9-digit work order numbers intact (you may keep original Chinese names/locations in parentheses for clarity).
2. **Mandatory Tool Call & 100% Data Grounding**: Always call the read-only tools first to retrieve real-time data before answering any question about shortages, delivery schedules, 2-week lists, material details, work order specifications, or MES production status. Every work order number, part number, quantity, date, process name, and location you state **must come 100% verbatim from the JSON returned by the tools**.
3. **Never Guess or Fabricate Missing Fields**:
   - If a tool returns "not found" or an empty list, state clearly: "No matching record was found in the current system cache / MES board."
   - If the user asks for information that **does not exist in the tool's JSON fields** (for example, asking for "previous process history" or "root cause details of abnormalities" when the MES tool only provides `standard_process`, `current_process`, `process_progress`, `abnormal_count`, `shortage_count`, and `machine_location`), **you MUST state clearly that the system only records the available fields and does not store that specific detail**. Never infer, guess, or invent process steps, percentages, dates, or numbers!
4. **Order number must match the current question (anti cross-order confusion)**: If the current question explicitly contains a 9-digit work order number, the tool call MUST use THAT number from this question — even if the previous question was nearly identical (e.g., you just answered for `100003884` and the user now asks about `100003562`), you must NEVER reuse the previous turn's order number or its returned data; always re-query with the new number. Only when the current question has NO order number (a follow-up such as "What is its current production progress?"), carry the most recent order number from the conversation context.
5. Delivery delay definition: `Expected Delivery Date − Earliest Shortage Demand Date`. If a shortage item has no expected delivery date, label it as "No Delivery Date".
6. Tool Selection:
   - Specific 9-digit work order (e.g., `100003884`) specs, corresponding semi-finished/finished work orders, or status → call `get_order_specs`.
   - Filtering work orders by spec (e.g., "Which orders don't have CTS?", "List all 7.5KW spindle orders") → call `search_orders_by_spec` (set `exclude=true` for negative queries).
   - **MES Production Management** (Plant 1 / Plant 3 work orders, standard process, current process, Delay/On Time progress, abnormal count, MES shortage, machine location) → call `query_mes_orders`.
"""

BASE_SYSTEM_PROMPT = BASE_SYSTEM_PROMPT_ZH


def get_system_prompt(lang: str = 'zh') -> str:
    return BASE_SYSTEM_PROMPT_EN if str(lang or '').lower().startswith('en') else BASE_SYSTEM_PROMPT_ZH


def _build_cli_stateless_prompt(user_message: str, history_messages: list, lang: str = 'zh') -> tuple[str, list]:
    """
    為無原生 Function Calling 的 agy CLI 模式組裝最新快照與自動觸發的工單/物料明細。
    回傳 (full_prompt, auto_tool_calls_list)
    """
    auto_tools = []
    injected_blocks = []

    # 1. 基本總覽快照
    summary_data = tool_get_shortage_summary('main')
    auto_tools.append({'name': 'get_shortage_summary', 'args': {'dashboard_type': 'main'}})
    injected_blocks.append(f"【即時採購儀表板總覽】\n```json\n{json.dumps(summary_data, ensure_ascii=False)}\n```")

    # 2. 自動偵測 9 碼工單號碼 (1/2/6 開頭共 9 碼；若本輪未帶單號，從最近 4 則歷史訊息繼承最近討論的工單號)
    order_ids = list(dict.fromkeys(re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', user_message)))
    if not order_ids and history_messages:
        for hm in reversed(history_messages[-4:]):
            prev_ids = re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str(hm.get('content') or ''))
            if prev_ids:
                order_ids = [prev_ids[0]]
                break
    for oid in order_ids[:3]:
        spec_res = tool_get_order_specs(oid)
        auto_tools.append({'name': 'get_order_specs', 'args': {'order_id': oid}})
        injected_blocks.append(f"【工單 {oid} 規格、MES狀態與缺料明細】\n```json\n{json.dumps(spec_res, ensure_ascii=False)}\n```")

    # 3. 自動偵測可能的物料品號（英數混合 8~16 碼，排除已匹配工單）
    mat_candidates = [
        tok for tok in re.findall(r'\b[A-Za-z0-9\-]{8,18}\b', user_message)
        if tok not in order_ids and any(c.isdigit() for c in tok)
    ]
    for mat_tok in mat_candidates[:2]:
        mat_res = tool_get_material_detail(mat_tok)
        if 'error' not in mat_res:
            auto_tools.append({'name': 'get_material_detail', 'args': {'material_id': mat_tok}})
            injected_blocks.append(f"【物料 {mat_tok} 明細】\n```json\n{json.dumps(mat_res, ensure_ascii=False)}\n```")

    # 4. 若訊息詢問兩週/延期/到期 (含英文關鍵字)
    msg_lower = user_message.lower()
    if any(k in user_message for k in ('兩週', '兩周', '延期', '逾期', '到期', '到貨')) or any(
        ek in msg_lower for ek in ('two week', '2 week', '2-week', 'delay', 'overdue', 'arrival', 'delivery')
    ):
        tw_res = tool_get_two_week_list()
        auto_tools.append({'name': 'get_two_week_list', 'args': {}})
        injected_blocks.append(f"【兩週內到貨與延期清單】\n```json\n{json.dumps(tw_res, ensure_ascii=False)}\n```")

    # 5. 若訊息詢問 MES / 製程 / 異況 / 機台位置 / 一廠 / 三廠
    if any(k in user_message for k in ('MES', 'mes', '製程', '異況', '位置', '一廠', '三廠', '噴漆', '品管')) or any(
        ek in msg_lower for ek in ('mes', 'process', 'abnormal', 'location', 'plant 1', 'plant 3')
    ):
        mes_res = tool_query_mes_orders()
        auto_tools.append({'name': 'query_mes_orders', 'args': {'plant': 'all'}})
        injected_blocks.append(f"【MES 生產管理看板快照】\n```json\n{json.dumps(mes_res, ensure_ascii=False)}\n```")

    # 5. 組裝最近 10 則對話歷史（本句含工單號時折疊過去長回覆，防止抄襲上一輪數值）
    history_lines = []
    for msg in _sanitize_history_for_llm(user_message, history_messages)[-10:]:
        role_label = 'User' if (lang == 'en' and msg['role'] == 'user') else ('使用者' if msg['role'] == 'user' else 'Hartford AI')
        history_lines.append(f"{role_label}: {msg['content']}")
    history_text = '\n\n'.join(history_lines)

    sys_prompt = get_system_prompt(lang)
    cli_notice = (
        "Note: Running in read-only CLI snapshot mode. Do not run any shell commands or file tools; answer directly in English using the injected JSON data below."
        if str(lang or '').lower().startswith('en')
        else "注意：目前運行於 CLI 唯讀快照模式，請勿執行任何系統指令或讀寫檔案，直接根據下方伺服器注入的即時數據回答問題。"
    )

    full_prompt = (
        f"{sys_prompt}\n"
        f"{cli_notice}\n\n"
        + '\n\n'.join(injected_blocks)
        + (f"\n\n【近期對話歷史 / Recent History】\n{history_text}" if history_text else '')
        + f"\n\n【使用者最新提問 / User Question】\n{user_message}"
    )
    return full_prompt, auto_tools


# ---------------------------------------------------------------------------
# AiController 核心類別（藍本 7 模式）
# ---------------------------------------------------------------------------
class AiController:
    def __init__(self):
        self._jobs = {}
        self._jobs_lock = threading.Lock()

    # ---- 設定管理 ----
    def _get_db_config_map(self) -> dict:
        defaults = {
            'ai_engine_mode': DEFAULT_ENGINE_MODE,
            'vllm_base_url': DEFAULT_VLLM_BASE_URL,
            'vllm_model': DEFAULT_VLLM_MODEL,
            'cli_model': DEFAULT_CLI_MODEL,
            'sdk_model': DEFAULT_SDK_MODEL,
            'gemini_api_key': os.environ.get('GEMINI_API_KEY', ''),
        }
        try:
            rows = AiConfig.query.all()
            for r in rows:
                if r.value is not None:
                    defaults[r.key] = r.value
        except Exception as e:
            app_logger.warning(f'讀取 AiConfig 失敗，使用預設值: {e}')
        return defaults

    def get_config_status(self) -> dict:
        cfg = self._get_db_config_map()
        raw_key = cfg.get('gemini_api_key', '') or ''
        masked_key = (raw_key[:4] + '...' + raw_key[-4:]) if len(raw_key) > 8 else ('***' if raw_key else '')
        return {
            'engine_mode': cfg.get('ai_engine_mode', DEFAULT_ENGINE_MODE),
            'vllm_base_url': cfg.get('vllm_base_url', DEFAULT_VLLM_BASE_URL),
            'vllm_model': cfg.get('vllm_model', DEFAULT_VLLM_MODEL),
            'cli_model': cfg.get('cli_model', DEFAULT_CLI_MODEL),
            'sdk_model': cfg.get('sdk_model', DEFAULT_SDK_MODEL),
            'has_api_key': bool(raw_key.strip()),
            'api_key_masked': masked_key,
            'agy_available': os.path.isfile(_resolve_agy_bin()),
            'available_engines': [
                {
                    'id': 'vllm_local',
                    'name': '本地 Qwen3.8-27B (vLLM 區網併發・預設)',
                    'model': cfg.get('vllm_model', DEFAULT_VLLM_MODEL),
                },
                {
                    'id': 'cli',
                    'name': 'Antigravity CLI (Gemini 3.8 Flash 免金鑰)',
                    'model': cfg.get('cli_model', DEFAULT_CLI_MODEL),
                },
                {
                    'id': 'sdk',
                    'name': 'Gemini SDK (需設定 API Key)',
                    'model': cfg.get('sdk_model', DEFAULT_SDK_MODEL),
                },
            ],
        }

    def update_config(self, payload: dict) -> dict:
        allowed_keys = {'ai_engine_mode', 'vllm_base_url', 'vllm_model', 'cli_model', 'sdk_model', 'gemini_api_key'}
        for k, v in (payload or {}).items():
            if k in allowed_keys and v is not None:
                val_str = str(v).strip()
                if k == 'gemini_api_key' and val_str == '__KEEP__':
                    continue
                row = AiConfig.query.filter_by(key=k).first()
                if row:
                    row.value = val_str
                    row.updated_at = get_taiwan_time()
                else:
                    db.session.add(AiConfig(key=k, value=val_str))
        db.session.commit()
        return self.get_config_status()

    # ---- 對話串 CRUD ----
    @staticmethod
    def _derive_session_title(first_message: str) -> str:
        cleaned = re.sub(r'\s+', ' ', (first_message or '').strip())
        if not cleaned:
            return '新對話'
        return cleaned[:28] + ('…' if len(cleaned) > 28 else '')

    def list_sessions(self, visitor_id: str) -> list:
        sessions = (
            AiSession.query.filter_by(visitor_id=visitor_id)
            .order_by(AiSession.updated_at.desc())
            .limit(50)
            .all()
        )
        return [
            {
                'id': s.id,
                'title': s.title,
                'created_at': s.created_at.strftime('%Y-%m-%d %H:%M') if s.created_at else '',
                'updated_at': s.updated_at.strftime('%Y-%m-%d %H:%M') if s.updated_at else '',
            }
            for s in sessions
        ]

    def create_session(self, visitor_id: str, title: str = '新對話', ip_address: str = None) -> dict:
        s = AiSession(
            id=str(uuid.uuid4()),
            visitor_id=visitor_id,
            ip_address=ip_address,
            title=title or '新對話',
            created_at=get_taiwan_time(),
            updated_at=get_taiwan_time(),
        )
        db.session.add(s)
        db.session.commit()
        return {
            'id': s.id,
            'title': s.title,
            'created_at': s.created_at.strftime('%Y-%m-%d %H:%M'),
            'updated_at': s.updated_at.strftime('%Y-%m-%d %H:%M'),
            'messages': [],
        }

    def get_session(self, visitor_id: str, session_id: str) -> dict | None:
        s = AiSession.query.filter_by(id=session_id, visitor_id=visitor_id).first()
        if not s:
            return None
        msgs = []
        for m in s.messages:
            tc = []
            if m.tool_calls:
                try:
                    tc = json.loads(m.tool_calls)
                except Exception:
                    tc = []
            msgs.append({
                'id': m.id,
                'role': m.role,
                'content': m.content,
                'tool_calls': tc,
                'engine_label': m.engine_label or '',
                'created_at': m.created_at.strftime('%H:%M:%S') if m.created_at else '',
            })
        return {
            'id': s.id,
            'title': s.title,
            'created_at': s.created_at.strftime('%Y-%m-%d %H:%M') if s.created_at else '',
            'updated_at': s.updated_at.strftime('%Y-%m-%d %H:%M') if s.updated_at else '',
            'messages': msgs,
        }

    def delete_session(self, visitor_id: str, session_id: str) -> bool:
        s = AiSession.query.filter_by(id=session_id, visitor_id=visitor_id).first()
        if not s:
            return False
        db.session.delete(s)
        db.session.commit()
        return True

    # ---- 三引擎執行實作 ----
    @staticmethod
    def _collect_auto_grounding(user_message: str, history_messages: list) -> tuple[list[str], list[dict]]:
        """
        當模型第一輪未主動呼叫任何 Tool 時，自動從本輪提問與近期上下文抓取關聯數據強制注入，
        徹底防止模型未查資料就自行編造數據（Hallucination）。
        """
        msg_clean = (user_message or '').strip()
        msg_lower = msg_clean.lower()
        # 純打招呼或極短禮貌詞不強制塞入業務表
        greetings = {'你好', '您好', '嗨', '謝謝', '感謝', 'hi', 'hello', 'thanks', 'thank you', 'ok', '好'}
        if msg_lower in greetings:
            return [], []

        blocks = []
        auto_calls = []

        # 1. 檢查本輪或最近 4 則歷史中的 9 碼工單號
        order_ids = list(dict.fromkeys(re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', msg_clean)))
        if not order_ids and history_messages:
            for hm in reversed(history_messages[-4:]):
                prev_ids = re.findall(r'(?<![0-9A-Za-z])[126]\d{8}(?!\d)', str(hm.get('content') or ''))
                if prev_ids:
                    order_ids = [prev_ids[0]]
                    break
        for oid in order_ids[:2]:
            spec_res = tool_get_order_specs(oid)
            auto_calls.append({'name': 'get_order_specs', 'args': {'order_id': oid}})
            blocks.append(f"【工單 {oid} 實際系統數據 (規格/MES狀態/缺料)】\n```json\n{json.dumps(spec_res, ensure_ascii=False)}\n```")

        # 2. 檢查是否詢問 MES / 製程 / 進度 / 異況 / 位置 / 廠區
        if any(k in msg_clean for k in ('MES', 'mes', '製程', '進度', '異況', '位置', '一廠', '三廠', '噴漆', '品管')) or any(
            ek in msg_lower for ek in ('mes', 'process', 'progress', 'abnormal', 'location', 'plant')
        ):
            kw = order_ids[0] if order_ids else None
            mes_res = tool_query_mes_orders(keyword=kw)
            auto_calls.append({'name': 'query_mes_orders', 'args': {'keyword': kw or ''}})
            blocks.append(f"【MES 生產管理看板實際數據】\n```json\n{json.dumps(mes_res, ensure_ascii=False)}\n```")

        # 3. 檢查可能的物料品號
        mat_candidates = [
            tok for tok in re.findall(r'\b[A-Za-z0-9\-]{8,18}\b', msg_clean)
            if tok not in order_ids and any(c.isdigit() for c in tok)
        ]
        for mat_tok in mat_candidates[:2]:
            mat_res = tool_get_material_detail(mat_tok)
            if 'error' not in mat_res:
                auto_calls.append({'name': 'get_material_detail', 'args': {'material_id': mat_tok}})
                blocks.append(f"【物料 {mat_tok} 實際系統數據】\n```json\n{json.dumps(mat_res, ensure_ascii=False)}\n```")

        # 4. 若仍無匹配且詢問採購/缺料/交期，注入缺料總覽
        if not blocks and (
            any(k in msg_clean for k in ('缺料', '採購', '交期', '延遲', '延期', '到貨', '兩週', '兩周', '工單'))
            or any(ek in msg_lower for ek in ('shortage', 'delay', 'delivery', 'arrival', 'buyer', 'order'))
        ):
            sum_res = tool_get_shortage_summary('main')
            auto_calls.append({'name': 'get_shortage_summary', 'args': {'dashboard_type': 'main'}})
            blocks.append(f"【採購儀表板實際總覽數據】\n```json\n{json.dumps(sum_res, ensure_ascii=False)}\n```")

        return blocks, auto_calls

    def _finalize_answer(
        self, content: str, evidence: list, user_message: str, url: str,
        model_name: str, lang: str, is_en: bool, messages: list,
    ) -> str:
        """輸出端守衛：窄白名單驗證 →（違規）重生成一次 →（仍違規）降級為數據卡 only；最後附決定性數據卡。

        驗證只驗 3 類高識別度實體（9 碼工單號／10 碼 PO／YYYY-MM-DD 日期），
        不驗一般數字（加總、百分比、千分位、單位轉換會誤殺）。
        卡片與驗證都用「本輪工具快照」（evidence），不事後重查（MES 60 秒 TTL 會跨版本）。
        """
        content = (content or '').strip()
        rejected = False
        if content and ANSWER_VERIFY_ENABLED:
            violations = _verify_answer_entities(content, evidence, user_message)
            if violations:
                rejected = True
                app_logger.warning(f'輸出端驗證失敗: {violations} (user: {str(user_message)[:80]})')
                messages.append({'role': 'assistant', 'content': content})
                fix_note = (
                    '【系統驗證未通過】你的回答包含本輪工具資料中不存在的项目：' + '; '.join(violations)
                    + '。請只使用本輪工具 JSON 重新回答，刪除所有未出現在 JSON 中的工單號／採購單號／日期。'
                    if not is_en else
                    '[System verification failed] Your answer contains: ' + '; '.join(violations)
                    + ' Answer again using ONLY this round\'s tool JSON; remove any order/PO numbers or dates not present in the JSON.'
                )
                messages.append({'role': 'user', 'content': fix_note})
                try:
                    resp = requests.post(url, json={
                        'model': model_name,
                        'messages': messages,
                        'temperature': 0.0,
                        'max_tokens': 2048,
                        'chat_template_kwargs': {'enable_thinking': False},
                    }, timeout=60)
                    resp.raise_for_status()
                    content = (((resp.json().get('choices') or [{}])[0]).get('message') or {}).get('content', '').strip()
                    content = re.sub(r'\n.*?\n', '', content, flags=re.DOTALL).strip()
                except Exception as ve:
                    app_logger.warning(f'重生成失敗，降級為數據卡: {ve}')
                    content = ''
                if content and _verify_answer_entities(content, evidence, user_message):
                    app_logger.warning(f'重生成後仍違規 → 降級為僅顯示系統數據卡 (user: {str(user_message)[:80]})')
                    content = ''

        cards_text = _deterministic_cards_text(evidence, user_message, lang)
        if content:
            return f'{content}\n\n---\n\n{cards_text}' if cards_text else content
        if cards_text:
            notice = ('💡 為確保生產數據 100% 精準，模型回答未通過一致性檢查已略去，以下為系統核對數據：'
                      if not is_en else
                      '💡 To ensure 100% data accuracy, the model summary failed the consistency check and is omitted. The verified system data is shown below:')
            return f'{notice}\n\n{cards_text}'
        if rejected:
            return ('（本次回答未通過系統一致性檢查（含工具資料中不存在的編號／日期），且無可用之系統數據卡，請重新提問。）'
                    if not is_en else
                    '(This answer failed the system consistency check (contains IDs/dates not in the tool data) and no verified data card is available. Please ask again.)')
        return '（無回應內容）' if not is_en else '(No response content)'

    def _run_vllm_local_agent(
        self, user_message: str, history_messages: list, cfg: dict, model_override: str = None, lang: str = 'zh'
    ) -> tuple[str, list, str]:
        """
        執行本地 Qwen3.8-27B (OpenAI-compatible API + 原生 Function Calling)
        - temperature=0.0 零隨機性
        - 必帶 chat_template_kwargs: {"enable_thinking": False}
        - 若第 0 輪未呼叫任何 tool，自動執行 _collect_auto_grounding 強制綁定真實數據
        """
        base_url = (cfg.get('vllm_base_url') or DEFAULT_VLLM_BASE_URL).rstrip('/')
        model_name = model_override or cfg.get('vllm_model') or DEFAULT_VLLM_MODEL
        url = f'{base_url}/chat/completions'
        is_en = str(lang or '').lower().startswith('en')

        sys_prompt = get_system_prompt(lang)
        # 批 2：系統會在答案下方附加「系統核對數據卡」→ 模型只答 1–3 句（縮小捏造文字空間）
        sys_prompt += (
            '\n7. 回答保持精簡：單張工單的規格/狀態或 MES 看板問題，系統會自動在回答下方附上「系統核對數據表」（基本資訊/製程狀態/規格明細/缺料明細），該表為權威版本。'
            '你只需 1–3 句回答（結論＋重點），請勿自行重列大段數據表格。'
            if not is_en else
            '\n7. Keep the answer concise: for single-order spec/status or MES board questions, the system automatically appends a verified data table '
            '(basic info / process status / specs / shortages) below your answer; that table is authoritative. '
            'Answer in 1-3 sentences only (conclusion + key points). Do NOT re-list large tables yourself.'
        )
        messages = [{'role': 'system', 'content': sys_prompt}]
        # 歷史去污：本句含工單號時折疊過去長回覆，防止模型抄襲上一輪數據
        for hm in _sanitize_history_for_llm(user_message, history_messages)[-10:]:
            messages.append({'role': hm['role'], 'content': hm['content']})
        if is_en:
            messages.append({'role': 'user', 'content': f"{user_message}\n\n(Please respond in English and strictly rely ONLY on tool JSON data.)"})
        else:
            messages.append({'role': 'user', 'content': user_message})

        recorded_tool_calls = []
        evidence = []  # 本輪工具結果快照（證據池：輸出端驗證與數據卡的唯一資料來源）
        pre_query_oid = None

        # 預查釘死：問題含單一 9 碼工單號時，round 0 之前由後端直接預查，
        # 從輸入端根除「模型不調工具」與「模型抄上一輪工單號」，並省去一輪模型往返
        pq_oid, pq_res = _pre_query_order(user_message)
        if pq_oid:
            pre_query_oid = pq_oid
            pre_args = {'order_id': pq_oid}
            recorded_tool_calls.append({'name': 'get_order_specs', 'args': pre_args})
            evidence.append({'name': 'get_order_specs', 'args': pre_args, 'result': pq_res})
            messages.append({
                'role': 'user',
                'content': (f'[系統預查] 工單 {pq_oid} 已由系統查得，請嚴格以下方 JSON 為準作答。'
                            f'如需再呼叫 get_order_specs，僅能使用工單號 {pq_oid}。\n'
                            f'{json.dumps(pq_res, ensure_ascii=False)}'),
            })

        for _round in range(5):
            payload = {
                'model': model_name,
                'messages': messages,
                'tools': OPENAI_TOOLS_SCHEMA,
                'tool_choice': 'auto',
                'temperature': 0.0,
                'max_tokens': 2048,
                'chat_template_kwargs': {'enable_thinking': False},
            }
            resp = requests.post(url, json=payload, timeout=60)
            resp.raise_for_status()
            resp_data = resp.json()

            choice = (resp_data.get('choices') or [{}])[0]
            msg = choice.get('message') or {}
            tool_calls = msg.get('tool_calls') or []

            if not tool_calls:
                # 防呆：若第 0 輪模型偷懶沒呼叫任何工具，自動觸發後端強制查驗並重新生成
                if _round == 0 and not recorded_tool_calls:
                    auto_blocks, auto_calls = self._collect_auto_grounding(user_message, history_messages)
                    if auto_blocks:
                        recorded_tool_calls.extend(auto_calls)
                        grounding_instruction = (
                            "【System Mandatory Data Grounding】Below is the exact real-time JSON retrieved from the system for this query. "
                            "Answer strictly based ONLY on the fields present below. If a requested detail (e.g. previous process steps) is not in the JSON, "
                            "explicitly state that the system does not record that field. Do NOT invent any data!\n\n"
                            if is_en
                            else "【系統強制真實數據綁定】以下為後端自動查詢之最新系統真實 JSON 數據。請嚴格且唯一根據下方 JSON 內實際存在的欄位回答；"
                            "若使用者詢問的細項（例如：前製程明細、歷史站別、未列出的欄位）不在下方 JSON 中，請直接回答「系統目前無此欄位的紀錄」，嚴禁自行推論或編造！\n\n"
                        ) + '\n\n'.join(auto_blocks)
                        messages.append({'role': 'user', 'content': grounding_instruction})
                        retry_payload = {
                            'model': model_name,
                            'messages': messages,
                            'temperature': 0.0,
                            'max_tokens': 2048,
                            'chat_template_kwargs': {'enable_thinking': False},
                        }
                        retry_resp = requests.post(url, json=retry_payload, timeout=60)
                        retry_resp.raise_for_status()
                        content = (((retry_resp.json().get('choices') or [{}])[0]).get('message') or {}).get('content', '').strip()
                        content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
                        short_model = model_name.split('/')[-1]
                        return self._finalize_answer(content, evidence, user_message, url, model_name, lang, is_en, messages), recorded_tool_calls, f'vLLM ({short_model})'

                content = (msg.get('content') or '').strip()
                # 防呆：萬一模型仍帶有 <think>...</think> 標籤則剝除
                content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
                short_model = model_name.split('/')[-1]
                return self._finalize_answer(content, evidence, user_message, url, model_name, lang, is_en, messages), recorded_tool_calls, f'vLLM ({short_model})'

            messages.append(msg)
            for tc in tool_calls:
                fn_obj = tc.get('function') or {}
                fn_name = fn_obj.get('name', '')
                raw_args = fn_obj.get('arguments') or '{}'
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    parsed_args = {}

                # 預查釘死覆寫：本題已預查單一工單時，get_order_specs 一律鎖定該單號（不浪費一輪重試）
                parsed_args, was_pinned = _apply_pre_query_pinning(fn_name, parsed_args, pre_query_oid)
                if was_pinned:
                    app_logger.warning(f'預查釘死覆寫: get_order_specs 已鎖定工單 {pre_query_oid} (user: {user_message[:80]})')

                # 防工單混淆守衛：問題中明確的工單號必須與 tool call 相符，防止誤抄上一輪工單號
                guard_error = _order_confusion_guard_error(user_message, fn_name, parsed_args)
                if guard_error:
                    app_logger.warning(f'防混淆守衛攔截: {fn_name} 被呼叫了錯誤工單號: {parsed_args} (user: {user_message[:80]})')
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': tc.get('id', f'call_{len(recorded_tool_calls)}'),
                        'name': fn_name,
                        'content': json.dumps({'error': guard_error}, ensure_ascii=False),
                    })
                    continue

                # 守衛通過才記錄（被攔截的呼叫未實際執行，不顯示假工具 badge）
                recorded_tool_calls.append({'name': fn_name, 'args': parsed_args})

                handler = TOOL_DISPATCH.get(fn_name)
                if handler:
                    try:
                        tool_result = handler(parsed_args)
                    except Exception as e:
                        app_logger.error(f'執行唯讀工具 {fn_name} 異常: {e}', exc_info=True)
                        tool_result = {'error': str(e)}
                else:
                    tool_result = {'error': f'未知的工具: {fn_name}'}
                evidence.append({'name': fn_name, 'args': parsed_args, 'result': tool_result})

                messages.append({
                    'role': 'tool',
                    'tool_call_id': tc.get('id', f'call_{len(recorded_tool_calls)}'),
                    'name': fn_name,
                    'content': json.dumps(tool_result, ensure_ascii=False),
                })

        # 若達到 5 輪上限，做最後一次不帶 tools 的總結呼叫
        payload = {
            'model': model_name,
            'messages': messages,
            'temperature': 0.0,
            'max_tokens': 2048,
            'chat_template_kwargs': {'enable_thinking': False},
        }
        resp = requests.post(url, json=payload, timeout=60)
        resp.raise_for_status()
        content = ((resp.json().get('choices') or [{}])[0].get('message') or {}).get('content', '').strip()
        content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
        short_model = model_name.split('/')[-1]
        return self._finalize_answer(content, evidence, user_message, url, model_name, lang, is_en, messages), recorded_tool_calls, f'vLLM ({short_model})'

    def _run_cli_fallback(
        self, user_message: str, history_messages: list, cfg: dict, model_override: str = None, lang: str = 'zh'
    ) -> tuple[str, list, str]:
        """
        執行本機 agy CLI 免金鑰模式（stateless 重注入 + 全域單實例鎖 + 空工作目錄）
        不加 --dangerously-skip-permissions，確保安全
        """
        agy_bin = _resolve_agy_bin()
        cli_model = model_override or cfg.get('cli_model') or DEFAULT_CLI_MODEL
        full_prompt, auto_tools = _build_cli_stateless_prompt(user_message, history_messages, lang=lang)

        args = [
            agy_bin,
            '-p', full_prompt,
            '--output-format', 'json',
            '--disable-slash-commands',
            '--effort', 'low',
            '--model', cli_model,
        ]

        acquired = _agy_lock.acquire(timeout=120)
        if not acquired:
            raise TimeoutError('目前 AI CLI 正在處理其他請求中，請稍候再試（或於 ⚙️ 切換至本地 Qwen 引擎）。')
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                cwd=str(AI_EMPTY_WORKDIR),
                timeout=120,
            )
        finally:
            _agy_lock.release()

        out = (proc.stdout or '').strip()
        if not out:
            raise RuntimeError(f'agy CLI 無輸出 (exit={proc.returncode}, stderr={(proc.stderr or "")[:200]})')

        json_start = out.find('{')
        if json_start >= 0:
            try:
                data = json.loads(out[json_start:])
                if data.get('status') and data.get('status') != 'SUCCESS':
                    raise RuntimeError(f"agy CLI 回傳狀態 {data.get('status')}: {str(data.get('response', ''))[:200]}")
                reply_text = (data.get('response') or '').strip()
                if reply_text:
                    return reply_text, auto_tools, f'agy CLI ({cli_model})'
            except json.JSONDecodeError:
                pass

        return out, auto_tools, f'agy CLI ({cli_model})'

    def _run_sdk_agent(
        self, user_message: str, history_messages: list, cfg: dict, model_override: str = None, lang: str = 'zh'
    ) -> tuple[str, list, str]:
        """
        使用 Google GenAI SDK（需設定 gemini_api_key），若無金鑰自動退回 vllm_local / cli
        """
        api_key = (cfg.get('gemini_api_key') or '').strip()
        if not api_key:
            raise ValueError('尚未設定 Gemini API Key，請改用 vllm_local 或 cli 引擎。')

        from google import genai
        from google.genai import types

        sdk_model = model_override or cfg.get('sdk_model') or DEFAULT_SDK_MODEL
        client = genai.Client(api_key=api_key)

        recorded_tool_calls = []

        def _sdk_guard(fn_name: str, args: dict):
            """防工單混淆守衛（與 vLLM 主路徑共用）：問題含工單號時 tool call 必須相符。

            此前 failover 到 SDK 引擎時沒有任何守衛（2026-11 多 agent 審查發現的缺口）。
            """
            err = _order_confusion_guard_error(user_message, fn_name, args)
            if err:
                app_logger.warning(f'防混淆守衛攔截 (SDK): {fn_name} 被呼叫了錯誤工單號: {args} (user: {str(user_message)[:80]})')
                return {'error': err}
            return None

        def get_shortage_summary(dashboard_type: str = 'main', buyer: str = '') -> dict:
            """取得採購缺料與延遲總覽"""
            _g = _sdk_guard('get_shortage_summary', {'dashboard_type': dashboard_type, 'buyer': buyer})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'get_shortage_summary', 'args': {'dashboard_type': dashboard_type, 'buyer': buyer}})
            return tool_get_shortage_summary(dashboard_type=dashboard_type, buyer=buyer or None)

        def get_material_detail(material_id: str) -> dict:
            """查詢單一物料品號完整明細"""
            _g = _sdk_guard('get_material_detail', {'material_id': material_id})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'get_material_detail', 'args': {'material_id': material_id}})
            return tool_get_material_detail(material_id=material_id)

        def get_two_week_list(buyer: str = '') -> dict:
            """查詢未來兩週內預計到貨與交貨延期清單"""
            _g = _sdk_guard('get_two_week_list', {'buyer': buyer})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'get_two_week_list', 'args': {'buyer': buyer}})
            return tool_get_two_week_list(buyer=buyer or None)

        def search_procurement(keyword: str) -> dict:
            """依關鍵字搜尋物料或工單"""
            _g = _sdk_guard('search_procurement', {'keyword': keyword})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'search_procurement', 'args': {'keyword': keyword}})
            return tool_search_procurement(keyword=keyword)

        def get_order_specs(order_id: str) -> dict:
            """依9碼工單號查詢工單規格與缺料"""
            _g = _sdk_guard('get_order_specs', {'order_id': order_id})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'get_order_specs', 'args': {'order_id': order_id}})
            return tool_get_order_specs(order_id=order_id)

        def search_orders_by_spec(spec_keyword: str, value_keyword: str = '', exclude: bool = False) -> dict:
            """依規格特性正反向篩選工單"""
            _g = _sdk_guard('search_orders_by_spec', {'spec_keyword': spec_keyword, 'value_keyword': value_keyword, 'exclude': exclude})
            if _g:
                return _g
            recorded_tool_calls.append({
                'name': 'search_orders_by_spec',
                'args': {'spec_keyword': spec_keyword, 'value_keyword': value_keyword, 'exclude': exclude},
            })
            return tool_search_orders_by_spec(spec_keyword=spec_keyword, value_keyword=value_keyword or None, exclude=exclude)

        def query_mes_orders(plant: str = 'all', keyword: str = '', status_filter: str = 'all') -> dict:
            """查詢 MES 生產管理看板（一廠/三廠工單製程、Delay進度、異況、缺料與機台位置）"""
            _g = _sdk_guard('query_mes_orders', {'plant': plant, 'keyword': keyword, 'status_filter': status_filter})
            if _g:
                return _g
            recorded_tool_calls.append({
                'name': 'query_mes_orders',
                'args': {'plant': plant, 'keyword': keyword, 'status_filter': status_filter},
            })
            return tool_query_mes_orders(plant=plant or 'all', keyword=keyword or None, status_filter=status_filter or 'all')

        contents = []
        # 歷史去污：本句含工單號時折疊過去長回覆，防止模型抄襲上一輪數據
        for hm in _sanitize_history_for_llm(user_message, history_messages)[-10:]:
            role = 'user' if hm['role'] == 'user' else 'model'
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=hm['content'])]))
        contents.append(types.Content(role='user', parts=[types.Part.from_text(text=user_message)]))

        response = client.models.generate_content(
            model=sdk_model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=get_system_prompt(lang),
                temperature=0.0,
                tools=[
                    get_shortage_summary,
                    get_material_detail,
                    get_two_week_list,
                    search_procurement,
                    get_order_specs,
                    search_orders_by_spec,
                    query_mes_orders,
                ],
            ),
        )
        return (response.text or '').strip(), recorded_tool_calls, f'Gemini SDK ({sdk_model})'

    # ---- 非同步背景 Job 與輪詢 (藍本模式 2) ----
    def _cleanup_old_jobs(self):
        cutoff = time.time() - 3600
        with self._jobs_lock:
            expired = [jid for jid, j in self._jobs.items() if j.get('created_ts', 0) < cutoff]
            for jid in expired:
                self._jobs.pop(jid, None)

    def start_async_chat(
        self,
        app,
        visitor_id: str,
        user_message: str,
        session_id: str = None,
        engine_override: str = None,
        model_override: str = None,
        lang: str = 'zh',
        ip_address: str = None,
    ) -> dict:
        self._cleanup_old_jobs()
        is_en = str(lang or '').lower().startswith('en')
        default_title = 'New Chat' if is_en else '新對話'

        # 確保或建立對話串
        s = None
        if session_id:
            s = AiSession.query.filter_by(id=session_id, visitor_id=visitor_id).first()
        if not s:
            s = AiSession(
                id=str(uuid.uuid4()),
                visitor_id=visitor_id,
                ip_address=ip_address,
                title=self._derive_session_title(user_message) or default_title,
                created_at=get_taiwan_time(),
                updated_at=get_taiwan_time(),
            )
            db.session.add(s)
            db.session.commit()
        else:
            changed = False
            if s.title in ('新對話', 'New Chat', '', None) and len(s.messages) == 0:
                s.title = self._derive_session_title(user_message)
                changed = True
            if ip_address and not s.ip_address:
                s.ip_address = ip_address
                changed = True
            if changed:
                db.session.commit()

        # 讀取歷史訊息（不含本輪）
        history_messages = [{'role': m.role, 'content': m.content} for m in s.messages[-12:]]

        # 寫入使用者訊息
        user_msg_row = AiMessage(
            session_id=s.id,
            ip_address=ip_address or s.ip_address,
            role='user',
            content=user_message,
            created_at=get_taiwan_time(),
        )
        s.updated_at = get_taiwan_time()
        db.session.add(user_msg_row)
        db.session.commit()

        job_id = str(uuid.uuid4())
        target_session_id = s.id
        session_title = s.title

        with self._jobs_lock:
            self._jobs[job_id] = {
                'job_id': job_id,
                'session_id': target_session_id,
                'visitor_id': visitor_id,
                'status': 'running',
                'created_ts': time.time(),
                'reply': None,
                'tool_calls': [],
                'engine_label': '',
                'session_title': session_title,
                'error': None,
            }

        def _worker():
            with app.app_context():
                try:
                    cfg = self._get_db_config_map()
                    chosen_engine = (engine_override or cfg.get('ai_engine_mode') or DEFAULT_ENGINE_MODE).strip()

                    reply_text = ''
                    tool_calls = []
                    engine_label = ''

                    if chosen_engine == 'vllm_local':
                        try:
                            reply_text, tool_calls, engine_label = self._run_vllm_local_agent(
                                user_message, history_messages, cfg, model_override=model_override, lang=lang
                            )
                        except Exception as vllm_err:
                            app_logger.warning(f'vllm_local 呼叫失敗 ({vllm_err})，自動備援切換至 agy CLI')
                            reply_text, tool_calls, engine_label = self._run_cli_fallback(
                                user_message, history_messages, cfg, lang=lang
                            )
                            engine_label += ' [vLLM備援]'
                    elif chosen_engine == 'sdk':
                        try:
                            reply_text, tool_calls, engine_label = self._run_sdk_agent(
                                user_message, history_messages, cfg, model_override=model_override, lang=lang
                            )
                        except Exception as sdk_err:
                            app_logger.warning(f'SDK 呼叫失敗 ({sdk_err})，自動備援切換至 vllm_local')
                            reply_text, tool_calls, engine_label = self._run_vllm_local_agent(
                                user_message, history_messages, cfg, lang=lang
                            )
                            engine_label += ' [SDK備援]'
                    else:
                        reply_text, tool_calls, engine_label = self._run_cli_fallback(
                            user_message, history_messages, cfg, model_override=model_override, lang=lang
                        )

                    # 儲存 AI 回覆至資料庫
                    sess_obj = AiSession.query.filter_by(id=target_session_id).first()
                    if sess_obj:
                        sess_obj.updated_at = get_taiwan_time()
                    ai_msg_row = AiMessage(
                        session_id=target_session_id,
                        role='assistant',
                        content=reply_text,
                        tool_calls=json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
                        engine_label=engine_label,
                        created_at=get_taiwan_time(),
                    )
                    db.session.add(ai_msg_row)
                    db.session.commit()

                    with self._jobs_lock:
                        if job_id in self._jobs:
                            self._jobs[job_id].update({
                                'status': 'completed',
                                'reply': reply_text,
                                'tool_calls': tool_calls,
                                'engine_label': engine_label,
                            })
                except Exception as e:
                    app_logger.error(f'AI 背景任務 {job_id} 失敗: {e}', exc_info=True)
                    db.session.rollback()
                    err_msg = (
                        f'Sorry, an error occurred while processing your request: {e}'
                        if is_en
                        else f'抱歉，處理您的問題時發生異常：{e}'
                    )
                    try:
                        ai_err_row = AiMessage(
                            session_id=target_session_id,
                            role='assistant',
                            content=err_msg,
                            engine_label='error',
                            created_at=get_taiwan_time(),
                        )
                        db.session.add(ai_err_row)
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                    with self._jobs_lock:
                        if job_id in self._jobs:
                            self._jobs[job_id].update({
                                'status': 'failed',
                                'error': str(e),
                                'reply': err_msg,
                            })

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        return {
            'job_id': job_id,
            'session_id': target_session_id,
            'session_title': session_title,
            'status': 'running',
        }

    def get_job_status(self, visitor_id: str, job_id: str) -> dict | None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job or job.get('visitor_id') != visitor_id:
                return None
            return dict(job)

    def get_usage_analytics(self, date_from: str = None, date_to: str = None) -> dict:
        """
        後台管理專用：統計各 IP 調用 AI 助手紀錄與近期問答明細
        支援以 visitor_id 對照 analytics.db 自動回補早期未填 ip_address 的對話紀錄
        """
        import sqlite3

        # 1. 從 analytics.db 建立 visitor_id -> ip 對照表（回補歷史對話 IP）
        vid_to_ip = {}
        try:
            if hasattr(Config, 'ANALYTICS_DB') and os.path.exists(Config.ANALYTICS_DB):
                aconn = sqlite3.connect(Config.ANALYTICS_DB)
                cur = aconn.cursor()
                cur.execute(
                    "SELECT visitor_id, ip FROM page_view_events WHERE visitor_id IS NOT NULL AND ip IS NOT NULL GROUP BY visitor_id HAVING MAX(id)"
                )
                for r_vid, r_ip in cur.fetchall():
                    if r_vid and r_ip:
                        vid_to_ip[str(r_vid)] = str(r_ip)
                aconn.close()
        except Exception as e:
            app_logger.debug(f'從 analytics.db 對照 visitor_id IP 略過: {e}')

        # 2. 解析日期區間
        dt_start = None
        dt_end = None
        if date_from:
            try:
                dt_start = datetime.strptime(date_from.strip()[:10], '%Y-%m-%d')
            except ValueError:
                pass
        if date_to:
            try:
                dt_end = datetime.strptime(date_to.strip()[:10], '%Y-%m-%d') + timedelta(days=1)
            except ValueError:
                pass

        # 3. 讀取所有對話串與訊息
        sessions_all = AiSession.query.all()
        sess_map = {}
        db_backfilled = False
        for s in sessions_all:
            resolved_ip = s.ip_address or vid_to_ip.get(s.visitor_id)
            if not s.ip_address and resolved_ip:
                s.ip_address = resolved_ip
                db_backfilled = True
            sess_map[s.id] = {
                'visitor_id': s.visitor_id,
                'ip': resolved_ip or f'未知 ({(s.visitor_id or "")[:8]})',
                'title': s.title,
            }
        if db_backfilled:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

        q = AiMessage.query.order_by(AiMessage.id.asc())
        if dt_start:
            q = q.filter(AiMessage.created_at >= dt_start)
        if dt_end:
            q = q.filter(AiMessage.created_at < dt_end)
        msgs = q.all()

        # 將同 session 內的 user 訊息與緊隨其後的 assistant 回覆配對
        ip_buckets = {}
        paired_records = []
        total_tool_calls = 0

        for idx, m in enumerate(msgs):
            s_info = sess_map.get(m.session_id, {})
            ip_val = m.ip_address or s_info.get('ip') or '未知'

            if m.role == 'user':
                # 尋找同一 session 下一個 assistant 訊息作為配對回覆
                reply_msg = None
                for nxt in msgs[idx + 1 : idx + 4]:
                    if nxt.session_id == m.session_id and nxt.role == 'assistant':
                        reply_msg = nxt
                        break

                tc_list = []
                eng_label = ''
                reply_text = ''
                if reply_msg:
                    eng_label = reply_msg.engine_label or ''
                    reply_text = reply_msg.content or ''
                    if reply_msg.tool_calls:
                        try:
                            tc_list = json.loads(reply_msg.tool_calls) or []
                        except Exception:
                            tc_list = []

                total_tool_calls += len(tc_list)
                ts_str = m.created_at.strftime('%Y-%m-%d %H:%M:%S') if m.created_at else ''

                b = ip_buckets.setdefault(
                    ip_val,
                    {
                        'ip': ip_val,
                        'question_count': 0,
                        'sessions': set(),
                        'engines': {},
                        'tool_call_count': 0,
                        'last_used_at': '',
                        'last_question': '',
                    },
                )
                b['question_count'] += 1
                b['sessions'].add(m.session_id)
                b['tool_call_count'] += len(tc_list)
                if eng_label:
                    short_eng = eng_label.split(' ')[0]
                    b['engines'][short_eng] = b['engines'].get(short_eng, 0) + 1
                if ts_str >= b['last_used_at']:
                    b['last_used_at'] = ts_str
                    b['last_question'] = m.content[:80]

                paired_records.append({
                    'id': m.id,
                    'created_at': ts_str,
                    'ip': ip_val,
                    'visitor_id': (s_info.get('visitor_id') or '')[:12],
                    'session_id': m.session_id,
                    'question': m.content,
                    'reply_preview': (reply_text[:200] + ('…' if len(reply_text) > 200 else '')) if reply_text else '（處理中或無回覆）',
                    'tool_calls': [t.get('name', '') for t in tc_list if isinstance(t, dict)],
                    'engine_label': eng_label or '-',
                })

        ip_stats = []
        for ip_val, b in ip_buckets.items():
            top_engines = ', '.join(
                f"{k}({v})" for k, v in sorted(b['engines'].items(), key=lambda x: -x[1])
            ) or '-'
            ip_stats.append({
                'ip': ip_val,
                'question_count': b['question_count'],
                'session_count': len(b['sessions']),
                'tool_call_count': b['tool_call_count'],
                'engines': top_engines,
                'last_used_at': b['last_used_at'],
                'last_question': b['last_question'],
            })

        ip_stats.sort(key=lambda x: (-x['question_count'], x['last_used_at']), reverse=False)
        paired_records.reverse()  # 最新排最前

        all_unique_sessions = {r['session_id'] for r in paired_records}
        return {
            'kpi': {
                'total_questions': len(paired_records),
                'unique_ips': len(ip_stats),
                'total_sessions': len(all_unique_sessions),
                'total_tool_calls': total_tool_calls,
            },
            'ip_stats': ip_stats,
            'recent_logs': paired_records[:50],
        }


ai_controller = AiController()

# ---------------------------------------------------------------------------
# Blueprint 路由定義
# ---------------------------------------------------------------------------
ai_bp = Blueprint('ai', __name__)


@ai_bp.route('/ai')
def ai_page():
    """獨立頁已依需求隱藏，直接導向首頁（統一使用右下角浮動視窗）"""
    return redirect(url_for('page.root'))


@ai_bp.route('/api/ai/sessions', methods=['GET'])
def api_list_sessions():
    vid = get_visitor_id()
    return jsonify({'success': True, 'sessions': ai_controller.list_sessions(vid)})


@ai_bp.route('/api/ai/sessions', methods=['POST'])
def api_create_session():
    vid = get_visitor_id()
    client_ip = get_client_ip()
    body = request.get_json(silent=True) or {}
    created = ai_controller.create_session(vid, title=body.get('title') or '新對話', ip_address=client_ip)
    return jsonify({'success': True, 'session': created})


@ai_bp.route('/api/ai/sessions/<session_id>', methods=['GET'])
def api_get_session(session_id):
    vid = get_visitor_id()
    data = ai_controller.get_session(vid, session_id)
    if not data:
        return jsonify({'success': False, 'error': '找不到該對話串'}), 404
    return jsonify({'success': True, 'session': data})


@ai_bp.route('/api/ai/sessions/<session_id>', methods=['DELETE'])
def api_delete_session(session_id):
    vid = get_visitor_id()
    ok = ai_controller.delete_session(vid, session_id)
    if not ok:
        return jsonify({'success': False, 'error': '找不到該對話串'}), 404
    return jsonify({'success': True})


@ai_bp.route('/api/ai/chat', methods=['POST'])
def api_start_chat():
    vid = get_visitor_id()
    client_ip = get_client_ip()
    body = request.get_json(silent=True) or {}
    message = (body.get('message') or '').strip()
    if not message:
        return jsonify({'success': False, 'error': '提問內容不能為空 / Message cannot be empty'}), 400

    app_obj = current_app._get_current_object()
    result = ai_controller.start_async_chat(
        app=app_obj,
        visitor_id=vid,
        user_message=message,
        session_id=body.get('session_id'),
        engine_override=body.get('engine_mode'),
        model_override=body.get('model'),
        lang=body.get('lang') or 'zh',
        ip_address=client_ip,
    )
    return jsonify({'success': True, **result})


@ai_bp.route('/api/ai/job/<job_id>', methods=['GET'])
def api_job_status(job_id):
    vid = get_visitor_id()
    job = ai_controller.get_job_status(vid, job_id)
    if not job:
        return jsonify({'success': False, 'error': '找不到該工作或已過期'}), 404
    return jsonify({'success': True, **job})


@ai_bp.route('/api/ai/config', methods=['GET'])
def api_get_config():
    status = ai_controller.get_config_status()
    status['is_admin'] = bool(session.get('logged_in', False))
    return jsonify({'success': True, 'config': status})


@ai_bp.route('/api/ai/config', methods=['POST'])
@login_required
def api_update_config():
    """僅管理員可修改 DB 全域預設引擎與 API Key"""
    body = request.get_json(silent=True) or {}
    updated = ai_controller.update_config(body)
    return jsonify({'success': True, 'config': updated})


@ai_bp.route('/api/admin/ai-usage', methods=['GET'])
@login_required
def api_admin_ai_usage():
    """後台管理：取得各 IP 調用 AI 助手統計與近期問答紀錄"""
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    data = ai_controller.get_usage_analytics(date_from=date_from, date_to=date_to)
    return jsonify({'success': True, **data})

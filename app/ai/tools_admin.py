# -*- coding: utf-8 -*-
"""Admin-only AI tools."""

from app.ai.config import *  # noqa: F401,F403
from app.analytics import store as analytics_store
from app.models.database import ComponentRequirement, PartDrawingMapping, User


def _paginate(query, page: int, per_page: int, max_per_page: int = 200) -> tuple:
    try:
        page = int(page)
        per_page = int(per_page)
    except (TypeError, ValueError):
        return None, 'page 與 per_page 必須是整數', page, per_page
    if page < 1 or per_page < 1 or per_page > max_per_page:
        return None, f'page 必須 >= 1；per_page 必須介於 1 到 {max_per_page}', page, per_page
    return query.paginate(page=page, per_page=per_page, error_out=False), None, page, per_page


def tool_get_component_requirements(
    search: str = '',
    page: int = 1,
    per_page: int = 50,
) -> dict:
    """查詢成品組件需求維護資料。"""
    query = ComponentRequirement.query
    search = (search or '').strip()
    if search:
        query = query.filter(
            db.or_(
                ComponentRequirement.material_id.like(f'%{search}%'),
                ComponentRequirement.base_material_id.like(f'%{search}%'),
                ComponentRequirement.description.like(f'%{search}%'),
                ComponentRequirement.note.like(f'%{search}%'),
            )
        )
    pagination, error, page, per_page = _paginate(
        query.order_by(ComponentRequirement.updated_at.desc()),
        page,
        per_page,
    )
    if error:
        return {'error': error}

    items = [{
        '物料編號': item.material_id,
        '基礎物料ID': item.base_material_id or '',
        '說明': item.description or '',
        '備註': item.note or '',
        '最後更新': item.updated_at.strftime('%Y-%m-%d %H:%M:%S') if item.updated_at else '',
    } for item in pagination.items]
    return {
        '總筆數': pagination.total,
        '目前頁': page,
        '每頁筆數': per_page,
        '總頁數': pagination.pages,
        '回傳筆數': len(items),
        '成品組件需求': items,
        'truncated': len(items) < pagination.total,
        'complete': len(items) >= pagination.total,
    }


def tool_get_part_drawing_mappings(
    search: str = '',
    page: int = 1,
    per_page: int = 50,
) -> dict:
    """查詢品號圖號對照資料。"""
    query = PartDrawingMapping.query
    search = (search or '').strip()
    if search:
        query = query.filter(
            db.or_(
                PartDrawingMapping.part_number.like(f'%{search}%'),
                PartDrawingMapping.drawing_number.like(f'%{search}%'),
            )
        )
    pagination, error, page, per_page = _paginate(
        query.order_by(PartDrawingMapping.part_number),
        page,
        per_page,
    )
    if error:
        return {'error': error}

    items = [{
        '品號': item.part_number,
        '圖號': item.drawing_number,
        '最後更新': item.updated_at.strftime('%Y-%m-%d %H:%M:%S') if item.updated_at else '',
    } for item in pagination.items]
    return {
        '總筆數': pagination.total,
        '目前頁': page,
        '每頁筆數': per_page,
        '總頁數': pagination.pages,
        '回傳筆數': len(items),
        '品號圖號對照': items,
        'truncated': len(items) < pagination.total,
        'complete': len(items) >= pagination.total,
    }


def tool_get_users(
    search: str = '',
    role: str = '',
    status: str = 'all',
    page: int = 1,
    per_page: int = 50,
) -> dict:
    """查詢使用者管理資料；不回傳密碼雜湊。"""
    query = User.query
    search = (search or '').strip()
    role = (role or '').strip()
    status = (status or 'all').strip().lower()

    if status not in ('all', 'active', 'inactive'):
        return {'error': 'status 必須為 all、active 或 inactive'}
    if search:
        pattern = f'%{search}%'
        query = query.filter(
            db.or_(
                User.id.ilike(pattern),
                User.username.ilike(pattern),
                User.full_name.ilike(pattern),
                User.email.ilike(pattern),
                User.department.ilike(pattern),
            )
        )
    if role:
        query = query.filter(User.role == role)
    if status == 'active':
        query = query.filter(User.is_active == True)
    elif status == 'inactive':
        query = query.filter(User.is_active == False)

    pagination, error, page, per_page = _paginate(
        query.order_by(User.created_at.desc()),
        page,
        per_page,
    )
    if error:
        return {'error': error}

    items = [{
        '員工編號': item.id,
        '帳號': item.username,
        '姓名': item.full_name or '',
        '部門': item.department or '',
        '角色': item.role,
        '狀態': '啟用' if item.is_active else '停用',
        '建立時間': item.created_at.strftime('%Y-%m-%d %H:%M') if item.created_at else '',
        '更新時間': item.updated_at.strftime('%Y-%m-%d %H:%M') if item.updated_at else '',
    } for item in pagination.items]
    return {
        '總筆數': pagination.total,
        '目前頁': page,
        '每頁筆數': per_page,
        '總頁數': pagination.pages,
        '回傳筆數': len(items),
        '使用者清單': items,
        'truncated': len(items) < pagination.total,
        'complete': len(items) >= pagination.total,
    }


def tool_get_admin_analytics(
    section: str = 'dashboard',
    date_from: str = '',
    date_to: str = '',
    limit: int = 50,
) -> dict:
    """查詢管理員流量分析；敏感識別欄位會被移除。"""
    section = (section or 'dashboard').strip().lower()
    if section not in ('dashboard', 'trend', 'pages', 'heatmap', 'users', 'recent'):
        return {'error': 'section 必須為 dashboard、trend、pages、heatmap、users 或 recent'}

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return {'error': 'limit 必須是整數'}

    date_from = (date_from or '').strip() or None
    date_to = (date_to or '').strip() or None
    if section == 'dashboard':
        data = analytics_store.get_kpis(date_from, date_to)
    elif section == 'trend':
        data = analytics_store.get_daily_trend(date_from, date_to)
    elif section == 'pages':
        data = analytics_store.get_top_pages(date_from, date_to, limit)
    elif section == 'heatmap':
        data = analytics_store.get_heatmap(date_from, date_to)
    elif section == 'users':
        data = analytics_store.get_top_visitors(date_from, date_to, limit)
        data = [
            {k: v for k, v in item.items() if k != 'visitor_id'}
            for item in data
        ]
    else:
        data = analytics_store.get_recent(limit)
        data = [
            {k: v for k, v in item.items() if k not in ('ip', 'visitor_id', 'user_agent')}
            for item in data
        ]

    return {
        '分析區段': section,
        '日期起日': date_from or '',
        '日期迄日': date_to or '',
        '資料': data,
        'truncated': False,
        'complete': True,
    }

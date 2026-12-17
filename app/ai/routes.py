# -*- coding: utf-8 -*-
"""AI 助手路由模組（2026-11-13 自 ai_controller.py 單體拆出）

ai_bp Blueprint＋10 支路由＋控制器實體。
"""
from app.ai.config import *  # noqa: F401,F403
from app.ai.service import AiController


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
        is_admin=session.get('role') == 'admin',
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
    status['is_admin'] = session.get('role') == 'admin'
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

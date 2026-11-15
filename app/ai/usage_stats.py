# -*- coding: utf-8 -*-
"""AI 助手用量統計模組（2026-11-13 自 ai_controller.py 單體拆出）

後台管理專用：各 IP 調用紀錄與近期問答明細（含 analytics.db IP 回補）。
"""
from app.ai.config import *  # noqa: F401,F403

def get_usage_analytics(date_from: str = None, date_to: str = None) -> dict:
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



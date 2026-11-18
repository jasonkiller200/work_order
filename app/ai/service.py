# -*- coding: utf-8 -*-
"""AI 助手服務核心模組（2026-11-13 自 ai_controller.py 單體拆出）

AiController：三引擎調度（vllm_local/cli/sdk）、session/ job 管理、
自動 grounding 與答復後處理。
"""
from app.ai.config import *  # noqa: F401,F403
from app.ai.config import _resolve_agy_bin
from app.ai.tools_procurement import (
    tool_get_shortage_summary, tool_get_material_detail, tool_get_two_week_list, tool_get_inspection_list,
    tool_search_procurement, _aggregate_shortage_by_material,
)
from app.ai.tools_order_mes import (
    tool_get_order_specs, tool_search_orders_by_spec, tool_query_mes_orders,
)
from app.ai.cards import _deterministic_cards_text
from app.ai.guards import (
    _verify_answer_entities, _order_confusion_guard_error, _sanitize_history_for_llm,
    _pre_query_order, _apply_pre_query_pinning,
)
from app.ai.prompts import OPENAI_TOOLS_SCHEMA, get_system_prompt, _build_cli_stateless_prompt
from app.ai.usage_stats import get_usage_analytics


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
    'get_inspection_list': lambda args: tool_get_inspection_list(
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

        def get_inspection_list(buyer: str = '') -> dict:
            """查詢品檢中（品質檢驗中庫存 > 0）的物料清單，依缺料緊急度排序。buyer 選填（採購人員姓名關鍵字）。"""
            _g = _sdk_guard('get_inspection_list', {'buyer': buyer})
            if _g:
                return _g
            recorded_tool_calls.append({'name': 'get_inspection_list', 'args': {'buyer': buyer}})
            return tool_get_inspection_list(buyer=buyer or None)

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
                    get_inspection_list,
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
        """後台管理專用：統計各 IP 調用 AI 助手紀錄與近期問答明細（實作在 app/ai/usage_stats.py）"""
        return get_usage_analytics(date_from, date_to)

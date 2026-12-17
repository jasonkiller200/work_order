# -*- coding: utf-8 -*-
"""AI 助手防幻覺守衛模組（2026-11-13 自 ai_controller.py 單體拆出）

輸入端：防串單/預查釘死/歷史去污；輸出端：窄白名單實體驗證。
"""
from app.ai.config import *  # noqa: F401,F403
from app.ai.tools_order_mes import tool_get_order_specs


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
            blob_parts.append(json.dumps(ev.get('result'), ensure_ascii=False, default=str))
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



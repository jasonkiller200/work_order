# -*- coding: utf-8 -*-
"""AI 助手決定性數據卡模組（2026-11-13 自 ai_controller.py 單體拆出）

工單/MES 數據卡渲染與 markdown 表格 helper（零 LLM 直出）。
"""
from app.ai.config import *  # noqa: F401,F403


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



# -*- coding: utf-8 -*-
"""AI 助手 Prompt 模組（2026-11-13 自 ai_controller.py 單體拆出）

雙語同義詞字典、系統 Prompt（中/英）、OpenAI Tools schema、CLI stateless 快照 Prompt。
"""
from app.ai.config import *  # noqa: F401,F403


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



OPENAI_TOOLS_SCHEMA = [
    {
        'type': 'function',
        'function': {
            'name': 'get_component_requirements',
            'description': '管理員查詢成品組件需求維護資料，支援搜尋與分頁。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'search': {'type': 'string', 'description': '選填，物料、基礎物料、說明或備註關鍵字'},
                    'page': {'type': 'integer', 'minimum': 1},
                    'per_page': {'type': 'integer', 'minimum': 1, 'maximum': 200},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_part_drawing_mappings',
            'description': '管理員查詢品號圖號對照資料，支援搜尋與分頁。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'search': {'type': 'string', 'description': '選填，品號或圖號關鍵字'},
                    'page': {'type': 'integer', 'minimum': 1},
                    'per_page': {'type': 'integer', 'minimum': 1, 'maximum': 200},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_users',
            'description': '管理員查詢使用者管理資料；不回傳密碼雜湊。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'search': {'type': 'string'},
                    'role': {'type': 'string'},
                    'status': {'type': 'string', 'enum': ['all', 'active', 'inactive']},
                    'page': {'type': 'integer', 'minimum': 1},
                    'per_page': {'type': 'integer', 'minimum': 1, 'maximum': 200},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_admin_analytics',
            'description': '管理員查詢流量分析；敏感 IP、visitor_id、user_agent 欄位會被移除。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'section': {
                        'type': 'string',
                        'enum': ['dashboard', 'trend', 'pages', 'heatmap', 'users', 'recent'],
                    },
                    'date_from': {'type': 'string', 'description': 'YYYY-MM-DD'},
                    'date_to': {'type': 'string', 'description': 'YYYY-MM-DD'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
                },
            },
        },
    },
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
                'name': 'get_inspection_list',
                'description': '查詢採購儀表板中「品檢中」（品質檢驗中庫存 > 0）的物料清單，依缺料緊急度排序（逾期欠料 > 30日內缺料無交期 > 交貨延期）。當使用者詢問「品檢」「品檢中」「品質檢驗中」「哪些料在品檢」「品檢中哪個最急」時使用。',
                'parameters': {
                    'type': 'object',
                    'properties': {
                        'buyer': {
                            'type': 'string',
                            'description': '選填，依採購人員姓名關鍵字篩選（例如：buyer3）',
                        },
                    },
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
            'name': 'get_open_purchase_orders',
            'description': '查詢未結案採購單清單，支援採購人員、維護日期區間、採購單/物料關鍵字及分頁。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'buyer_id': {
                        'type': 'string',
                        'description': '選填，採購人員 ID（purchase_group）',
                    },
                    'date_start': {
                        'type': 'string',
                        'description': '選填，交期維護日期起日，格式 YYYY-MM-DD',
                    },
                    'date_end': {
                        'type': 'string',
                        'description': '選填，交期維護日期迄日，格式 YYYY-MM-DD',
                    },
                    'search': {
                        'type': 'string',
                        'description': '選填，採購單號或物料品號關鍵字',
                    },
                    'page': {
                        'type': 'integer',
                        'minimum': 1,
                        'description': '頁碼，預設 1',
                    },
                    'per_page': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 200,
                        'description': '每頁筆數，預設 100，最多 200',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_work_order_statistics',
            'description': '查詢半品／成品工單統計列表，支援搜尋、排序、廠別、分頁；可取得工單號、客戶、機型、廠別、需求日、出貨日與缺料筆數。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_type': {
                        'type': 'string',
                        'enum': ['semi', 'finished'],
                        'description': "工單類型：'semi'=2/6開頭半品，'finished'=1開頭成品",
                    },
                    'search': {
                        'type': 'string',
                        'description': '選填，工單號、客戶、品名、機型或對應成品關鍵字',
                    },
                    'sort_by': {
                        'type': 'string',
                        'description': '選填，排序欄位，例如需求日期、工單號碼、缺料筆數、生產開始、生產結束、成品出貨日',
                    },
                    'sort_order': {
                        'type': 'string',
                        'enum': ['asc', 'desc'],
                        'description': '排序方向',
                    },
                    'factory': {
                        'type': 'string',
                        'enum': ['', '一廠', '三廠'],
                        'description': '選填，只適用成品工單的廠別篩選',
                    },
                    'page': {
                        'type': 'integer',
                        'minimum': 1,
                        'description': '頁碼，預設 1',
                    },
                    'per_page': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 200,
                        'description': '每頁筆數，預設 50，最多 200',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_allocated_shortage',
            'description': '查詢領料系統已撥缺料清單，支援成品／半品分類、工單關鍵字、採購人員及分頁。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_type': {
                        'type': 'string',
                        'enum': ['all', 'semi', 'finished'],
                        'description': "缺料類型：'all'=全部、'semi'=2/6開頭半品、'finished'=1開頭成品",
                    },
                    'search': {
                        'type': 'string',
                        'description': '選填，物料、品名、採購人員或關聯工單關鍵字',
                    },
                    'buyer': {
                        'type': 'string',
                        'description': '選填，採購人員姓名關鍵字',
                    },
                    'page': {
                        'type': 'integer',
                        'minimum': 1,
                        'description': '頁碼，預設 1',
                    },
                    'per_page': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 200,
                        'description': '每頁筆數，預設 100，最多 200',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_finished_work_order_requirements',
            'description': '查詢成品工單的基本資訊與組件物料需求，包含客戶、機型、訂單號、出貨日、廠別、需求量、庫存、缺料、需求日、採購人員與預計交期。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_id': {
                        'type': 'string',
                        'description': '1開頭的9碼成品工單號碼',
                    },
                    'filter_components': {
                        'type': 'boolean',
                        'description': '是否依成品組件需求資料庫過濾，預設 true',
                    },
                },
                'required': ['order_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_work_order_shortage_details',
            'description': '查詢指定工單的物料缺料明細，包含物料、需求量、庫存、缺料、需求日、採購人員、交期與成品出貨日。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_id': {
                        'type': 'string',
                        'description': '9碼工單號碼',
                    },
                    'order_type': {
                        'type': 'string',
                        'enum': ['semi', 'finished'],
                        'description': "工單類型：'semi'=2/6開頭半品，'finished'=1開頭成品",
                    },
                    'filter_components': {
                        'type': 'boolean',
                        'description': '成品工單是否依成品組件需求資料庫過濾',
                    },
                },
                'required': ['order_id'],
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
   - 詢問未結案採購單、採購單號、採購人員、供應商、未結數量、更新交期、分批交期或維護時間 → 呼叫 `get_open_purchase_orders`。
   - 詢問領料系統已撥缺料、關聯工單、預計到貨日或採購人員 → 呼叫 `get_allocated_shortage`。
   - 詢問工單統計列表、成品／半品工單缺料筆數、廠別、客戶、出貨日或工單缺料明細 → 呼叫 `get_work_order_statistics` 或 `get_work_order_shortage_details`。
   - 詢問成品工單組件物料需求、可用庫存、組件缺料、需求日、採購人員或預計交期 → 呼叫 `get_finished_work_order_requirements`。
   - 詢問某張 9 碼工單（如 `100003884`）的規格、主軸、控制器、CTS、對應半品/成品工單，或該單狀態 → 呼叫 `get_order_specs`。
   - 詢問「哪些工單有/沒有某規格」（如「哪些單沒有 CTS」、「列出 7.5KW 主軸工單」）→ 呼叫 `search_orders_by_spec`（若問「沒有」請設 `exclude=true`）。
   - 詢問 **MES 生產管理看板**（如一廠/三廠工單、目前製程、標準製程、製程進度 Delay/On Time、異況、機台位置）→ 呼叫 `query_mes_orders`。
   - 詢問**品檢中／品質檢驗中**的物料（如「哪些料在品檢」「品檢中哪個最急」「品檢中庫存」）→ 呼叫 `get_inspection_list`。
   - 提醒：採購儀表板的物料有「品檢中（品質檢驗中）」庫存欄位，詢問品檢狀態時**先呼叫 `get_inspection_list` 查過再回答**，不要直接說「系統沒有品檢欄位」。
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
   - Open purchase orders, PO numbers, buyer, supplier, outstanding quantity, updated delivery date, delivery batches, or maintenance time → call `get_open_purchase_orders`.
   - Allocated shortage from the requisition system, related orders, estimated arrival date, or buyer → call `get_allocated_shortage`.
   - Work order statistics, semi/finished shortage counts, factory, customer, shipment date, or work order shortage details → call `get_work_order_statistics` or `get_work_order_shortage_details`.
   - Finished work order component requirements, available stock, component shortages, demand dates, buyers, or delivery dates → call `get_finished_work_order_requirements`.
   - Specific 9-digit work order (e.g., `100003884`) specs, corresponding semi-finished/finished work orders, or status → call `get_order_specs`.
   - Filtering work orders by spec (e.g., "Which orders don't have CTS?", "List all 7.5KW spindle orders") → call `search_orders_by_spec` (set `exclude=true` for negative queries).
   - **MES Production Management** (Plant 1 / Plant 3 work orders, standard process, current process, Delay/On Time progress, abnormal count, MES shortage, machine location) → call `query_mes_orders`.
   - Materials under quality inspection (e.g., "Which materials are under inspection (品檢中)?", "Which inspected item is most urgent?") → call `get_inspection_list`. Note: procurement materials have an "inspection in progress (品質檢驗中)" stock field — **call `get_inspection_list` before saying the system has no inspection data**.
"""

BASE_SYSTEM_PROMPT = BASE_SYSTEM_PROMPT_ZH



def get_system_prompt(lang: str = 'zh') -> str:
    return BASE_SYSTEM_PROMPT_EN if str(lang or '').lower().startswith('en') else BASE_SYSTEM_PROMPT_ZH



def _build_cli_stateless_prompt(user_message: str, history_messages: list, lang: str = 'zh') -> tuple[str, list]:
    """
    為無原生 Function Calling 的 agy CLI 模式組裝最新快照與自動觸發的工單/物料明細。
    回傳 (full_prompt, auto_tool_calls_list)
    """
    # lazy import 破環（prompts ↔ tools/guards 模組層互相引用會成循環）
    from app.ai.tools_procurement import tool_get_shortage_summary, tool_get_material_detail, tool_get_two_week_list, tool_get_inspection_list
    from app.ai.tools_order_mes import tool_get_order_specs, tool_query_mes_orders
    from app.ai.guards import _sanitize_history_for_llm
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

    # 4.5 若訊息詢問品檢 / 品質檢驗（物料維度）
    if any(k in user_message for k in ('品檢', '品質檢驗')) or 'inspection' in msg_lower:
        insp_res = tool_get_inspection_list()
        auto_tools.append({'name': 'get_inspection_list', 'args': {}})
        injected_blocks.append(f"【品檢中物料清單】\n```json\n{json.dumps(insp_res, ensure_ascii=False)}\n```")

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

# AI 助手功能規劃（order 專案前端）

> 狀態：**已完工、重啟 5002 正式上線並通過實測**（2026-11-13 更新：已完成 DB 表、`app/ai_controller.py`、7 支唯讀 tools 含 MES 看板串接、中/英雙語切換、8 方向縮放浮動窗、五層防幻覺與防串單守衛＋決定性系統核對數據卡、SQLite WAL 併發優化，以及 `/admin_dashboard` 各 IP 調用統計與近期問答紀錄）。
> 模式定案：**`vllm_local`（本地 Qwen3.8-27B，預設）＋`agy CLI` 免金鑰備援／進階切換＋`sdk` 備用**；**不做 RAG**（資料每 15 分鐘動態變動，全面採用 `cache_manager` 記憶體快取＋MES 60 秒快取＋結構化唯讀 Tools 即時查詢）。
> 下階段目標：**將單體 `app/ai_controller.py`（2,621 行，2026-11-13 現況）拆分模組化為 `app/ai/` 子套件（方案 B：9 個子模組）**（詳見 §11 評估與重構規劃）。

## 1. 背景與結論（全部實測驗證過，2026-11-05）

- 目標：order 專案（Flask port 5002）前端加 AI 助手互動應用（採購數據問答）。
- **`google-antigravity` Python SDK（0.1.23，已裝進 order venv）不能用 CLI 免金鑰**：
  - 實測 `Agent(config=LocalAgentConfig(...))` 不傳 api_key → `AntigravityValidationError: A Gemini API key is required`（Python 驗證層在 localharness 啟動前就擋）
  - 官方 issue #20（Support Google Account OAuth and reuse of CLI auth file）仍開放
  - SDK 的 localharness.exe 與 agy 共用 `~/.gemini/antigravity` 資料目錄＋keyring 登入（target `gemini:antigravity`），架構上「未來可以」，目前卡 SDK 驗證層
- **agy CLI 免金鑰可行（採用）**：
  - `agy -p "..." --output-format json` → 乾淨 JSON：`{conversation_id, status, response, duration_seconds, num_turns, usage}`，簡單問題 ~8 秒
  - `--conversation <ID>` 可續指定對話（實測 num_turns 遞增、`cache_read_tokens` 快取有效）
  - token 自動管理：跑一次 `agy -p` 會把 keyring token 刷新（Windows Credential Manager target `gemini:antigravity`）
- agy 路徑（本機）：`C:\Users\ralf\AppData\Local\agy\bin\agy.exe`（on PATH as `agy`）

## 2. 參考藍本：garage 專案 `ai_controller.py`

使用者另一專案（頂級黑手智慧車庫管理系統）的 `AI 汽機車維修助手 Controller`，已驗證的 7 個模式直接照搬：

1. **雙引擎架構**：SDK 模式（有 key，Function Calling）＋ CLI 免金鑰 fallback（無 key 自動備援），DB 設定 `ai_engine_mode`＝sdk/cli 可切換
2. **背景 job＋輪詢**：`start_async_chat()` → job_id → `get_job_status()`；解決手機區網瀏覽器長連線逾時/螢幕休眠導致 fetch 中斷
3. **SQLite 持久化**：`ai_sessions`／`ai_messages`（tool_calls JSON、engine_label、sdk_conversation_id、第一句自動產生標題 `_derive_session_title`）
4. **唯讀 Python tools**（Function Calling，SDK 模式）：garage 版 4 支（車隊清單/保養履歷/零件庫/歷史搜尋）→ order 版改成採購 4 支
5. **每回合重新注入最新快照**（CLI 模式 stateless＋帶最近 10 則歷史）：數據 15 分就變（17:30 快照、15 分 refresh），每次回答都是現數據
6. **全域 `subprocess.Popen.__init__` monkeypatch 加 `CREATE_NO_WINDOW`**：背景服務不彈黑窗
7. **`--effort low`＋預設 model `gemini-3.8-flash`**：聊天 UX 偏快

garage 專案的 CLI fallback 指令（參考）：
```
agy -p <system_prompt+歷史+提問> --output-format text --disable-slash-commands --effort low
cwd = 空工作目錄、timeout=120s、CREATE_NO_WINDOW
```

## 3. order 版設計

### 3.1 檔案
- `app/ai_controller.py`（照 garage 藍本改）
  - `AiController`：sessions CRUD、`chat()`、`start_async_chat()`、`get_job_status()`、`get_config_status()`／`update_config()`
  - `_run_vllm_local_agent()`：本地 Qwen3.8-27B 主路徑（OpenAI-compatible 原生 Function Calling，直連 `cache_manager` 唯讀 tools）
  - `_run_cli_fallback()`：agy CLI 免金鑰路徑（stateless 重注入）
  - `_run_sdk_agent_async()`：SDK 路徑（有 key 才啟用；workspaces＝空目錄、禁用全部檔案/執行工具、enable_subagents=False）
- routes（blueprint）：
  - `GET /api/ai/sessions`、`POST /api/ai/sessions`、`GET /api/ai/sessions/<id>`、`DELETE /api/ai/sessions/<id>`（免登入，綁 `pv_vid` cookie）
  - `POST /api/ai/chat`（回 job_id＋session_id，免登入）
  - `GET /api/ai/job/<job_id>`（免登入）
  - `GET /api/ai/config`（免登入讀取）、`POST /api/ai/config`（**掛 `@login_required`**，僅管理員可改 DB 全域預設引擎與 API key；一般使用者走前端 `localStorage` 自選）
  - `GET /api/admin/ai-usage`（**掛 `@login_required`**，後台管理專用：統計各 IP 調用次數、對話數、工具調用數與近期問答紀錄，支援自動比對 `analytics.db` 的 `visitor_id` 回補歷史 IP）
- `order_management.db` 加兩表：`ai_sessions(id, visitor_id, ip_address, title, sdk_conversation_id, created_at, updated_at)`、`ai_messages(id, session_id, ip_address, role, content, tool_calls, engine_label, created_at)`
- 前端：右下角浮動窗（主入口，`/ai` 獨立頁與導覽列連結已隱藏導向首頁）＋ `/admin_dashboard` 後台 AI 調用統計面板

### 3.2 資料來源與上下文（不做 RAG，直連 `cache_manager` 記憶體快取）
採購與規格資料每 15 分鐘動態刷新，**原則上不做向量 RAG**（避免索引延遲與否定條件漏單），全部由 server 端從 `cache_manager.get_current_data()` 與 DB 唯讀餵食（agent 不碰 DB/檔案）：
- **零磁碟 I/O 複用現有雙緩衝快取**：`DataService` 每 15 分鐘已將半品/成品儀表板（`materials_dashboard`、`finished_dashboard`）、需求明細（`demand_details_map`）、工單總表摘要（`order_summary_map`）及工單規格總表（`specs_map`、`specs_data`）載入記憶體，Tools 直接 O(1) 或記憶體遍歷讀取，不重複讀 P 碟 Excel。
- 採購人員對照、延遲定義＝到貨日−缺料需求日。

### 3.3 唯讀 tools（`vllm_local` 與 `sdk` 原生 Function Calling；共 7 支）
1. `get_shortage_summary()`：缺料/延遲總覽（從 `materials_dashboard` / `finished_dashboard` 彙整）
2. `get_material_detail(material_id)`：單物料明細（庫存、缺料工單、PO、buyer、到貨排程、替代品）
3. `get_two_week_list(buyer=None)`：兩週內/延期交貨清單（可選填採購員過濾）
4. `search_procurement(keyword)`：跨物料品號/品名/工單/供應商關鍵字搜尋
5. `get_order_specs(order_id)`：**單筆訂單規格＋MES狀態查詢**——直接讀取記憶體 `cache_manager.get_current_data()["specs_map"][order_id]` 並附帶 `order_summary_map`（客戶、機型、出貨日）及 MES 看板該工單的製程/位置/異況，零磁碟 I/O、隨系統快取同步更新。實例問法：「100003884 規格」「這單主軸幾 KW」「有 CTS 嗎」
   - **agy CLI 模式**（無 function calling）：問題含 9 位工單號（regex）或品號 → 自動把該單規格/物料明細注入 prompt（同「每回合重注入」機制）
6. `search_orders_by_spec(spec_keyword, value_keyword=None, exclude=False)`：**反向/條件規格篩選**（取代原 Phase 2 RAG）——直接在記憶體對線上工單的 `specs_data` 進行結構化條件過濾（支援正向匹配與 `exclude=True` 否定條件），100% 精確且耗時 `< 10ms`。實例問法：「哪些單沒有 CTS」「列出所有 7.5KW 主軸單」
7. `query_mes_orders(plant='all', keyword=None, status_filter='all')`：**MES 生產管理看板即時查詢**——串接 `http://192.168.6.119:5009/api/mes/orders`（附 60 秒記憶體快取），查詢一廠/三廠工單的標準製程、目前製程、製程進度（On Time / Delay(天數)）、異況數、MES 缺料數與機台位置，支援廠區、關鍵字（工單/客戶/機型/製程/位置）與狀態（`delayed`/`abnormal`/`shortage`/`on_time`）過濾。

### 3.4 安全與權限隔離
- 工作目錄鎖死在空目錄（`order/scratch/ai_chat_ws` 之類）；不傳 `--add-dir`
- tools 全部唯讀（只讀 `cache_manager` 記憶體快取與 DB 查詢）
- CLI 模式不加 `--dangerously-skip-permissions`（照 garage 藍本：prompt 約束＋空工作目錄；非互動模式需要授權的 tool 會被拒，安全）
- 對話串 **per 瀏覽器隔離（複用現成 `pv_vid` Cookie）**：直接讀取 `app/__init__.py` 已發放的 365 天效期 `pv_vid`（`Config.PV_COOKIE_NAME`，缺時 fallback 至 Flask session），未登入的一般採購/生管人員重開瀏覽器也不會遺失對話紀錄
- 權限切分：問答與個人對話串 API 免登入開放廠內使用；修改系統全域設定 `POST /api/ai/config` 強制 `@login_required`
- CLI 用 stateless 重注入（不用 `--conversation`）→ 不跟 Hermes 的 agy bot 共享 agy 對話庫

### 3.5 設定
- 引擎三選一（2026-11-11 優化定案）：
  - **vllm_local**（**預設**）：**本地 Qwen3.8-27B**（`http://192.168.7.22:8001/v1`、model `/home/jason/models/Qwen3.8-27B-AWQ-INT4`、OpenAI-compatible、**原生 function calling 2026-11-11 實測正確**、66 tok ~1s）——支援 6 支唯讀 tools 按需拉取動態資料、資料不出區網、免金鑰、**不跟 agy 單實例搶**、可多人併發
  - **cli**：agy CLI 免金鑰、Gemini 3.8 Flash——深度推理/備援切換用（stateless 快照注入）
  - **sdk**：Gemini API key（有值才啟用）
- 切換層級：DB 全域預設（`vllm_local`）＋**前端 ⚙️ 每瀏覽器可自選引擎**（localStorage 覆寫）
- **vLLM 請求必帶 `chat_template_kwargs: {"enable_thinking": false}`**——Qwen3 會把英文思考文字漏進 content（2026-11-11 實測），關掉思考模式
- 預設 model：vllm_local＝`/home/jason/models/Qwen3.8-27B-AWQ-INT4`（224k context）；cli＝`gemini-3.8-flash`
- `google-antigravity` 0.1.23 已裝 order venv（Python 3.13.9）

## 4. 執行順序（開工時照做）
1. DB 兩表＋`app/ai_controller.py`（`vllm_local` Function Calling ＋ `cli` 雙軌實作，6 支唯讀 tools 接 `cache_manager`）
2. routes＋curl 測通（先不接前端）
3. 前端頁面（右下角 Hartford AI 浮動窗＋`/ai` 獨立頁）
4. **重啟 5002 → 挑沒人用的時段、使用者明確點頭才動**（上班時間可能有其他人在用）
- 開工時先刪掉 `C:\app\order\ai_assistant.py`（11/05 早先寫的初版 wrapper，被這版取代）

## 5. 待使用者拍板（開工前）
1. 助手範圍＝採購數據問答（缺料/交期/兩週清單/物料）？還要多加什麼（例如餵 SAP 匯出檔）？
2. 多使用者：per 瀏覽器各自對話串，對嗎？
3. 前端：獨立頁面 vs 儀表板側欄/浮動窗？

## 6. 其他備註
- 測試殘留在 scratch（自動清理）：`venv-gemini`（測試 venv）、`agy_oauth_test.py`、`antigravity_sdk_test.py`、probe*.json
- agy keyring 解碼怪癖（若要直接讀 token）：keyring 把 blob 誤解成 UTF-16LE → `raw.encode("utf-16-le").decode("utf-8")` 才是 JSON；token 值屬憑證，不可印進聊天/日誌
- agy 模型清單：`agy models`（Claude Opus/Sonnet 5.5、Gemini 3.8 Flash、GPT-OSS 120B…）；長任務慣用 `gemini-4-argon-high`
- 一次只跑一個 agy 程序（共享 CLI；Hermes agy bot 也在用）→ wrapper 加全域 lock

## 7. 評估（2026-11-11 複核，全部現狀已實測）

**結論：可行性高，可照 §4 順序動工。** 四塊要件全部現成：

| 層 | 現狀 | 風險 |
|---|---|---|
| 資料 | `cache_manager.get_current_data()` 每 15 分鐘已載入採購儀表板、需求明細、工單總表與 `specs_map`/`specs_data`；零磁碟 I/O、不做 RAG，agent 只讀不碰 DB/P 碟 | 低 |
| 模型 | 預設 **`vllm_local`（7.22:8001 Qwen3.8-27B，原生 Function Calling、可併發）**；備援 **`agy 1.5.4`**（免金鑰）＋`sdk` | 低 |
| 藍本 | garage `ai_controller.py` 7 模式已驗證 | 低 |
| 應用 | Flask＋Pico CSS＋`app/views/*.html` 分頁；問答免登入（綁 `pv_vid` cookie）、全域設定 `POST /api/ai/config` 掛 `@login_required` | 低 |

風險與對策：
1. **agy 單實例 contention**：已將 **`vllm_local`（本地 Qwen3.8-27B，7.22:8001）設為預設引擎**，獨立實例、可多人併發且支援 6 支唯讀 tools；Hermes agy bot 與 order app 共用的 `agy CLI` 作為第二引擎並加全域 lock＋排隊保護。
2. **延遲**：`vllm_local` 呼叫約 1–3s、`agy CLI` 約 8–40s → 統一走 async job＋輪詢（藍本模式 2，已含）。
3. **資料時效（不做 RAG）**：5002 背景 15 分 refresh `cache_manager` → `vllm_local` tools 直接讀最新記憶體快取、`agy CLI` 每回合重注入最新快照，回答永遠是當下最新數據，無向量索引過期或否定條件漏單問題。
4. **生產重啟**：5002 多人共用 → 加路由/前端後重啟一次，挑沒人用時段＋使用者點頭（§4 第 4 步）。
5. **安全與隔離**：個人對話綁 365 天 `pv_vid` cookie、修改系統預設設定需管理員 `@login_required`；CLI stateless、空工作目錄、tools 全唯讀、不加 `--dangerously-skip-permissions`（§3.4 維持）。

## 8. Hartford AI 動態圖像（入口識別）

目標：一個用戶一眼認得出「這是 AI 助手」的動態形象，作為進入問答的入口。

**形象設計**
- 角色「Hartford AI」小機器人：頭＝主軸夾頭/4 爪意象（貼公司主軸業務），Hartford 藍 `#1e88e5`＋銀灰金屬、圓潤友善
- 三態 CSS keyframes 動畫：
  - **idle**：輕微浮動＋偶爾眨眼（呼吸感，提示可點擊）
  - **thinking**：光環脈動/天線閃爍（agent 執行中）
  - **answering/完成**：短暫提亮一次
- 實作：SVG 角色＋`ai-avatar.css` 動畫（任意解析度銳利、跟隨淺/深色主題、~5KB）；AI 生成位圖則嵌進圓形視窗再包 CSS 動畫
- 放置：
  1. **全域右下角浮動按鈕**（56–64px 圓，主入口，所有頁可見）← 用戶識別入口
  2. 聊天 drawer 標題（帶三態動畫）
  3. `/ai` 獨立頁 header（放大版）
  4. 選配：favicon 靜止一帧（現 favicon 為藍底 P 字，保留或並列）
- **浮動聊天窗行為（2026-11-11 使用者要求）**：
  - **可自由移動**：拖曳標題欄整窗移動（drag，游標 move、防觸碰選取）
  - **可縮放**：拖右下角 handle 調寬/高（min 320x400、max 視口 90%）
  - **記住狀態**：位置＋尺寸存 localStorage（per 瀏覽器），下次開窗同位置
  - **重置鈕**：標題欄小鈕，一鍵回到右下角預設位置/預設尺寸
  - **手機適配**：浮動窗在手機（窄視口）自動變全螢幕 sheet，不啟用拖曳/縮放（無空間拖）
  - 移動/縮放用純 JS＋CSS（transform/width/height），不引第三方 drag 套件
- 檔案：`app/static/images/hartford-ai/`（角色素材）、`app/static/css/ai-avatar.css`、`app/static/js/ai-chat.js`

**角色製作兩條路（可並行、由使用者定案）**
- **A 手繪 SVG**：我直接畫，快（當天可出）、銳利、動畫最順；風格偏「icon 化」
- **B AI 生成**：本機 ComfyUI＋Z-Image-Turbo（5090）出 2–3 張候選（同_prompt：圓潤機器人、主軸夾頭頭、Hartford 藍）→ 使用者挑一 → 去背＋嵌 SVG 框；質感較「像圖」但為位圖
- 建議：A 先出原型接上功能、B 並行出圖讓使用者選，最終形象以使用者為準

## 9. 待拍板項目——**已定案（2026-11-11 使用者拍板＋架構優化）**
1. **範圍（不做 RAG）**：採購數據問答（缺料/延遲/兩週清單/到貨/物料明細）＋**訂單規格正反向查詢**（直接從 `cache_manager` 記憶體中的 `specs_map` 與 `specs_data` 查詢單筆工單規格或按條件篩選工單，不做向量 RAG，確保動態資料 100% 即時精確）。
2. **多使用者與權限**：per 瀏覽器各自對話串（直接綁現有 365 天效期的 `pv_vid` cookie，fallback Flask session）；問答 API 免登入開放廠內使用，`POST /api/ai/config` 全域設定掛 `@login_required`。
3. **前端形態**：以右下角浮動視窗為主入口（支援 8 方向自由縮放與標題拖曳）；`/ai` 獨立頁與導覽列連結先隱藏（導向首頁）。
4. **中/英雙語切換（國際同仁支援）**：浮動視窗標題列提供 `🌐 EN` / `🌐 中文` 一鍵切換（記憶於 `localStorage`），自動切換介面語系、快速範例按鈕、AI 回覆語言，並內建中英專業術語同義詞擴展（如 `spindle`↔`主軸`、`CTS`↔`中心出水`）以跨語系檢索中文 SAP 資料。
5. **Hartford AI 形象**：**只手繪 SVG**（不用 AI 生成）——主軸夾頭頭小機器人、Hartford 藍 #1e88e5、三態動畫（idle/thinking/answering），已就位於 `app/static/js/ai-avatar.js` 與 `app/static/css/ai-avatar.css`。
6. **模型引擎**：**本地 Qwen3.8-27B（`vllm_local`，7.22:8001，預設）**＋agy CLI（Gemini，免金鑰切換/備援）＋Gemini SDK（備用）；每瀏覽器可在 ⚙️ 自選（`localStorage`）。

## 10. 2026-11-12 ～ 2026-11-13 擴充與上線項目紀錄

1. **MES 生產管理看板串接（第 7 支工具 `query_mes_orders`）**
   - 串接 `http://192.168.6.119:5009/api/mes/orders`（附 60 秒記憶體 TTL 快取），支援查詢一廠／三廠工單的標準製程、目前製程、製程進度（`On Time` / `Delay(天數)`）、異況數、MES 缺料數與機台位置。
   - `get_order_specs(order_id)` 同步整合 MES 即時狀態，查單張工單即可同時取得 SAP 規格、缺料（按料號去重口徑）與 MES 製程位置。
2. **多層防幻覺、防串單守衛與決定性系統核對數據卡**
   - **輸入端預查釘死 (`_pre_query_order` / `_apply_pre_query_pinning`)**：問題含單一 9 碼工單號時，後端於第 0 輪前自動預查並鎖定該單號，省去一輪模型往返且杜絕抄錯單號。
   - **歷史去污 (`_sanitize_history_for_llm`)**：當本句含 9 碼工單號時，自動折疊歷史訊息中的長表格，防止 In-Context Contamination 抄襲上一輪數值。
   - **防工單混淆守衛 (`_order_confusion_guard_error`)**：攔截模型在 Function Calling 中誤傳非本題工單號的行為（`vllm_local` 與 `sdk` 雙路徑共用）。
   - **第 0 輪未調工具強制查驗 (`_collect_auto_grounding`)**：搭配 `temperature=0.0`，若模型第 0 輪未調用任何工具，後端自動抓取關聯數據強制重跑。
   - **輸出端窄白名單實體核驗與決定性數據卡 (`_verify_answer_entities` / `_finalize_answer` / `_deterministic_cards_text`)**：核驗回覆中的 9 碼工單號、10 碼 PO 號與日期是否 100% 存在於本輪工具證據池，並於回覆下方自動附上由系統直接渲染的「📌 系統核對數據表」。
3. **SQLite 高併發防鎖定優化**
   - `app/__init__.py` 設定 `timeout=30`，並在每次連線啟用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA busy_timeout=30000`，解決背景同步與前端 API 併發讀寫時的 `database is locked` 問題。
4. **後台管理 (`/admin_dashboard`) 各 IP 調用統計與近期問答紀錄**
   - `ai_sessions` 與 `ai_messages` 新增 `ip_address` 欄位，並支援透過 `visitor_id` 自動比對 `instance/analytics.db` (`page_view_events`) 回補歷史 IP。
   - 後台新增 4 張 KPI 卡片（總提問數、不重複 IP 數、總對話數、工具調用總數）、各 IP 調用排行表、以及最新 50 筆問答與工具調用紀錄。

---

## 11. 下階段規劃：AI 助手控制器模組化重構（定案：方案 B）

### 11.1 現況痛點分析
目前 `app/ai_controller.py` 單一檔案已成長至 **2,621 行（約 127 KB）**（2026-11-13 實測，commit 295f30f；11/12 基線為 2,552 行），同時承載了 **7 種不同職責**：
1. 系統底層設定、Windows `CREATE_NO_WINDOW` Popen 補丁、訪客 ID 與 IP 解析。
2. 7 支唯讀業務查詢 Tools、雙語同義詞字典、MES 60 秒快取、OpenAI Tool Schema。
3. 輸入端防串單守衛（預查釘死、歷史去污、工單混淆攔截、自動 Grounding）。
4. 輸出端實體白名單驗證與決定性 Markdown 數據卡渲染器。
5. 中／英雙語 System Prompts 與 CLI Stateless Prompt 組裝器。
6. 三引擎執行器（`vllm_local`、`cli`、`sdk`）與非同步背景 Job 執行緒管理。
7. 對話串 CRUD、後台 IP 統計分析（跨 `analytics.db` 查詢）與 Flask Blueprint 路由。

**單體檔案帶來的維護風險**：
- 後續新增第 8、9 支業務查詢 Tool 或調整 Prompt／卡片格式時，容易在同一大檔中產生合併衝突或誤改引擎邏輯。
- 單元測試（如單獨測試防混淆守衛、數據卡渲染或單一 Tool）需載入整個 Controller。
- 與專案既有的 `app/controllers/`、`app/services/`、`app/analytics/` 分層結構不一致。

### 11.2 定案拆分架構：方案 B（`app/ai/` 9 個子模組＋相容門面）

比照專案中 `app/analytics/` 的高內聚子套件模式，建立 `app/ai/` 目錄，按**單一職責原則（SRP）**拆分為 **9 個小模組**（將 `tools` 拆為採購與工單/MES 兩支，並獨立 `usage_stats.py`，確保每個檔案控制在 **750 行以內**（唯一例外：`service.py` ~800 行，見 §11.3）），同時保留 `app/ai_controller.py` 作為**向後相容門面（Facade）**，確保 `app/__init__.py` 與外部測試腳本零修改無痛銜接：

```text
app/
├── ai/                           # 🆕 AI 助手核心模組套件（共 9 個子模組）
│   ├── __init__.py               # (~30 行) 匯出 ai_bp, ai_controller 與公開介面
│   ├── config.py                 # (~120 行) 常數、預設模型設定、Windows Popen 防黑窗補丁、訪客/IP 工具函式
│   ├── prompts.py                # (~180 行) 中/英 System Prompts、BILINGUAL_SYNONYMS 雙語字典、CLI 快照組裝
│   ├── tools_procurement.py      # (~500 行) 採購 4 支唯讀 Tools（缺料總覽、物料明細、兩週清單、跨採購搜尋）
│   ├── tools_order_mes.py        # (~500 行) 工單與 MES 3 支 Tools、MES 60s 快取、OPENAI_TOOLS_SCHEMA、TOOL_DISPATCH
│   ├── cards.py                  # (~155 行) 決定性系統核對數據卡渲染器（工單規格卡、MES 看板卡、Markdown 表格轉義）
│   ├── guards.py                 # (~190 行) 防幻覺與防串單守衛（預查釘死、歷史去污、混淆攔截、窄白名單驗證、自動 Grounding）
│   ├── usage_stats.py            # (~180 行) 後台 /admin_dashboard 各 IP 調用統計與 analytics.db 歷史 IP 回補
│   ├── service.py                # (~740 行) AiController 核心類別（三引擎調度、Sessions/Config CRUD、非同步 Job）
│   └── routes.py                 # (~115 行) Flask Blueprint (ai_bp) 10 支 HTTP 路由端點定義
└── ai_controller.py              # 🔄 薄門面 (Facade，~35 行)：re-export `app.ai` 符號，100% 向後相容
```

**2026-11-13 研究驗證（對照 2,621 行實際結構）**：切分點、行數估算與依賴方向（`config`/`prompts` → `tools_procurement` → `tools_order_mes`/`cards`/`usage_stats` → `guards` → `service` → `routes`）全部與實際代碼一致、無循環。全 app 唯一外部引用為 `app/__init__.py:10` 的 `from app.ai_controller import ai_bp`——facade 只需 re-export `ai_bp` 即 100% 向後相容；`app/analytics/` 子套件模式確認存在，架構前提成立。

### 11.3 行數變化預估與各模組依賴關係（單向無循環依賴）

- **行數變化對比**：
  - `app/ai_controller.py`：由 **2,621 行** 縮減至 **~35 行**（減少 **98.7%**）。
  - **單一檔案上限**：由 **2,621 行** 降至 **~800 行**（`service.py` 為唯一超過 750 的檔案——三引擎調度本質內聚，不硬拆），其餘子模組皆在 **~550 行以內**（`tools_order_mes.py` ~540 行、其中 `query_mes_orders` 單函式 345 行），閱讀與維護複雜度大幅降低。
  - **AI 模組總行數**：因各檔案獨立 `import` 與模組標頭註解，合計約 **2,780 行**（分散於 10 個小檔，較原單檔微增約 6%）。

| 模組檔案 | 預估行數 | 核心職責 | 依賴對象 |
|---|---|---|---|
| `app/ai/config.py` | ~120 行 | 預設常數（`DEFAULT_VLLM_*` 等）、`CREATE_NO_WINDOW` 補丁、`_resolve_agy_bin`、`get_visitor_id`、`get_client_ip` | `app.config`、標準庫 |
| `app/ai/prompts.py` | ~180 行 | `BASE_SYSTEM_PROMPT_ZH/EN`、`get_system_prompt`、`BILINGUAL_SYNONYMS`、`_expand_bilingual_keywords` | 純常數與字串處理（零內部依賴） |
| `app/ai/tools_procurement.py` | ~500 行 | `_get_cache_or_snapshot`、`tool_get_shortage_summary`、`tool_get_material_detail`、`tool_get_two_week_list`、`tool_search_procurement` | `cache_manager`、`models.database`、`prompts` |
| `app/ai/tools_order_mes.py` | ~540 行 | `_fetch_mes_orders_cached`、`tool_get_order_specs`、`tool_search_orders_by_spec`、`tool_query_mes_orders`、`OPENAI_TOOLS_SCHEMA`、`TOOL_DISPATCH` | `cache_manager`、`tools_procurement`、`prompts` |
| `app/ai/cards.py` | ~155 行 | `_md_escape_cell`、`_md_table`、`_render_deterministic_order_card`、`_render_deterministic_mes_card`、`_deterministic_cards_text` | 純資料轉 Markdown（零 DB 依賴） |
| `app/ai/guards.py` | ~190 行 | `_order_confusion_guard_error`、`_sanitize_history_for_llm`、`_pre_query_order`、`_apply_pre_query_pinning`、`_verify_answer_entities`、`collect_auto_grounding` | `tools_procurement`、`tools_order_mes` |
| `app/ai/usage_stats.py` | ~180 行 | `get_usage_analytics`（各 IP 調用排行、近期 50 筆問答與 `analytics.db` `visitor_id` 回補） | `models.database`、`app.config` |
| `app/ai/service.py` | ~800 行 | `AiController`（Config/Session CRUD、`_run_vllm_local_agent`、`_run_cli_fallback`、`_run_sdk_agent`、非同步 Job） | `config`、`prompts`、`tools_*`、`guards`、`cards`、`usage_stats` |
| `app/ai/routes.py` | ~115 行 | `ai_bp = Blueprint('ai', __name__)` 及 10 支路由（`/api/ai/*`、`/api/admin/ai-usage`） | `service`、`config`、`decorators` |
| `app/ai/__init__.py` | ~30 行 | 套件入口，統一匯出 `ai_bp`、`ai_controller` 與公開介面 | `routes`、`service` |
| `app/ai_controller.py` | ~35 行 | 向後相容匯出層（`from app.ai import *`），讓既有 `from app.ai_controller import ai_bp, ai_controller` 完全不需改動 | `app.ai` |

### 11.4 重構執行步驟與安全檢核
0. **Step 0：安全網固化並版控（2026-11-13 研究新增、必做第一項）**：將 11/12 防幻覺批次的 71 項單測＋E2E 重放腳本固化成 `app/tests/test_ai_unit.py`＋`app/tests/e2e_ai_chat.py` 並 commit 進 repo，先在**現行單體**上跑綠——作為 Step 3 的回歸基線。（此 71 項目前為一次性 inline 腳本、跑完即丟、未進版控；「重構後重新驗證」不等於「重構前回歸基線」。）
1. **Step 1：建立 `app/ai/` 子模組並遷移程式碼**（保持單向依賴：`config` / `prompts` → `tools_procurement` → `tools_order_mes` / `cards` / `usage_stats` → `guards` → `service` → `routes`）。
2. **Step 2：將 `app/ai_controller.py` 改為向後相容 Facade**，重新匯出 `ai_bp`、`ai_controller`、7 支 `tool_*` 及守衛函式，確保不破壞任何既有呼叫端。
3. **Step 3：離線自動化驗證（不影響線上 5002）**：
   - 在 `app.app_context()` 中測試所有模組匯入、7 支唯讀 Tools 輸出、防混淆守衛、決定性數據卡渲染、以及 `/api/ai/config`、`/api/ai/sessions`、`/api/admin/ai-usage` 路由狀態碼。
   - **回歸基線**：重跑 Step 0 的版本控測試——重構前綠、重構後必須全綠（正確性判斷的唯一依據，不是事後重新驗證）。
4. **Step 4：版控與上線**：確認測試全數通過後，待使用者方便時段重啟 5002 完成切換。
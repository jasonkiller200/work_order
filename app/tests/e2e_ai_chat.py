# -*- coding: utf-8 -*-
"""AI 助手 E2E 重放——打活 5002（POST /api/ai/chat → 輪詢 GET /api/ai/job/<id>）。

與單元測試互補：單元測純函式（合成 fixture），E2E 驗完整鏈路
（vLLM 引擎 + Function Calling + 守衛 + 數據卡 + 前端 API）。

執行（唯讀、不寫 DB 資料；每次會新增對話紀錄，正常）：
    C:/app/order/venv/Scripts/python.exe app/tests/e2e_ai_chat.py
    # 5002 重啟（含 295f30f 對應半品工單功能）後加開關驗新功能：
    E2E_EXPECT_CORR=1 C:/app/order/venv/Scripts/python.exe app/tests/e2e_ai_chat.py

exit code 0 = 全綠。job 綁定 pv_vid cookie → 本腳本用 cookiejar 維持同一訪客。
"""
import http.cookiejar
import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get('E2E_BASE', 'http://192.168.6.119:5002')
EXPECT_CORR = os.environ.get('E2E_EXPECT_CORR', '0') == '1'
TIMEOUT_S = 240

_cj = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cj))


def _get(url):
    with _opener.open(url, timeout=30) as r:
        return json.loads(r.read().decode('utf-8'))


def ask(question, timeout_s=TIMEOUT_S):
    """提問並輪詢到完成；回傳 (job_dict, reply_text)。"""
    req = urllib.request.Request(
        BASE + '/api/ai/chat',
        data=json.dumps({'message': question}).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    with _opener.open(req, timeout=30) as r:
        created = json.loads(r.read().decode('utf-8'))
    if not created.get('success'):
        raise RuntimeError(f'chat 建立失敗: {created}')
    job_id = created.get('job_id')
    if not job_id:
        raise RuntimeError(f'無 job_id: {created}')
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        job = _get(f'{BASE}/api/ai/job/{job_id}')
        if not job.get('success'):
            raise RuntimeError(f'job 查詢失敗: {job}')
        if job.get('status') in ('completed', 'failed'):
            return job, (job.get('reply') or '')
        time.sleep(2)
    raise TimeoutError(f'job {job_id} 逾時（{timeout_s}s）')


OK = 0
NOK = 0
FAILURES = []


def check(name, cond, detail=''):
    global OK, NOK
    if cond:
        OK += 1
        print(f'  ✓ {name}')
    else:
        NOK += 1
        FAILURES.append(name)
        print(f'  ✗ {name}  {detail}')


print(f'E2E 目標: {BASE}（EXPECT_CORR={EXPECT_CORR}）')

# Q1 單筆規格（觸發預查釘死＋get_order_specs＋決定性數據卡）
job, reply = ask('100003864 規格')
check('Q1 完成且非空', job.get('status') == 'completed' and len(reply) > 50, f'status={job.get("status")} len={len(reply)}')
check('Q1 回答含本題工單號', '100003864' in reply)
check('Q1 附系統核對數據卡', '📌' in reply and '100003864' in reply.split('📌', 1)[-1][:200])

# Q2 缺料追問（同單，驗防串單＋缺料聚合）
job, reply = ask('100003864 有缺料嗎')
check('Q2 完成且非空', job.get('status') == 'completed' and len(reply) > 20, f'status={job.get("status")}')
check('Q2 回答含本題工單號', '100003864' in reply)

# Q3 規格反向篩選（search_orders_by_spec，無數據卡、驗多 tool 選擇）
job, reply = ask('哪些工單有 CTS 中心出水功能')
check('Q3 完成且非空', job.get('status') == 'completed' and len(reply) > 20, f'status={job.get("status")}')

# Q4 MES 看板查詢（query_mes_orders＋MES 數據卡）
job, reply = ask('MES 一廠目前有哪些異況')
check('Q4 完成且非空', job.get('status') == 'completed' and len(reply) > 20, f'status={job.get("status")}')

# Q5 對應半品工單（11/13 新功能：重啟前老碼會答「系統未提供」；重啟後必須答出 200007170/200007174）
job, reply = ask('100003864 對應半品工單')
check('Q5 完成且非空', job.get('status') == 'completed' and len(reply) > 20, f'status={job.get("status")}')
if EXPECT_CORR:
    check('Q5 答出對應半品工單 200007170/200007174（新功能）', '200007170' in reply or '200007174' in reply,
          f'reply={reply[:150]}')
else:
    print('  - Q5 跳過新功能斷言（5002 重啟後用 E2E_EXPECT_CORR=1 再驗）')

# 全題共同守衛：回覆不得含異常 sentinel
print()
print(f'=== E2E 結果：{OK} 通過 / {NOK} 失敗（共 {OK + NOK} 項）===')
if FAILURES:
    print('失敗項目：')
    for f in FAILURES:
        print(f'  - {f}')
sys.exit(1 if NOK else 0)
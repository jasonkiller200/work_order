# -*- coding: utf-8 -*-
"""
AI 採購與訂單規格助手控制器 (app/ai_controller.py)

統一使用 vLLM 引擎：
vllm_local：區網 Qwen3.8-27B (http://192.168.7.22:8001/v1)，原生 Function Calling、支援併發

CLI 與 SDK 方法保留於舊版相容程式碼，但目前 AI 請求不再使用。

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

_cache_source_meta_lock = threading.Lock()
_cache_source_meta = {
    'source': 'cache',
    'as_of': None,
    'freshness': 'fresh',
}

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
        _set_cache_source_metadata(
            source='cache',
            as_of=get_taiwan_time().isoformat(),
            freshness='fresh',
        )
        return data
    snap_dir = _PROJECT_ROOT / 'snapshots'
    if snap_dir.is_dir():
        snaps = sorted(snap_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        for snap in snaps[:1]:
            try:
                with open(snap, 'r', encoding='utf-8') as f:
                    _set_cache_source_metadata(
                        source='snapshot',
                        as_of=datetime.fromtimestamp(snap.stat().st_mtime).isoformat(),
                        freshness='stale',
                    )
                    return json.load(f)
            except Exception:
                pass
    _set_cache_source_metadata(
        source='unknown',
        as_of=None,
        freshness='unknown',
    )
    return {}


def _set_cache_source_metadata(source: str, as_of: str | None, freshness: str) -> None:
    with _cache_source_meta_lock:
        _cache_source_meta.update({
            'source': source,
            'as_of': as_of,
            'freshness': freshness,
        })


def _get_cache_source_metadata() -> dict:
    with _cache_source_meta_lock:
        return dict(_cache_source_meta)



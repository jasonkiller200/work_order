# -*- coding: utf-8 -*-
"""
AI 助手控制器 facade（app/ai_controller.py，2026-11-13 模組化後）

原 2621 行單體已拆為 app/ai/ 9 子模組（docs/AI助手功能規劃.md §11）；
本檔只重新匯出全部 top-level 名稱，保證既有匯入（app/__init__.py 的 ai_bp、
app/tests/test_ai_unit.py 的 ac.* 用法）零改動。
"""

from app.ai.config import *  # noqa: F401,F403
from app.ai.prompts import *  # noqa: F401,F403
from app.ai.tools_procurement import *  # noqa: F401,F403
from app.ai.tools_order_mes import *  # noqa: F401,F403
from app.ai.cards import *  # noqa: F401,F403
from app.ai.guards import *  # noqa: F401,F403
from app.ai.usage_stats import *  # noqa: F401,F403
from app.ai.service import *  # noqa: F401,F403
from app.ai.routes import *  # noqa: F401,F403

# star import 抓不到 underscore 私有名稱，逐一顯式匯出（回歸基線 app/tests/test_ai_unit.py 依賴）
from app.ai.config import _resolve_agy_bin, _get_cache_or_snapshot  # noqa: F401
from app.ai.prompts import _expand_bilingual_keywords, _build_cli_stateless_prompt  # noqa: F401
from app.ai.tools_procurement import _aggregate_shortage_by_material  # noqa: F401
from app.ai.tools_order_mes import _fetch_mes_orders_cached, _get_semi_finished_correspondence  # noqa: F401
from app.ai.cards import (  # noqa: F401
    _md_escape_cell, _md_table,
    _render_deterministic_order_card, _render_deterministic_mes_card,
    _deterministic_cards_text,
)
from app.ai.guards import (  # noqa: F401
    _order_confusion_guard_error, _sanitize_history_for_llm,
    _pre_query_order, _apply_pre_query_pinning, _verify_answer_entities,
)

# -*- coding: utf-8 -*-
"""vLLM ToolSpec registry and dispatch builder."""

from dataclasses import dataclass
import os
from datetime import date, datetime
from typing import Any, Callable

from app.ai.config import _get_cache_source_metadata
from app.ai.prompts import OPENAI_TOOLS_SCHEMA
from app.utils.helpers import get_taiwan_time


@dataclass(frozen=True)
class ToolArgument:
    name: str
    default: Any = None
    boolean: bool = False


@dataclass(frozen=True)
class ToolSpec:
    name: str
    handler_name: str
    arguments: tuple[ToolArgument, ...]
    schema: dict
    source: str
    sources: tuple[str, ...]
    truncated: bool = False
    admin: bool = False


_SCHEMA_BY_NAME = {
    item['function']['name']: item
    for item in OPENAI_TOOLS_SCHEMA
}


def _json_safe(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


VLLM_TOOL_SPECS = (
    ToolSpec(
        name='get_shortage_summary',
        handler_name='tool_get_shortage_summary',
        arguments=(
            ToolArgument('dashboard_type', 'main'),
            ToolArgument('buyer'),
        ),
        schema=_SCHEMA_BY_NAME['get_shortage_summary'],
        source='cache',
        sources=('cache',),
        truncated=True,
    ),
    ToolSpec(
        name='get_material_detail',
        handler_name='tool_get_material_detail',
        arguments=(ToolArgument('material_id', ''),),
        schema=_SCHEMA_BY_NAME['get_material_detail'],
        source='cache',
        sources=('cache', 'db'),
        truncated=True,
    ),
    ToolSpec(
        name='get_two_week_list',
        handler_name='tool_get_two_week_list',
        arguments=(ToolArgument('buyer'),),
        schema=_SCHEMA_BY_NAME['get_two_week_list'],
        source='cache',
        sources=('cache',),
        truncated=True,
    ),
    ToolSpec(
        name='get_inspection_list',
        handler_name='tool_get_inspection_list',
        arguments=(ToolArgument('buyer'),),
        schema=_SCHEMA_BY_NAME['get_inspection_list'],
        source='cache',
        sources=('cache',),
        truncated=True,
    ),
    ToolSpec(
        name='search_procurement',
        handler_name='tool_search_procurement',
        arguments=(ToolArgument('keyword', ''),),
        schema=_SCHEMA_BY_NAME['search_procurement'],
        source='cache',
        sources=('cache',),
        truncated=True,
    ),
    ToolSpec(
        name='get_open_purchase_orders',
        handler_name='tool_get_open_purchase_orders',
        arguments=(
            ToolArgument('buyer_id', ''),
            ToolArgument('date_start', ''),
            ToolArgument('date_end', ''),
            ToolArgument('search', ''),
            ToolArgument('page', 1),
            ToolArgument('per_page', 100),
        ),
        schema=_SCHEMA_BY_NAME['get_open_purchase_orders'],
        source='db',
        sources=('db',),
    ),
    ToolSpec(
        name='get_work_order_statistics',
        handler_name='tool_get_work_order_statistics',
        arguments=(
            ToolArgument('order_type', 'semi'),
            ToolArgument('search', ''),
            ToolArgument('sort_by', ''),
            ToolArgument('sort_order', 'asc'),
            ToolArgument('factory', ''),
            ToolArgument('page', 1),
            ToolArgument('per_page', 50),
        ),
        schema=_SCHEMA_BY_NAME['get_work_order_statistics'],
        source='cache',
        sources=('cache', 'semi_table'),
    ),
    ToolSpec(
        name='get_work_order_shortage_details',
        handler_name='tool_get_work_order_shortage_details',
        arguments=(
            ToolArgument('order_id', ''),
            ToolArgument('order_type', 'semi'),
            ToolArgument('filter_components', False, boolean=True),
        ),
        schema=_SCHEMA_BY_NAME['get_work_order_shortage_details'],
        source='cache',
        sources=('cache', 'db'),
    ),
    ToolSpec(
        name='get_finished_work_order_requirements',
        handler_name='tool_get_finished_work_order_requirements',
        arguments=(
            ToolArgument('order_id', ''),
            ToolArgument('filter_components', True, boolean=True),
        ),
        schema=_SCHEMA_BY_NAME['get_finished_work_order_requirements'],
        source='cache',
        sources=('cache', 'db'),
    ),
    ToolSpec(
        name='get_allocated_shortage',
        handler_name='tool_get_allocated_shortage',
        arguments=(
            ToolArgument('order_type', 'all'),
            ToolArgument('search', ''),
            ToolArgument('buyer', ''),
            ToolArgument('page', 1),
            ToolArgument('per_page', 100),
        ),
        schema=_SCHEMA_BY_NAME['get_allocated_shortage'],
        source='external',
        sources=('external', 'db'),
    ),
    ToolSpec(
        name='get_component_requirements',
        handler_name='tool_get_component_requirements',
        arguments=(
            ToolArgument('search', ''),
            ToolArgument('page', 1),
            ToolArgument('per_page', 50),
        ),
        schema=_SCHEMA_BY_NAME['get_component_requirements'],
        source='db',
        sources=('db',),
        admin=True,
    ),
    ToolSpec(
        name='get_part_drawing_mappings',
        handler_name='tool_get_part_drawing_mappings',
        arguments=(
            ToolArgument('search', ''),
            ToolArgument('page', 1),
            ToolArgument('per_page', 50),
        ),
        schema=_SCHEMA_BY_NAME['get_part_drawing_mappings'],
        source='db',
        sources=('db',),
        admin=True,
    ),
    ToolSpec(
        name='get_users',
        handler_name='tool_get_users',
        arguments=(
            ToolArgument('search', ''),
            ToolArgument('role', ''),
            ToolArgument('status', 'all'),
            ToolArgument('page', 1),
            ToolArgument('per_page', 50),
        ),
        schema=_SCHEMA_BY_NAME['get_users'],
        source='db',
        sources=('db',),
        admin=True,
    ),
    ToolSpec(
        name='get_admin_analytics',
        handler_name='tool_get_admin_analytics',
        arguments=(
            ToolArgument('section', 'dashboard'),
            ToolArgument('date_from', ''),
            ToolArgument('date_to', ''),
            ToolArgument('limit', 50),
        ),
        schema=_SCHEMA_BY_NAME['get_admin_analytics'],
        source='db',
        sources=('db',),
        admin=True,
    ),
    ToolSpec(
        name='get_order_specs',
        handler_name='tool_get_order_specs',
        arguments=(ToolArgument('order_id', ''),),
        schema=_SCHEMA_BY_NAME['get_order_specs'],
        source='cache',
        sources=('cache', 'mes', 'semi_table'),
    ),
    ToolSpec(
        name='search_orders_by_spec',
        handler_name='tool_search_orders_by_spec',
        arguments=(
            ToolArgument('spec_keyword', ''),
            ToolArgument('value_keyword'),
            ToolArgument('exclude', False, boolean=True),
        ),
        schema=_SCHEMA_BY_NAME['search_orders_by_spec'],
        source='cache',
        sources=('cache',),
        truncated=True,
    ),
    ToolSpec(
        name='query_mes_orders',
        handler_name='tool_query_mes_orders',
        arguments=(
            ToolArgument('plant', 'all'),
            ToolArgument('keyword'),
            ToolArgument('status_filter', 'all'),
        ),
        schema=_SCHEMA_BY_NAME['query_mes_orders'],
        source='mes',
        sources=('mes',),
        truncated=True,
    ),
)


def get_vllm_tools_schema(is_admin: bool = False) -> list[dict]:
    """Return public or admin-enabled vLLM tool schemas."""
    return [
        spec.schema
        for spec in VLLM_TOOL_SPECS
        if (is_admin or not spec.admin) and is_tool_enabled(spec.name)
    ]


ADMIN_TOOL_NAMES = {
    spec.name
    for spec in VLLM_TOOL_SPECS
    if spec.admin
}


def is_admin_tool_allowed(tool_name: str, is_admin: bool) -> bool:
    return tool_name not in ADMIN_TOOL_NAMES or bool(is_admin)


def get_enabled_tool_names() -> set[str]:
    """AI_TOOL_FLAGS 為逗號分隔 allowlist；未設定時全部工具啟用。"""
    raw = os.environ.get('AI_TOOL_FLAGS', '').strip()
    if not raw:
        return {spec.name for spec in VLLM_TOOL_SPECS}
    return {
        name.strip()
        for name in raw.split(',')
        if name.strip()
    }


def is_tool_enabled(tool_name: str) -> bool:
    return tool_name in get_enabled_tool_names()


def is_tool_allowed(tool_name: str, is_admin: bool) -> bool:
    return is_admin_tool_allowed(tool_name, is_admin) and is_tool_enabled(tool_name)


def build_tool_dispatch(handler_map: dict[str, Callable[..., Any]]) -> dict[str, Callable]:
    """Build dispatch from the registry and actual tool handlers."""
    missing = [
        spec.handler_name
        for spec in VLLM_TOOL_SPECS
        if spec.handler_name not in handler_map
    ]
    if missing:
        raise RuntimeError(f'缺少 ToolSpec handler: {", ".join(missing)}')

    dispatch = {}
    for spec in VLLM_TOOL_SPECS:
        handler = handler_map[spec.handler_name]

        def invoke(args: dict | None, *, _spec=spec, _handler=handler):
            args = args or {}
            kwargs = {}
            for argument in _spec.arguments:
                value = args.get(argument.name, argument.default)
                if argument.boolean:
                    value = bool(value)
                kwargs[argument.name] = value
            result = _handler(**kwargs)
            if not isinstance(result, dict):
                return result

            result = _json_safe(dict(result))
            has_error = bool(result.get('error'))
            cache_meta = _get_cache_source_metadata()
            source = result.get(
                'source',
                cache_meta['source'] if _spec.source == 'cache' else _spec.source,
            )
            as_of = result.get(
                'as_of',
                cache_meta['as_of'] if _spec.source == 'cache' else get_taiwan_time().isoformat(),
            )
            freshness = result.get(
                'freshness',
                cache_meta['freshness'] if _spec.source == 'cache' else 'fresh',
            )
            sources = result.get('sources', list(_spec.sources))
            if has_error:
                freshness = 'unknown'

            truncated = result.get('truncated', _spec.truncated)
            complete = result.get('complete', not truncated and not has_error)
            result.update({
                'source': source,
                'sources': sources,
                'as_of': as_of,
                'freshness': freshness,
                'truncated': truncated,
                'complete': complete,
                'error_code': 'tool_error' if has_error else None,
            })
            return result

        dispatch[spec.name] = invoke
    return dispatch


OPENAI_TOOLS_SCHEMA = get_vllm_tools_schema(is_admin=False)

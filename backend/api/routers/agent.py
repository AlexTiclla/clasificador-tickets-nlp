"""Endpoints REST del Agente IA de Triaje y Asignación (`/admin/agente`)."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query

from api.agent.llm import LLMClient, OllamaClient
from api.agent.schemas import AgentDecisionInput, AgentMessageInput
from api.agent.service import (
    clear_session_focus,
    get_run,
    get_session_detail,
    handle_message,
    list_runs,
    resolve_decision,
)
from api.auth import require_admin
from api.config import settings
from api.db import get_db
from api.model import current_model

router = APIRouter(prefix='/admin/agente', dependencies=[Depends(require_admin)])


def get_llm_client() -> LLMClient:
    return OllamaClient()


@router.get('/health')
def agent_health(llm: LLMClient = Depends(get_llm_client)):
    ollama = llm.check_health()
    classifier_ok = False
    model_sha = None
    if not settings.agent_fail_classifier:
        try:
            _, model_sha = current_model()
            classifier_ok = True
        except Exception:
            classifier_ok = False
    return {
        'ollama': ollama,
        'clasificador_disponible': classifier_ok,
        'modelo_sha256': model_sha,
        'limites': {
            'max_tool_calls': settings.agent_max_tool_calls,
            'max_history_turns': settings.agent_max_history_turns,
            'router_history_user_turns': settings.agent_router_history_user_turns,
            'focus_ttl_turns': settings.agent_focus_ttl_turns,
            'second_opinion': settings.agent_second_opinion,
            'timeout_segundos': settings.agent_llm_timeout,
        },
    }


@router.post('/mensaje')
def post_agent_message(
    payload: AgentMessageInput,
    conn: sqlite3.Connection = Depends(get_db),
    llm: LLMClient = Depends(get_llm_client),
):
    return handle_message(conn, payload, llm)


@router.post('/ejecuciones/{run_id}/decision')
def post_agent_decision(
    run_id: int,
    payload: AgentDecisionInput,
    conn: sqlite3.Connection = Depends(get_db),
):
    return resolve_decision(conn, run_id, payload)


@router.get('/ejecuciones')
def get_agent_runs(
    sesion_id: str | None = None,
    estado: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    conn: sqlite3.Connection = Depends(get_db),
):
    return list_runs(conn, sesion_id=sesion_id, estado=estado, limit=limit)


@router.get('/ejecuciones/{run_id}')
def get_agent_run(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_db),
):
    return get_run(conn, run_id)


@router.get('/sesiones/{sesion_id}')
def get_agent_session(
    sesion_id: str,
    conn: sqlite3.Connection = Depends(get_db),
):
    return get_session_detail(conn, sesion_id)


@router.delete('/sesiones/{sesion_id}/foco')
def delete_agent_session_focus(
    sesion_id: str,
    conn: sqlite3.Connection = Depends(get_db),
):
    return clear_session_focus(conn, sesion_id)

"""Suite de regresión conversacional basada en `tests/fixtures/agent_golden.jsonl`."""
from __future__ import annotations

import pytest

from api.agent.schemas import AgentMessageInput
from api.agent.service import handle_message
from scripts.eval_agent import RecordedFakeLLM, evaluate_turn, load_golden, seed_eval_db


def _params():
    return [pytest.param(case, id=case['id']) for case in load_golden()]


@pytest.mark.parametrize('case', _params())
def test_golden_conversation(case, tmp_path):
    conn = seed_eval_db(tmp_path / 'golden.db')
    llm = RecordedFakeLLM()
    try:
        sesion_id = None
        prev_emp = None
        for idx, turn in enumerate(case['turnos'], 1):
            payload = AgentMessageInput(
                sesion_id=sesion_id,
                mensaje=turn['mensaje'],
                codigo_ticket=turn.get('codigo_ticket'),
            )
            res = handle_message(conn, payload, llm)
            sesion_id = res['sesion_id']
            ev = evaluate_turn(conn, turn['mensaje'], turn.get('esperado') or {}, res, prev_emp=prev_emp)
            prev_emp = ev['empleado'] or prev_emp
            assert ev['ok'], f"{case['id']} turno {idx}: {ev['failures']}"
    finally:
        conn.close()

"""Configuración por variables de entorno.

- MODEL_DIR: directorio del modelo dentro de clasificador-tickets-nlp (o ruta absoluta).
  Por defecto `artifacts/comparison_customers_v4` (plegado de tildes + quejas con negación). Para volver al
  modelo anterior: `MODEL_DIR=artifacts/comparison_customers_v3`.
- DB_PATH: base SQLite de tickets (por defecto `data/tickets.db` en este repositorio).
- ADMIN_PASSWORD: contraseña del administrador. Sin ella el inicio de sesión responde 503.
- SECRET_KEY: clave para firmar los tokens. Sin ella se genera una al iniciar (los tokens
  dejan de valer al reiniciar la API).
- UMBRAL_REVISION: opcional (0-1). Si se define, los tickets con confianza menor pasan a revisión
  manual. Es provisional: las probabilidades no están calibradas.
- AGENT_OLLAMA_URL: URL base de Ollama local (por defecto `http://127.0.0.1:11434`).
- AGENT_LLM_MODEL: modelo local de Ollama (por defecto `qwen2.5:3b`).
- AGENT_LLM_TIMEOUT: timeout HTTP en segundos para Ollama (por defecto `45`).
- AGENT_KEEP_ALIVE: retención del modelo en RAM/VRAM (por defecto `30m`).
- AGENT_MAX_TOOL_CALLS: límite duro de herramientas por ejecución (por defecto `6`).
- AGENT_MAX_HISTORY_TURNS: máximo de mensajes recientes de la sesión para contexto (por defecto `6`).
- AGENT_ROUTER_HISTORY_USER_TURNS: máximo de mensajes del operador enviados al router (por defecto `3`).
- AGENT_FOCUS_TTL_TURNS: turnos sin referencia antes de soltar el ticket en foco (por defecto `6`).
- AGENT_ML_MIN_CONFIDENCE: confianza mínima del clasificador ML antes de activar segunda opinión (por defecto `0.60`).
- AGENT_ML_MIN_MARGIN: margen top1-top2 mínimo antes de activar segunda opinión (por defecto `0.20`).
- AGENT_SECOND_OPINION: `1` (defecto) para habilitar segunda opinión (léxico + LLM), `0` para desactivarla.
- AGENT_DRAFT_MAX_TOKENS: tope de tokens para la interpretación breve del LLM (por defecto `220`).
- AGENT_BATCH_MAX_TICKETS: máximo de tickets por lote en `triaje_lote` (por defecto `5`).
- AGENT_FAIL_CLASSIFIER: si es `1`/`true`, simula fallo controlado del servicio de predicción.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from src.models.train import ROOT

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve(value: str, base: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else base / path


def _threshold() -> float | None:
    raw = os.environ.get('UMBRAL_REVISION', '').strip()
    if not raw:
        return None
    value = float(raw)
    if not 0 < value < 1:
        raise ValueError('UMBRAL_REVISION debe estar entre 0 y 1.')
    return value


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    value = int(raw)
    if value < 1:
        raise ValueError(f'{name} debe ser un entero positivo.')
    return value


def _positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    value = float(raw)
    if value <= 0:
        raise ValueError(f'{name} debe ser mayor que 0.')
    return value


def _flag(name: str, default: str = '0') -> bool:
    return os.environ.get(name, default).strip().lower() in {'1', 'true', 'yes', 'si'}


@dataclass
class Settings:
    model_dir: Path = field(default_factory=lambda: _resolve(
        os.environ.get('MODEL_DIR', 'artifacts/comparison_customers_v4'), ROOT))
    db_path: Path = field(default_factory=lambda: _resolve(os.environ.get('DB_PATH', 'data/tickets.db'), BACKEND_ROOT))
    admin_password: str | None = field(default_factory=lambda: os.environ.get('ADMIN_PASSWORD') or None)
    secret_key: str = field(default_factory=lambda: os.environ.get('SECRET_KEY') or secrets.token_hex(32))
    review_threshold: float | None = field(default_factory=_threshold)
    token_ttl_seconds: int = 8 * 3600
    rate_limit_per_minute: int = 10
    human_manifest: Path = ROOT / 'data/raw/custom/human_evaluation_clients_manifest.json'
    agent_ollama_url: str = field(
        default_factory=lambda: os.environ.get('AGENT_OLLAMA_URL', 'http://127.0.0.1:11434').strip().rstrip('/'))
    agent_llm_model: str = field(default_factory=lambda: os.environ.get('AGENT_LLM_MODEL', 'qwen2.5:3b').strip())
    agent_llm_timeout: float = field(default_factory=lambda: _positive_float('AGENT_LLM_TIMEOUT', 45.0))
    agent_keep_alive: str = field(default_factory=lambda: os.environ.get('AGENT_KEEP_ALIVE', '30m').strip())
    agent_max_tool_calls: int = field(default_factory=lambda: _positive_int('AGENT_MAX_TOOL_CALLS', 6))
    agent_max_history_turns: int = field(default_factory=lambda: _positive_int('AGENT_MAX_HISTORY_TURNS', 6))
    agent_router_history_user_turns: int = field(
        default_factory=lambda: _positive_int('AGENT_ROUTER_HISTORY_USER_TURNS', 3))
    agent_focus_ttl_turns: int = field(default_factory=lambda: _positive_int('AGENT_FOCUS_TTL_TURNS', 6))
    agent_ml_min_confidence: float = field(default_factory=lambda: _positive_float('AGENT_ML_MIN_CONFIDENCE', 0.60))
    agent_ml_min_margin: float = field(default_factory=lambda: _positive_float('AGENT_ML_MIN_MARGIN', 0.20))
    agent_second_opinion: bool = field(default_factory=lambda: _flag('AGENT_SECOND_OPINION', '1'))
    agent_draft_max_tokens: int = field(default_factory=lambda: _positive_int('AGENT_DRAFT_MAX_TOKENS', 220))
    agent_batch_max_tickets: int = field(default_factory=lambda: _positive_int('AGENT_BATCH_MAX_TICKETS', 5))
    agent_fail_classifier: bool = field(default_factory=lambda: _flag('AGENT_FAIL_CLASSIFIER', '0'))

    @property
    def model_path(self) -> Path:
        return self.model_dir / 'pipeline.joblib'

    @property
    def report_path(self) -> Path:
        return self.model_dir / 'report.json'

    @property
    def human_path(self) -> Path:
        return self.model_dir / 'human_clients_report.json'

    @property
    def dataset_path(self) -> Path:
        return self.model_dir / 'dataset_stats.json'

    @property
    def test_path(self) -> Path:
        return self.model_dir / 'test_report.json'


settings = Settings()

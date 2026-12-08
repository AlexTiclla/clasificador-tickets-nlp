"""Cliente HTTP local para Ollama (sin dependencias externas, usando urllib.request)."""
from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.request
from typing import Any, Protocol

from api.config import settings

_CODE_FENCE = re.compile(r'^```(?:json)?\s*|\s*```$', re.IGNORECASE)


class LLMError(RuntimeError):
    """Error controlado al comunicarse con el modelo de lenguaje local."""


class LLMClient(Protocol):
    model_name: str

    def check_health(self) -> dict[str, Any]:
        ...

    def chat_json(self, messages: list[dict[str, str]], schema: dict[str, Any], max_tokens: int = 160) -> dict[str, Any]:
        ...

    def chat_text(self, messages: list[dict[str, str]], max_tokens: int = 240) -> str:
        ...


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = _CODE_FENCE.sub('', raw.strip()).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError('La respuesta JSON del modelo no es un objeto.')
    return parsed


class OllamaClient:
    """Cliente minimalista contra la API local de Ollama (`/api/tags` y `/api/chat`)."""

    def __init__(
        self,
        url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        keep_alive: str | None = None,
    ) -> None:
        self._url = url.rstrip('/') if url else None
        self._model = model
        self._timeout = timeout
        self._keep_alive = keep_alive
        self.last_done_reason: str | None = None

    @property
    def url(self) -> str:
        return (self._url or settings.agent_ollama_url).rstrip('/')

    @property
    def model_name(self) -> str:
        return self._model or settings.agent_llm_model

    @property
    def timeout(self) -> float:
        return self._timeout if self._timeout is not None else settings.agent_llm_timeout

    @property
    def keep_alive(self) -> str:
        return self._keep_alive if self._keep_alive is not None else settings.agent_keep_alive

    def check_health(self) -> dict[str, Any]:
        endpoint = f'{self.url}/api/tags'
        req = urllib.request.Request(endpoint, method='GET')
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                payload = json.loads(resp.read().decode('utf-8'))
            models = [m.get('name', '') for m in payload.get('models', []) if isinstance(m, dict) and m.get('name')]
            installed = self.model_name in models or f'{self.model_name}:latest' in models
            return {
                'disponible': True,
                'url': self.url,
                'modelo_configurado': self.model_name,
                'modelo_instalado': installed,
                'modelos_disponibles': models,
                'error': None if installed else f'El modelo «{self.model_name}» no está instalado en Ollama.',
            }
        except urllib.error.HTTPError as exc:
            detail = f'Ollama respondió HTTP {exc.code}.'
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
            detail = f'No se pudo conectar con Ollama en {self.url}.'
        except (ValueError, json.JSONDecodeError):
            detail = 'Respuesta inválida al consultar el estado de Ollama.'
        return {
            'disponible': False,
            'url': self.url,
            'modelo_configurado': self.model_name,
            'modelo_instalado': False,
            'modelos_disponibles': [],
            'error': detail,
        }

    def _post_chat(self, payload: dict[str, Any]) -> str:
        endpoint = f'{self.url}/api/chat'
        body = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode('utf-8', errors='ignore').strip()
            msg = f'Ollama devolvió HTTP {exc.code}.'
            if raw_err:
                try:
                    parsed = json.loads(raw_err)
                    if isinstance(parsed, dict) and parsed.get('error'):
                        msg = f"Ollama devolvió HTTP {exc.code}: {parsed['error']}"
                except json.JSONDecodeError:
                    msg = f'Ollama devolvió HTTP {exc.code}: {raw_err[:200]}'
            raise LLMError(msg) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise LLMError(f'Tiempo de espera agotado ({int(self.timeout)} s) al consultar Ollama.') from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise LLMError(f'Tiempo de espera agotado ({int(self.timeout)} s) al consultar Ollama.') from exc
            raise LLMError(f'No se pudo conectar con Ollama en {self.url}.') from exc
        except OSError as exc:
            raise LLMError(f'Error de red al comunicarse con Ollama: {exc}.') from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise LLMError('Ollama devolvió una respuesta que no es JSON válido.') from exc

        self.last_done_reason = data.get('done_reason') if isinstance(data, dict) else None
        message = data.get('message') if isinstance(data, dict) else None
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LLMError('Ollama devolvió una respuesta vacía.')
        return content.strip()

    def chat_json(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        max_tokens: int = 160,
    ) -> dict[str, Any]:
        payload = {
            'model': self.model_name,
            'messages': messages,
            'stream': False,
            'format': schema,
            'keep_alive': self.keep_alive,
            'options': {
                'temperature': 0,
                'num_predict': max_tokens,
            },
        }
        raw = self._post_chat(payload)
        try:
            return _parse_json_object(raw)
        except (ValueError, json.JSONDecodeError):
            retry_messages = [
                *messages,
                {'role': 'assistant', 'content': raw},
                {
                    'role': 'user',
                    'content': (
                        'Tu respuesta anterior no fue un objeto JSON válido según el esquema. '
                        'Responde únicamente con un objeto JSON válido sin texto ni bloques adicionales.'
                    ),
                },
            ]
            retry_payload = {**payload, 'messages': retry_messages}
            raw_retry = self._post_chat(retry_payload)
            try:
                return _parse_json_object(raw_retry)
            except (ValueError, json.JSONDecodeError) as exc:
                raise LLMError('El modelo local no devolvió un JSON válido tras reintentar.') from exc

    def chat_text(self, messages: list[dict[str, str]], max_tokens: int = 240) -> str:
        payload = {
            'model': self.model_name,
            'messages': messages,
            'stream': False,
            'keep_alive': self.keep_alive,
            'options': {
                'temperature': 0.2,
                'num_predict': max_tokens,
            },
        }
        return self._post_chat(payload)

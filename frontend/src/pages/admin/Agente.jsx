import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { notifyChange, request } from '../../api.js'
import Markdown from '../../components/Markdown.jsx'
import { ErrorBox, Icon, Loading, PageHeader, dateTime, integer, percent, useResource } from '../../components/ui.jsx'

const QUICK_PROMPTS = [
  {
    label: 'Revisión manual y carga',
    text: 'Muéstrame los tickets en revisión manual y la carga actual por área',
  },
  {
    label: 'Listar tickets abiertos',
    text: 'Lista los tickets abiertos',
  },
  {
    label: 'Clasificar texto libre',
    text: 'Clasifica: Necesito una copia de mi factura de compra',
  },
  {
    label: 'Triaje por lote (nuevos)',
    text: 'Propón asignaciones para los tickets nuevos',
  },
  {
    label: 'Fuera de alcance',
    text: 'Escribe un código en Python para ordenar una lista',
  },
]

const ROUTE_LABELS = {
  triaje_ticket: 'Triaje de ticket',
  ajustar_propuesta: 'Ajustar propuesta',
  consulta_operativa: 'Consulta operativa',
  pedir_informacion: 'Pedir información',
  fuera_de_alcance: 'Fuera de alcance',
  error: 'Error',
}

const SUBROUTE_LABELS = {
  ajustar_propuesta: 'Ajuste de propuesta',
  referencia_foco: 'Referencia al foco',
  referencia_confirmacion: 'Confirmación de ticket',
  grounding_aclaracion: 'Aclaración de entidad',
  triaje_lote: 'Triaje por lote',
  saludo: 'Saludo (pre-router)',
  prerouter: 'Pre-router',
  sin_foco: 'Sin foco activo',
  decision_chat: 'Decisión por chat',
}

const ORIGIN_LABELS = {
  ml: 'Clasificador ML',
  operador: 'Indicado por operador',
  consenso: 'Consenso léxico + LLM',
  llm: 'Segunda opinión LLM',
}

const RUN_STATE_LABELS = {
  completado: 'Completado',
  esperando_info: 'Esperando info',
  esperando_aprobacion: 'Esperando aprobación',
  aprobado: 'Aprobado',
  corregido: 'Corregido',
  rechazado: 'Rechazado',
  fuera_de_alcance: 'Fuera de alcance',
  error_modelo: 'Error del modelo ML',
  error_llm: 'Error de Ollama',
}

function ApprovalCard({ run, areas, onResolved }) {
  const prop = run.propuesta
  const [areaId, setAreaId] = useState(String(prop.area_id || ''))
  const [empleadoId, setEmpleadoId] = useState(prop.empleado_id ? String(prop.empleado_id) : '')
  const [nota, setNota] = useState(prop.nota_sugerida || '')
  const [employees, setEmployees] = useState(prop.candidatos_empleados || [])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  useEffect(() => {
    setAreaId(String(prop.area_id || ''))
    setEmpleadoId(prop.empleado_id ? String(prop.empleado_id) : '')
    setNota(prop.nota_sugerida || '')
    setEmployees(prop.candidatos_empleados || [])
    setErr('')
  }, [run.id, prop])

  useEffect(() => {
    if (!areaId) { setEmployees([]); return }
    let alive = true
    request('/admin/empleados', { params: { area_id: Number(areaId) } })
      .then((list) => {
        if (!alive) return
        const active = list.filter((e) => e.activo).sort((a, b) => a.tickets_abiertos - b.tickets_abiertos || a.nombre.localeCompare(b.nombre))
        setEmployees(active)
        setEmpleadoId((prev) => (active.some((e) => String(e.id) === prev) ? prev : (active[0] ? String(active[0].id) : '')))
      })
      .catch(() => { if (alive) setEmployees([]) })
    return () => { alive = false }
  }, [areaId])

  const edited = (
    Number(areaId) !== Number(prop.area_id) ||
    String(empleadoId || '') !== String(prop.empleado_id || '') ||
    nota.trim() !== (prop.nota_sugerida || '').trim()
  )
  const probs = useMemo(() => Object.entries(prop.probabilidades || {}).sort((a, b) => b[1] - a[1]), [prop.probabilidades])
  const senales = prop.senales || {}
  const alertas = prop.alertas || []
  const originLabel = ORIGIN_LABELS[prop.origen_area] || prop.origen_area || 'Clasificador ML'

  async function decide(accion) {
    setBusy(true); setErr('')
    try {
      const body = accion === 'rechazar'
        ? { accion: 'rechazar', nota: nota.trim() || undefined }
        : accion === 'corregir'
          ? { accion: 'corregir', area_id: Number(areaId), empleado_id: empleadoId ? Number(empleadoId) : null, nota: nota.trim() || null }
          : { accion: 'aprobar', nota: nota.trim() || null }
      const result = await request(`/admin/agente/ejecuciones/${run.id}/decision`, { method: 'POST', body })
      notifyChange()
      onResolved(result)
    } catch (e) {
      setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  return <div className="hitl-card" role="region" aria-label="Propuesta pendiente de aprobación humana">
    <div className="hitl-head">
      <div>
        <span className="overline">PATRÓN 9 · HUMAN IN THE LOOP · RUN #{run.id}</span>
        <h4>Propuesta para {prop.codigo} · {prop.cliente_nombre}</h4>
      </div>
      <div className="hitl-badges">
        <span className={`agent-badge origin-badge origin-${prop.origen_area || 'ml'}`}>
          Origen: {originLabel}
        </span>
        {prop.reemplaza_run && (
          <span className="agent-badge replaced-pill">Reemplaza #{prop.reemplaza_run}</span>
        )}
        <span className="agent-badge state-esperando_aprobacion">Requiere confirmación</span>
      </div>
    </div>

    <blockquote className="ticket-message">{prop.mensaje_ticket}</blockquote>

    {alertas.length > 0 && <div className="hitl-alerts" role="status">
      {alertas.map((msg, idx) => <div key={idx} className="hitl-alert-row">
        <strong>Aviso:</strong> <span>{msg}</span>
      </div>)}
    </div>}

    <div className="hitl-meta">
      <div>
        <span className="muted small">Clasificador ML:</span>{' '}
        <strong>{prop.etiqueta_predicha || 'Aclaración requerida'}</strong>{' '}
        {prop.confianza != null && <span className="muted small">({percent(prop.confianza)})</span>}
      </div>
      <div className="guide-pill">
        <Icon name="book" size={14}/>
        <span>
          <strong>{prop.guia_codigo}</strong> · {prop.guia_titulo}
          {prop.guia_coincidencia === 'baja' && ' (guía general)'}
        </span>
      </div>
    </div>

    {(senales.lexico || senales.llm) && <div className="hitl-signals">
      {senales.lexico && <div className="signal-chip">
        <span className="muted small">Léxico guías:</span>{' '}
        <strong>{senales.lexico.area_top || 'Sin empate claro'}</strong>
        {senales.lexico.score_top > 0 && <span className="muted small"> (pts: {senales.lexico.score_top})</span>}
      </div>}
      {senales.llm && <div className="signal-chip signal-llm">
        <span className="muted small">Segunda opinión LLM:</span>{' '}
        <strong>{senales.llm.area}</strong>
        {senales.llm.justificacion && <span className="muted small"> — {senales.llm.justificacion}</span>}
      </div>}
    </div>}

    {probs.length > 0 && <div className="ranking compact">
      {probs.map(([name, value]) => <div className="rank-row" key={name}>
        <span>{name}</span>
        <div className="rank-bar"><i style={{ width: `${value * 100}%` }}/></div>
        <b>{percent(value)}</b>
      </div>)}
    </div>}

    <div className="action-grid">
      <label className="field">
        <span>Área destino</span>
        <select value={areaId} disabled={busy} onChange={(e) => setAreaId(e.target.value)}>
          {areas.filter((a) => a.activa).map((a) => <option key={a.id} value={a.id}>{a.nombre}</option>)}
        </select>
      </label>
      <label className="field">
        <span>Empleado asignado</span>
        <select value={empleadoId} disabled={busy || !areaId} onChange={(e) => setEmpleadoId(e.target.value)}>
          <option value="">Sin asignar empleado</option>
          {employees.map((e) => <option key={e.id} value={e.id}>{e.nombre} · {integer(e.tickets_abiertos)} abiertos</option>)}
        </select>
      </label>
    </div>

    <label className="field">
      <span>Nota interna ({nota.length}/500)</span>
      <textarea className="short" maxLength={500} value={nota} disabled={busy} onChange={(e) => setNota(e.target.value)}/>
    </label>

    <ErrorBox error={err}/>

    <div className="hitl-actions">
      <button
        type="button"
        className="primary-button"
        disabled={busy || !areaId}
        onClick={() => decide(edited ? 'corregir' : 'aprobar')}
      >
        <Icon name="check" size={16}/>
        <span>{busy ? 'Aplicando…' : edited ? 'Aplicar corrección' : 'Aprobar tal cual'}</span>
      </button>
      <button type="button" className="secondary-button danger-outline" disabled={busy} onClick={() => decide('rechazar')}>
        Rechazar
      </button>
      <Link className="text-link" to={`/admin/tickets?id=${prop.ticket_id}`}>Ver ticket</Link>
      <span className="muted small">También puedes aprobar escribiendo «sí, apruébalo» en el chat.</span>
    </div>
  </div>
}

export default function Agente() {
  const [params, setParams] = useSearchParams()
  const preloadedTicket = params.get('ticket') || ''

  const health = useResource(() => request('/admin/agente/health'))
  const areas = useResource(() => request('/admin/areas'))
  const history = useResource(() => request('/admin/agente/ejecuciones', { params: { limit: 12 } }))

  const [sessionId, setSessionId] = useState(null)
  const [sessionContext, setSessionContext] = useState(null)
  const [suggestions, setSuggestions] = useState([])
  const [messages, setMessages] = useState([])
  const [activeRun, setActiveRun] = useState(null)
  const [inspectedRun, setInspectedRun] = useState(null)
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [sendError, setSendError] = useState('')
  const threadEndRef = useRef(null)

  useEffect(() => {
    if (preloadedTicket) {
      setInput(`Analiza y propone asignación para el ticket ${preloadedTicket}`)
    }
  }, [preloadedTicket])

  useEffect(() => {
    threadEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }, [messages.length, activeRun?.id, suggestions.length])

  const sendMessage = useCallback(async (textOverride, ticketOverride) => {
    const text = (textOverride ?? input).trim()
    if (!text || busy) return
    setBusy(true); setSendError('')
    try {
      const body = { mensaje: text }
      if (sessionId) body.sesion_id = sessionId
      const tk = ticketOverride !== undefined ? ticketOverride : (preloadedTicket && text.includes(preloadedTicket) ? preloadedTicket : null)
      if (tk) body.codigo_ticket = tk
      const res = await request('/admin/agente/mensaje', { method: 'POST', body })
      setSessionId(res.sesion_id)
      setMessages(res.mensajes)
      setActiveRun(res.run)
      setInspectedRun(res.run)
      setSessionContext(res.contexto || null)
      setSuggestions(res.sugerencias || res.run?.sugerencias || [])
      setInput('')
      if (res.run?.estado === 'aprobado' || res.run?.estado === 'corregido') {
        notifyChange()
      }
      history.reload()
    } catch (e) {
      setSendError(e.message)
    } finally {
      setBusy(false)
    }
  }, [busy, history, input, preloadedTicket, sessionId])

  async function clearFocusChip() {
    if (!sessionId || busy) return
    setSendError('')
    try {
      const res = await request(`/admin/agente/sesiones/${sessionId}/foco`, { method: 'DELETE' })
      setSessionContext(res.contexto || null)
    } catch (e) {
      setSendError(e.message)
    }
  }

  function resetSession() {
    setSessionId(null)
    setSessionContext(null)
    setSuggestions([])
    setMessages([])
    setActiveRun(null)
    setInspectedRun(null)
    setInput('')
    setSendError('')
    if (preloadedTicket) {
      const next = new URLSearchParams(params)
      next.delete('ticket')
      setParams(next, { replace: true })
    }
  }

  function handleResolved(result) {
    setActiveRun(result.run)
    setInspectedRun(result.run)
    setMessages(result.mensajes)
    if (result.contexto) setSessionContext(result.contexto)
    setSuggestions(result.sugerencias || [])
    history.reload()
  }

  function inspectHistoryRun(item) {
    setInspectedRun(item)
    if (item.estado === 'esperando_aprobacion' && item.propuesta) {
      setActiveRun(item)
    }
  }

  const ollama = health.data?.ollama
  const ollamaReady = Boolean(ollama?.disponible && ollama?.modelo_instalado)
  const classifierReady = Boolean(health.data?.clasificador_disponible)
  const traceRun = inspectedRun || activeRun
  const focusTicket = sessionContext?.ticket_foco
  const groundingInfo = traceRun?.contexto_entrada?.grounding
  const descartes = groundingInfo?.descartes || []

  return <section className="section agent-page">
    <PageHeader
      kicker="COPILOTO OPERATIVO V2"
      title="Agente IA de Triaje y Asignación"
      actions={<>
        <button type="button" className="secondary-button small" onClick={health.reload}>
          <Icon name="refresh" size={14}/> Comprobar servicios
        </button>
        <button type="button" className="secondary-button small" onClick={resetSession}>
          <Icon name="plus" size={14}/> Nueva sesión
        </button>
      </>}
    >
      Combina enrutamiento v2 con memoria de sesión y grounding (Patrón 7), herramientas conectadas al clasificador ML y SQLite (Patrón 1), segunda opinión encadenada (Patrón 4), triaje por lote (Patrones 5 y 8) y aprobación humana por tarjeta o chat (Patrón 9).
    </PageHeader>

    <div className="agent-status-bar">
      <div className="agent-pill">
        <span className={`status-dot ${health.loading ? '' : ollamaReady ? 'online' : 'offline'}`}/>
        <strong>Ollama:</strong>{' '}
        {health.loading ? 'Comprobando…' : ollamaReady
          ? `${ollama.modelo_configurado} listo`
          : (ollama?.error || 'Desconectado')}
      </div>
      <div className="agent-pill">
        <span className={`status-dot ${health.loading ? '' : classifierReady ? 'online' : 'offline'}`}/>
        <strong>Clasificador ML:</strong>{' '}
        {health.loading ? 'Comprobando…' : classifierReady ? 'Pipeline activo' : 'No disponible'}
      </div>
      {health.data?.limites && <div className="agent-pill muted">
        Límite: {health.data.limites.max_tool_calls} herramientas · timeout {health.data.limites.timeout_segundos} s
        {health.data.limites.second_opinion ? ' · 2da opinión activa' : ''}
      </div>}
    </div>

    <ErrorBox error={health.error} onRetry={health.reload}/>

    <div className="workspace-grid agent-grid">
      {/* Columna izquierda: Conversación + Human in the loop */}
      <div className="detail-card agent-chat-card">
        <div className="card-head">
          <span className="icon-box lavender"><Icon name="spark" size={19}/></span>
          <div>
            <h3>Conversación operativa</h3>
            <p>{sessionId ? `Sesión ${sessionId.slice(0, 8)}…` : 'Inicia un triaje, una consulta operativa o prueba un escenario rápido.'}</p>
          </div>
        </div>

        {preloadedTicket && !sessionId && <div className="alert info with-action">
          <span>Ticket <strong>{preloadedTicket}</strong> precargado desde la bandeja.</span>
          <button
            type="button"
            className="secondary-button small"
            disabled={busy}
            onClick={() => sendMessage(`Analiza y propone asignación para el ticket ${preloadedTicket}`, preloadedTicket)}
          >
            Analizar {preloadedTicket}
          </button>
        </div>}

        {focusTicket && <div className="agent-focus-bar" role="status" aria-label="Ticket en foco de la sesión">
          <span className="focus-chip">
            <span>Ticket en foco: <strong>{focusTicket.codigo}</strong></span>
            <button
              type="button"
              className="focus-clear-btn"
              onClick={clearFocusChip}
              disabled={busy}
              title="Soltar ticket en foco"
              aria-label={`Quitar ${focusTicket.codigo} del foco`}
            >
              ✕
            </button>
          </span>
          {sessionContext?.propuesta_pendiente_run && (
            <span className="muted small">Propuesta pendiente #{sessionContext.propuesta_pendiente_run}</span>
          )}
        </div>}

        <div className="agent-quick-chips" role="group" aria-label="Pruebas rápidas">
          {QUICK_PROMPTS.map((q) => <button
            key={q.label}
            type="button"
            className="filter-chip"
            disabled={busy}
            onClick={() => sendMessage(q.text, null)}
          >
            {q.label}
          </button>)}
        </div>

        <div className="agent-thread" aria-live="polite">
          {messages.length === 0 && <div className="agent-empty">
            <Icon name="message" size={22}/>
            <strong>Listo para asistir en el triaje</strong>
            <p>Indica un código <code>TK-2026-000012</code> o <code>ticket 12</code>, pega un mensaje de cliente o consulta la carga operativa.</p>
          </div>}
          {messages.map((m) => <div key={m.id} className={`chat-bubble role-${m.rol}`}>
            <div className="chat-meta">
              <strong>{m.rol === 'usuario' ? 'Operador' : 'Agente IA'}</strong>
              <span>{dateTime(m.creado_en)}</span>
            </div>
            {m.rol === 'usuario' ? <p>{m.contenido}</p> : <Markdown content={m.contenido}/>}
          </div>)}
          {busy && <Loading label="Ejecutando enrutador y herramientas locales…"/>}
          <div ref={threadEndRef}/>
        </div>

        {suggestions.length > 0 && !busy && <div className="agent-suggestions" role="group" aria-label="Respuestas rápidas sugeridas">
          <span className="muted small">Sugerencias:</span>
          {suggestions.map((s, idx) => <button
            key={`${s.label}-${idx}`}
            type="button"
            className="suggestion-chip"
            disabled={busy}
            onClick={() => sendMessage(s.mensaje, null)}
          >
            {s.label}
          </button>)}
        </div>}

        {activeRun?.estado === 'esperando_aprobacion' && activeRun.propuesta && (
          <ApprovalCard run={activeRun} areas={areas.data || []} onResolved={handleResolved}/>
        )}

        <ErrorBox error={sendError}/>

        <form className="agent-form" onSubmit={(e) => { e.preventDefault(); sendMessage() }}>
          <textarea
            className="agent-input"
            value={input}
            maxLength={2000}
            disabled={busy}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); sendMessage() } }}
            placeholder="Ej.: Analiza el ticket 12, asígnalo a Camila Torres, propón otro empleado o escribe «sí, apruébalo»…"
            aria-label="Mensaje para el agente"
          />
          <div className="agent-form-footer">
            <span className="muted small">{input.length} / 2000 · Ctrl+Enter para enviar</span>
            <button type="submit" className="primary-button" disabled={busy || !input.trim()}>
              <Icon name="send" size={15}/>
              <span>{busy ? 'Procesando…' : 'Enviar'}</span>
            </button>
          </div>
        </form>
      </div>

      {/* Columna derecha: Traza en vivo e historial */}
      <div className="agent-side">
        <div className="detail-card agent-trace-card">
          <div className="detail-header">
            <div>
              <span className="overline">OBSERVABILIDAD Y TRAZA</span>
              <h3>{traceRun ? `Ejecución #${traceRun.id}` : 'Sin ejecución seleccionada'}</h3>
            </div>
            {traceRun && <span className="muted small nowrap">{integer(traceRun.latencia_ms)} ms</span>}
          </div>

          {!traceRun ? <p className="muted small">Envía una solicitud o selecciona una corrida del historial para inspeccionar la ruta, el grounding, las herramientas ejecutadas y su resultado.</p> : <>
            <div className="trace-badges">
              <span className="agent-badge route-badge">
                Ruta: {ROUTE_LABELS[traceRun.ruta_seleccionada] || traceRun.ruta_seleccionada}
              </span>
              {traceRun.subruta && <span className="agent-badge subroute-badge">
                {SUBROUTE_LABELS[traceRun.subruta] || traceRun.subruta}
              </span>}
              <span className={`agent-badge state-${traceRun.estado}`}>
                {RUN_STATE_LABELS[traceRun.estado] || traceRun.estado}
              </span>
              {traceRun.contexto_entrada?.truncado && (
                <span className="agent-badge state-esperando_info">Texto truncado</span>
              )}
            </div>

            <div className="trace-limits">
              <span>Herramientas: <strong>{traceRun.llamadas_herramientas} / {traceRun.max_llamadas}</strong></span>
              <span>Modelo: <strong>{traceRun.modelo_llm}</strong></span>
              {traceRun.version_prompt && <span>Prompt: <strong>{traceRun.version_prompt}</strong></span>}
            </div>

            {traceRun.error && <div className="alert error" role="alert">
              <strong>Error registrado:</strong> {traceRun.error}
            </div>}

            {(traceRun.decision_router || groundingInfo) && <div className="trace-section">
              <h4>Router y grounding</h4>
              {descartes.length > 0 && <div className="trace-discards">
                {descartes.map((d, idx) => <span key={idx} className="discard-pill">
                  Descartado {d.campo}: «{d.valor}» ({d.motivo})
                </span>)}
              </div>}
              {groundingInfo && (groundingInfo.area || groundingInfo.empleado || groundingInfo.area_filtro) && (
                <div className="trace-accepted">
                  {groundingInfo.area && <span className="accepted-pill">Área aceptada: {groundingInfo.area}</span>}
                  {groundingInfo.empleado && <span className="accepted-pill">Empleado aceptado: {groundingInfo.empleado}</span>}
                  {groundingInfo.area_filtro && <span className="accepted-pill">Filtro área: {groundingInfo.area_filtro}</span>}
                </div>
              )}
              <details className="trace-json-details">
                <summary>Ver decisión cruda del router y contexto</summary>
                <pre>{JSON.stringify({
                  decision_router: traceRun.decision_router,
                  contexto_entrada: traceRun.contexto_entrada,
                }, null, 2)}</pre>
              </details>
            </div>}

            <div className="trace-section">
              <h4>Herramientas ejecutadas</h4>
              {traceRun.herramientas.length === 0 ? (
                <p className="muted small">Ninguna herramienta invocada (0 / {traceRun.max_llamadas}).</p>
              ) : <ol className="tool-trace-list">
                {traceRun.herramientas.map((t, idx) => <li key={`${t.nombre}-${idx}`} className={`tool-item ${t.ok ? 'ok' : 'fail'}`}>
                  <div className="tool-head">
                    <strong>{t.nombre}</strong>
                    <div className="tool-meta">
                      <span className={`tool-status ${t.ok ? 'ok' : 'fail'}`}>{t.ok ? 'OK' : 'Error'}</span>
                      <span className="muted small">{t.ms} ms</span>
                    </div>
                  </div>
                  <details>
                    <summary>Ver argumentos y salida</summary>
                    <pre>{JSON.stringify({ args: t.args, resultado: t.resultado, error: t.error }, null, 2)}</pre>
                  </details>
                </li>)}
              </ol>}
            </div>

            {traceRun.decision_humana && <div className="trace-section">
              <h4>Decisión humana registrada</h4>
              <div className="decision-summary">
                <strong>Acción: {traceRun.decision_humana.accion}</strong>
                {traceRun.decision_humana.canal && <span> · Canal: {traceRun.decision_humana.canal}</span>}
                {traceRun.decision_humana.area_nombre && <span> · Área: {traceRun.decision_humana.area_nombre}</span>}
                {traceRun.decision_humana.empleado_nombre && <span> · Empleado: {traceRun.decision_humana.empleado_nombre}</span>}
                {traceRun.decision_humana.por_run && <span> · Reemplazada por #{traceRun.decision_humana.por_run}</span>}
                {traceRun.decision_humana.resuelto_en && <small>{dateTime(traceRun.decision_humana.resuelto_en)}</small>}
              </div>
            </div>}
          </>}
        </div>

        <div className="detail-card agent-history-card">
          <div className="detail-header">
            <div>
              <span className="overline">REGISTRO SQLITE</span>
              <h3>Ejecuciones recientes</h3>
            </div>
            <button type="button" className="icon-button" onClick={history.reload} aria-label="Actualizar historial">
              <Icon name="refresh" size={16}/>
            </button>
          </div>
          <ErrorBox error={history.error} onRetry={history.reload}/>
          {history.loading && !history.data ? <Loading label="Cargando historial…"/> : (
            history.data?.items?.length ? <ul className="run-history-list">
              {history.data.items.map((item) => <li key={item.id}>
                <button
                  type="button"
                  className={`run-history-item${traceRun?.id === item.id ? ' active' : ''}`}
                  onClick={() => inspectHistoryRun(item)}
                >
                  <div className="run-history-top">
                    <strong>#{item.id} · {ROUTE_LABELS[item.ruta_seleccionada] || item.ruta_seleccionada}</strong>
                    <span className={`agent-badge small state-${item.estado}`}>
                      {RUN_STATE_LABELS[item.estado] || item.estado}
                    </span>
                  </div>
                  <p>{item.entrada}</p>
                  <small>{dateTime(item.creado_en)} · {item.llamadas_herramientas}/{item.max_llamadas} tools · {integer(item.latencia_ms)} ms</small>
                </button>
              </li>)}
            </ul> : <p className="muted small">Todavía no hay ejecuciones registradas.</p>
          )}
        </div>
      </div>
    </div>
  </section>
}

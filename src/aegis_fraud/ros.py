"""Spanish internal investigation dossier. No external resources or submissions."""

from collections import defaultdict
from datetime import datetime
from html import escape
from typing import Literal

import networkx as nx
from fastapi import HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse

from .features import LOCAL
from .schema import CaseReport, Factor

type Export = Literal["json", "html"]
ACTIONS = {"allow": "Aprobar", "challenge": "Solicitar verificación adicional", "block": "Bloquear"}
REASONS = {
    "accessibility_overlay_active": "El banco detectó una superposición sospechosa en el pago.",
    "qr_payload_mismatch": "Los datos del QR difieren de la orden verificada. Posible quishing.",
    "is_new_ip_country": "La sesión proviene de un país de IP nuevo para el cliente.",
    "qr_baiting": "QR cerca del límite diario a cuenta nueva de noche o en fin de semana.",
    "threshold_probing": "Montos crecientes desde la misma cuenta y dispositivo.",
    "payday_drain": "Primer pago a cuenta reciente con vaciado alto en una fecha de pago.",
    "velocity": "Se alcanzó el límite de intentos en la ventana de velocidad.",
    "multi_hop": "Cadena rápida de tres saltos con montos comparables.",
    "rapid_forwarding": "Reenvío tras recibir fondos de al menos tres cuentas.",
    "device_amount": "Dispositivo nuevo y monto al menos seis veces superior a la mediana.",
    "smurfing": "Pagos pequeños similares superaron los límites de fraccionamiento.",
    "fan_out": "Dispersión hacia tres o más destinos tras recibir fondos.",
    "medium_risk": "Puntaje dentro de la franja de verificación adicional.",
    "smishing_drain": "Dispositivo habitual, primer envío y vaciado elevado del saldo.",
}


def bob(minor: int) -> str:
    return "BOB " + f"{minor / 100:,.2f}".translate(str.maketrans(".,", ",."))


def local(at: datetime) -> str:
    return at.astimezone(LOCAL).isoformat()


def explain(factor: Factor, case: CaseReport) -> str:
    name = factor.code
    v = case.feature_values.get(name, 0)
    return {
        "amount_bob": "Importe de " + bob(case.transaction.amount_minor),
        "amount_ratio": f"El importe equivale a {v:.2f} veces la mediana reciente."
        if case.feature_values.get("history_size")
        else "Sin referencia de importes previos.",
        "qr": "Transferencia QR" if v else "Transferencia bancaria",
        "night": "Horario de madrugada" if v else "Fuera de la madrugada",
        "unfamiliar_device": "Dispositivo nuevo"
        if v
        else (
            "Dispositivo habitual"
            if case.feature_values.get("history_size")
            else "Sin historial de dispositivos"
        ),
        "first_payment": "Primer pago a este destino" if v else "Destino conocido",
        "history_size": f"{v:g} pagos recientes en el perfil",
        "outgoing_2m": f"{v:g} intentos anteriores en dos minutos",
        "payee_sources_10m": f"El destino recibió fondos de {v:g} cuentas en diez minutos.",
        "sender_sources_10m": f"El origen recibió fondos de {v:g} cuentas en diez minutos.",
        "young_payee": "Antigüedad desconocida"
        if v < 0
        else (
            "Cuenta destino de menos de una semana" if v else "Cuenta destino de una semana o más"
        ),
        "unusual_hour": "Hora atípica para el cliente" if v else "Sin anomalía horaria confirmada",
        "drain_10m": f"Salida acumulada del {v:.1%} del saldo en diez minutos"
        if v >= 0
        else "Saldo previo desconocido",
        "fan_out": f"{v:g} destinos tras recibir fondos",
        "chain": "Cadena de tres saltos" if v else "Sin cadena rápida de tres saltos",
        "payee_attempts": f"{v:g} cuentas intentaron pagar a este destino",
        "split_sources": f"{v:g} remitentes de pagos pequeños similares",
        "split_total_bob": "Pagos similares por " + bob(round(v * 100)),
        "forwarding_ratio": f"Reenvío del {v:.1%} de ingresos netos recientes"
        if v >= 0
        else "Sin ingresos netos recientes",
    }.get(name, "Factor del modelo")


def diagram(case: CaseReport, labels: dict[str, str]) -> str:
    tx = case.transaction
    graph: nx.DiGraph[str] = nx.DiGraph()
    graph.add_nodes_from(labels)
    graph.add_edges_from((e.sender, e.recipient) for e in case.graph.settlements)
    graph.add_edge(tx.sender, tx.recipient)
    # Keep the complete edge register even when a drawing would be unreadable.
    if len(labels) > 60:
        return "<p>Red extensa. Consulte el registro completo de conexiones.</p>"
    distances = nx.single_source_shortest_path_length(graph.to_undirected(), tx.recipient)
    columns: dict[int, list[str]] = defaultdict(list)
    for node in labels:
        columns[distances[node]].append(node)
    width, height = 180 * len(columns), max(180, 70 * max(map(len, columns.values())))
    pos = {
        node: (width - 90 - 180 * k, height * (i + 1) // (len(group) + 1))
        for k, group in columns.items()
        for i, node in enumerate(group)
    }
    svg = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Trazabilidad de fondos">',
        '<defs><marker id="a" markerWidth="7" markerHeight="7" refX="6" refY="3"',
        ' orient="auto"><path d="M0 0L6 3L0 6Z" fill="#284b65"/></marker></defs>',
    ]

    def line(a: str, b: str, proposed: bool) -> str:
        x, y = pos[a]
        u, v = pos[b]
        dx, dy = u - x, v - y
        scale = 1 / max(abs(dx) / 36, abs(dy) / 17)
        style = 'stroke="#b85916" stroke-dasharray="6 4"' if proposed else 'stroke="#187c73"'
        return (
            f'<path d="M{x} {y} L{u - dx * scale} {v - dy * scale}" {style} '
            'stroke-width="2" marker-end="url(#a)"/>'
        )

    svg.extend(line(e.sender, e.recipient, False) for e in case.graph.settlements)
    svg.append(line(tx.sender, tx.recipient, True))
    for node, (x, y) in pos.items():
        svg.append(
            f'<rect x="{x - 35}" y="{y - 16}" width="70" height="32" rx="8" '
            f'fill="#e2eef6"/><text x="{x}" y="{y + 5}" text-anchor="middle">'
            f"{labels[node]}</text>"
        )
    return "".join(svg) + "</svg>"


TITLE = "Clasificación Regulatoria Preliminar (Uso Interno Oficial de Cumplimiento)"
SUGGESTION = "Art. 185 Bis CP - Estafas y otras defraudaciones / Fraude Digital"
LEGAL_NOTE = (
    "Hipótesis de trabajo. El art. 185 bis del Código Penal se refiere a la legitimación "
    "de ganancias ilícitas. La posible estafa debe evaluarse por separado (art. 335). "
    "La alerta técnica no acredita un delito ni determina la obligación de reportar."
)
NOTICE = (
    "Uso interno y confidencial. Este reporte constituye un insumo técnico interno sujeto "
    "a validación del Oficial de Cumplimiento (Funcionario Responsable) para su eventual "
    "remisión confidencial a la UIF mediante el canal autorizado. No se ha remitido a la UIF."
)


def flag(value: bool | None) -> str:
    return "Sin dato" if value is None else ("Sí" if value else "No")


def dossier(case: CaseReport | None, format: Export) -> Response:
    if not case:
        raise HTTPException(404, "Operación desconocida")
    tx, s, g = case.transaction, case.score, case.graph
    labels = {node: f"C{i:02d}" for i, node in enumerate(g.accounts, 1)}
    reasons = list(
        dict.fromkeys(
            REASONS[r.code] for r in s.triggered_rules + s.challenge_reasons + s.bolivia.signals
        )
    )
    mode_note = (
        "Modo sombra. Solo se registró la recomendación."
        if s.mode == "shadow"
        else "Evaluación activa."
    )
    factors = [
        {"factor": explain(f, case), "aporte_log_odds": f.log_odds_contribution}
        for f in s.top_model_factors
    ]
    edges = [
        {
            "id": e.transaction_id,
            "origen": labels[e.sender],
            "destino": labels[e.recipient],
            "monto": bob(e.amount_minor),
            "liquidada": local(e.settled_at),
        }
        for e in g.settlements
    ]
    scope = "Nacional (Bolivia), por confirmar" if tx.department else "Por determinar"
    classification = {
        "titulo": TITLE,
        "delito_precedente_sugerido": SUGGESTION,
        "nota_juridica": LEGAL_NOTE,
        "alcance_geografico": scope,
        "departamento": tx.department,
        "integridad": {
            "algoritmo": "SHA-256",
            "verificada": case.chain_verified,
            "secuencia": case.score_sequence,
            "prev_hash": case.prev_hash,
            "record_hash": case.record_hash,
        },
        "aviso_cumplimiento": NOTICE,
    }
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    }
    if format == "json":
        headers["Content-Disposition"] = f'attachment; filename="ROS-{tx.transaction_id}.json"'
        return JSONResponse(
            {
                "version": "1.0",
                "aviso": NOTICE,
                "clasificacion_regulatoria_preliminar": classification,
                "telemetria": {
                    "is_new_ip_country": tx.is_new_ip_country,
                    "accessibility_overlay_active": tx.accessibility_overlay_active,
                    "qr_payload_mismatch": tx.qr_payload_mismatch,
                },
                "operacion": {
                    "id": tx.transaction_id,
                    "hora_bolivia": local(tx.timestamp),
                    "monto": bob(tx.amount_minor),
                    "canal": "QR" if tx.channel == "qr" else "Transferencia bancaria",
                    "origen": labels[tx.sender],
                    "destino": labels[tx.recipient],
                    "dispositivo": tx.device,
                },
                "decision": ACTIONS[s.decision],
                "modo": s.mode,
                "recomendacion": ACTIONS[s.recommendation],
                "calendario": s.bolivia.calendar,
                "puntaje": s.model_score,
                "umbral_bloqueo": s.threshold,
                "umbral_verificacion": s.challenge_threshold,
                "modelo": s.model_version,
                "version_politica": s.policy_version,
                "secuencia": case.score_sequence,
                "reglas": reasons,
                "factores_treeshap": factors,
                "grafo": {
                    "desde_exclusivo": local(g.start_exclusive),
                    "hasta": local(g.end_inclusive),
                    "cuentas": {label: node for node, label in labels.items()},
                    "liquidaciones": edges,
                },
            },
            headers=headers,
        )
    rules = "".join(f"<li>{escape(r)}</li>" for r in reasons) or "<li>Sin reglas activadas</li>"
    items = (
        "".join(
            f"<li>{escape(explain(f, case))} · +{f.log_odds_contribution or 0:.3f}</li>"
            for f in s.top_model_factors
        )
        or "<li>Sin aportes positivos</li>"
    )
    rows = "".join(
        f"<tr><td>{e['origen']} → {e['destino']}</td><td>{e['monto']}</td>"
        f"<td>{e['liquidada'][:19].replace('T', ' ')}</td></tr>"
        for e in edges
    )
    accounts = "".join(f"<p><b>{v}</b> <code>{escape(k)}</code></p>" for k, v in labels.items())
    reviewed = tx.timestamp.astimezone(LOCAL).strftime("%d/%m/%Y %H:%M:%S")
    channel = "QR" if tx.channel == "qr" else "Transferencia bancaria"
    controls = ""
    if case.policy:
        policy = case.policy
        controls = (
            f"<p>Verificación desde {policy.challenge_threshold:.1%} · "
            f"Bloqueo desde {policy.block_threshold:.1%} · "
            f"Vaciado desde {policy.drain_threshold:.0%}</p>"
            f"<p>Velocidad · {policy.velocity_limit} intentos en "
            f"{policy.velocity_window_seconds} segundos</p>"
            f"<p>Fraccionamiento · Desde {policy.smurfing_min_senders} remitentes, "
            f"máximo {bob(int(policy.smurfing_max_bob * 100))} por pago, "
            f"acumulado mínimo {bob(int(policy.smurfing_total_bob * 100))}</p>"
        )
    return HTMLResponse(
        f"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ROS · {escape(tx.transaction_id)}</title>
<style>body{{font:15px/1.5 system-ui;color:#16334a;margin:3% auto;padding:0 4%;max-width:880px}}
h1,h2{{line-height:1.2}}h2{{font-size:18px;border-top:1px solid #cad6de;padding-top:1em}}
strong,a{{color:#126d64}}code{{overflow-wrap:anywhere}}table,svg{{width:100%}}
td,th{{text-align:left;padding:6px;border-bottom:1px solid #cad6de}}svg{{max-height:360px}}
@media print{{nav{{display:none}}body{{font-size:9pt;margin:0;padding:0}}p{{margin:6pt 0}}
svg,tr,li{{break-inside:avoid}}
section{{break-before:page}}
h2{{break-after:avoid}}}}@page{{size:A4;margin:14mm}}</style>
<nav>Imprimir o guardar como PDF con Ctrl+P · <a href="?format=json">Descargar JSON</a></nav>
<p>AEGIS-FRAUD / ROS · CONFIDENCIAL</p><h1>Dossier de Operación Sospechosa</h1>
<p>{NOTICE}</p><strong>{ACTIONS[s.decision]} · {bob(tx.amount_minor)}</strong>
<p>{mode_note} Recomendación · {ACTIONS[s.recommendation]}.
Calendario · {", ".join(s.bolivia.calendar) or "Sin coincidencias"}</p>
<p>{escape(tx.transaction_id)} · {labels[tx.sender]} → {labels[tx.recipient]} ·
{reviewed} · Bolivia UTC-4 · {channel}</p>
<p>Puntaje {s.model_score:.2%} · Umbral de bloqueo {s.threshold:.2%} ·
Modelo {escape(s.model_version)} · Política {s.policy_version} · Registro {case.score_sequence}</p>
<h2>Reglas y motivos</h2><ul>{rules}</ul>
<h2>Factores TreeSHAP</h2><p>Aportes positivos en log-odds.</p><ul>{items}</ul>
<h2>Trazabilidad de los últimos diez minutos</h2>
<p>Línea continua · Liquidación previa. Línea discontinua · Operación analizada.</p>
{diagram(case, labels)}
<table><tr><th>Flujo</th><th>Monto</th><th>Liquidación UTC-4</th></tr>{rows}</table>
<section><p>AEGIS-FRAUD / ROS · {escape(tx.transaction_id)} · CONFIDENCIAL</p>
<h2>{TITLE}</h2>
<p><b>Delito precedente sugerido · </b>{SUGGESTION}</p>
<p>{LEGAL_NOTE}</p>
<p><b>Alcance geográfico · </b>{scope} · <b>Departamento · </b>{tx.department or "Sin dato"}</p>
<p>País de IP nuevo · {flag(tx.is_new_ip_country)} ·
Superposición sospechosa · {flag(tx.accessibility_overlay_active)} ·
Discrepancia de QR · {flag(tx.qr_payload_mismatch)}</p>
<p><b>Cadena SHA-256 verificada al emitir el expediente</b> · Evento {case.score_sequence}</p>
<p>record_hash<br><code>{escape(case.record_hash)}</code><br>
prev_hash<br><code>{escape(case.prev_hash)}</code></p>
<p>{NOTICE}</p>
<h2>Política aplicada · Versión {s.policy_version}</h2>{controls}
<h2>Cuentas seudonimizadas</h2>{accounts}
<h2>Dispositivo de origen</h2><code>{escape(tx.device)}</code>
<h2>Revisión de cumplimiento</h2>
<p>Responsable __________________________________ Fecha ___________________</p>
<p>Conclusión y sustento documental</p><br><hr><br><hr>
<p>Registrar la decisión final en el sistema autorizado de la entidad.</p>
</section></html>""",
        headers=headers,
    )

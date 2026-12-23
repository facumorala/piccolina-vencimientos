"""
Endpoints de API para integraciones externas (otros dashboards de Piccolina).

Protegidos con un token compartido (header `X-API-Token`) que se setea
en Railway tanto en COMPRAS como acá. Sin sesión Flask, sin login web.

Lo usa COMPRAS para dos cosas. La segunda (dic-2026) son los pagos de Mercado
Pago: pide los vencimientos sin pagar y registra cuál canceló cada pago. La
primera es el OCR de mail: cuando llega una factura
de un proveedor de servicios en la whitelist (Verisure, Bistrosoft, etc.),
en vez de crear borrador de compra la deriva acá.
"""
import os
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from flask import Blueprint, jsonify, request

from extensions import get_db, today_ar
from models import Vencimiento, CATEGORIAS
from services import pagos

bp = Blueprint("api_externa", __name__)


def _token_configurado() -> str:
    return (os.getenv("API_TOKEN_DESDE_COMPRAS") or "").strip()


def _autorizar() -> bool:
    """Compara el header X-API-Token contra la env var. Si la env var no
    está configurada, deja todo bloqueado (NO entra nada)."""
    esperado = _token_configurado()
    if not esperado:
        return False
    recibido = (request.headers.get("X-API-Token") or "").strip()
    return bool(recibido) and recibido == esperado


def _parse_decimal(s):
    if s is None or str(s).strip() == "":
        return None
    try:
        return Decimal(str(s).replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return None


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y-%m-%d").date()
    except ValueError:
        return None


@bp.route("/vencimiento-desde-compras", methods=["POST"])
def vencimiento_desde_compras():
    """
    Crea un vencimiento a partir de una factura detectada por el OCR de COMPRAS.

    Headers:
        X-API-Token: token compartido (env API_TOKEN_DESDE_COMPRAS)

    Body JSON esperado:
        {
            "cuit_emisor": "33-71630774-9",
            "numero_comprobante": "A000101311061",
            "proveedor_nombre": "VERISURE ARGENTINA",
            "monto": 97418.96,
            "fecha_vencimiento": "2026-05-14",   // YYYY-MM-DD
            "categoria": "servicios",            // opcional, default "servicios"
            "tipo": "Servicios",                 // opcional, default "Servicios"
            "concepto": "...",                   // opcional, autogenerado si falta
            "periodo_facturado": "mayo 2026",    // opcional
            "marcar_estimado": true              // si true, entra con flags estimado
        }

    Respuestas:
        201 → vencimiento creado. Body: {"status": "creado", "id": 123}
        200 → ya existía (dedup por cuit+numero). Body: {"status": "duplicado", "id": 123}
        400 → datos inválidos.
        401 → token faltante o incorrecto.
    """
    if not _autorizar():
        return jsonify({"error": "no autorizado"}), 401

    data = request.get_json(silent=True) or {}

    cuit = (data.get("cuit_emisor") or "").strip()
    numero = (data.get("numero_comprobante") or "").strip()
    if not cuit or not numero:
        return jsonify({"error": "cuit_emisor y numero_comprobante son obligatorios"}), 400

    monto = _parse_decimal(data.get("monto"))
    fecha_vto = _parse_date(data.get("fecha_vencimiento"))
    if monto is None or fecha_vto is None:
        return jsonify({"error": "monto y fecha_vencimiento son obligatorios"}), 400

    categoria = (data.get("categoria") or "servicios").strip()
    if categoria not in CATEGORIAS:
        return jsonify({"error": f"categoria '{categoria}' no es válida"}), 400

    db = get_db()

    # Dedup por (cuit_emisor, numero_comprobante).
    existente = db.query(Vencimiento).filter(
        Vencimiento.cuit_emisor == cuit,
        Vencimiento.numero_comprobante == numero,
    ).first()
    if existente:
        return jsonify({"status": "duplicado", "id": existente.id}), 200

    proveedor_nombre = (data.get("proveedor_nombre") or "Servicio").strip()[:80]
    tipo = (data.get("tipo") or "Servicios").strip()[:80]
    concepto_default = f"{proveedor_nombre} — {numero}"
    concepto = (data.get("concepto") or concepto_default).strip()[:200]
    periodo = (data.get("periodo_facturado") or "").strip() or None
    marcar_estimado = bool(data.get("marcar_estimado", False))

    # Intentamos derivar periodo_desde/hasta del string. Si no se puede,
    # caemos al mes de la fecha de vencimiento como fallback (igual queda
    # marcado como estimado, para que Facu lo revise al editar).
    from services.periodo import parsear_legacy, primer_dia, ultimo_dia
    p_desde, p_hasta = parsear_legacy(periodo)
    if (not p_desde or not p_hasta) and fecha_vto is not None:
        p_desde = primer_dia(fecha_vto.year, fecha_vto.month)
        p_hasta = ultimo_dia(fecha_vto.year, fecha_vto.month)

    v = Vencimiento(
        categoria=categoria,
        tipo=tipo,
        concepto=concepto,
        periodo_facturado=periodo,
        periodo_desde=p_desde,
        periodo_hasta=p_hasta,
        monto=monto,
        monto_estimado=marcar_estimado,
        estimado_monto_de="OCR — revisar" if marcar_estimado else None,
        fecha_vencimiento=fecha_vto,
        fecha_estimada=marcar_estimado,
        # NO es_recurrente: cada mes llega una factura nueva por mail. Si fuera
        # recurrente, el generador de horizonte crearía 12 copias estimadas
        # que se pisarían con las reales mes a mes.
        es_recurrente=False,
        cuit_emisor=cuit[:20],
        numero_comprobante=numero[:40],
        notas=(
            "Cargado automáticamente desde el OCR de COMPRAS "
            f"(mail de {proveedor_nombre})."
        ),
    )
    db.add(v)
    db.commit()

    return jsonify({"status": "creado", "id": v.id}), 201


# ─── Pagos de Mercado Pago (control diario de COMPRAS) ────────────────────────

DIAS_ADELANTE = 60      # hasta cuándo se ofrecen los que todavía no vencieron
DIAS_PAGADOS = 45       # hasta cuándo se ofrecen los que ya se marcaron pagados a mano


@bp.route("/vencimientos-abiertos", methods=["GET"])
def vencimientos_abiertos():
    """
    Lo que falta pagar (vencido y próximos 60 días) y los nº de operación de
    Mercado Pago ya registrados. También los marcados pagados a mano hace poco, sin
    operación, para unirlos con su pago. Lo cubierto por un plan no va: se paga por cuotas.
    """
    if not _autorizar():
        return jsonify({"error": "no autorizado"}), 401
    db = get_db()
    vs = db.query(Vencimiento).filter(
        Vencimiento.pagado.is_(False)
        | (Vencimiento.pago_op.is_(None) & (Vencimiento.fecha_pago >= today_ar() - timedelta(days=DIAS_PAGADOS))),
        Vencimiento.plan_id.is_(None) | Vencimiento.plan_cuota_nro.isnot(None),
        Vencimiento.fecha_vencimiento.is_(None)
        | (Vencimiento.fecha_vencimiento <= today_ar() + timedelta(days=DIAS_ADELANTE)),
    ).order_by(Vencimiento.fecha_vencimiento.asc().nullslast(), Vencimiento.id).all()
    ops = db.query(Vencimiento.pago_op).filter(Vencimiento.pago_op.isnot(None)).distinct().all()
    return jsonify({
        "vencimientos": [{
            "id": v.id, "concepto": v.concepto, "categoria": v.categoria, "periodo": v.periodo_facturado,
            "debe": None if v.monto is None else float(pagos.debe(v)),
            "vence": v.fecha_vencimiento.isoformat() if v.fecha_vencimiento else None,
            "pagado": v.fecha_pago.isoformat() if v.pagado and v.fecha_pago else None,
            "es_cuota": v.plan_cuota_nro is not None,
        } for v in vs],
        "ops": [o for (o,) in ops],
    })


@bp.route("/pago-desde-compras", methods=["POST"])
def pago_desde_compras():
    """
    Registra qué vencimientos canceló un pago de Mercado Pago.

    Body: {"op": "1954…", "fecha": "2026-12-21", "monto": 910090.29, "vencimientos": [461],
           "parcial": false, "intereses": true, "ensayo": false}
    200 {"status": "registrado" | "ya estaba", "pagos": [{id, concepto, categoria, monto, falta}]}
    400 {"error": "..."}: no cierra; no se guardó nada. Repetir el mismo `op` no duplica.
    """
    if not _autorizar():
        return jsonify({"error": "no autorizado"}), 401
    d = request.get_json(silent=True) or {}
    op, fecha, monto = str(d.get("op") or "").strip()[:40], _parse_date(d.get("fecha")), _parse_decimal(d.get("monto"))
    ids = d.get("vencimientos")
    if not op or not fecha or not monto or monto <= 0 or not isinstance(ids, list) or not ids \
            or not all(type(i) is int for i in ids) or len(set(ids)) != len(ids):
        return jsonify({"error": "faltan datos del pago"}), 400

    def ficha(v, falta=0):
        return {"id": v.id, "concepto": v.concepto, "categoria": v.categoria,
                "monto": float(pagos.debe(v) or 0), "falta": float(falta or 0)}

    db = get_db()
    ya = db.query(Vencimiento).filter(Vencimiento.pago_op == op).order_by(Vencimiento.id).all()
    if ya:
        return jsonify({"status": "ya estaba", "pagos": [ficha(v) for v in ya]})
    # Se traban los renglones: dos toques seguidos no pagan dos veces.
    vs = db.query(Vencimiento).filter(Vencimiento.id.in_(ids)).order_by(Vencimiento.id).with_for_update().all()
    try:
        if len(vs) != len(ids):
            raise ValueError("Alguno de esos vencimientos ya no existe. Volvé a abrir la pantalla.")
        if len(vs) == 1 and vs[0].pagado:
            hechos = [pagos.enlazar(vs[0], fecha, monto, op, intereses=bool(d.get("intereses")))]
        elif len(vs) == 1:
            hechos = [pagos.registrar(db, vs[0], fecha, "transfer", monto=monto, op=op,
                                      parcial=bool(d.get("parcial")), intereses=bool(d.get("intereses")))]
        else:
            if any(v.monto is None for v in vs):
                raise ValueError("Hay uno sin importe: cargale primero el importe en Vencimientos.")
            total = sum(pagos.debe(v) for v in vs)
            if abs(total - monto) > pagos.TOLERANCIA:
                raise ValueError(f"No cierra: el pago es de {pagos.plata(monto)} y esos vencimientos suman {pagos.plata(total)}.")
            hechos = [pagos.enlazar(v, fecha, pagos.debe(v), op) if v.pagado
                      else pagos.registrar(db, v, fecha, "transfer", op=op) for v in vs]
    except ValueError as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    salida = [ficha(h, pagos.debe(vs[0]) if h is not vs[0] and len(vs) == 1 else 0) for h in hechos]
    if d.get("ensayo"):
        db.rollback()
    else:
        db.commit()
    return jsonify({"status": "registrado", "pagos": salida})

"""
Registrar y deshacer pagos de un vencimiento, enteros o en parte (dic-2026).

Un PAGO PARCIAL parte el vencimiento en dos: el original se queda con lo que
falta, y se crea otro, ya pagado, por lo que se pagó. Así la suma del mes no
cambia y los totales, el calendario y los otros tableros siguen andando igual.

Lo usan la pantalla (botón Pagar) y Compras (pagos de Mercado Pago, api_externa.py).
Ninguna función hace commit: lo hace quien llama.
"""
from decimal import Decimal

from models import Vencimiento

TOLERANCIA = Decimal("3")   # pesos de diferencia por redondeo


def plata(n):
    return "$" + f"{int(round(n or 0)):,}".replace(",", ".")


def debe(v):
    """Lo que falta pagar, con intereses. None si todavía no tiene importe."""
    return None if v.monto is None else v.monto + (v.monto_intereses or 0)


def _marcar(v, fecha, metodo, op):
    v.pagado, v.fecha_pago, v.metodo_pago, v.pago_op = True, fecha, metodo, op
    v.es_repeticion = False      # pagarlo también lo confirma como revisado


def registrar(db, v, fecha, metodo, monto=None, op=None, parcial=False, intereses=False):
    """
    Paga `v`. Sin `monto`, se paga entero. Devuelve el vencimiento que quedó pagado
    (`v`, o el nuevo si fue una parte). ValueError si algo no cierra.
    """
    if v.pagado:
        raise ValueError(f"«{v.concepto}» ya figura pagado.")
    total = debe(v)
    if monto is None:
        _marcar(v, fecha, metodo, op)
        return v
    if monto <= 0:
        raise ValueError("El importe pagado tiene que ser mayor a cero.")
    if total is None:            # repetido del mes anterior, sin importe: vale lo que se pagó
        v.monto = monto
        _marcar(v, fecha, metodo, op)
        return v
    dif = monto - total
    if abs(dif) <= TOLERANCIA:
        _marcar(v, fecha, metodo, op)
        return v
    if dif > 0:
        if not intereses:
            raise ValueError(f"Se pagaron {plata(monto)} y «{v.concepto}» es de {plata(total)}. "
                             f"Si los {plata(dif)} de más son intereses, hay que marcarlo.")
        v.monto_intereses = (v.monto_intereses or 0) + dif
        _marcar(v, fecha, metodo, op)
        return v
    if not parcial:
        raise ValueError(f"Se pagaron {plata(monto)} y «{v.concepto}» es de {plata(total)}. "
                         "Si es solo una parte, hay que marcarlo como pago parcial.")
    if v.plan_cuota_nro is not None:
        raise ValueError("Una cuota de una financiación se paga entera, no en partes.")
    if monto >= v.monto:
        raise ValueError(f"Con {plata(monto)} se cubre la deuda pero no todos los intereses. Corregí primero los intereses.")
    parte = Vencimiento(
        categoria=v.categoria, tipo=v.tipo, concepto=f"{v.concepto[:180]} (pago parcial)",
        periodo_facturado=v.periodo_facturado, periodo_desde=v.periodo_desde, periodo_hasta=v.periodo_hasta,
        monto=monto, fecha_vencimiento=v.fecha_vencimiento, plan_id=v.plan_id,
        es_recurrente=False, pago_de_id=v.id,
        notas=f"Pago de una parte de «{v.concepto}». Lo que falta sigue pendiente aparte.",
    )
    _marcar(parte, fecha, metodo, op)
    v.monto -= monto
    v.es_repeticion = False
    db.add(parte)
    db.flush()
    return parte


def enlazar(v, fecha, monto, op, intereses=False):
    """
    `v` ya se había marcado pagado a mano: se le anota qué operación de Mercado Pago fue
    y la fecha real. No se paga de nuevo.
    """
    if v.pago_op:
        raise ValueError(f"«{v.concepto}» ya está unido a otro pago de Mercado Pago.")
    total = debe(v)
    if total is None:
        v.monto = total = monto
    dif = monto - total
    if dif > TOLERANCIA and intereses:
        v.monto_intereses = (v.monto_intereses or 0) + dif
    elif abs(dif) > TOLERANCIA:
        raise ValueError(f"«{v.concepto}» figura pagado por {plata(total)} y este pago es de {plata(monto)}."
                         + (f" Si los {plata(dif)} de más son intereses, hay que marcarlo." if dif > 0 else ""))
    v.fecha_pago, v.metodo_pago, v.pago_op = fecha, v.metodo_pago or "transfer", op
    return v


def deshacer(db, v):
    """
    Deshace el pago. Si era una parte, la plata vuelve al vencimiento original y la
    parte desaparece. Devuelve el que quedó pendiente.
    """
    original = db.get(Vencimiento, v.pago_de_id) if v.pago_de_id and v.pagado else None
    if original is not None and not original.pagado and original.monto is not None:
        original.monto += v.monto or 0
        if v.comprobante_datos and not original.comprobante_datos:      # no se pierde el papel
            original.comprobante_datos = v.comprobante_datos
            original.comprobante_nombre = v.comprobante_nombre
            original.comprobante_tipo = v.comprobante_tipo
        db.delete(v)
        return original
    v.pagado, v.fecha_pago, v.metodo_pago, v.pago_op = False, None, None, None
    return v

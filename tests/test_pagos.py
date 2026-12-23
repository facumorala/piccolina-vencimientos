"""
Pagos en partes y pagos de Mercado Pago que llegan desde Compras (dic-2026).
Usa una base SQLite temporal (nunca la de producción).
"""
from datetime import date
from decimal import Decimal as D

import pytest

from tests.test_bandeja_avisos import _cliente, app, gente  # noqa: F401  (primero: prepara la base temporal)
import extensions  # noqa: I001
from models import Vencimiento

LLAVE = {"X-API-Token": "llave-de-prueba"}


@pytest.fixture
def db(app, monkeypatch):  # noqa: F811
    monkeypatch.setenv("API_TOKEN_DESDE_COMPRAS", LLAVE["X-API-Token"])
    s = extensions.SessionFactory()
    s.query(Vencimiento).delete()
    s.commit()
    yield s
    s.query(Vencimiento).delete()
    s.commit()
    s.close()


def nuevo(db, monto=1000, **k):
    datos = dict(categoria="impuestos", tipo="IVA", concepto="IVA", monto=monto, fecha_vencimiento=date(2026, 12, 10),
                 periodo_facturado="noviembre 2026", periodo_desde=date(2026, 11, 1), periodo_hasta=date(2026, 11, 30))
    v = Vencimiento(**dict(datos, **k))
    db.add(v)
    db.commit()
    return v.id


def todos(db):
    db.expire_all()
    return db.query(Vencimiento).order_by(Vencimiento.id).all()


def pagar(app, gente, vid, **k):  # noqa: F811
    return _cliente(app, gente["facu"]).post(f"/vencimientos/{vid}/pagar", data=dict(k, fecha_pago="2026-12-20"), follow_redirects=True)


def mandar(app, **k):  # noqa: F811
    return app.test_client().post("/api/pago-desde-compras", json=dict(dict(op="111222", fecha="2026-12-20"), **k), headers=LLAVE)


def test_entero_como_siempre(app, gente, db):  # noqa: F811
    vid = nuevo(db)
    pagar(app, gente, vid, metodo_pago="transfer")
    v, = todos(db)
    assert v.pagado and v.monto == 1000 and v.fecha_pago == date(2026, 12, 20) and v.metodo_pago == "transfer"


def test_parcial_y_deshacer(app, gente, db):  # noqa: F811
    vid = nuevo(db)
    assert "faltan $700" in pagar(app, gente, vid, monto_pagado="300").get_data(as_text=True)
    v, parte = todos(db)
    assert (v.monto, v.pagado, parte.monto, parte.pagado, parte.pago_de_id) == (700, False, 300, True, vid)
    assert parte.periodo_desde == v.periodo_desde          # el costo sigue en su mes
    c = _cliente(app, gente["facu"])
    # se puede seguir editando el original, y repetir el mes no trae la parte
    r = c.post(f"/vencimientos/{vid}/editar", follow_redirects=True, data=dict(
        categoria="impuestos", nombre="IVA", periodo_tipo="mensual", periodo_anio="2026", periodo_mes="11", monto="700", fecha_vencimiento="2026-12-10"))
    assert "Vencimiento actualizado" in r.get_data(as_text=True)
    c.post(f"/vencimientos/{parte.id}/eliminar-pago")
    v, = todos(db)
    assert v.monto == 1000 and not v.pagado
    pagar(app, gente, vid, monto_pagado="300")
    c.post(f"/vencimientos/{todos(db)[1].id}/eliminar")
    assert [x.monto for x in todos(db)] == [1000]


def test_pagar_lo_que_falta_y_deshacer_la_parte(app, gente, db):  # noqa: F811
    vid = nuevo(db)
    pagar(app, gente, vid, monto_pagado="300")
    pagar(app, gente, vid)
    assert all(x.pagado for x in todos(db)) and sum(x.monto for x in todos(db)) == 1000
    _cliente(app, gente["facu"]).post(f"/vencimientos/{todos(db)[1].id}/eliminar-pago")
    assert sorted((x.monto, x.pagado) for x in todos(db)) == [(300, False), (700, True)]   # la deuda no se pierde


def test_de_mas_solo_si_son_intereses(app, gente, db):  # noqa: F811
    vid = nuevo(db)
    assert "No se registró" in pagar(app, gente, vid, monto_pagado="1100").get_data(as_text=True)
    assert not todos(db)[0].pagado
    pagar(app, gente, vid, monto_pagado="1100", con_intereses="1")
    v, = todos(db)
    assert v.pagado and v.monto == 1000 and v.monto_intereses == 100


def test_cuota_no_se_parte_y_importe_raro(app, gente, db):  # noqa: F811
    vid = nuevo(db, plan_id=1, plan_cuota_nro=3)
    for monto in ("300", "abc", "0"):
        pagar(app, gente, vid, monto_pagado=monto)
        assert len(todos(db)) == 1 and not todos(db)[0].pagado


def test_puerta_cerrada_sin_llave(app, db):  # noqa: F811
    c = app.test_client()
    assert c.get("/api/vencimientos-abiertos").status_code == 401
    assert c.post("/api/pago-desde-compras", json={}, headers={"X-API-Token": "otra"}).status_code == 401


def test_abiertos(app, db):  # noqa: F811
    a = nuevo(db, monto_intereses=50)
    b = nuevo(db, plan_id=1, plan_cuota_nro=2)
    nuevo(db, plan_id=1)                                   # cubierto por un plan
    nuevo(db, pagado=True, pago_op="999")
    nuevo(db, fecha_vencimiento=date(2099, 1, 1))
    r = app.test_client().get("/api/vencimientos-abiertos", headers=LLAVE).get_json()
    assert [(v["id"], v["debe"], v["es_cuota"]) for v in r["vencimientos"]] == [(a, 1050.0, False), (b, 1000.0, True)]
    assert r["ops"] == ["999"]


def test_desde_compras_una_sola_vez(app, db):  # noqa: F811
    a = nuevo(db)
    r = mandar(app, monto=300.5, vencimientos=[a], parcial=True).get_json()
    assert r["status"] == "registrado" and r["pagos"][0]["monto"] == 300.5 and r["pagos"][0]["falta"] == 699.5
    assert mandar(app, monto=300.5, vencimientos=[a], parcial=True).get_json()["status"] == "ya estaba"
    assert [x.monto for x in todos(db)] == [D("699.50"), D("300.50")]


def test_desde_compras_no_cierra_o_ensayo(app, db):  # noqa: F811
    a, b = nuevo(db), nuevo(db, 500)
    for k in (dict(monto=300, vencimientos=[a]), dict(monto=1400, vencimientos=[a, b]), dict(monto=1000, vencimientos=[a, 999999]),
              dict(monto=1000, vencimientos=[a, a]), dict(monto=1000, vencimientos=[]), dict(monto=0, vencimientos=[a]), dict(monto=1100, vencimientos=[a])):
        assert mandar(app, **k).status_code == 400, k
    assert mandar(app, monto=1500, vencimientos=[a, b], ensayo=True).get_json()["status"] == "registrado"
    assert not any(x.pagado for x in todos(db))
    assert len(mandar(app, monto=1500, vencimientos=[a, b]).get_json()["pagos"]) == 2
    assert all(x.pagado and x.pago_op == "111222" for x in todos(db))


def test_ya_marcado_a_mano_se_une_sin_pagar_de_nuevo(app, db):  # noqa: F811
    from tiempo import hoy_ar
    a = nuevo(db, 905938, pagado=True, fecha_pago=hoy_ar())
    nuevo(db, pagado=True, fecha_pago=date(2020, 1, 1))            # viejo: no se ofrece
    r = app.test_client().get("/api/vencimientos-abiertos", headers=LLAVE).get_json()["vencimientos"]
    assert [(v["id"], v["pagado"]) for v in r] == [(a, hoy_ar().isoformat())]
    for k in (dict(monto=910090.29), dict(monto=500, parcial=True)):
        assert mandar(app, vencimientos=[a], **k).status_code == 400
    assert mandar(app, vencimientos=[a], monto=910090.29, intereses=True).status_code == 200
    v = next(x for x in todos(db) if x.id == a)
    assert v.monto == 905938 and v.monto_intereses == D("4152.29") and v.fecha_pago == date(2026, 12, 20) and v.pago_op == "111222"
    assert len(todos(db)) == 2
    assert mandar(app, op="333", vencimientos=[a], monto=910090.29).status_code == 400      # ya es de otra operación


def test_sin_importe_vale_lo_pagado(app, db):  # noqa: F811
    a = nuevo(db, None, es_repeticion=True)
    mandar(app, monto=850, vencimientos=[a])
    v, = todos(db)
    assert v.pagado and v.monto == 850 and not v.es_repeticion

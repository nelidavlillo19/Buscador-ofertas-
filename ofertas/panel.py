"""Genera el panel web estático (HTML + data.json) con estadísticas y gráficos."""
from __future__ import annotations

import json
import shutil
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from . import alertas as mod_alertas

PLANTILLA = Path(__file__).resolve().parent.parent / "web" / "index.html"
DIAS_SIN_VER = 45   # productos que no aparecen hace más de esto se dejan fuera del panel
DIAS_ALERTAS = 7


def exportar(con: sqlite3.Connection, fecha: str, config: dict, salida: Path, demo: bool = False) -> Path:
    hoy = date.fromisoformat(fecha)
    # "habitual" = mediana de la misma ventana que usan las alertas
    desde_habitual = (hoy - timedelta(days=config["productos"].get("dias_historial", 60))).isoformat()
    vistos_desde = (hoy - timedelta(days=DIAS_SIN_VER)).isoformat()

    # Historial completo desde el primer día registrado. Para que el archivo sea liviano, de cada producto
    # se guardan sólo los días en que cambió el precio: [n° de día, precio]; el panel rellena los demás días.
    fechas = [f[0] for f in con.execute("SELECT DISTINCT fecha FROM precios ORDER BY fecha")]
    indice = {f: i for i, f in enumerate(fechas)}
    series: dict[str, list] = defaultdict(list)
    for f in con.execute("SELECT producto_id, fecha, precio, precio_lista FROM precios ORDER BY fecha"):
        series[f["producto_id"]].append((f["fecha"], f["precio"], f["precio_lista"]))

    # alertas recientes, compactas: [producto, n° de día, tipo, descuento, precio, referencia]
    desde_alertas = (hoy - timedelta(days=DIAS_ALERTAS)).isoformat()
    alertas = [[a["producto_id"], indice.get(a["fecha"]), a["tipo"], a["descuento"], a["precio"], a["referencia"]]
               for a in con.execute("SELECT * FROM alertas WHERE fecha >= ? ORDER BY fecha DESC, descuento DESC",
                                    (desde_alertas,)) if a["fecha"] in indice]
    con_oferta = {a[0] for a in alertas}

    productos = []
    for p in con.execute("SELECT * FROM productos WHERE ultima_vez>=?", (vistos_desde,)):
        serie = series.get(p["id"])
        if not serie:
            continue
        precios = [s[1] for s in serie]
        ultimo = serie[-1]
        cambios, anterior = [], None
        for i, (dia, precio, _) in enumerate(serie):
            hueco = i and indice[dia] != indice[serie[i - 1][0]] + 1  # días sin precio: se marcan con null
            if hueco:
                cambios.append([indice[serie[i - 1][0]] + 1, None])
            if precio != anterior or hueco:
                cambios.append([indice[dia], precio])
            anterior = precio
        minimo = min(serie, key=lambda s: s[1])
        productos.append({
            "id": p["id"], "n": p["nombre"], "t": p["tienda"], "c": p["categoria"], "u": p["url"],
            **({"img": p["imagen"]} if p["id"] in con_oferta and p["imagen"] else {}),
            "p": ultimo[1], "pl": ultimo[2],
            "min": minimo[1], "fmin": indice[minimo[0]], "max": max(precios), "p0": serie[0][1],
            "f0": indice[serie[0][0]],
            "med": statistics.median([s[1] for s in serie if s[0] >= desde_habitual] or precios),
            "h": cambios, "ult": indice[ultimo[0]],
            **({"est": p["calificacion"], "nev": p["evaluaciones"]} if p["calificacion"] else {}),
        })

    # productos en oferta por día, categoría y tienda (para el gráfico, respetando los filtros)
    por_dia = [list(f) for f in con.execute(
        """SELECT a.fecha, p.categoria, p.tienda, COUNT(DISTINCT a.producto_id) AS n FROM alertas a
           JOIN productos p ON p.id = a.producto_id GROUP BY 1, 2, 3 ORDER BY 1""")]

    datos = {
        "generado": datetime.now().isoformat(timespec="minutes"),
        "fecha": fecha,
        "demo": demo,
        "umbral": config["productos"].get("umbral_descuento", 30),
        "categorias": {k: v.get("nombre", k) for k, v in config["productos"]["categorias"].items()},
        "tiendas": {t["id"]: t["nombre"] for t in config["tiendas"]},
        "fechas": fechas,
        "grupos": {k: v.get("aviso_agrupado") or ("regalos" if v.get("nombre", "").startswith("🎁") else "")
                   for k, v in config["productos"]["categorias"].items()},
        "productos": productos,
        "alertas": alertas,
        "alertas_por_dia": por_dia,
        "vigilancia": mod_alertas.vigilancia(con, fecha, config["productos"].get("umbral_descuento", 30),
                                             config["productos"]["categorias"]),
    }
    salida.mkdir(parents=True, exist_ok=True)
    (salida / "data.json").write_text(json.dumps(datos, ensure_ascii=False, separators=(",", ":")),
                                      encoding="utf-8")
    shutil.copy(PLANTILLA, salida / "index.html")
    return salida / "index.html"

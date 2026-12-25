"""Uso:
    python -m ofertas rastrear          # revisa tiendas, guarda precios, alerta, respalda y arma el panel
    python -m ofertas probar <tienda>   # diagnostica una tienda (plataforma detectada y resultados)
    python -m ofertas panel             # sólo regenera el panel web
    python -m ofertas demo              # panel con datos simulados para ver cómo se ve
    python -m ofertas licitaciones      # licitaciones nuevas de consultoría/educación en Mercado Público
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import adapters, alertas, db, panel, respaldo
from .filtros import aplicar_filtro, clasificar
from .modelos import Producto
from .red import Cliente

RAIZ = Path(__file__).resolve().parent.parent
DATOS = RAIZ / "data"
RUTA_DB = DATOS / "precios.sqlite"
SITIO = RAIZ / "sitio"

log = logging.getLogger("ofertas")


def cargar_config() -> dict:
    leer = lambda nombre: yaml.safe_load((RAIZ / "config" / nombre).read_text(encoding="utf-8"))  # noqa: E731
    avisos = leer("avisos.yaml") if (RAIZ / "config" / "avisos.yaml").exists() else {}
    productos = leer("productos.yaml")
    # activa: false en una categoría la pausa (no se busca ni se avisa) sin borrarla
    pausadas = {k for k, v in productos["categorias"].items() if v.get("activa") is False}
    productos["categorias"] = {k: v for k, v in productos["categorias"].items() if k not in pausadas}
    tiendas = leer("tiendas.yaml")["tiendas"]
    for t in tiendas:
        if t.get("categorias"):
            t["categorias"] = [c for c in t["categorias"] if c not in pausadas]
    return {"tiendas": tiendas, "productos": productos, "avisos": avisos or {}}


def solo_nuevas(config: dict, fecha: str) -> bool:
    hasta = config["avisos"].get("solo_nuevas_hasta")
    return bool(hasta) and fecha <= str(hasta)


def url_panel() -> str:
    """Dirección de la página con gráficos (GitHub Pages), calculada del nombre del repositorio."""
    if os.environ.get("URL_PANEL"):
        return os.environ["URL_PANEL"]
    repo = os.environ.get("GITHUB_REPOSITORY", "")  # p. ej. "nelidavlillo19/Buscador-ofertas-"
    if "/" not in repo:
        return ""
    dueno, nombre = repo.split("/", 1)
    return f"https://{dueno.lower()}.github.io/{nombre}/"


def hoy() -> str:
    return datetime.now(ZoneInfo("America/Santiago")).date().isoformat()


def recolectar(tienda: dict, categorias: dict, cliente: Cliente) -> list[Producto]:
    """Productos de interés de una tienda, ya clasificados por categoría."""
    adaptador = adapters.crear(tienda, cliente)
    if adaptador is None:
        return []
    permitidas = tienda.get("categorias") or list(categorias)
    encontrados: dict[str, Producto] = {}

    if tienda.get("catalogo_completo"):
        for p in adaptador.catalogo():
            cid = clasificar(p, categorias, permitidas)
            if cid:
                p.categoria = cid
                encontrados[p.id] = p

    for cid in permitidas:
        cat = categorias.get(cid)
        if not cat:
            log.warning("%s: categoría desconocida %r", tienda["id"], cid)
            continue
        for termino in cat.get("buscar", []):
            try:
                resultados = adaptador.buscar(termino)
            except Exception:  # noqa: BLE001 - una búsqueda rota no debe frenar el resto
                log.exception("%s: falló la búsqueda %r", tienda["id"], termino)
                continue
            for p in resultados:
                if p.id not in encontrados and aplicar_filtro(p, cat):
                    p.categoria = cid
                    encontrados[p.id] = p
    # productos seguidos uno a uno (p. ej. las bicicletas que se van a comprar): siempre se guardan
    if hasattr(adaptador, "seguidos") and tienda.get("seguir"):
        for p in adaptador.seguidos():
            p.categoria = tienda.get("categoria_seguidos", "bicicletas_seguidas")
            encontrados[p.id] = p
    return list(encontrados.values())


def escribir_estado(fecha: str, resumen: dict, lista: list, aviso: str) -> None:
    """data/ESTADO.md: resumen legible de la última revisión (tiendas, ofertas y avisos)."""
    lineas = [f"# Última revisión: {fecha}", "", f"- Hora: {datetime.now(ZoneInfo('America/Santiago')):%H:%M} (Chile)",
              f"- Ofertas encontradas: {len({a.producto_id for a in lista})} "
              f"({len({a.producto_id for a in lista if a.nueva})} nuevas)",
              f"- Avisos: {aviso}", "", "| Tienda | Productos |", "|---|---|"]
    lineas += [f"| {n} | {c}{' ⚠️' if c == 0 else ''} |" for n, c in resumen.items()]
    (DATOS / "ESTADO.md").write_text("\n".join(lineas) + "\n", encoding="utf-8")


def cmd_rastrear(args) -> int:
    config = cargar_config()
    categorias = config["productos"]["categorias"]
    fecha = args.fecha or hoy()
    con = db.conectar(RUTA_DB)
    tiendas = [t for t in config["tiendas"]
               if t.get("activa", True) and (not args.tienda or t["id"] in args.tienda)]

    def revisar(tienda: dict) -> list[Producto]:
        # Cada tienda con su propio cliente: se respeta la pausa entre peticiones a una misma tienda,
        # pero varias tiendas se revisan a la vez (son sitios distintos).
        log.info("Revisando %s ...", tienda["nombre"])
        try:
            return recolectar(tienda, categorias, Cliente(pausa=args.pausa))
        except Exception:  # noqa: BLE001
            log.exception("%s: error inesperado, se continúa con la siguiente tienda", tienda["id"])
            return []

    resumen = {}
    with ThreadPoolExecutor(max_workers=args.paralelas) as pool:
        for tienda, productos in zip(tiendas, pool.map(revisar, tiendas)):
            for p in productos:
                db.guardar(con, p, fecha)
            con.commit()
            resumen[tienda["nombre"]] = len(productos)
            log.info("%s: %d productos de interés", tienda["nombre"], len(productos))

    lista = alertas.detectar(con, fecha, config["productos"].get("umbral_descuento", 30),
                             config["productos"].get("dias_historial", 60), categorias,
                             {t["id"]: t for t in config["tiendas"]})
    con.commit()
    carpeta_alertas = DATOS / "alertas"
    carpeta_alertas.mkdir(parents=True, exist_ok=True)
    texto = alertas.resumen_markdown(lista, fecha, categorias)
    (carpeta_alertas / f"{fecha}.md").write_text(texto, encoding="utf-8")
    (carpeta_alertas / "ULTIMAS.md").write_text(texto, encoding="utf-8")

    if not args.sin_avisos:
        try:
            nombres = {t["nombre"]: t["id"] for t in config["tiendas"]}
            revisadas = {nombres[n]: (n, c) for n, c in resumen.items()}
            vig = alertas.vigilancia(con, fecha, config["productos"].get("umbral_descuento", 30), categorias)
            # Bicicletas (aviso_agrupado): fuera del correo diario; van en su reporte 2 veces por semana,
            # salvo las ofertas nuevas de 50%+ que se avisan de inmediato en un correo aparte.
            diarias, agrupadas = alertas.separar_agrupadas(lista, categorias)
            aviso = alertas.notificar(diarias, fecha, categorias, url_panel(), revisadas, vig,
                                      solo_nuevas(config, fecha))
            por_id = {t["id"]: t["nombre"] for t in config["tiendas"]}
            for grupo, del_grupo in agrupadas.items():
                inmediatas = alertas.urgentes(del_grupo, categorias)
                if inmediatas:
                    titulo = TITULOS_AGRUPADOS.get(grupo, f"Oferta {grupo}")
                    aviso += f" · {grupo}: " + alertas.enviar_correo(*alertas.correo_urgente(
                        inmediatas, fecha, categorias, por_id, titulo, url_panel()))
        except Exception as e:  # noqa: BLE001 - un aviso fallido no debe impedir el respaldo
            log.exception("No se pudieron enviar los avisos (revisa GMAIL_USUARIO / GMAIL_CLAVE_APP)")
            aviso = f"ERROR al enviar: {type(e).__name__}: {str(e)[:200]}"
    else:
        aviso = "avisos desactivados en esta ejecución"
    escribir_estado(fecha, resumen, lista, aviso)
    respaldo.respaldar(con, DATOS / "respaldos", fecha)
    panel.exportar(con, fecha, config, SITIO)

    print("\nProductos por tienda:")
    for nombre, n in resumen.items():
        print(f"  {nombre:<15} {n:>5}{'   <-- revisar' if n == 0 else ''}")
    print(f"\nAlertas de {config['productos'].get('umbral_descuento', 30)}%+: {len(lista)} "
          f"({sum(a.nueva for a in lista)} nuevas). Detalle en data/alertas/{fecha}.md")
    return 0


TITULOS_AGRUPADOS = {"bicicletas": "🚲 Bicicletas"}


def cmd_reporte_agrupado(args) -> int:
    """Reporte de categorías con aviso_agrupado (p. ej. bicicletas) con los precios ya guardados por la
    revisión diaria: no vuelve a revisar tiendas. Incluye las ofertas de los últimos `--dias` días."""
    config = cargar_config()
    todas = config["productos"]["categorias"]
    cats = {k: v for k, v in todas.items() if v.get("aviso_agrupado") == args.grupo}
    if not cats:
        print(f"No hay categorías con aviso_agrupado {args.grupo!r}")
        return 1
    con = db.conectar(RUTA_DB)
    fecha = con.execute("SELECT MAX(fecha) FROM precios").fetchone()[0] or hoy()
    desde = (datetime.fromisoformat(fecha) - timedelta(days=args.dias - 1)).date().isoformat()
    marcas = ",".join("?" * len(cats))
    mejores: dict[str, alertas.Alerta] = {}
    for f in con.execute(
            f"""SELECT a.*, p.nombre, p.tienda, p.url, p.categoria FROM alertas a
                JOIN productos p ON p.id = a.producto_id
                WHERE a.fecha BETWEEN ? AND ? AND p.categoria IN ({marcas}) ORDER BY a.fecha""",
            (desde, fecha, *cats)):
        a = alertas.Alerta(f["producto_id"], f["tipo"], f["descuento"], f["precio"], f["referencia"], f["nombre"],
                           f["tienda"], f["url"], f["categoria"])
        if f["producto_id"] not in mejores or a.descuento >= mejores[f["producto_id"]].descuento:
            mejores[f["producto_id"]] = a
    nombres = {t["id"]: t["nombre"] for t in config["tiendas"]}
    revisadas = {nombres.get(t, t): n for t, n in con.execute(
        f"""SELECT p.tienda, COUNT(*) FROM precios pr JOIN productos p ON p.id = pr.producto_id
            WHERE pr.fecha = ? AND p.categoria IN ({marcas}) GROUP BY p.tienda""", (fecha, *cats))}
    titulo = "🚲 Reporte de bicicletas" if args.grupo == "bicicletas" else f"Reporte {args.grupo}"
    asunto, texto, html = alertas.reporte_grupo(
        con, fecha, cats, nombres, list(mejores.values()), revisadas, titulo, url_panel(), por_categoria=8,
        que=f"de {args.grupo}", desde=f"los últimos {args.dias} días")
    try:
        aviso = "avisos desactivados" if args.sin_avisos else alertas.enviar_correo(asunto, texto, html)
    except Exception as e:  # noqa: BLE001
        aviso = f"ERROR al enviar: {type(e).__name__}: {str(e)[:200]}"
    (DATOS / f"ESTADO_{args.grupo.upper()}.md").write_text(
        f"# {titulo}: {fecha} (enviado {datetime.now(ZoneInfo('America/Santiago')):%F %H:%M})\n\n"
        f"- Correo: {aviso}\n- Ofertas de los últimos {args.dias} días: {len(mejores)}\n\n"
        + "\n".join(f"- {n}: {c}" for n, c in revisadas.items()) + "\n", encoding="utf-8")
    print(asunto, "|", aviso)
    return 0


def cmd_grupo(args) -> int:
    """Revisa sólo las categorías de un grupo (p. ej. viaje) y envía su propio reporte por correo."""
    config = cargar_config()
    todas = config["productos"]["categorias"]
    cats = {k: v for k, v in todas.items() if v.get("grupo") == args.grupo}
    if not cats:
        print(f"No hay categorías con grupo {args.grupo!r}")
        return 1
    fecha = hoy()
    # Base propia del grupo (data/viaje.sqlite): así no choca con la revisión diaria al guardar.
    con = db.conectar(DATOS / f"{args.grupo}.sqlite")
    cliente = Cliente(pausa=args.pausa)
    nombres = {t["id"]: t["nombre"] for t in config["tiendas"]}
    revisadas = {}
    for tienda in config["tiendas"]:
        propias = [c for c in tienda.get("categorias") or [] if c in cats]
        if not tienda.get("activa", True) or not propias:
            continue
        try:
            productos = recolectar(dict(tienda, categorias=propias, catalogo_completo=False), todas, cliente)
        except Exception:  # noqa: BLE001
            log.exception("%s: error inesperado", tienda["id"])
            productos = []
        for p in productos:
            db.guardar(con, p, fecha)
        con.commit()
        revisadas[tienda["nombre"]] = len(productos)
        log.info("%s: %d productos de %s", tienda["nombre"], len(productos), args.grupo)
    lista = alertas.detectar(con, fecha, config["productos"].get("umbral_descuento", 30),
                             config["productos"].get("dias_historial", 60), todas,
                             {t["id"]: t for t in config["tiendas"]})
    con.commit()
    titulo = {"viaje": "🧳 Reporte de viaje"}.get(args.grupo, f"Reporte {args.grupo}")
    asunto, texto, html = alertas.reporte_grupo(con, fecha, cats, nombres, lista, revisadas, titulo, url_panel())
    try:
        aviso = "avisos desactivados" if args.sin_avisos else alertas.enviar_correo(asunto, texto, html)
    except Exception as e:  # noqa: BLE001
        aviso = f"ERROR al enviar: {type(e).__name__}: {str(e)[:200]}"
    (DATOS / f"ESTADO_{args.grupo.upper()}.md").write_text(
        f"# {titulo}: {fecha} {datetime.now(ZoneInfo('America/Santiago')):%H:%M}\n\n- Correo: {aviso}\n\n"
        + "\n".join(f"- {n}: {c}" for n, c in revisadas.items()) + "\n", encoding="utf-8")
    print(asunto, "|", aviso)
    return 0


def cmd_probar(args) -> int:
    config = cargar_config()
    tienda = next((t for t in config["tiendas"] if t["id"] == args.tienda), None)
    if not tienda:
        print(f"No existe la tienda {args.tienda!r}. Opciones: {[t['id'] for t in config['tiendas']]}")
        return 1
    cliente = Cliente(pausa=args.pausa)
    adaptador = adapters.crear(tienda, cliente)
    if adaptador is None:
        print(f"{tienda['url']} no responde (¿red bloqueada o sitio caído?)")
        return 2
    print(f"Plataforma usada: {type(adaptador).__name__}")
    termino = args.termino or next(iter(config["productos"]["categorias"][tienda["categorias"][0]]["buscar"]))
    resultados = adaptador.buscar(termino)
    print(f"Búsqueda {termino!r}: {len(resultados)} productos")
    for p in resultados[:15]:
        desc = f"  -{p.descuento_declarado:.0f}%" if p.descuento_declarado else ""
        print(f"  ${p.precio:>10,.0f}{desc}  {p.nombre[:70]}")
    return 0 if resultados else 2


def cmd_correo_prueba(args) -> int:
    """Envía las mejores ofertas vigentes (aunque no sean nuevas) para comprobar el correo."""
    config = cargar_config()
    categorias = config["productos"]["categorias"]
    con = db.conectar(RUTA_DB)
    fecha = con.execute("SELECT MAX(fecha) FROM alertas").fetchone()[0] or hoy()
    lista = [alertas.Alerta(f["producto_id"], f["tipo"], f["descuento"], f["precio"], f["referencia"],
                            f["nombre"], f["tienda"], f["url"], f["categoria"], nueva=False)
             for f in con.execute("""SELECT a.*, p.nombre, p.tienda, p.url, p.categoria FROM alertas a
                                     JOIN productos p ON p.id = a.producto_id WHERE a.fecha = ?""", (fecha,))]
    try:
        nombres = {t["id"]: t["nombre"] for t in config["tiendas"]}
        revisadas = {f["tienda"]: (nombres.get(f["tienda"], f["tienda"]), f["n"]) for f in con.execute(
            """SELECT p.tienda, COUNT(*) AS n FROM precios pr JOIN productos p ON p.id = pr.producto_id
               WHERE pr.fecha = ? GROUP BY p.tienda ORDER BY n DESC""", (fecha,))}
        vig = alertas.vigilancia(con, fecha, config["productos"].get("umbral_descuento", 30), categorias)
        resultado = alertas.notificar(lista, f"{fecha} (correo de prueba)", categorias,
                                      url_panel(), revisadas, vig)
    except Exception as e:  # noqa: BLE001
        resultado = f"ERROR al enviar: {type(e).__name__}: {str(e)[:300]}"
    salida = RAIZ / "diagnostico" / "correo_resultado.txt"
    salida.parent.mkdir(exist_ok=True)
    salida.write_text(f"{datetime.now(ZoneInfo('America/Santiago')):%Y-%m-%d %H:%M} {resultado}\n", encoding="utf-8")
    print(resultado)
    return 0


def cmd_panel(args) -> int:
    config = cargar_config()
    con = db.conectar(RUTA_DB)
    fila = con.execute("SELECT MAX(fecha) FROM precios").fetchone()
    print(panel.exportar(con, fila[0] or hoy(), config, SITIO))
    return 0


def cmd_demo(args) -> int:
    from .demo import generar
    config = cargar_config()
    ruta = DATOS / "demo.sqlite"
    ruta.unlink(missing_ok=True)
    con = db.conectar(ruta)
    fecha = generar(con, config, dias=args.dias)
    categorias = config["productos"]["categorias"]
    for dia in sorted({f[0] for f in con.execute("SELECT DISTINCT fecha FROM precios")})[-args.dias:]:
        alertas.detectar(con, dia, config["productos"].get("umbral_descuento", 30),
                         config["productos"].get("dias_historial", 60), categorias,
                             {t["id"]: t for t in config["tiendas"]})
    con.commit()
    print(panel.exportar(con, fecha, config, RAIZ / "sitio-demo", demo=True))
    return 0


def cmd_licitaciones(args) -> int:
    from . import licitaciones as lic
    ticket = (os.environ.get("MERCADOPUBLICO_TICKET") or "").strip()
    if not ticket:
        print("Falta el secreto MERCADOPUBLICO_TICKET (ver README, sección Licitaciones del Estado)")
        return 1
    config = yaml.safe_load((RAIZ / "config" / "licitaciones.yaml").read_text(encoding="utf-8"))
    fecha = hoy()
    vigentes, activas = lic.buscar(ticket, config)
    ruta_vistas = DATOS / "licitaciones_vistas.json"
    vistas = lic.cargar_vistas(ruta_vistas)
    nuevas = [x for x in vigentes if x.codigo not in vistas]
    print(f"{activas} activas revisadas; {len(vigentes)} de interés; {len(nuevas)} nuevas")
    if nuevas and not args.sin_avisos:
        print(alertas.enviar_correo(*lic.correo(nuevas, len(vigentes), fecha)))
    lic.guardar_vistas(ruta_vistas, vistas, vigentes, fecha)
    (DATOS / "LICITACIONES.md").write_text(lic.estado_markdown(vigentes, fecha, activas), encoding="utf-8")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ofertas", description="Buscador de ofertas familiar")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--pausa", type=float, default=1.5, help="segundos entre peticiones a una tienda")
    sub = parser.add_subparsers(dest="comando", required=True)

    p = sub.add_parser("rastrear")
    p.add_argument("--fecha", help="fecha a registrar (AAAA-MM-DD), por defecto hoy en Chile")
    p.add_argument("--tienda", action="append", help="sólo estas tiendas (se puede repetir)")
    p.add_argument("--sin-avisos", action="store_true", help="no enviar Telegram/correo")
    p.add_argument("--paralelas", type=int, default=6, help="tiendas revisadas a la vez (cada una con su pausa)")
    p.set_defaults(func=cmd_rastrear)

    p = sub.add_parser("probar")
    p.add_argument("tienda")
    p.add_argument("termino", nargs="?")
    p.set_defaults(func=cmd_probar)

    sub.add_parser("panel").set_defaults(func=cmd_panel)

    p = sub.add_parser("grupo", help="revisa un grupo de categorías y envía su reporte (p. ej. viaje)")
    p.add_argument("grupo")
    p.add_argument("--sin-avisos", action="store_true")
    p.set_defaults(func=cmd_grupo)
    p = sub.add_parser("reporte-agrupado", help="reporte de categorías con aviso_agrupado (p. ej. bicicletas)")
    p.add_argument("grupo")
    p.add_argument("--dias", type=int, default=4, help="ofertas de los últimos N días (por defecto 4)")
    p.add_argument("--sin-avisos", action="store_true")
    p.set_defaults(func=cmd_reporte_agrupado)
    sub.add_parser("correo-prueba").set_defaults(func=cmd_correo_prueba)

    p = sub.add_parser("licitaciones", help="licitaciones nuevas de consultoría y educación (Mercado Público)")
    p.add_argument("--sin-avisos", action="store_true")
    p.set_defaults(func=cmd_licitaciones)

    p = sub.add_parser("demo")
    p.add_argument("--dias", type=int, default=90)
    p.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

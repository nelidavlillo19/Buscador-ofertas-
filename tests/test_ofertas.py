from datetime import date, timedelta
from pathlib import Path

import yaml

from ofertas import alertas, db
from ofertas.adapters.jsonld import extraer_productos
from ofertas.adapters.shopify import Shopify
from ofertas.adapters.vtex import Vtex
from ofertas.filtros import aplicar_filtro, clasificar
from ofertas.modelos import Producto, Variante

TIENDA = {"id": "t", "url": "https://tienda.cl"}


def test_shopify_toma_variante_mas_barata_disponible():
    p = Shopify(TIENDA, None)._producto({
        "id": 1, "title": "Polera niña", "handle": "polera", "vendor": "X",
        "images": [{"src": "//cdn/img.jpg"}],
        "variants": [
            {"title": "2", "price": "9990.00", "compare_at_price": "14990.00", "available": True},
            {"title": "4", "price": "5990.00", "compare_at_price": None, "available": False},
        ],
    })
    assert (p.precio, p.precio_lista) == (9990, 14990)
    assert (p.url, p.imagen) == ("https://tienda.cl/products/polera", "https://cdn/img.jpg")
    assert p.descuento_declarado == 33.4


def test_shopify_js_en_centavos():
    p = Shopify(TIENDA, None)._producto(
        {"id": 2, "title": "Zapato", "handle": "z", "variants": [{"title": "22", "price": 3999000,
                                                                   "compare_at_price": 4999000}]},
        centavos=True)
    assert (p.precio, p.precio_lista) == (39990, 49990)


def test_vtex_lee_price_y_listprice():
    p = Vtex(TIENDA, None)._producto({
        "productId": "55", "productName": "Compota manzana", "brand": "B", "link": "https://tienda.cl/compota/p",
        "items": [{"name": "90 g", "images": [{"imageUrl": "i.jpg"}],
                   "sellers": [{"commertialOffer": {"Price": 690, "ListPrice": 990, "AvailableQuantity": 10}}]}],
    })
    assert (p.sku, p.precio, p.precio_lista, p.disponible) == ("55", 690, 990, True)


def test_jsonld_itemlist():
    html = """<script type="application/ld+json">{"@type":"ItemList","itemListElement":[
      {"@type":"ListItem","item":{"@type":"Product","name":"Café grano 1kg","sku":"A1","url":"/cafe",
       "offers":{"@type":"Offer","price":"15990","availability":"InStock"}}}]}</script>"""
    [p] = extraer_productos(html, "t", "https://tienda.cl")
    assert (p.nombre, p.sku, p.precio, p.url) == ("Café grano 1kg", "A1", 15990, "https://tienda.cl/cafe")


def test_filtro_tallas_ajusta_precio_y_no_confunde_12_con_2():
    cat = {"incluir": ["niña"], "tallas": ["2"]}
    p = Producto("t", "1", "Vestido Nina", "u", 5000, variantes=[
        Variante("12", 5000), Variante("2", 8000, 12000), Variante("24M", 4000)])
    assert aplicar_filtro(p, cat).precio == 8000
    sin_talla = Producto("t", "2", "Vestido niña", "u", 5000, variantes=[Variante("12", 5000)])
    assert aplicar_filtro(sin_talla, cat) is None


def test_clasificar_respeta_excluir():
    cats = {"juguetes_mascotas": {"incluir": ["juguete"], "excluir": []},
            "juguetes_ninos": {"incluir": ["juguete"], "excluir": ["perro"]}}
    p = Producto("t", "1", "Juguete didáctico", "u", 1000)
    assert clasificar(p, cats, ["juguetes_ninos"]) == "juguetes_ninos"
    p2 = Producto("t", "2", "Juguete perro", "u", 1000)
    assert clasificar(p2, cats, ["juguetes_ninos"]) is None


def test_alertas_declarada_e_historica(tmp_path):
    con = db.conectar(tmp_path / "x.sqlite")
    hoy = date(2026, 9, 29)
    for i in range(10, 0, -1):
        dia = (hoy - timedelta(days=i)).isoformat()
        db.guardar(con, Producto("t", "a", "Cafetera", "u", 100000, categoria="cafeteras"), dia)
        db.guardar(con, Producto("t", "b", "Galletas", "u", 1000, categoria="galletas_colacion"), dia)
    # a: baja real 40% sin anuncio; b: "oferta" inflada (lista 2000) que no es real vs historial
    db.guardar(con, Producto("t", "a", "Cafetera", "u", 60000), hoy.isoformat())
    db.guardar(con, Producto("t", "b", "Galletas", "u", 1000, precio_lista=2000), hoy.isoformat())
    res = {(a.producto_id, a.tipo): a.descuento for a in alertas.detectar(con, hoy.isoformat(), 30, 60)}
    assert res == {("t:a", "historico"): 40.0, ("t:b", "declarado"): 50.0}


def test_alerta_no_se_repite_al_dia_siguiente(tmp_path):
    con = db.conectar(tmp_path / "x.sqlite")
    for dia, precio in [("2026-09-28", 500), ("2026-09-29", 500), ("2026-09-30", 400)]:
        db.guardar(con, Producto("t", "a", "Barrita", "u", precio, precio_lista=1000), dia)
    nuevas = [[a.nueva for a in alertas.detectar(con, d, 30, 60)] for d in ("2026-09-28", "2026-09-29", "2026-09-30")]
    assert nuevas == [[True], [False], [True]]  # vuelve a avisar sólo si baja más


def test_traje_bano_exige_tipo_y_genero_y_talla():
    import yaml
    cats = yaml.safe_load(open("config/productos.yaml", encoding="utf-8"))["categorias"]
    traje = Producto("t", "1", "Traje de Baño UV Niña Flores", "u", 9990,
                     variantes=[Variante("2", 9990), Variante("4", 8990)])
    assert clasificar(traje, cats, None) == "traje_bano_nina_t2"
    polera = Producto("t", "2", "Polera niña manga corta", "u", 5990, variantes=[Variante("2", 5990)])
    assert clasificar(polera, cats, None) == "ropa_nina_t2"
    crema = Producto("t", "3", "Crema hidratante corporal infantil 400 ml", "u", 5990)
    assert clasificar(crema, cats, None) == "crema_cuerpo_ninos"


def test_instax_avisa_cualquier_oferta(tmp_path):
    import yaml
    cats = yaml.safe_load(open("config/productos.yaml", encoding="utf-8"))["categorias"]
    film = Producto("t", "f", "Fujifilm Instax Mini Film Pack 20 fotos", "u", 15990, precio_lista=16990)
    camara = Producto("t", "c", "Cámara Instax Mini 12", "u", 69990)
    assert clasificar(film, cats, None) == "pelicula_instax_mini"
    assert clasificar(camara, cats, None) is None
    con = db.conectar(tmp_path / "x.sqlite")
    film.categoria = "pelicula_instax_mini"
    db.guardar(con, film, "2026-09-30")
    db.guardar(con, Producto("t", "g", "Galletas", "u", 900, precio_lista=1000, categoria="galletas_colacion"),
               "2026-09-30")
    res = alertas.detectar(con, "2026-09-30", 30, 60, cats)
    # galletas -10% no alcanza el 30%; la película avisa por la oferta y por costar $800 por foto
    assert sorted((a.producto_id, a.tipo) for a in res) == [("t:f", "declarado"), ("t:f", "por_unidad")]


def test_talla_no_confunde_meses_con_anios():
    from ofertas.filtros import _talla_coincide
    seis = ["6", "6A", "6 años", "6T"]
    assert _talla_coincide("5-6A", seis) and _talla_coincide("6-7A", seis) and _talla_coincide("6 años", seis)
    assert not _talla_coincide("6-9M", seis) and not _talla_coincide("3-6M", seis) and not _talla_coincide("6M", seis)


def test_aviso_limita_por_categoria_y_un_aviso_por_producto():
    muchas = [alertas.Alerta(f"t:{i}", "declarado", 50, 1, 2, categoria="calzado") for i in range(20)]
    muchas += [alertas.Alerta("t:x", "declarado", 40, 1, 2, categoria="cafe"),
               alertas.Alerta("t:x", "historico", 45, 1, 2, categoria="cafe")]
    elegidas = alertas.seleccionar_para_aviso(muchas)
    assert len(elegidas) == 6 and [a.tipo for a in elegidas if a.producto_id == "t:x"] == ["historico"]


def test_sfcc_superzoo_oferta_y_rango():
    from ofertas.adapters.sfcc import extraer
    tarjeta = '''<div class="product" data-pid="{pid}" data-url="x"><div class="product-tile">
      <img class="tile-image" src="/img.jpg"/><span class="product-brand text-micro">Marca</span>
      <div class="pdp-link"><a class="link" href="/p/{pid}.html"><h2 class="text-base">Alimento perro {pid}</h2></a></div>
      <div class="price">{precio}</div><!-- END_dwmarker -->'''
    oferta = ('<span><del><span class="strike-through list"><span class="value" content="64990">$64.990</span>'
              '</span></del><span class="sales"><span class="value" content="39990">$39.990</span></span></span>')
    rango = ('<span class="range"><span class="sales"><span class="value" content="26341"></span></span> - '
             '<span class="sales"><span class="value" content="59990"></span></span></span>')
    a, b = extraer(tarjeta.format(pid="A", precio=oferta) + tarjeta.format(pid="B", precio=rango), "sz", "https://s.cl")
    assert (a.precio, a.precio_lista, a.url) == (39990, 64990, "https://s.cl/p/A.html")
    assert (b.precio, b.precio_lista) == (26341, None)


def test_falabella_next_data_ignora_precio_cmr():
    import json
    from ofertas.adapters.falabella import extraer
    datos = {"props": {"pageProps": {"results": [{
        "skuId": "9", "displayName": "Pack de 20 Film Instax Mini", "url": "https://f/9", "brand": "FUJIFILM",
        "sellerName": "Dust2", "mediaUrls": ["https://img"],
        "prices": [{"type": "cmrPrice", "price": ["19.990"], "crossed": False},
                   {"type": "eventPrice", "price": ["21.990"], "crossed": False},
                   {"type": "normalPrice", "price": ["29.490"], "crossed": True}]}]}}}
    [p] = extraer(f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(datos)}</script>', "falabella")
    assert (p.precio, p.precio_lista, p.nombre) == (21990, 29490, "Pack de 20 Film Instax Mini (vende Dust2)")


def test_cencosud_render_data():
    import json
    from ofertas.adapters.cencosud import productos_render
    datos = {"plp": {"plp_products": {"products": [{"productId": "1", "productName": "Compota"}]}}}
    pagina = f"<script>window.__renderData = {json.dumps(json.dumps(datos))};</script>"
    assert productos_render(pagina)[0]["productName"] == "Compota"


def test_ikea_avisa_productos_bajo_10000_y_peluches_primero(tmp_path):
    import yaml
    cats = yaml.safe_load(open("config/productos.yaml", encoding="utf-8"))["categorias"]
    con = db.conectar(tmp_path / "x.sqlite")
    peluche = Producto("ikea", "p", "DJUNGELSKOG Peluche oso", "u", 9990)
    caja = Producto("ikea", "c", "Caja organizadora", "u", 4990)
    mueble = Producto("ikea", "m", "Estante", "u", 59990)
    assert clasificar(peluche, cats, None) == "peluches"
    peluche.categoria, caja.categoria, mueble.categoria = "peluches", "organizacion_hogar", "organizacion_hogar"
    for p in (caja, peluche, mueble):
        db.guardar(con, p, "2026-10-03")
    res = alertas.detectar(con, "2026-10-03", 30, 60, cats, {"ikea": {"alerta_precio_maximo": 10000}})
    assert sorted((a.producto_id, a.tipo) for a in res) == [("ikea:c", "precio_bajo"), ("ikea:p", "precio_bajo")]
    assert alertas.seleccionar_para_aviso(res, cats)[0].producto_id == "ikea:p"


def test_ikea_api():
    from ofertas.adapters.ikea import extraer
    datos = {"searchResultPage": {"products": {"main": {"items": [{"product": {
        "itemNo": "00402808", "name": "DJUNGELSKOG", "typeName": "Peluche", "pipUrl": "https://ikea/p/1",
        "allProductImage": [{"altText": "DJUNGELSKOG Peluche, orangután"}], "onlineSellable": True,
        "salesPrice": {"numeral": 12990.0, "previous": {"wholeNumber": "16.990"}}}}]}}}}
    [p] = extraer(datos, "ikea")
    assert (p.nombre, p.precio, p.precio_lista) == ("DJUNGELSKOG Peluche, orangután", 12990, 16990)


def test_instax_cuenta_fotos_y_avisa_bajo_1000_por_foto(tmp_path):
    import yaml
    from ofertas.unidades import contar
    assert contar("PELÍCULA PACK X2 INSTAX MINI 2×20") == 40
    assert contar("Pelicula Instax Mini 10X2 Pack") == 20
    assert contar("INSTAX MINI 10/PK HEART SKETCH") == 10
    assert contar("Twin Pack 20 Hojas 53x86mm") == 20
    assert contar("Pack X3 películas Instax Mini 60 fotos") == 60
    assert contar("PACK X4 PELÍCULA INSTAX MINI 80 UN") == 80
    cats = yaml.safe_load(open("config/productos.yaml", encoding="utf-8"))["categorias"]
    con = db.conectar(tmp_path / "x.sqlite")
    barato = Producto("f", "a", "Pack X5 películas Instax mini 100 fotos", "u", 87990, categoria="pelicula_instax_mini")
    justo = Producto("f", "b", "Pack Instax Film Mini 100 Fotos", "u", 99990, categoria="pelicula_instax_mini")
    for p in (barato, justo):
        db.guardar(con, p, "2026-10-04")
    res = alertas.detectar(con, "2026-10-04", 30, 60, cats)
    assert [(a.producto_id, a.tipo, a.referencia) for a in res] == [("f:a", "por_unidad", 880)]
    assert alertas.insignia(res[0]) == "$880 c/foto"


def test_oferta_inflada_no_se_avisa_y_queda_en_vigilancia(tmp_path):
    con = db.conectar(tmp_path / "x.sqlite")
    # 5 días a $6.796 (-60%); antes del CyberDay sube a $8.495 y lo anuncia como "-50%"
    for d in range(25, 30):
        db.guardar(con, Producto("c", "t", "Traje de baño", "u", 6796, precio_lista=16990, categoria="ropa"),
                   f"2026-09-{d}")
    db.guardar(con, Producto("c", "t", "Traje de baño", "u", 8495, precio_lista=16990, categoria="ropa"), "2026-09-30")
    assert [a for a in alertas.detectar(con, "2026-09-30", 30, 60) if a.tipo == "declarado"] == []
    vig = alertas.vigilancia(con, "2026-09-30", 30)
    assert [(i["producto_id"], i["minimo"], i["subida"]) for i in vig["infladas"]] == [("c:t", 6796, 25.0)]
    assert [i["producto_id"] for i in vig["subidas"]] == ["c:t"]
    # una baja real bajo el mínimo de 30 días sí se avisa
    db.guardar(con, Producto("c", "t", "Traje de baño", "u", 4990, precio_lista=16990, categoria="ropa"), "2026-10-01")
    [a] = [a for a in alertas.detectar(con, "2026-10-01", 30, 60) if a.tipo == "declarado"]
    assert a.nota.startswith("precio más bajo en 30 días")


def test_modo_solo_nuevas_no_envia_sin_novedades_y_omite_vigentes():
    vieja = alertas.Alerta("t:a", "declarado", 50, 1000, 2000, "Vieja", "t", "u", "c", nueva=False)
    nueva = alertas.Alerta("t:b", "declarado", 40, 600, 1000, "Nueva", "t", "u", "c", nueva=True)
    assert "no se envió" in alertas.notificar([vieja], "2026-10-05", {}, solo_nuevas=True)
    asunto, texto, html = alertas.resumen_diario([vieja, nueva], "2026-10-05", {}, {}, solo_nuevas=True)
    assert "1 ofertas nuevas" in asunto and "Nueva" in html and "Vieja" not in html


def test_categorias_de_las_fotos():
    import yaml
    cats = yaml.safe_load(open("config/productos.yaml", encoding="utf-8"))["categorias"]
    casos = {
        "Película Polaroid Color i-Type Film 8 fotos": "pelicula_polaroid",
        "Polaroid Go Film doble pack": None,             # otro formato, no sirve para la Polaroid Lab
        "Hot Wheels Mario Kart Waluigi": "hot_wheels_mario_kart",
        "Escalera cuerda plast 2m": "juegos_escalada",
        "Jugo orgánico manzana AMA 200 ml": "snacks_bebe_marcas",
        "Cama para perro": None,                         # "<ama>" exige la palabra completa
        "Zapatero 2 niveles plegable bambú": "organizacion_hogar",
    }
    for nombre, esperado in casos.items():
        r = clasificar(Producto("x", "1", nombre, "u", 1000), cats, None)
        assert r == esperado or (esperado is None and r not in ("pelicula_polaroid", "snacks_bebe_marcas")), nombre


def test_lider_walmart_next_data():
    import json
    from ofertas.adapters.walmart import extraer
    datos = {"props": {"pageProps": {"initialData": {"searchResult": {"itemStacks": [{"items": [
        {"usItemId": "1", "name": "Yoguito Frutilla con bombilla", "canonicalUrl": "/ip/yoguito/1",
         "priceInfo": {"linePrice": "$1.883", "wasPrice": "$2.690"}, "image": "i.jpg"},
        {"usItemId": "2", "name": "", "priceInfo": {"linePrice": "$3.290"}, "isOutOfStock": True}]}]}}}}}
    [p] = extraer(f"<script id=__NEXT_DATA__ type=application/json>{json.dumps(datos)}</script>", "lider",
                  "https://super.lider.cl")
    assert (p.nombre, p.precio, p.precio_lista, p.url) == ("Yoguito Frutilla con bombilla", 1883, 2690,
                                                           "https://super.lider.cl/ip/yoguito/1")


def test_farmacias_cruzverde_y_salcobrand_usan_precio_publico():
    from ofertas.adapters import cruzverde, salcobrand
    [c] = cruzverde.extraer({"hits": [{"productId": "1", "productName": "Pañales XXG 60", "brand": "PAMPERS",
                                       "prices": {"price-sale-cl": 17759, "price-list-cl": 32290}, "stock": 3}]},
                            "cruzverde", "https://www.cruzverde.cl")
    assert (c.precio, c.precio_lista, c.marca, c.url) == (17759, 32290, "Pampers",
                                                         "https://www.cruzverde.cl/panales-xxg-60/1.html")
    [s] = salcobrand.extraer({"hits": [{"sku": "9", "name": "Pañales Pampers XXG 60", "slug": "p-xxg",
                                        "normal_price": 31899, "direct_discount": "17544.0",
                                        "direct_discount_sbpay": "14355.0", "has_stock": True}]},
                             "salcobrand", "https://salcobrand.cl")
    assert (s.precio, s.precio_lista, s.url) == (17544, 31899, "https://salcobrand.cl/products/p-xxg")


def test_reporte_de_viaje(tmp_path):
    con = db.conectar(tmp_path / "x.sqlite")
    cats = {"maleta_cabina": {"nombre": "Maleta de cabina", "grupo": "viaje"}}
    db.guardar(con, Producto("f", "m1", "Maleta cabina 20", "u", 39990, precio_lista=79990, categoria="maleta_cabina"),
               "2026-10-05")
    db.guardar(con, Producto("f", "m2", "Maleta cabina S", "u", 29990, categoria="maleta_cabina"), "2026-10-05")
    lista = alertas.detectar(con, "2026-10-05", 30, 60, cats)
    asunto, texto, html = alertas.reporte_grupo(con, "2026-10-05", cats, {"f": "Falabella"}, lista,
                                                {"Falabella": 2}, "🧳 Reporte de viaje")
    assert "1 ofertas nuevas" in asunto and "Maleta cabina 20" in html and "-50%" in html
    assert texto.index("Maleta cabina 20") < texto.rindex("Maleta cabina S")   # lo más rebajado primero


def test_hm_usa_departamento_para_saber_si_es_de_nina():
    cats = yaml.safe_load((Path(__file__).parent.parent / "config/productos.yaml").read_text())["categorias"]
    item = lambda talla: {"name": f"Vestido {talla}", "sellers": [{"commertialOffer": {  # noqa: E731
        "Price": 2990, "ListPrice": 5990, "AvailableQuantity": 5}}]}
    datos = {"productId": "1", "productName": "Vestido estampado", "brand": "H&M", "linkText": "1",
             "categories": ["/NIÑOS/NIÑA 2-8A/ROPA/VESTIDOS/kids_girls/", "/NIÑOS/"],
             "items": [item("2-3A"), item("4-5A")]}
    p = Vtex({"id": "hm", "url": "https://cl.hm.com", "nombre_con_categoria": True}, None)._producto(datos)
    assert p.nombre == "Vestido estampado · NIÑOS NIÑA 2-8A"
    assert clasificar(p, cats, ["ropa_nina_t2", "calzado_mujer"]) == "ropa_nina_t2"
    mujer = Vtex({"id": "hm", "url": "https://cl.hm.com", "nombre_con_categoria": True}, None)._producto(
        {**datos, "categories": ["/MUJER/VESTIDOS/"]})
    assert clasificar(mujer, cats, ["calzado_mujer"]) is None


def test_cocina_madera_avisa_precio_bajo_o_bien_evaluada_con_descuento(tmp_path):
    cats = yaml.safe_load((Path(__file__).parent.parent / "config/productos.yaml").read_text())["categorias"]
    con = db.conectar(tmp_path / "x.sqlite")
    hoy = "2026-10-14"
    prods = [
        ("scoop", "Cocina De Juego Infantil De Madera", 69990, 129990, 4.3, 27),   # precio bajo
        ("bandu", "Cocina de Juguete Infantil Madera Bandú", 99000, 110000, 4.9, 38),  # bien evaluada
        ("muvter", "Cocina de Madera Infantil Dream Kitchen", 129990, None, 4.7, 18),  # sin descuento
        ("form", "Cocina Infantil de Madera Maia", 119900, 139900, 5.0, 2),           # pocas opiniones
        ("mini", "Cocina madera mini", 18990, 19990, None, 0),                         # muy barata
    ]
    for sku, nombre, precio, lista, cal, ev in prods:
        p = Producto("falabella", sku, nombre, "u", precio, lista, calificacion=cal, evaluaciones=ev)
        p.categoria = aplicar_filtro(p, cats["cocina_juguete_madera"]) and "cocina_juguete_madera"
        db.guardar(con, p, hoy)
    res = alertas.detectar(con, hoy, 30, 60, cats)
    tipos = {(a.producto_id, a.tipo) for a in res}
    assert ("falabella:scoop", "precio_bajo") in tipos and ("falabella:bandu", "bien_evaluada") in tipos
    assert not {pid for pid, _ in tipos} & {"falabella:muvter", "falabella:form", "falabella:mini"}
    assert "4.9" in next(a.nota for a in res if a.tipo == "bien_evaluada")


def test_pampers_por_panal_y_talla_l():
    from ofertas.filtros import _talla_coincide
    from ofertas.unidades import contar
    assert contar("Pañal Pants XXG CS x46ud") == 46 and contar("Premium Care XXG 56 pañales") == 56
    assert _talla_coincide("Polera L", ["L"]) and not _talla_coincide("Polera XL", ["L"])
    assert not _talla_coincide("Polera Lila M", ["L"])


def test_bicicleta_solo_avisa_bien_evaluadas_y_sin_rueditas(tmp_path):
    cats = yaml.safe_load((Path(__file__).parent.parent / "config/productos.yaml").read_text())["categorias"]
    cat = cats["bicicleta_aro16"]
    assert not aplicar_filtro(Producto("f", "r", "Bicicleta Aro 16 Niño con Ruedas de Apoyo", "u", 1), cat)
    con = db.conectar(tmp_path / "x.sqlite")
    for sku, cal, ev in (("buena", 4.7, 20), ("sin_nota", None, 0)):
        p = Producto("falabella", sku, "Bicicleta Aro 16 Niño Azul", "u", 60000, 120000, calificacion=cal, evaluaciones=ev)
        p.categoria = "bicicleta_aro16"
        db.guardar(con, p, "2026-10-14")
    res = alertas.detectar(con, "2026-10-14", 30, 60, cats)
    assert {a.producto_id for a in res} == {"falabella:buena"}


def test_bicicletas_fuera_del_correo_diario_y_aviso_inmediato_desde_50():
    cats = yaml.safe_load((Path(__file__).parent.parent / "config/productos.yaml").read_text())["categorias"]
    bici40 = alertas.Alerta("f:1", "declarado", 40, 60000, 100000, "Bicicleta Aro 16", "f", "u", "bicicleta_aro16")
    bici55 = alertas.Alerta("f:2", "declarado", 55, 45000, 100000, "Bicicleta Aro 14", "f", "u", "bicicleta_nino_marcas")
    vieja = alertas.Alerta("f:3", "declarado", 60, 40000, 100000, "Bicicleta Aro 16", "f", "u", "bicicleta_aro16",
                           nueva=False)
    jugo = alertas.Alerta("j:1", "declarado", 35, 1000, 1540, "Jugo naranja", "j", "u", "jugo_naranja")
    diarias, agrupadas = alertas.separar_agrupadas([bici40, bici55, vieja, jugo], cats)
    assert diarias == [jugo] and len(agrupadas["bicicletas"]) == 3
    assert alertas.urgentes(agrupadas["bicicletas"], cats) == [bici55]


def test_reporte_agrupado_bicicletas(tmp_path, monkeypatch):
    import ofertas.__main__ as cli
    monkeypatch.setattr(cli, "RUTA_DB", tmp_path / "p.sqlite")
    monkeypatch.setattr(cli, "DATOS", tmp_path)
    con = db.conectar(tmp_path / "p.sqlite")
    p = Producto("falabella", "b1", "Bicicleta Aro 16 Niño", "u", 70000, 100000)
    p.categoria = "bicicleta_aro16"
    db.guardar(con, p, "2026-11-09")
    con.execute("INSERT INTO alertas VALUES ('falabella:b1', '2026-11-08', 'declarado', 30, 70000, 100000)")
    con.commit()
    assert cli.main(["reporte-agrupado", "bicicletas", "--sin-avisos"]) == 0
    estado = (tmp_path / "ESTADO_BICICLETAS.md").read_text()
    assert "Ofertas de los últimos 4 días: 1" in estado


def test_sandalias_ninos_avisa_bajo_6500_sin_oferta(tmp_path):
    cats = yaml.safe_load((Path(__file__).parent.parent / "config/productos.yaml").read_text())["categorias"]
    cat = cats["sandalias_agua_ninos"]
    assert aplicar_filtro(Producto("h", "1", "Zapatilla De Agua Infantil Wetland", "u", 3000), cat)
    assert not aplicar_filtro(Producto("h", "2", "Sandalia Mujer Café", "u", 3000), cat)
    con = db.conectar(tmp_path / "x.sqlite")
    for sku, precio in (("barata", 4990), ("cara", 12990)):
        p = Producto("hites", sku, "Sandalia Niña Rosado", "u", precio)
        p.categoria = "sandalias_agua_ninos"
        db.guardar(con, p, "2026-12-02")
    res = alertas.detectar(con, "2026-12-02", 30, 60, cats)
    assert {(a.producto_id, a.tipo) for a in res} == {("hites:barata", "precio_bajo")}


def test_tricot_lee_data_ga():
    from ofertas.adapters.sfcc import extraer_tricot
    ga = ('{&quot;ecommerce&quot;:{&quot;items&quot;:[{&quot;item_id&quot;:&quot;412970&quot;,&quot;item_name&quot;:'
          '&quot;Sandalia infantil (24 a 29) cupcake&quot;,&quot;discount&quot;:9000,&quot;item_brand&quot;:&quot;Coogi&quot;,'
          '&quot;price&quot;:2990}]}}')
    pagina = (f'<div class="product h-100" data-pid="412970"><a href="/sandalia-infantil-412970.html">'
              f'<img data-src="https://x/i.jpg" data-ga="{ga}"></a></div>')
    p = extraer_tricot(pagina, "tricot", "https://www.tricot.cl")[0]
    assert (p.sku, p.precio, p.precio_lista, p.marca) == ("412970", 2990, 11990, "Coogi")
    assert p.url == "https://www.tricot.cl/sandalia-infantil-412970.html"


def test_shopify_sigue_productos_puntuales():
    class ClienteFalso:
        def json(self, url):
            assert url == "https://t.cl/products/bici-16.js"
            return {"id": 9, "handle": "bici-16", "title": "Bicicleta Raleigh Maverick Aro 16",
                    "variants": [{"title": "Default", "price": 11999000, "compare_at_price": 15999000, "available": True}]}
    a = Shopify({"id": "t", "url": "https://t.cl", "seguir": ["bici-16"]}, ClienteFalso())
    [p] = a.seguidos()
    assert (p.precio, p.precio_lista, p.url) == (119990, 159990, "https://t.cl/products/bici-16")

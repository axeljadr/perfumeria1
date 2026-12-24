"""Pruebas del motor de filtros y de cada pantalla que lo usa."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apartados.models import PagoApartado, PedidoApartado, PedidoApartadoItem
from catalogo.models import Acorde, FamiliaOlfativa, Nota, Perfume, Presentacion
from contabilidad.models import Compra, Concepto, Inventario, Movimiento, ReservaInventario
from contabilidad.servicios_inventario import registrar_movimiento, unidades_disponibles
from tienda.models import PedidoOnline

from .filtros import ConjuntoFiltros, Opciones, RangoFechas, RangoNumero, buscar

ALMACENES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=ALMACENES, RATELIMIT_ENABLE=False)
class FiltrosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user("staff-filtros", password="x", is_staff=True)
        cls.oriental = FamiliaOlfativa.objects.create(nombre="Oriental")
        cls.jazmin = Nota.objects.create(nombre="Jazmín")
        cls.vainilla = Nota.objects.create(nombre="Vainilla")
        cls.dulce = Acorde.objects.create(nombre="Dulce")
        cls.yara = Perfume.objects.create(
            nombre="Yara", marca="Lattafa", genero="mujer", familia_olfativa=cls.oriental, estela="fuerte"
        )
        cls.asad = Perfume.objects.create(nombre="Asad", marca="lattafa ", genero="hombre")
        cls.club = Perfume.objects.create(nombre="Club de Nuit", marca="Armaf", genero="unisex")
        cls.yara.notas.add(cls.jazmin, cls.vainilla)
        cls.asad.notas.add(cls.vainilla)
        cls.yara.acordes.add(cls.dulce)

        def presentacion(perfume, tipo, ml, precio):
            return Presentacion.objects.create(
                perfume=perfume, tipo=tipo, volumen_ml=ml, precio=Decimal(precio)
            )

        cls.yara_5 = presentacion(cls.yara, "decant", "5", "90")
        cls.yara_100 = presentacion(cls.yara, "original", "100", "650")
        cls.asad_10 = presentacion(cls.asad, "decant", "10", "200")
        cls.club_105 = presentacion(cls.club, "original", "105", "900")
        registrar_movimiento(cls.yara_5.inventario_id, Decimal("12"), "saldo_inicial")

        def pedido(cliente, estado, pres, pago=None, surtido=True):
            p = PedidoApartado.objects.create(cliente_nombre=cliente, estado=estado)
            PedidoApartadoItem.objects.create(
                pedido=p, presentacion=pres, cantidad=2, precio_unitario=pres.precio, surtido=surtido
            )
            if pago:
                PagoApartado.objects.create(
                    pedido=p, fecha=timezone.localdate(), monto=Decimal(pago), metodo="transferencia"
                )
            return p

        cls.p_abierto = pedido("María Peña", "abierto", cls.yara_5, "50", surtido=False)
        cls.p_liquidado = pedido("Luis", "liquidado", cls.asad_10, "400")
        cls.p_cancelado = pedido("Ana", "cancelado", cls.club_105)

        cls.venta = Concepto.objects.create(nombre="Venta", tipo="ingreso")
        cls.renta = Concepto.objects.create(nombre="Renta", tipo="egreso")
        cls.mov_venta = Movimiento.objects.create(concepto=cls.venta, monto=Decimal("500"), descripcion="Mostrador")
        cls.mov_renta = Movimiento.objects.create(concepto=cls.renta, monto=Decimal("80"), estado="pendiente")
        cls.compra = Compra.objects.create(
            perfume=cls.yara, proveedor="Proveedor A", cantidad_comprada=2, precio_unitario=Decimal("300"),
            costo_total=Decimal("600"), estado="completada", movimiento_contable=cls.mov_renta,
        )
        cls.compra_b = Compra.objects.create(
            perfume=cls.club, proveedor="Bodega", cantidad_comprada=1, precio_unitario=Decimal("500"),
            costo_total=Decimal("500"),
        )

    def setUp(self):
        self.client.force_login(self.staff)

    def pks(self, vista, clave, **params):
        respuesta = self.client.get(reverse(vista), params)
        self.assertEqual(respuesta.status_code, 200)
        return {getattr(o, "pk", o) for o in respuesta.context[clave]}

    # ---------- Motor ----------
    def conjunto(self, consulta, *filtros, **kwargs):
        return ConjuntoFiltros(RequestFactory().get("/x/?" + consulta), filtros, **kwargs)

    def test_busqueda_ignora_acentos_y_orden_de_palabras(self):
        for texto in ("jazmin", "JAZMÍN", "yara lattafa", "lattafa   yara"):
            hallados = buscar(Perfume.objects.all(), texto, ["nombre", "marca", "notas__nombre"])
            self.assertEqual(list(hallados), [self.yara], texto)
        self.assertFalse(buscar(Perfume.objects.all(), ".* (", ["nombre"]).exists())

    def test_valores_invalidos_se_ignoran(self):
        filtros = self.conjunto(
            "genero=hombre&genero=x'&precio_min=abc&precio_max=NaN&fecha_inicio=2026-99-99",
            Opciones("genero", "Género", Perfume.GENERO_CHOICES, campo="genero"),
            RangoNumero("precio", "Precio", campo="presentaciones__precio"),
            RangoFechas("fecha", "Fecha", campo="creado_en__date"),
        )
        self.assertEqual(list(filtros.aplicar(Perfume.objects.all())), [self.asad])
        self.assertEqual(filtros.total_activos, 1)

    def test_rango_invertido_se_corrige(self):
        filtros = self.conjunto("m_min=500&m_max=10", RangoNumero("m", "Monto"))
        self.assertEqual((filtros["m"].minimo, filtros["m"].maximo), (Decimal("10"), Decimal("500")))

    def test_fichas_quitan_solo_su_valor(self):
        filtros = self.conjunto(
            "genero=hombre&genero=mujer&page=3", Opciones("genero", "Género", Perfume.GENERO_CHOICES)
        )
        self.assertEqual([f["url"] for f in filtros.fichas], ["?genero=mujer", "?genero=hombre"])

    def test_valor_inicial_se_puede_quitar(self):
        def filtro():
            return Opciones("genero", "Género", Perfume.GENERO_CHOICES, campo="genero", inicial=["mujer"])

        filtros = self.conjunto("", filtro())
        self.assertEqual(filtros["genero"].valores, ["mujer"])
        self.assertEqual(filtros.fichas[0]["url"], "?genero=")
        self.assertEqual(self.conjunto("genero=", filtro())["genero"].valores, [])

    def test_unidades_disponibles_equivale_a_stock_disponible(self):
        ReservaInventario.objects.create(
            inventario_id=self.yara_5.inventario_id, cantidad=Decimal("4"), referencia_tipo="x",
            referencia_id=1, expira_en=timezone.now() + timedelta(hours=1),
        )
        presentaciones = Presentacion.objects.select_related("inventario")
        with self.assertNumQueries(2):
            unidades = unidades_disponibles(presentaciones)
        self.assertEqual(unidades, {p.pk: p.stock_disponible() for p in presentaciones})
        self.assertEqual(unidades[self.yara_5.pk], 1)

    # ---------- Catálogo ----------
    def test_catalogo_filtros_multiples(self):
        casos = [
            ({"genero": ["hombre", "mujer"]}, {self.yara, self.asad}),
            ({"marca": "Lattafa"}, {self.yara, self.asad}),  # junta "Lattafa" y "lattafa "
            ({"nota": [self.jazmin.pk, self.vainilla.pk]}, {self.yara, self.asad}),
            ({"nota": [self.jazmin.pk, self.vainilla.pk], "nota_modo": "todas"}, {self.yara}),
            ({"acorde": self.dulce.pk, "familia": self.oriental.pk, "estela": "fuerte"}, {self.yara}),
            ({"q": "vainilla"}, {self.yara, self.asad}),
            ({"disponibilidad": "existencia"}, {self.yara}),
            ({"disponibilidad": "pedido", "tipo": "decant"}, {self.asad}),
            ({"ml": ["5", "10"]}, {self.yara, self.asad}),
            # Yara tiene decant y tiene algo de $650, pero no un decant de $650
            ({"tipo": "decant", "precio_min": "300"}, set()),
            ({"precio_max": "250"}, {self.yara, self.asad}),
        ]
        for params, esperado in casos:
            self.assertEqual(self.pks("catalogo", "perfumes", **params), {p.pk for p in esperado}, params)

    def test_buscadores_json(self):
        datos = self.client.get(reverse("api_buscar_perfumes"), {"q": "lattafa yara"}).json()["resultados"]
        self.assertEqual([p["nombre"] for p in datos], ["Yara"])
        self.assertEqual(datos[0]["decants"][0]["stock"], 2)
        url = reverse("apartados:buscar_presentaciones")
        for texto, esperado in (("yara 5ml", self.yara_5), ("decant 10 ml", self.asad_10), ("yara original", self.yara_100)):
            self.assertEqual([p["id"] for p in self.client.get(url, {"q": texto}).json()], [esperado.pk], texto)
        self.assertEqual(self.client.get(reverse("buscar_nota"), {"q": "jazmin"}).json()[0]["nombre"], "Jazmín")

    def test_clasificacion(self):
        self.assertEqual(self.pks("notas_lista", "notas", q="jazmin"), {self.jazmin.pk})
        self.assertEqual(self.pks("familias_lista", "familias", uso="sin_uso"), set())
        self.assertEqual(self.pks("acordes_lista", "acordes", uso="en_uso"), {self.dulce.pk})
        self.assertEqual(self.pks("notas_lista", "notas", imagen="con"), set())

    # ---------- Pedidos ----------
    def test_pedidos(self):
        abierto, liquidado, cancelado = self.p_abierto, self.p_liquidado, self.p_cancelado
        casos = [
            ({"estado": ["abierto", "cancelado"]}, {abierto, cancelado}),
            ({"q": "pena"}, {abierto}),
            ({"q": "asad"}, {liquidado}),
            ({"pago": "parcial"}, {abierto}),
            ({"pago": "pagado"}, {liquidado}),
            ({"pago": "sin_pagos"}, set()),
            ({"surtido": "pendiente"}, {abierto}),
            ({"saldo_min": "1"}, {abierto}),
            ({"total_min": "300", "total_max": "500"}, {liquidado}),
            ({"metodo": "transferencia"}, {abierto, liquidado}),
            ({"perfume": self.yara.pk, "tipo": "decant"}, {abierto}),
            ({"fecha_fin": "2000-01-01"}, set()),
        ]
        for params, esperado in casos:
            self.assertEqual(
                self.pks("apartados:lista_pedidos", "pedidos", **params), {p.pk for p in esperado}, params
            )
        resumen = self.client.get(reverse("apartados:lista_pedidos")).context["resumen"]
        self.assertEqual(resumen["total"], Decimal("580"))
        self.assertEqual(resumen["saldo"], Decimal("130"))

    def test_por_surtir_no_recorta_el_faltante_al_filtrar(self):
        otro = PedidoApartado.objects.create(cliente_nombre="Zoe")
        PedidoApartadoItem.objects.create(
            pedido=otro, presentacion=self.yara_5, cantidad=2, precio_unitario=Decimal("90")
        )
        url = reverse("apartados:por_surtir")
        grupo, = self.client.get(url, {"q": "zoe", "situacion": "falta"}).context["grupos"]
        self.assertEqual(grupo["requerido"], Decimal("20"))
        self.assertEqual(grupo["faltante"], Decimal("8"))
        self.assertEqual(self.client.get(url, {"situacion": "alcanza"}).context["grupos"], [])
        self.assertContains(self.client.get(url, {"q": "nadie"}), "coincide con estos filtros")

    def test_mas_vendidas(self):
        def ids(**params):
            ranking = self.client.get(reverse("apartados:mas_vendidas"), params).context["ranking"]
            return [r["presentacion_id"] for r in ranking]

        self.assertEqual(ids(), [self.asad_10.pk])  # por defecto: liquidados y entregados
        self.assertCountEqual(ids(estado=""), [self.asad_10.pk, self.yara_5.pk])
        self.assertEqual(ids(estado="abierto", genero="mujer", ml="5"), [self.yara_5.pk])

    def test_panel_web(self):
        def pedido(nombre, estado, total, **extra):
            return PedidoOnline.objects.create(
                nombre=nombre, email="a@example.com", telefono="1", calle="c", numero="1", colonia="c",
                codigo_postal="88000", ciudad="Reynosa", estado_mx=extra.pop("estado_mx", "TM"),
                metodo_envio="local", subtotal=total, total=total, estado=estado, **extra,
            )

        uno = pedido("José", "pagado", Decimal("100"))
        dos = pedido("Rita", "sin_stock", Decimal("900"), estado_mx="NL")
        casos = [
            ({"q": "jose"}, {uno}),
            ({"atencion": "1"}, {dos}),
            ({"estado": ["pagado", "sin_stock"]}, {uno, dos}),
            ({"destino": "NL"}, {dos}),
            ({"total_max": "500", "guia": "sin"}, {uno}),
            ({"guia": "con"}, set()),
        ]
        for params, esperado in casos:
            self.assertEqual(self.pks("tienda:panel_lista", "pedidos", **params), {p.pk for p in esperado}, params)

    # ---------- Contabilidad ----------
    def test_movimientos(self):
        casos = [
            ({"tipo": ["ingreso", "egreso"]}, {self.mov_venta, self.mov_renta}),
            ({"origen": "compra"}, {self.mov_renta}),
            ({"origen": "manual"}, {self.mov_venta}),
            ({"q": "mostrador"}, {self.mov_venta}),
            ({"q": f"#{self.mov_renta.pk}"}, {self.mov_renta}),
            ({"monto_max": "100", "estado": "pendiente"}, {self.mov_renta}),
            ({"concepto": [self.venta.pk]}, {self.mov_venta}),
            ({"correccion": "corregido"}, set()),
        ]
        for params, esperado in casos:
            self.assertEqual(
                self.pks("contabilidad:movimiento_list", "movimientos", **params), {m.pk for m in esperado}, params
            )

    def test_compras(self):
        casos = [
            ({"proveedor": ["Bodega", "Proveedor A"]}, {self.compra, self.compra_b}),
            ({"costo_min": "550"}, {self.compra}),
            ({"q": "armaf"}, {self.compra_b}),
            ({"estado": "en_proceso", "marca": "Armaf"}, {self.compra_b}),
        ]
        for params, esperado in casos:
            self.assertEqual(
                self.pks("contabilidad:compra_list", "compras", **params), {c.pk for c in esperado}, params
            )

    def test_inventario(self):
        bolsa = Inventario.objects.create(nombre="Bolsa", categoria="empaque", cantidad=3, stock_minimo=5)
        viejo = Inventario.objects.create(nombre="Etiqueta", categoria="insumo", activo=False)
        ReservaInventario.objects.create(
            inventario=bolsa, cantidad=Decimal("1"), referencia_tipo="x", referencia_id=1,
            expira_en=timezone.now() + timedelta(hours=1),
        )
        casos = [
            ({"existencia": "bajo"}, {bolsa.pk}),
            ({"existencia": "apartado"}, {bolsa.pk}),
            ({"cantidad_min": "2", "cantidad_max": "2"}, {bolsa.pk}),
            ({"categoria": ["empaque", "insumo"]}, {bolsa.pk}),
            ({"categoria": ["empaque", "insumo"], "activo": ["si", "no"]}, {bolsa.pk, viejo.pk}),
            ({"existencia": "disponible", "marca": "Lattafa"}, {self.yara_5.inventario_id}),
        ]
        for params, esperado in casos:
            self.assertEqual(self.pks("contabilidad:inventario_list", "articulos", **params), esperado, params)

    def test_historial_de_inventario(self):
        for params, total in (
            ({"inventario": self.yara_5.inventario_id}, 1),
            ({"sentido": "salida"}, 0),
            ({"motivo": "saldo_inicial", "referencia": "manual", "q": "yara"}, 1),
        ):
            self.assertEqual(len(self.pks("contabilidad:inventario_historial", "page", **params)), total, params)

    def test_presentaciones_y_lista_de_precios(self):
        casos = [
            ({"q": "yara 5 ml"}, {self.yara_5}),
            ({"existencia": "bajo"}, {self.yara_5}),
            ({"tipo": "original", "precio_min": "700"}, {self.club_105}),
            ({"perfume": [self.yara.pk, self.asad.pk], "tipo": "decant"}, {self.yara_5, self.asad_10}),
            ({"orden": "-existencia", "ml": "5"}, {self.yara_5}),
        ]
        for params, esperado in casos:
            self.assertEqual(
                self.pks("contabilidad:presentacion_list", "presentaciones", **params),
                {p.pk for p in esperado},
                params,
            )
        self.assertEqual(self.client.get(reverse("contabilidad:lista_precios_selector")).status_code, 200)
        datos = self.client.get(
            reverse("contabilidad:lista_precios_perfumes_json"), {"genero": ["mujer", "unisex"], "tipo": "original"}
        ).json()["perfumes"]
        self.assertEqual({p["id"] for p in datos}, {self.yara.pk, self.club.pk})

    def test_lista_de_precios_pdf(self):
        # Sesión, usuario, perfumes y presentaciones: no debe crecer con la selección.
        for perfumes in ([self.yara], [self.yara, self.asad, self.club]):
            with self.assertNumQueries(4):
                respuesta = self.client.post(
                    reverse("contabilidad:lista_precios_pdf"), {"perfumes": [p.pk for p in perfumes]}
                )
            self.assertTrue(respuesta.content.startswith(b"%PDF"))

    # ---------- Pedido público ----------
    def test_pedido_publico(self):
        PedidoApartadoItem.objects.create(
            pedido=self.p_abierto, presentacion=self.club_105, precio_unitario=Decimal("900"), anulado=True
        )
        self.client.logout()
        respuesta = self.client.get(
            reverse("apartados:pedido_publico", args=[self.p_abierto.token_publico])
        )
        self.assertContains(respuesta, self.p_abierto.folio)
        self.assertContains(respuesta, "En camino a tienda")
        self.assertContains(respuesta, "$130.00")
        self.assertNotContains(respuesta, "María")  # el nombre va oculto
        self.assertNotContains(respuesta, "Club de Nuit")  # línea anulada

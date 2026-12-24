"""Ofertas, promociones, regalos y avisos de punta a punta."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apartados.models import PedidoApartado
from catalogo.models import Perfume, Presentacion
from contabilidad.models import Aviso, Inventario, Promocion, RegaloPedido
from contabilidad.promociones import calcular
from contabilidad.servicios_inventario import registrar_movimiento
from tienda import pagos, servicios
from tienda.models import ConfiguracionTienda, PedidoOnline
from tienda.tests import DATOS_CHECKOUT, pago_mp

D = Decimal


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    RATELIMIT_ENABLE=False,
    ENVIA_API_KEY="",
)
class PromocionesTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("staff-promo", password="x", is_staff=True)
        self.yara = Perfume.objects.create(nombre="Yara", marca="Lattafa", genero="mujer")
        self.asad = Perfume.objects.create(nombre="Asad", marca="Lattafa", genero="hombre")
        self.decant = self._pres(self.yara, "decant", "5", "100")
        self.botella = self._pres(self.yara, "original", "100", "650")
        self.asad_decant = self._pres(self.asad, "decant", "5", "100")
        registrar_movimiento(self.decant.inventario_id, 100, "saldo_inicial")
        registrar_movimiento(self.botella.inventario_id, 3, "saldo_inicial")
        registrar_movimiento(self.asad_decant.inventario_id, 3, "saldo_inicial")
        ConfiguracionTienda.get_config()

    # ---------- ayudas
    def _pres(self, perfume, tipo, ml, precio):
        return Presentacion.objects.create(perfume=perfume, tipo=tipo, volumen_ml=ml, precio=D(precio))

    def _promo(self, tipo="por_monto", **datos):
        promo = Promocion.objects.create(nombre=datos.pop("nombre", tipo), tipo=tipo, **datos)
        return promo

    def _ofertar(self, precio="500"):
        self.botella.precio_oferta = D(precio)
        self.botella.save()

    def _lineas(self, *pares):
        return [(p, n, p.precio_final) for p, n in pares]

    def _ml(self, presentacion):
        return Inventario.objects.get(pk=presentacion.inventario_id).cantidad

    def _libre(self, presentacion):
        return Inventario.objects.get(pk=presentacion.inventario_id).disponible()

    def _agregar(self, presentacion, n):
        self.client.post(reverse("tienda:carrito_agregar"), {"presentacion_id": presentacion.pk, "cantidad": n})

    def _comprar(self):
        self.client.post(reverse("tienda:checkout"), DATOS_CHECKOUT)
        with patch("tienda.pagos.crear_preferencia", return_value=("p", "https://mp.test/")):
            self.client.post(reverse("tienda:checkout_envio"), {"opcion": "local"})
        return PedidoOnline.objects.latest("pk")

    def _pedido_manual(self, presentacion, n, precio, **extra):
        self.client.force_login(self.staff)
        datos = {
            "cliente_nombre": "Ana", "aplicar_promociones": "on",
            "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1", "items-MAX_NUM_FORMS": "1000",
            "items-0-presentacion": presentacion.pk, "items-0-cantidad": n, "items-0-precio_unitario": precio,
            **extra,
        }
        with patch.object(PedidoApartado, "generar_codigo_qr"):
            respuesta = self.client.post(reverse("apartados:crear"), datos)
        self.assertEqual(respuesta.status_code, 302)
        return PedidoApartado.objects.latest("pk")

    def _editar(self, pedido, n, precio, **extra):
        item = pedido.items.get()
        datos = {
            "cliente_nombre": "Ana", "aplicar_promociones": "on",
            "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "1", "items-MAX_NUM_FORMS": "1000",
            "items-0-id": item.pk, "items-0-pedido": pedido.pk,
            "items-0-presentacion": item.presentacion_id, "items-0-cantidad": n, "items-0-precio_unitario": precio,
            **extra,
        }
        respuesta = self.client.post(reverse("apartados:editar_pedido", args=[pedido.pk]), datos)
        self.assertEqual(respuesta.status_code, 302)
        pedido.refresh_from_db()

    # ---------- ofertas
    def test_oferta_en_panel_tienda_y_carrito(self):
        self.client.force_login(self.staff)
        url = reverse("contabilidad:ofertas")
        self.assertEqual([p.pk for p in self.client.get(url).context["presentaciones"]], [self.botella.pk])
        for malo in ("650", "700", "0", "-5"):
            respuesta = self.client.post(url, {"presentacion": self.botella.pk, "precio_oferta": malo})
            self.assertContains(respuesta, "La oferta debe ser mayor")
        self.assertRedirects(
            self.client.post(url, {"presentacion": self.botella.pk, "precio_oferta": "500"}), url
        )
        self.botella.refresh_from_db()
        self.assertEqual((self.botella.precio, self.botella.precio_final), (D("650"), D("500")))
        self.client.logout()

        ofertas = self.client.get(reverse("catalogo"), {"oferta": "1", "disponibilidad": "existencia"})
        self.assertEqual([p.pk for p in ofertas.context["perfumes"]], [self.yara.pk])
        self.assertContains(ofertas, "$500.00")
        rango = self.client.get(reverse("catalogo"), {"precio_min": "450", "precio_max": "550"})
        self.assertEqual([p.pk for p in rango.context["perfumes"]], [self.yara.pk])
        self.assertContains(self.client.get(reverse("detalle_perfume", args=[self.yara.pk])), 'data-antes="650.00"')
        rapida = self.client.get(reverse("api_detalle_perfume", args=[self.yara.pk])).json()["presentaciones"]
        self.assertIn((500.0, 650.0), [(p["precio"], p["precio_antes"]) for p in rapida])
        self._agregar(self.botella, 1)
        self.assertEqual(self.client.get(reverse("tienda:carrito")).context["subtotal"], D("500"))

        self.client.force_login(self.staff)
        self.client.post(url, {"presentacion": self.botella.pk, "precio_oferta": ""})
        self.botella.refresh_from_db()
        self.assertEqual(self.botella.precio_final, D("650"))

    def test_oferta_mayor_al_precio_normal_se_ignora(self):
        self._ofertar("500")
        Presentacion.objects.filter(pk=self.botella.pk).update(precio=D("400"))
        self.botella.refresh_from_db()
        self.assertEqual(self.botella.precio_final, D("400"))

    # ---------- cálculo
    def test_regalo_cada_200(self):
        promo = self._promo(cantidad_regalos=1)
        for piezas, esperado in ((1, 0), (2, 1), (3, 1), (6, 3)):
            r = calcular(self._lineas((self.decant, piezas)))
            self.assertEqual(sum(n for _, n in r.regalos), esperado, piezas)
        promo.cantidad_regalos, promo.maximo_regalos = 2, 5
        promo.save()
        self.assertEqual(calcular(self._lineas((self.decant, 6))).regalos, [(promo, 5)])

    def test_regalo_cuenta_despues_del_descuento(self):
        self._promo()
        self._promo("descuento_total", monto_base=D("300"), descuento_valor=D("10"))
        r = calcular(self._lineas((self.decant, 4)))
        self.assertEqual((r.descuento, r.neto), (D("40.00"), D("360.00")))
        self.assertEqual(r.regalos[0][1], 1)

    def test_regalo_por_perfume_completo(self):
        promo = self._promo("por_original", ml_regalo=D("3"))
        self.assertEqual(calcular(self._lineas((self.botella, 2), (self.decant, 1))).regalos, [(promo, 2)])

    def test_descuentos_no_se_acumulan(self):
        self._promo("descuento_total", nombre="Total", monto_base=D("200"), descuento_valor=D("10"))
        perfume = self._promo("descuento_perfume", nombre="Yara 20", descuento_valor=D("20"))
        perfume.perfumes.add(self.yara)
        r = calcular(self._lineas((self.decant, 2), (self.asad_decant, 1)))
        self.assertEqual((r.descuento, r.descuento_nombre), (D("40.00"), "Yara 20"))
        # 20% del normal (520) no mejora la oferta (500); el 10% solo rebaja el decant.
        self._ofertar("500")
        r = calcular(self._lineas((self.botella, 1), (self.asad_decant, 1)))
        self.assertEqual((r.descuento, r.descuento_nombre), (D("10.00"), "Total"))

    def test_descuento_en_pesos_y_vigencia(self):
        promo = self._promo(
            "descuento_total", monto_base=D("200"), descuento_tipo="pesos", descuento_valor=D("50")
        )
        lineas = self._lineas((self.decant, 2))
        self.assertEqual(calcular(lineas).neto, D("150"))
        hoy = timezone.localdate()
        for cambios in (
            {"activa": False},
            {"vigente_desde": hoy + timedelta(days=1)},
            {"vigente_hasta": hoy - timedelta(days=1)},
        ):
            Promocion.objects.filter(pk=promo.pk).update(
                **{"activa": True, "vigente_desde": None, "vigente_hasta": None, **cambios}
            )
            self.assertEqual(calcular(lineas).descuento, 0, cambios)

    # ---------- pedidos web
    def test_web_elige_aroma_aparta_descuenta_y_devuelve(self):
        promo = self._promo()
        self._agregar(self.decant, 4)
        self.assertContains(self.client.get(reverse("tienda:carrito")), f'name="regalo_{promo.pk}"', count=2)
        self.client.post(
            reverse("tienda:carrito_regalos"), {f"regalo_{promo.pk}": [self.asad.pk, self.yara.pk]}
        )
        pedido = self._comprar()
        self.assertEqual([r.perfume_id for r in pedido.regalos.all()], [self.asad.pk, self.yara.pk])
        self.assertEqual((self._libre(self.asad_decant), self._libre(self.decant)), (D("1"), D("78")))
        self.assertEqual(self._ml(self.decant), D("100"))

        servicios.aplicar_pago_mp(pago_mp(pedido))
        servicios.aplicar_pago_mp(pago_mp(pedido))
        self.assertEqual((self._ml(self.asad_decant), self._ml(self.decant)), (D("1"), D("78")))
        self.assertTrue(all(r.surtido for r in pedido.regalos.all()))
        self.assertContains(self.client.get(pedido.get_absolute_url()), "Tus regalos")

        with patch("tienda.pagos.reembolsar"):
            servicios.reembolsar_pedido(pedido)
        self.assertEqual((self._ml(self.asad_decant), self._ml(self.decant)), (D("3"), D("100")))

    def test_web_sin_ml_para_el_regalo_no_detiene_la_venta(self):
        self._promo(perfume_regalo=self.asad, ml_regalo=D("5"))
        self._agregar(self.decant, 2)
        pedido = self._comprar()
        servicios.aplicar_pago_mp(pago_mp(pedido))
        pedido.refresh_from_db()
        self.assertEqual((pedido.estado, pedido.regalos.get().surtido), ("pagado", False))

        self.client.force_login(self.staff)
        lista = self.client.get(reverse("tienda:panel_lista"), {"atencion": "1"})
        self.assertContains(lista, "Regalo pendiente")
        self.assertContains(self.client.get(reverse("tienda:panel_detalle", args=[pedido.pk])), "Pendiente")
        self.client.post(
            reverse("contabilidad:regalo_asignar", args=[pedido.regalos.get().pk]), {"perfume": self.yara.pk}
        )
        self.assertTrue(pedido.regalos.get().surtido)
        self.assertEqual(self._ml(self.decant), D("85"))

    def test_web_cancelar_suelta_el_regalo(self):
        self._promo(perfume_regalo=self.asad)
        self._agregar(self.decant, 2)
        pedido = self._comprar()
        self.assertEqual(self._libre(self.asad_decant), D("1"))
        servicios.cancelar_sin_pago(pedido)
        self.assertEqual(self._libre(self.asad_decant), D("3"))

    def test_web_cobra_el_total_con_descuento(self):
        promo = self._promo("descuento_total", monto_base=D("200"), descuento_valor=D("10"))
        self._agregar(self.decant, 2)
        pedido = self._comprar()
        self.assertEqual((pedido.subtotal, pedido.descuento, pedido.total), (D("200"), D("20"), D("240")))
        with patch("tienda.pagos._request", return_value={"id": "1", "init_point": "x"}) as mp:
            pagos.crear_preferencia(pedido)
        cuerpo = next(a for a in [*mp.call_args.args, *mp.call_args.kwargs.values()] if isinstance(a, dict) and "items" in a)
        self.assertEqual(sum(D(str(i["unit_price"])) * i["quantity"] for i in cuerpo["items"]), pedido.total)
        Promocion.objects.filter(pk=promo.pk).update(descuento_valor=D("50"))
        pedido.refresh_from_db()
        self.assertEqual(pedido.total, D("240"))

    def test_no_se_acepta_un_aroma_sin_existencia(self):
        promo = self._promo(ml_regalo=D("5"))
        self._agregar(self.decant, 2)
        self.client.post(reverse("tienda:carrito_regalos"), {f"regalo_{promo.pk}": [self.asad.pk]})
        self.assertIsNone(self._comprar().regalos.get().perfume_id)

    # ---------- pedidos manuales
    def test_manual_descuento_regalo_edicion_y_cancelacion(self):
        self._promo(perfume_regalo=self.asad)
        self._promo("descuento_total", monto_base=D("300"), descuento_valor=D("10"))
        pedido = self._pedido_manual(self.decant, 4, "100")
        self.assertEqual((pedido.descuento, pedido.total), (D("40"), D("360")))
        self.assertEqual(self._ml(self.asad_decant), D("1"))
        self.assertContains(self.client.get(reverse("apartados:lista_pedidos")), "$360")
        self.assertContains(self.client.get(reverse("apartados:detalle", args=[pedido.pk])), "Surtido")
        self.assertContains(
            self.client.get(reverse("apartados:pedido_publico", args=[pedido.token_publico])), "Tus regalos"
        )
        self.assertContains(self.client.get(reverse("apartados:reporte_semanal")), "$360.00")

        # Pausar las promociones no altera el pedido si no cambian sus productos.
        Promocion.objects.update(activa=False)
        self._editar(pedido, 4, "100", cliente_nombre="Ana María")
        self.assertEqual((pedido.total, pedido.regalos.count()), (D("360"), 1))
        Promocion.objects.update(activa=True)
        self._editar(pedido, 1, "100")
        self.assertEqual((pedido.descuento, pedido.regalos.count()), (D("0"), 0))
        self.assertEqual(self._ml(self.asad_decant), D("3"))

        self._editar(pedido, 2, "100")
        self.assertEqual(self._ml(self.asad_decant), D("1"))
        self.client.post(reverse("apartados:cancelar_pedido", args=[pedido.pk]))
        self.assertEqual((self._ml(self.asad_decant), self._ml(self.decant)), (D("3"), D("100")))

    def test_manual_conserva_el_aroma_y_puede_omitir_promociones(self):
        self._promo()
        pedido = self._pedido_manual(self.decant, 2, "100")
        regalo = pedido.regalos.get()
        self.assertIsNone(regalo.perfume_id)
        self.assertContains(self.client.get(reverse("apartados:lista_pedidos")), "Regalo pendiente")
        self.client.post(reverse("contabilidad:regalo_asignar", args=[regalo.pk]), {"perfume": self.asad.pk})
        self._editar(pedido, 3, "100")
        self.assertEqual((pedido.regalos.get().perfume_id, self._ml(self.asad_decant)), (self.asad.pk, D("1")))
        self._editar(pedido, 3, "100", aplicar_promociones="")
        self.assertEqual((RegaloPedido.objects.count(), self._ml(self.asad_decant)), (0, D("3")))

    # ---------- categorías y existencias
    def test_regalo_solo_de_la_categoria_elegida(self):
        promo = self._promo(monto_base=D("200"))
        self.assertEqual(promo.categoria_regalo, "arabe")
        Perfume.objects.filter(pk=self.asad.pk).update(categoria="nicho")
        self._agregar(self.decant, 2)
        opciones = lambda: self.client.get(reverse("tienda:carrito")).context["regalos"][0]["opciones"]
        self.assertEqual(opciones(), [self.yara])
        self.client.post(reverse("tienda:carrito_regalos"), {f"regalo_{promo.pk}": self.asad.pk})
        self.assertEqual(self.client.get(reverse("tienda:carrito")).context["regalos"][0]["elegidos"], [None])
        Promocion.objects.update(categoria_regalo="")
        self.assertCountEqual(opciones(), [self.yara, self.asad])

    def test_solo_cuentan_las_compras_de_la_categoria(self):
        Perfume.objects.filter(pk=self.asad.pk).update(categoria="nicho")
        self.asad_decant.refresh_from_db()
        promo = self._promo(monto_base=D("200"), categoria_compra="arabe")
        self.assertEqual(calcular(self._lineas((self.asad_decant, 3))).regalos, [])
        mezcla = self._lineas((self.asad_decant, 3), (self.decant, 2))
        self.assertEqual(calcular(mezcla).regalos, [(promo, 1)])
        # El 10 % baja lo árabe a $180: ya no alcanza.
        self._promo("descuento_total", monto_base=D("100"), descuento_valor=D("10"))
        self.assertEqual(calcular(mezcla).regalos, [])

    def test_oferta_se_quita_al_agotarse(self):
        self._ofertar()
        registrar_movimiento(self.botella.inventario_id, -2, "venta")
        self.botella.refresh_from_db()
        self.assertEqual(self.botella.precio_oferta, D("500"))
        registrar_movimiento(self.botella.inventario_id, -1, "venta")
        self.botella.refresh_from_db()
        self.assertIsNone(self.botella.precio_oferta)

    def test_categorizar_varios(self):
        url = reverse("contabilidad:categorias")
        self.assertEqual(self.client.get(url).status_code, 302)  # solo staff
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(url), "Yara")
        self.client.post(url, {f"cat_{self.yara.pk}": "disenador", f"cat_{self.asad.pk}": "otra"})
        self.yara.refresh_from_db()
        self.asad.refresh_from_db()
        self.assertEqual((self.yara.categoria, self.asad.categoria), ("disenador", "arabe"))
        respuesta = self.client.get(reverse("catalogo"), {"categoria": "disenador"})
        self.assertContains(respuesta, "Yara")
        self.assertNotContains(respuesta, "Asad")

    # ---------- panel y avisos
    def test_popup(self):
        self.assertNotContains(self.client.get(reverse("catalogo")), "popup-avisos")
        Aviso.objects.create(titulo="Gran venta", enlace="/?oferta=1")
        for url in (reverse("catalogo"), reverse("detalle_perfume", args=[self.yara.pk])):
            self.assertContains(self.client.get(url), 'id="popup-avisos"')
        self.assertNotContains(self.client.get(reverse("tienda:carrito")), "popup-avisos")

    def test_panel_de_promociones(self):
        crear = reverse("contabilidad:promocion_create")
        self.assertEqual(self.client.get(crear).status_code, 302)  # solo staff
        self.client.force_login(self.staff)
        base = {
            "nombre": "2 ml por cada $200", "tipo": "por_monto", "monto_base": "200", "ml_regalo": "2",
            "cantidad_regalos": "1", "descuento_tipo": "porcentaje", "activa": "on",
        }
        self.assertEqual(self.client.get(crear).status_code, 200)
        self.assertRedirects(self.client.post(crear, base), reverse("contabilidad:promocion_list"))
        promo = Promocion.objects.get()
        self.assertContains(self.client.get(reverse("contabilidad:promocion_list")), promo.resumen)
        self.client.post(reverse("contabilidad:promocion_update", args=[promo.pk]), {**base, "monto_base": "250"})
        self.client.post(reverse("contabilidad:promocion_alternar", args=[promo.pk]))
        promo.refresh_from_db()
        self.assertEqual((promo.monto_base, promo.activa), (D("250"), False))
        for malo in (
            {"monto_base": "0"},
            {"tipo": "descuento_total"},
            {"tipo": "descuento_total", "descuento_valor": "100"},
            {"tipo": "descuento_total", "descuento_tipo": "pesos", "descuento_valor": "200"},
            {"tipo": "descuento_perfume", "descuento_valor": "10"},
            {"vigente_desde": "2026-12-20", "vigente_hasta": "2026-12-10"},
        ):
            self.assertEqual(self.client.post(crear, {**base, **malo}).status_code, 200, malo)

    def test_avisos(self):
        self.client.force_login(self.staff)
        crear = reverse("contabilidad:aviso_create")
        base = {"tipo": "banner", "titulo": "Rebajas", "orden": "0", "activa": "on", "enlace": "/?oferta=1"}
        self.assertEqual(self.client.post(crear, {**base, "enlace": "javascript:alert(1)"}).status_code, 200)
        self.client.post(crear, base)
        self.client.post(crear, {**base, "tipo": "importante", "titulo": "Cerramos el 25"})
        self.assertContains(self.client.get(reverse("contabilidad:aviso_list")), "Rebajas")
        self.client.logout()
        catalogo, carrito = self.client.get(reverse("catalogo")), self.client.get(reverse("tienda:carrito"))
        self.assertContains(catalogo, "Rebajas")
        self.assertNotContains(carrito, "Rebajas")
        for pagina in (catalogo, carrito):
            self.assertContains(pagina, "Cerramos el 25")
        Aviso.objects.update(activa=False)
        self.assertNotContains(self.client.get(reverse("catalogo")), "Cerramos el 25")

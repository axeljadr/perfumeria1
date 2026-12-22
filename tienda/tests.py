import hashlib
import hmac
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalogo.models import Perfume, Presentacion
from contabilidad.models import Inventario, Movimiento, ReservaInventario
from contabilidad.servicios_inventario import registrar_movimiento
from tienda import servicios
from tienda.models import REFERENCIA_INVENTARIO, ConfiguracionTienda, PedidoOnline

SECRETO = "secreto-webhook-prueba"

DATOS_CHECKOUT = {
    "nombre": "Ana López",
    "email": "ana@example.com",
    "telefono": "899 123 4567",
    "calle": "Av. Siempre Viva",
    "numero": "123",
    "colonia": "Centro",
    "codigo_postal": "88500",
    "ciudad": "Reynosa",
    "estado_mx": "TM",
    "referencias": "",
    "acepta_terminos": "on",
}


def firmar(data_id, request_id="req-1", ts="1700000000", secreto=SECRETO):
    manifiesto = f"id:{data_id};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()
    return {"HTTP_X_SIGNATURE": f"ts={ts},v1={v1}", "HTTP_X_REQUEST_ID": request_id}


def pago_mp(pedido, status="approved", monto=None, payment_id="111", fee="5.50"):
    return {
        "id": int(payment_id),
        "status": status,
        "status_detail": "accredited" if status == "approved" else status,
        "external_reference": str(pedido.token_publico),
        "transaction_amount": float(monto if monto is not None else pedido.total),
        "currency_id": "MXN",
        "payment_method_id": "visa",
        "payment_type_id": "credit_card",
        "fee_details": [{"type": "mercadopago_fee", "amount": float(fee)}],
    }


@override_settings(
    MP_ACCESS_TOKEN="TEST-token",
    MP_WEBHOOK_SECRET=SECRETO,
    ENVIA_API_KEY="",
    SITE_URL="https://tienda.test",
    TIENDA_EMAIL_STAFF="staff@example.com",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    RATELIMIT_ENABLE=False,
)
class TiendaTests(TestCase):
    def setUp(self):
        self.perfume = Perfume.objects.create(nombre="Yara", marca="Lattafa", genero="mujer")
        self.decant = Presentacion.objects.create(
            perfume=self.perfume, tipo="decant", volumen_ml="5", precio=Decimal("100.00")
        )
        # 50 ml de líquido → 10 decants de 5 ml
        registrar_movimiento(self.decant.inventario_id, 50, "saldo_inicial")
        ConfiguracionTienda.get_config()

    # ------------------------------------------------------------ helpers
    def _inventario(self):
        return Inventario.objects.get(pk=self.decant.inventario_id)

    def _agregar(self, cantidad):
        return self.client.post(
            reverse("tienda:carrito_agregar"),
            {"presentacion_id": self.decant.pk, "cantidad": cantidad},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def _checkout(self, cantidad=2):
        self._agregar(cantidad)
        respuesta = self.client.post(reverse("tienda:checkout"), DATOS_CHECKOUT)
        self.assertRedirects(respuesta, reverse("tienda:checkout_envio"))
        with patch("tienda.pagos.crear_preferencia", return_value=("pref-1", "https://mp.test/pagar")):
            respuesta = self.client.post(reverse("tienda:checkout_envio"), {"opcion": "local"})
        self.assertRedirects(respuesta, "https://mp.test/pagar", fetch_redirect_response=False)
        return PedidoOnline.objects.get()

    def _webhook(self, datos_pago, firma=None):
        data_id = str(datos_pago["id"])
        with patch("tienda.pagos.obtener_pago", return_value=datos_pago):
            return self.client.post(
                f"{reverse('tienda:webhook_mercadopago')}?type=payment&data.id={data_id}",
                data={"type": "payment", "data": {"id": data_id}},
                content_type="application/json",
                **(firma or firmar(data_id)),
            )

    # ------------------------------------------------------------ carrito
    def test_carrito_limita_a_la_existencia(self):
        respuesta = self._agregar(50)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()["cantidad"], 10)
        self.assertEqual(self.client.session["carrito"], {str(self.decant.pk): 10})

    def test_carrito_usa_precio_de_la_base_de_datos(self):
        self._agregar(1)
        self.decant.precio = Decimal("150.00")
        self.decant.save()
        respuesta = self.client.get(reverse("tienda:carrito"))
        self.assertEqual(respuesta.context["subtotal"], Decimal("150.00"))

    # ------------------------------------------------------------ checkout
    def test_checkout_reserva_sin_descontar(self):
        pedido = self._checkout(cantidad=2)
        self.assertEqual(pedido.estado, "pendiente_pago")
        self.assertEqual(pedido.metodo_envio, "local")
        self.assertEqual(pedido.total, Decimal("260.00"))  # 200 + 60 de entrega local
        self.assertEqual(pedido.telefono, "8991234567")
        inventario = self._inventario()
        self.assertEqual(inventario.cantidad, Decimal("50"))
        self.assertEqual(inventario.disponible(), Decimal("40"))

    def test_checkout_fuera_de_reynosa_usa_tarifa_de_respaldo_si_falla_la_api(self):
        self._agregar(1)
        datos = {**DATOS_CHECKOUT, "ciudad": "Monterrey", "estado_mx": "NL", "codigo_postal": "64000"}
        self.client.post(reverse("tienda:checkout"), datos)
        opciones = self.client.session["checkout_tienda"]["opciones"]
        self.assertEqual([o["id"] for o in opciones], ["paq-respaldo"])
        self.assertEqual(opciones[0]["costo"], "180.00")

    def test_envio_gratis_desde_monto(self):
        conf = ConfiguracionTienda.get_config()
        conf.envio_gratis_desde = Decimal("150")
        conf.save()
        pedido = self._checkout(cantidad=2)
        self.assertEqual(pedido.costo_envio, Decimal("0"))
        self.assertEqual(pedido.total, Decimal("200.00"))

    # ------------------------------------------------------------ webhook
    def test_webhook_aprobado_descuenta_y_contabiliza_una_sola_vez(self):
        pedido = self._checkout(cantidad=2)
        datos = pago_mp(pedido)

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self._webhook(datos).status_code, 200)
        self.assertEqual(self._webhook(datos).status_code, 200)  # reintento de MP

        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "pagado")
        self.assertTrue(pedido.inventario_descontado)
        self.assertEqual(self._inventario().cantidad, Decimal("40"))
        self.assertEqual(
            Movimiento.objects.filter(concepto__nombre="Venta en línea").count(), 1
        )
        self.assertEqual(
            Movimiento.objects.get(concepto__nombre="Comisión Mercado Pago").monto, Decimal("5.50")
        )
        destinatarios = [m.to for m in mail.outbox]
        self.assertIn(["ana@example.com"], destinatarios)
        self.assertIn(["staff@example.com"], destinatarios)

    def test_webhook_con_firma_invalida_se_rechaza(self):
        pedido = self._checkout()
        respuesta = self._webhook(pago_mp(pedido), firma=firmar("111", secreto="otro"))
        self.assertEqual(respuesta.status_code, 401)
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "pendiente_pago")

    def test_pago_rechazado_y_expiracion_liberan_existencia(self):
        pedido = self._checkout(cantidad=2)
        self._webhook(pago_mp(pedido, status="rejected"))
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "pendiente_pago")

        expirados = servicios.expirar_vencidos(ahora=timezone.now() + timedelta(hours=2))
        self.assertEqual(expirados, 1)
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "expirado")
        self.assertEqual(self._inventario().disponible(), Decimal("50"))

    def test_pago_tardio_revalida_existencia(self):
        pedido = self._checkout(cantidad=2)
        servicios.expirar_vencidos(ahora=timezone.now() + timedelta(hours=2))
        self._webhook(pago_mp(pedido))
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "pagado")
        self.assertEqual(self._inventario().cantidad, Decimal("40"))

    def test_pago_tardio_sin_existencia_queda_para_reembolso(self):
        pedido = self._checkout(cantidad=2)
        servicios.expirar_vencidos(ahora=timezone.now() + timedelta(hours=2))
        registrar_movimiento(self.decant.inventario_id, -45, "venta")  # quedan 5 ml
        self._webhook(pago_mp(pedido))
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "sin_stock")
        self.assertTrue(pedido.requiere_reembolso)
        self.assertEqual(self._inventario().cantidad, Decimal("5"))

    def test_pago_por_monto_menor_no_marca_pagado(self):
        pedido = self._checkout(cantidad=2)
        self._webhook(pago_mp(pedido, monto=Decimal("10")))
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "pendiente_pago")
        self.assertTrue(pedido.requiere_reembolso)
        self.assertFalse(pedido.inventario_descontado)

    # ------------------------------------------------------------ panel
    def _staff(self):
        usuario = get_user_model().objects.create_user("staff", password="x", is_staff=True)
        self.client.force_login(usuario)

    def test_panel_requiere_staff(self):
        cliente = get_user_model().objects.create_user("cliente", password="x")
        self.client.force_login(cliente)
        respuesta = self.client.get(reverse("tienda:panel_lista"))
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn("login", respuesta.url)

    def test_reembolso_devuelve_inventario_y_registra_egreso(self):
        pedido = self._checkout(cantidad=2)
        self._webhook(pago_mp(pedido))
        self._staff()
        with patch("tienda.pagos.reembolsar", return_value={"status": "approved"}) as reembolso:
            self.client.post(
                reverse("tienda:panel_accion", args=[pedido.pk]), {"accion": "reembolsar"}
            )
        reembolso.assert_called_once_with("111")
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "reembolsado")
        self.assertEqual(self._inventario().cantidad, Decimal("50"))
        reverso = Movimiento.objects.get(concepto__nombre="Reembolso venta en línea")
        self.assertEqual(reverso.monto, pedido.total)
        self.assertTrue(reverso.movimiento_original.corregido)

    def test_guia_manual_marca_enviado_y_contabiliza_costo(self):
        pedido = self._checkout(cantidad=1)
        self._webhook(pago_mp(pedido))
        self._staff()
        self.client.post(
            reverse("tienda:panel_accion", args=[pedido.pk]),
            {"accion": "guia_manual", "guia": "ABC123", "paqueteria": "estafeta", "costo": "95.00"},
        )
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "enviado")
        self.assertEqual(pedido.envio.guia, "ABC123")
        self.assertEqual(Movimiento.objects.get(concepto__nombre="Envío paquetería").monto, Decimal("95.00"))

    def test_cancelar_sin_pago_libera_reserva(self):
        pedido = self._checkout(cantidad=2)
        self._staff()
        self.client.post(reverse("tienda:panel_accion", args=[pedido.pk]), {"accion": "cancelar"})
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "cancelado")
        self.assertFalse(
            ReservaInventario.objects.filter(
                referencia_tipo=REFERENCIA_INVENTARIO, referencia_id=pedido.pk, estado="activa"
            ).exists()
        )

    def test_paginas_renderizan(self):
        self._agregar(1)
        self.assertContains(self.client.get(reverse("tienda:checkout")), "¿A dónde lo enviamos?")
        self.client.post(reverse("tienda:checkout"), DATOS_CHECKOUT)
        self.assertContains(self.client.get(reverse("tienda:checkout_envio")), "Pagar con Mercado Pago")
        pedido = self._checkout(cantidad=1)
        retorno = self.client.get(
            reverse("tienda:pago_retorno", args=["exito"]),
            {"external_reference": str(pedido.token_publico)},
        )
        self.assertContains(retorno, pedido.folio)
        self.assertEqual(self.client.session.get("carrito"), {})
        self._webhook(pago_mp(pedido))
        self._staff()
        self.assertContains(self.client.get(reverse("tienda:panel_lista")), pedido.folio)
        detalle = self.client.get(reverse("tienda:panel_detalle", args=[pedido.pk]))
        self.assertContains(detalle, "Marcar como preparando")

    # ------------------------------------------------------------ público
    def test_seguimiento_y_legales_son_publicos(self):
        pedido = self._checkout()
        self.client.logout()
        self.assertEqual(self.client.get(pedido.get_absolute_url()).status_code, 200)
        for pagina in ("privacidad", "terminos", "envios", "devoluciones"):
            self.assertEqual(self.client.get(reverse("tienda:legal", args=[pagina])).status_code, 200)

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apartados.models import PedidoApartado
from catalogo.models import Perfume, Presentacion
from contabilidad.models import Inventario, MovimientoInventario
from contabilidad.servicios_inventario import (
    abrir_botella,
    obtener_articulo,
    registrar_movimiento,
)


class ApartadosInventarioTests(TestCase):
    def setUp(self):
        self.perfume = Perfume.objects.create(
            nombre="Perfume de prueba",
            marca="Marca de prueba",
            genero="unisex",
        )

    def _confirmar_pedido(self, presentacion, cantidad):
        usuario = get_user_model().objects.create_user(
            username="staff-prueba",
            password="prueba-segura",
            is_staff=True,
        )
        self.client.force_login(usuario)
        datos = {
            "cliente_nombre": "Cliente de prueba",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-presentacion": str(presentacion.pk),
            "items-0-cantidad": str(cantidad),
            "items-0-precio_unitario": "100.00",
        }
        with patch("apartados.views.PedidoApartado.generar_codigo_qr"):
            return self.client.post(reverse("apartados:crear"), datos)

    def test_abrir_botella_usa_el_articulo_con_stock_manual(self):
        obtener_articulo(self.perfume, "original")
        inventario_original = Inventario.objects.create(
            nombre="Stock manual de perfume",
            categoria="original",
            perfume=self.perfume,
            unidad="unidad",
        )
        registrar_movimiento(inventario_original.pk, 2, "saldo_inicial")
        inventario_liquido = obtener_articulo(self.perfume, "liquido")
        inventario_liquido_manual = Inventario.objects.create(
            nombre="Líquido manual de perfume",
            categoria="liquido",
            perfume=self.perfume,
            unidad="ml",
        )
        registrar_movimiento(inventario_liquido_manual.pk, 20, "saldo_inicial")
        decant = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="decant",
            volumen_ml="5",
            precio=Decimal("100.00"),
        )
        Presentacion.objects.filter(pk=decant.pk).update(
            inventario=inventario_liquido.pk,
        )

        abrir_botella(self.perfume, 100)

        inventario_original.refresh_from_db()
        inventario_liquido_manual.refresh_from_db()
        decant.refresh_from_db()
        self.assertEqual(inventario_original.cantidad, Decimal("1"))
        self.assertEqual(inventario_liquido_manual.cantidad, Decimal("120"))
        self.assertEqual(decant.inventario_id, inventario_liquido_manual.pk)
        self.assertEqual(decant.stock, 24)

    def test_confirmar_pedido_de_decants_descuenta_ml(self):
        inventario_liquido = Inventario.objects.create(
            nombre="Líquido manual de perfume",
            categoria="liquido",
            perfume=self.perfume,
            unidad="ml",
        )
        registrar_movimiento(inventario_liquido.pk, 100, "saldo_inicial")
        presentacion = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="decant",
            volumen_ml="5",
            precio=Decimal("100.00"),
        )
        Presentacion.objects.filter(pk=presentacion.pk).update(
            inventario=None,
        )

        respuesta = self._confirmar_pedido(presentacion, 2)

        self.assertEqual(respuesta.status_code, 302)
        pedido = PedidoApartado.objects.get()
        inventario_liquido.refresh_from_db()
        presentacion.refresh_from_db()
        movimiento = MovimientoInventario.objects.get(
            referencia_tipo="pedido",
            referencia_id=pedido.pk,
            motivo="venta",
        )
        self.assertEqual(inventario_liquido.cantidad, Decimal("90"))
        self.assertEqual(movimiento.cantidad, Decimal("-10"))
        self.assertEqual(presentacion.inventario_id, inventario_liquido.pk)
        self.assertEqual(presentacion.cantidad_inventario, Decimal("5"))

    def test_confirmar_pedido_descuenta_la_cantidad_solicitada_de_originales(self):
        inventario_original = Inventario.objects.create(
            nombre="Stock manual original",
            categoria="original",
            perfume=self.perfume,
            unidad="unidad",
        )
        registrar_movimiento(inventario_original.pk, 5, "saldo_inicial")
        presentacion = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="original",
            volumen_ml="100",
            precio=Decimal("1000.00"),
        )

        respuesta = self._confirmar_pedido(presentacion, 3)

        self.assertEqual(respuesta.status_code, 302)
        pedido = PedidoApartado.objects.get()
        inventario_original.refresh_from_db()
        movimiento = MovimientoInventario.objects.get(
            referencia_tipo="pedido",
            referencia_id=pedido.pk,
            motivo="venta",
        )
        self.assertEqual(inventario_original.cantidad, Decimal("2"))
        self.assertEqual(movimiento.cantidad, Decimal("-3"))

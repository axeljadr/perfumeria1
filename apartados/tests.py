from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse

from apartados.models import PagoApartado, PedidoApartado, PedidoApartadoItem
from catalogo.models import Perfume, Presentacion
from contabilidad.models import (
    Concepto,
    Inventario,
    Movimiento,
    MovimientoInventario,
    PresentacionInsumo,
)
from contabilidad.servicios_inventario import (
    abrir_botella,
    obtener_articulo,
    registrar_movimiento,
)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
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

    def _crear_presentacion_con_stock(self, cantidad=100):
        presentacion = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="decant",
            volumen_ml="5",
            precio=Decimal("100.00"),
        )
        registrar_movimiento(presentacion.inventario_id, cantidad, "saldo_inicial")
        return presentacion

    def _editar_pedido(
        self, pedido, item, cantidad, precio="100.00", con_insumos=False
    ):
        datos = {
            "cliente_nombre": pedido.cliente_nombre,
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": str(item.pk),
            "items-0-presentacion": str(item.presentacion_id),
            "items-0-cantidad": str(cantidad),
            "items-0-precio_unitario": precio,
        }
        if con_insumos:
            datos["con_insumos"] = "on"
        return self.client.post(
            reverse("apartados:editar_pedido", args=[pedido.pk]), datos
        )

    def _registrar_pago(self, pedido, monto="60.00"):
        return self.client.post(
            reverse("apartados:registrar_pago", args=[pedido.pk]),
            {
                "fecha": "2026-01-01",
                "monto": monto,
                "metodo": "efectivo",
                "observaciones": "",
            },
        )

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

    def test_editar_pedido_reconcilia_inventario_sin_borrar_movimientos(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 2)
        pedido = PedidoApartado.objects.get()
        item = pedido.items.get()

        respuesta = self._editar_pedido(pedido, item, 3)

        self.assertEqual(respuesta.status_code, 302)
        presentacion.inventario.refresh_from_db()
        pedido.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(presentacion.inventario.cantidad, Decimal("85"))
        self.assertEqual(item.cantidad, 3)
        self.assertFalse(item.anulado)
        self.assertEqual(
            MovimientoInventario.objects.filter(
                referencia_tipo="pedido", referencia_id=pedido.pk
            ).count(),
            3,
        )
        self.client.post(reverse("apartados:cancelar_pedido", args=[pedido.pk]))
        presentacion.inventario.refresh_from_db()
        self.assertEqual(presentacion.inventario.cantidad, Decimal("100"))

    def test_editar_opcion_insumos_reconcilia_su_inventario(self):
        presentacion = self._crear_presentacion_con_stock()
        insumo = Inventario.objects.create(
            nombre="Empaque de prueba",
            categoria="insumo",
            unidad="unidad",
        )
        registrar_movimiento(insumo.pk, 10, "saldo_inicial")
        PresentacionInsumo.objects.create(
            presentacion=presentacion,
            inventario=insumo,
            cantidad=Decimal("1"),
        )
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        item = pedido.items.get()

        respuesta = self._editar_pedido(
            pedido, item, 1, con_insumos=True
        )

        self.assertEqual(respuesta.status_code, 302)
        insumo.refresh_from_db()
        self.assertEqual(insumo.cantidad, Decimal("9"))

    def test_cancelar_pedido_usa_el_saldo_neto_de_movimientos_corregidos(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 2)
        pedido = PedidoApartado.objects.get()
        salida_original = MovimientoInventario.objects.get(
            referencia_tipo="pedido",
            referencia_id=pedido.pk,
            motivo="venta",
        )

        respuesta = self.client.post(
            reverse(
                "contabilidad:inventario_movimiento_correccion",
                args=[salida_original.pk],
            ),
            {"cantidad": "-7", "nota": "Corrección de venta"},
        )

        self.assertEqual(respuesta.status_code, 302)
        presentacion.inventario.refresh_from_db()
        self.assertEqual(presentacion.inventario.cantidad, Decimal("93"))
        self.client.post(reverse("apartados:cancelar_pedido", args=[pedido.pk]))
        presentacion.inventario.refresh_from_db()
        self.assertEqual(presentacion.inventario.cantidad, Decimal("100"))

    def test_editar_pedido_no_permite_total_menor_a_pagos(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        self._registrar_pago(pedido)
        item = pedido.items.get()

        respuesta = self._editar_pedido(pedido, item, 1, precio="50.00")

        self.assertEqual(respuesta.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.precio_unitario, Decimal("100.00"))
        self.assertContains(respuesta, "El nuevo total no puede ser menor")

    def test_editar_pago_compensa_el_movimiento_anterior(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        self._registrar_pago(pedido)
        pago = pedido.pagos.get()
        movimiento_original = pago.movimiento_contable

        respuesta = self.client.post(
            reverse("apartados:editar_pago", args=[pago.pk]),
            {
                "fecha": "2026-01-02",
                "monto": "80.00",
                "metodo": "transferencia",
                "observaciones": "Corrección",
            },
        )

        self.assertEqual(respuesta.status_code, 302)
        pago.refresh_from_db()
        movimiento_original.refresh_from_db()
        self.assertTrue(movimiento_original.corregido)
        self.assertEqual(pago.monto, Decimal("80.00"))
        self.assertEqual(pago.movimiento_contable.monto, Decimal("80.00"))
        self.assertEqual(
            Movimiento.objects.filter(movimiento_original=movimiento_original).count(),
            2,
        )
        ingresos = Movimiento.objects.filter(
            estado="confirmado", concepto__tipo="ingreso"
        ).aggregate(total=Sum("monto"))["total"]
        egresos = Movimiento.objects.filter(
            estado="confirmado", concepto__tipo="egreso"
        ).aggregate(total=Sum("monto"))["total"]
        self.assertEqual(ingresos - egresos, Decimal("80.00"))

    def test_editar_pago_no_permite_exceder_el_total_del_pedido(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        self._registrar_pago(pedido)
        pago = pedido.pagos.get()

        respuesta = self.client.post(
            reverse("apartados:editar_pago", args=[pago.pk]),
            {
                "fecha": "2026-01-02",
                "monto": "120.00",
                "metodo": "transferencia",
                "observaciones": "",
            },
        )

        self.assertEqual(respuesta.status_code, 200)
        pago.refresh_from_db()
        self.assertEqual(pago.monto, Decimal("60.00"))
        self.assertContains(respuesta, "El total de pagos no puede superar")
        self.assertEqual(Movimiento.objects.count(), 1)

    def test_cancelar_pedido_devuelve_stock_y_deja_reembolso_pendiente(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        self._registrar_pago(pedido)
        pago = pedido.pagos.get()

        respuesta = self.client.post(
            reverse("apartados:cancelar_pedido", args=[pedido.pk])
        )

        self.assertEqual(respuesta.status_code, 302)
        pedido.refresh_from_db()
        pago.refresh_from_db()
        presentacion.inventario.refresh_from_db()
        self.assertEqual(pedido.estado, "cancelado")
        self.assertEqual(presentacion.inventario.cantidad, Decimal("100"))
        self.assertTrue(pago.anulado)
        self.assertEqual(pago.movimiento_reembolso.estado, "pendiente")
        self.assertEqual(pedido.total_pagado, 0)
        detalle = self.client.get(reverse("apartados:detalle", args=[pedido.pk]))
        self.assertEqual(detalle.status_code, 200)
        self.assertContains(detalle, "Reembolso pendiente")

        respuesta = self.client.post(
            reverse("apartados:confirmar_reembolso", args=[pago.pk])
        )

        self.assertEqual(respuesta.status_code, 302)
        pago.refresh_from_db()
        self.assertEqual(pago.movimiento_reembolso.estado, "confirmado")
        ingresos = Movimiento.objects.filter(
            estado="confirmado", concepto__tipo="ingreso"
        ).aggregate(total=Sum("monto"))["total"]
        egresos = Movimiento.objects.filter(
            estado="confirmado", concepto__tipo="egreso"
        ).aggregate(total=Sum("monto"))["total"]
        self.assertEqual(ingresos - egresos, Decimal("0.00"))

    def test_anular_pago_no_elimina_registro_ni_asume_reembolso(self):
        presentacion = self._crear_presentacion_con_stock()
        self._confirmar_pedido(presentacion, 1)
        pedido = PedidoApartado.objects.get()
        self._registrar_pago(pedido)
        pago = pedido.pagos.get()
        movimiento_original = pago.movimiento_contable

        respuesta = self.client.post(
            reverse("apartados:eliminar_pago", args=[pago.pk])
        )

        self.assertEqual(respuesta.status_code, 302)
        pago.refresh_from_db()
        movimiento_original.refresh_from_db()
        self.assertTrue(PagoApartado.objects.filter(pk=pago.pk).exists())
        self.assertTrue(pago.anulado)
        self.assertEqual(pago.movimiento_reembolso.estado, "pendiente")
        self.assertTrue(movimiento_original.corregido)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class PedidosPorSurtirTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="staff-surtir", password="prueba-segura", is_staff=True
            )
        )
        self.perfume = Perfume.objects.create(
            nombre="Perfume nuevo", marca="Marca", genero="unisex"
        )
        self.original = Presentacion.objects.create(
            perfume=self.perfume, tipo="original", volumen_ml="100", precio=Decimal("900.00")
        )
        self.decant = Presentacion.objects.create(
            perfume=self.perfume, tipo="decant", volumen_ml="5", precio=Decimal("100.00")
        )

    def _crear(self, *lineas):
        datos = {
            "cliente_nombre": "Cliente que pagó por adelantado",
            "items-TOTAL_FORMS": str(len(lineas)),
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
        }
        for i, (presentacion, cantidad) in enumerate(lineas):
            datos[f"items-{i}-presentacion"] = str(presentacion.pk)
            datos[f"items-{i}-cantidad"] = str(cantidad)
            datos[f"items-{i}-precio_unitario"] = str(presentacion.precio)
        with patch("apartados.views.PedidoApartado.generar_codigo_qr"):
            respuesta = self.client.post(reverse("apartados:crear"), datos)
        self.assertEqual(respuesta.status_code, 302)
        return PedidoApartado.objects.latest("pk")

    def _cantidad(self, presentacion):
        presentacion.refresh_from_db()
        presentacion.inventario.refresh_from_db()
        return presentacion.inventario.cantidad

    def test_pedido_sin_existencia_se_crea_por_surtir(self):
        pedido = self._crear((self.original, 1))

        item = pedido.items.get()
        self.assertFalse(item.surtido)
        self.assertTrue(pedido.pendiente_surtir)
        self.assertFalse(pedido.inventario_descontado)
        self.assertEqual(self._cantidad(self.original), Decimal("0"))
        self.assertFalse(
            MovimientoInventario.objects.filter(referencia_tipo="pedido").exists()
        )

    def test_pedido_mixto_descuenta_solo_lo_que_hay(self):
        registrar_movimiento(self.decant.inventario_id, 20, "saldo_inicial")
        pedido = self._crear((self.decant, 2), (self.original, 1))

        self.assertTrue(pedido.items.get(presentacion=self.decant).surtido)
        self.assertFalse(pedido.items.get(presentacion=self.original).surtido)
        self.assertTrue(pedido.inventario_descontado)
        self.assertEqual(self._cantidad(self.decant), Decimal("10"))

    def test_surtir_cuando_llega_la_mercancia(self):
        pedido = self._crear((self.original, 1))
        registrar_movimiento(self.original.inventario_id, 2, "compra")

        respuesta = self.client.post(reverse("apartados:surtir_pedido", args=[pedido.pk]))

        self.assertEqual(respuesta.status_code, 302)
        self.assertFalse(pedido.pendiente_surtir)
        self.assertTrue(pedido.items.get().surtido)
        self.assertEqual(self._cantidad(self.original), Decimal("1"))

    def test_surtir_pendientes_respeta_orden_de_llegada(self):
        primero = self._crear((self.original, 1))
        segundo = self._crear((self.original, 1))
        registrar_movimiento(self.original.inventario_id, 1, "compra")

        self.client.post(reverse("apartados:por_surtir"))

        self.assertFalse(primero.pendiente_surtir)
        self.assertTrue(segundo.pendiente_surtir)
        # Un pedido entregado ya está concretado: nunca se marca por surtir.
        segundo.estado = "entregado"
        self.assertFalse(segundo.pendiente_surtir)
        self.assertEqual(self._cantidad(self.original), Decimal("0"))

    def test_no_se_entrega_con_productos_por_surtir(self):
        pedido = self._crear((self.original, 1))
        PagoApartado.objects.create(
            pedido=pedido, fecha="2026-01-01", monto=Decimal("900.00"), metodo="efectivo"
        )
        pedido.actualizar_estado_pago()

        self.client.post(
            reverse("apartados:cambiar_estado", args=[pedido.pk]), {"estado": "entregado"}
        )

        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "liquidado")

    def test_cancelar_mixto_devuelve_solo_lo_descontado(self):
        registrar_movimiento(self.decant.inventario_id, 20, "saldo_inicial")
        pedido = self._crear((self.decant, 2), (self.original, 1))

        self.client.post(reverse("apartados:cancelar_pedido", args=[pedido.pk]))

        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, "cancelado")
        self.assertEqual(self._cantidad(self.decant), Decimal("20"))
        self.assertEqual(self._cantidad(self.original), Decimal("0"))
        self.assertFalse(pedido.pendiente_surtir)

    def test_editar_pedido_con_pendientes_vuelve_a_intentar(self):
        pedido = self._crear((self.decant, 2))
        item = pedido.items.get()
        self.assertFalse(item.surtido)
        registrar_movimiento(self.decant.inventario_id, 50, "compra")

        datos = {
            "cliente_nombre": pedido.cliente_nombre,
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": str(item.pk),
            "items-0-presentacion": str(self.decant.pk),
            "items-0-cantidad": "3",
            "items-0-precio_unitario": "100.00",
        }
        self.client.post(reverse("apartados:editar_pedido", args=[pedido.pk]), datos)

        item.refresh_from_db()
        self.assertTrue(item.surtido)
        self.assertEqual(self._cantidad(self.decant), Decimal("35"))

    def test_lista_por_surtir_calcula_faltante(self):
        registrar_movimiento(self.decant.inventario_id, 3, "saldo_inicial")
        self._crear((self.decant, 2))  # requiere 10 ml, hay 3

        respuesta = self.client.get(reverse("apartados:por_surtir"))

        self.assertEqual(respuesta.status_code, 200)
        grupo = respuesta.context["grupos"][0]
        self.assertEqual(grupo["requerido"], Decimal("10"))
        self.assertEqual(grupo["disponible"], Decimal("3"))
        self.assertEqual(grupo["faltante"], Decimal("7"))
        self.assertContains(respuesta, "Registrar compra")
        detalle = self.client.get(
            reverse("apartados:detalle", args=[PedidoApartado.objects.get().pk])
        )
        self.assertContains(detalle, "Por surtir")

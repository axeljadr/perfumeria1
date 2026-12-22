from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse

from contabilidad.models import Concepto, Inventario, Movimiento, MovimientoInventario
from contabilidad.servicios_inventario import registrar_movimiento


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class InventarioContabilidadCrudTests(TestCase):
    def setUp(self):
        usuario = get_user_model().objects.create_user(
            username="staff-contabilidad",
            password="prueba-segura",
            is_staff=True,
        )
        self.client.force_login(usuario)

    def test_corregir_movimiento_inventario_conserva_origen_y_actualiza_saldo(self):
        inventario = Inventario.objects.create(nombre="Artículo de prueba")
        original = registrar_movimiento(inventario.pk, 10, "saldo_inicial")

        respuesta = self.client.post(
            reverse(
                "contabilidad:inventario_movimiento_correccion",
                args=[original.pk],
            ),
            {"cantidad": "8", "nota": "Conteo físico"},
        )

        self.assertEqual(respuesta.status_code, 302)
        original.refresh_from_db()
        inventario.refresh_from_db()
        self.assertTrue(original.corregido)
        self.assertEqual(inventario.cantidad, Decimal("8"))
        self.assertEqual(original.correcciones.count(), 2)
        self.assertEqual(
            list(
                original.correcciones.order_by("pk").values_list(
                    "cantidad", flat=True
                )
            ),
            [Decimal("-10"), Decimal("8")],
        )
        historial = self.client.get(
            reverse("contabilidad:inventario_historial"),
            {"inventario": inventario.pk},
        )
        self.assertEqual(historial.status_code, 200)

    def test_eliminar_articulo_con_historial_lo_desactiva(self):
        inventario = Inventario.objects.create(nombre="Artículo con historial")
        registrar_movimiento(inventario.pk, 2, "saldo_inicial")

        respuesta = self.client.post(
            reverse("contabilidad:inventario_delete", args=[inventario.pk])
        )

        self.assertEqual(respuesta.status_code, 302)
        inventario.refresh_from_db()
        self.assertFalse(inventario.activo)
        self.assertEqual(inventario.movimientos.count(), 1)

    def test_eliminar_articulo_vacio_sin_referencias_lo_borra(self):
        inventario = Inventario.objects.create(nombre="Artículo vacío")

        respuesta = self.client.post(
            reverse("contabilidad:inventario_delete", args=[inventario.pk])
        )

        self.assertEqual(respuesta.status_code, 302)
        self.assertFalse(Inventario.objects.filter(pk=inventario.pk).exists())

    def test_corregir_movimiento_confirmado_agrega_reversion_y_reemplazo(self):
        concepto = Concepto.objects.create(nombre="Venta de prueba", tipo="ingreso")
        original = Movimiento.objects.create(
            concepto=concepto,
            monto=Decimal("100.00"),
            cantidad=1,
            descripcion="Registro inicial",
        )

        respuesta = self.client.post(
            reverse("contabilidad:movimiento_update", args=[original.pk]),
            {
                "fecha": "2026-01-01",
                "concepto": concepto.pk,
                "monto": "80.00",
                "cantidad": "1",
                "descripcion": "Importe corregido",
                "estado": "confirmado",
            },
        )

        self.assertEqual(respuesta.status_code, 302)
        original.refresh_from_db()
        self.assertTrue(original.corregido)
        self.assertEqual(original.monto, Decimal("100.00"))
        self.assertEqual(original.correcciones.count(), 2)
        self.assertEqual(
            Movimiento.objects.filter(
                estado="confirmado",
                concepto__tipo="ingreso",
            ).aggregate(total=Sum("monto"))["total"],
            Decimal("180.00"),
        )
        self.assertEqual(
            Movimiento.objects.filter(
                estado="confirmado",
                concepto__tipo="egreso",
            ).aggregate(total=Sum("monto"))["total"],
            Decimal("100.00"),
        )
        movimientos = self.client.get(reverse("contabilidad:movimiento_list"))
        self.assertEqual(movimientos.status_code, 200)

    def test_corregir_movimiento_confirmado_conserva_origen_al_marcar_pendiente(self):
        concepto = Concepto.objects.create(nombre="Ingreso editable", tipo="ingreso")
        original = Movimiento.objects.create(
            concepto=concepto,
            monto=Decimal("100.00"),
            cantidad=1,
            descripcion="Registro inicial",
        )

        respuesta = self.client.post(
            reverse("contabilidad:movimiento_update", args=[original.pk]),
            {
                "fecha": "2026-01-01",
                "concepto": concepto.pk,
                "monto": "80.00",
                "cantidad": "1",
                "descripcion": "Corrección pendiente",
                "estado": "pendiente",
            },
        )

        self.assertEqual(respuesta.status_code, 302)
        original.refresh_from_db()
        self.assertTrue(original.corregido)
        self.assertEqual(original.estado, "confirmado")
        self.assertEqual(original.monto, Decimal("100.00"))
        correcciones = original.correcciones.order_by("pk")
        self.assertEqual(correcciones.count(), 2)
        self.assertEqual(correcciones[1].estado, "pendiente")


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class PantallasGestionTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user("staff-pantallas", password="x", is_staff=True)
        )

    def test_pantallas_principales_renderizan(self):
        inventario = Inventario.objects.create(nombre="Atomizador", stock_minimo=5)
        registrar_movimiento(inventario.pk, 2, "saldo_inicial")
        concepto = Concepto.objects.create(nombre="Venta mostrador", tipo="ingreso")
        Movimiento.objects.create(concepto=concepto, monto=Decimal("1234.50"))

        dashboard = self.client.get(reverse("contabilidad:dashboard"))
        self.assertContains(dashboard, "Inventario bajo")
        self.assertContains(dashboard, "$1,234.50")

        for nombre in ("inventario_list", "movimiento_list", "compra_list"):
            respuesta = self.client.get(reverse(f"contabilidad:{nombre}"))
            self.assertEqual(respuesta.status_code, 200, nombre)
        self.assertContains(self.client.get(reverse("contabilidad:movimiento_list")), "Venta mostrador")

    def test_gestion_requiere_staff(self):
        self.client.logout()
        cliente = get_user_model().objects.create_user("cliente-gestion", password="x")
        self.client.force_login(cliente)
        respuesta = self.client.get(reverse("contabilidad:dashboard"))
        self.assertEqual(respuesta.status_code, 302)

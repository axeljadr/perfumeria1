from decimal import Decimal

from django.test import TestCase

from catalogo.models import Perfume, Presentacion
from contabilidad.servicios_inventario import (
    abrir_botella,
    obtener_articulo,
    registrar_movimiento,
)


class PresentacionInventarioTests(TestCase):
    def setUp(self):
        self.perfume = Perfume.objects.create(
            nombre="Perfume de prueba",
            marca="Marca de prueba",
            genero="unisex",
        )

    def test_stock_de_original_se_calcula_desde_unidades_cerradas(self):
        inventario = obtener_articulo(self.perfume, "original")
        registrar_movimiento(inventario.pk, 2, "saldo_inicial")

        presentacion = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="original",
            volumen_ml="100",
            precio=Decimal("1000.00"),
        )

        self.assertEqual(presentacion.inventario_id, inventario.pk)
        self.assertEqual(presentacion.stock, 2)

    def test_stock_de_decant_se_calcula_despues_de_abrir_botella(self):
        inventario_original = obtener_articulo(self.perfume, "original")
        registrar_movimiento(inventario_original.pk, 1, "saldo_inicial")
        presentacion = Presentacion.objects.create(
            perfume=self.perfume,
            tipo="decant",
            volumen_ml="5",
            precio=Decimal("100.00"),
        )

        self.assertEqual(presentacion.stock, 0)
        abrir_botella(self.perfume, 100)

        presentacion.refresh_from_db()
        self.assertEqual(presentacion.stock, 20)


from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class CatalogoPaginasTests(TestCase):
    def setUp(self):
        self.yara = Perfume.objects.create(nombre="Yara", marca="Lattafa", genero="mujer")
        self.asad = Perfume.objects.create(nombre="Asad", marca="Lattafa", genero="hombre")
        for perfume, precios in ((self.yara, ("90.00", "650.00")), (self.asad, ("120.00", "700.00"))):
            Presentacion.objects.create(perfume=perfume, tipo="decant", volumen_ml="5", precio=Decimal(precios[0]))
            Presentacion.objects.create(perfume=perfume, tipo="original", volumen_ml="100", precio=Decimal(precios[1]))

    def test_catalogo_muestra_precio_minimo_y_filtra_por_genero(self):
        respuesta = self.client.get(reverse("catalogo"), {"genero": "mujer"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Yara")
        self.assertNotContains(respuesta, "Asad")
        self.assertContains(respuesta, "$90.00")
        self.assertContains(respuesta, "Por pedido")  # sin existencia
        self.assertIn("csrftoken", respuesta.cookies)

    def test_catalogo_ordena_por_precio(self):
        respuesta = self.client.get(reverse("catalogo"), {"orden": "-precio_desde"})
        nombres = [p.nombre for p in respuesta.context["perfumes"]]
        self.assertEqual(nombres, ["Asad", "Yara"])

    def test_detalle_publico_y_staff(self):
        url = reverse("detalle_perfume", args=[self.yara.pk])
        respuesta = self.client.get(url)
        self.assertContains(respuesta, "Agotado")
        self.assertNotContains(respuesta, "Administrar perfume")
        staff = get_user_model().objects.create_user("staff-cat", password="x", is_staff=True)
        self.client.force_login(staff)
        self.assertContains(self.client.get(url), "Administrar perfume")
        self.assertContains(self.client.get(reverse("catalogo")), "Nuevo perfume")

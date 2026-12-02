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

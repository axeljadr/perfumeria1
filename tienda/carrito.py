"""Carrito guardado en la sesión: {presentacion_id: cantidad}.

Los precios y la existencia SIEMPRE se recalculan desde la base de datos;
del navegador solo se acepta qué producto y cuántas piezas.
"""
from dataclasses import dataclass
from decimal import Decimal

from catalogo.models import Presentacion

SESSION_KEY = "carrito"
MAX_POR_LINEA = 20


@dataclass
class LineaCarrito:
    presentacion: Presentacion
    cantidad: int
    stock: int

    @property
    def precio(self):
        return self.presentacion.precio

    @property
    def subtotal(self):
        return self.presentacion.precio * self.cantidad

    @property
    def sin_stock_suficiente(self):
        return self.cantidad > self.stock

    @property
    def descripcion(self):
        p = self.presentacion
        return f"{p.perfume.marca} — {p.perfume.nombre} · {p.get_tipo_display()} {p.volumen_ml} ml"


def presentaciones_vendibles():
    return Presentacion.objects.filter(activo=True, perfume__activo=True).select_related(
        "perfume", "inventario"
    )


class Carrito:
    def __init__(self, request):
        self.session = request.session
        datos = self.session.get(SESSION_KEY)
        self.datos = datos if isinstance(datos, dict) else {}

    def _guardar(self):
        self.session[SESSION_KEY] = self.datos
        self.session.modified = True

    def cantidad_de(self, presentacion_id):
        return int(self.datos.get(str(presentacion_id), 0))

    def agregar(self, presentacion, cantidad=1):
        """Suma piezas respetando la existencia. Devuelve la cantidad final en el carrito."""
        return self.actualizar(presentacion, self.cantidad_de(presentacion.pk) + int(cantidad))

    def actualizar(self, presentacion, cantidad):
        cantidad = max(0, min(int(cantidad), MAX_POR_LINEA, presentacion.stock_disponible()))
        if cantidad <= 0:
            self.datos.pop(str(presentacion.pk), None)
        else:
            self.datos[str(presentacion.pk)] = cantidad
        self._guardar()
        return cantidad

    def quitar(self, presentacion_id):
        self.datos.pop(str(presentacion_id), None)
        self._guardar()

    def limpiar(self):
        self.datos = {}
        self._guardar()

    @property
    def total_piezas(self):
        return sum(int(c) for c in self.datos.values())

    def lineas(self):
        """Líneas válidas; descarta del carrito lo que ya no existe o se desactivó."""
        ids = [int(pk) for pk in self.datos if str(pk).isdigit()]
        presentaciones = {p.pk: p for p in presentaciones_vendibles().filter(pk__in=ids)}
        lineas = []
        cambio = False
        for pk_str, cantidad in list(self.datos.items()):
            presentacion = presentaciones.get(int(pk_str)) if str(pk_str).isdigit() else None
            if presentacion is None:
                self.datos.pop(pk_str)
                cambio = True
                continue
            lineas.append(
                LineaCarrito(
                    presentacion=presentacion,
                    cantidad=int(cantidad),
                    stock=presentacion.stock_disponible(),
                )
            )
        if cambio:
            self._guardar()
        return sorted(lineas, key=lambda l: l.descripcion)

    @staticmethod
    def subtotal(lineas):
        return sum((l.subtotal for l in lineas), Decimal("0"))

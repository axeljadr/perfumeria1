"""Promociones automáticas: qué descuento y qué regalos le tocan a un pedido.

Los descuentos no se acumulan: cada producto usa su oferta o un descuento, y el
pedido usa el que más ahorra. Los regalos sí se suman.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from catalogo.models import Perfume

from .models import Inventario, Promocion, RegaloPedido, ReservaInventario
from .servicios_inventario import _bloquear, devolver, liberar, registrar_movimiento

REFERENCIA = "regalo"  # movimientos y reservas con referencia_id = RegaloPedido.pk
CERO = Decimal("0")


def _centavos(monto):
    return monto.quantize(Decimal("0.01"), ROUND_HALF_UP)


@dataclass
class Resultado:
    subtotal: Decimal = CERO
    descuento: Decimal = CERO
    descuento_nombre: str = ""
    regalos: list = field(default_factory=list)  # [(Promocion, cantidad)]

    @property
    def neto(self):
        return self.subtotal - self.descuento


def calcular(lineas, hoy=None):
    """lineas: [(presentacion, cantidad, precio que se cobra por pieza)]."""
    lineas = list(lineas)
    r = Resultado(subtotal=sum((precio * n for _, n, precio in lineas), CERO))
    if not lineas:
        return r
    promos = list(Promocion.objects.vigentes(hoy).order_by("pk").prefetch_related("perfumes"))

    # Descuento a perfumes elegidos: en cada línea, la promoción que más ahorra.
    rebajas, nombres = [], []
    elegidos = [
        (p, {x.pk for x in p.perfumes.all()}) for p in promos if p.tipo == "descuento_perfume"
    ]
    for presentacion, n, precio in lineas:
        ahorro, nombre = CERO, ""
        for promo, ids in elegidos:
            if presentacion.perfume_id in ids:
                # Sobre el precio normal, para no sumarse a una oferta.
                rebajado = _centavos(presentacion.precio * (100 - promo.descuento_valor) / 100)
                if (precio - rebajado) * n > ahorro:
                    ahorro, nombre = (precio - rebajado) * n, promo.nombre
        rebajas.append(ahorro)
        if nombre and nombre not in nombres:
            nombres.append(nombre)
    opciones = [(sum(rebajas, CERO), " + ".join(nombres)[:255], rebajas)]

    # Descuento por total: lo que ya está en oferta cuenta para el mínimo, pero no se rebaja más.
    normales = [precio * n if precio >= pres.precio else CERO for pres, n, precio in lineas]
    sin_oferta = sum(normales, CERO)
    for promo in promos:
        if promo.tipo == "descuento_total" and r.subtotal >= promo.monto_base:
            if promo.descuento_tipo == "pesos":
                ahorro = min(promo.descuento_valor, sin_oferta)
            else:
                ahorro = _centavos(sin_oferta * promo.descuento_valor / 100)
            reparto = [ahorro * m / sin_oferta if m else CERO for m in normales]
            opciones.append((ahorro, promo.nombre, reparto))
    mejor, nombre, rebajas = max(opciones, key=lambda o: o[0])
    if mejor > 0:
        r.descuento, r.descuento_nombre = mejor, nombre

    for promo in promos:
        if not promo.es_regalo:
            continue
        cuentan = [
            (pres, n, precio * n - rebaja)
            for (pres, n, precio), rebaja in zip(lineas, rebajas)
            if promo.categoria_compra in ("", pres.perfume.categoria)
        ]
        if promo.tipo == "por_monto":
            veces = int(_centavos(sum((neto for *_, neto in cuentan), CERO)) // promo.monto_base)
        else:
            veces = sum(n for pres, n, _ in cuentan if pres.tipo == "original")
        cantidad = veces * promo.cantidad_regalos
        if promo.maximo_regalos:
            cantidad = min(cantidad, promo.maximo_regalos)
        if cantidad > 0:
            r.regalos.append((promo, cantidad))
    return r


# ---------- Aromas ----------
def _liquidos():
    return Inventario.objects.filter(categoria="liquido", unidad="ml", perfume__isnull=False)


def perfumes_para_regalo(ml, categoria=""):
    """{pk: Perfume} del catálogo con líquido libre para un decant de `ml` (categoria vacía = todas)."""
    apartado = Q(reservas__estado="activa", reservas__expira_en__gt=timezone.now())
    dinero = DecimalField(max_digits=12, decimal_places=2)
    articulos = (
        _liquidos()
        .filter(activo=True, perfume__activo=True)
        .annotate(
            libre=F("cantidad")
            - Coalesce(Sum("reservas__cantidad", filter=apartado), Value(CERO), output_field=dinero)
        )
        .filter(libre__gte=ml)
        .select_related("perfume")
        .order_by("perfume__marca", "perfume__nombre")
    )
    if categoria:
        articulos = articulos.filter(perfume__categoria=categoria)
    return {a.perfume_id: a.perfume for a in articulos}


def con_opciones(regalos):
    """Agrega a cada regalo la lista de aromas que el staff puede asignarle."""
    regalos, cache = list(regalos), {}
    for r in regalos:
        if r.editable:
            clave = (r.ml, r.promocion.categoria_regalo if r.promocion else "")
            if clave not in cache:
                cache[clave] = perfumes_para_regalo(*clave)
            opciones = dict(cache[clave])
            if r.perfume_id:
                opciones.setdefault(r.perfume_id, r.perfume)
            r.opciones = list(opciones.values())
    return regalos


# ---------- Regalos de un pedido ----------
def crear_regalos(regalos, elecciones=None, **pedido):
    """regalos: Resultado.regalos; elecciones: {promocion_id: [perfume_id, ...]}."""
    elecciones = elecciones or {}
    existentes = set(
        Perfume.objects.filter(pk__in={i for ids in elecciones.values() for i in ids if i}).values_list(
            "pk", flat=True
        )
    )
    filas = []
    for promo, cantidad in regalos:
        elegidos = [i if i in existentes else None for i in elecciones.get(promo.pk, [])]
        for i in range(cantidad):
            aroma = promo.perfume_regalo_id or (elegidos[i] if i < len(elegidos) else None)
            filas.append(
                RegaloPedido(promocion=promo, nombre=promo.nombre, ml=promo.ml_regalo, perfume_id=aroma, **pedido)
            )
    return RegaloPedido.objects.bulk_create(filas)


def _articulo_con(regalo):
    """Artículo bloqueado con líquido libre para el regalo, o None. Suelta su propia reserva."""
    articulo = _liquidos().filter(perfume_id=regalo.perfume_id).order_by("-cantidad").first()
    if articulo is None:
        return None
    articulo = _bloquear([articulo.pk])[articulo.pk]
    liberar(REFERENCIA, regalo.pk)
    return articulo if articulo.disponible() >= regalo.ml else None


@transaction.atomic
def apartar(regalo, minutos):
    """Aparta los ml mientras el cliente paga. Si no hay, el regalo queda pendiente."""
    articulo = _articulo_con(regalo) if regalo.perfume_id else None
    if articulo:
        ReservaInventario.objects.create(
            inventario=articulo,
            cantidad=regalo.ml,
            referencia_tipo=REFERENCIA,
            referencia_id=regalo.pk,
            expira_en=timezone.now() + timedelta(minutes=minutos),
        )


@transaction.atomic
def surtir(regalo):
    """Descuenta los ml del regalo. Nunca falla por existencia: devuelve si quedó surtido."""
    if regalo.surtido or not regalo.perfume_id:
        return regalo.surtido
    articulo = _articulo_con(regalo)
    if articulo is None:
        return False
    registrar_movimiento(
        articulo.pk, -regalo.ml, "regalo", referencia_tipo=REFERENCIA, referencia_id=regalo.pk,
        nota=f"{regalo.nombre} — {regalo.pedido.folio}",
    )
    regalo.surtido = True
    regalo.save(update_fields=["surtido"])
    return True


def surtir_regalos(pedido):
    for regalo in pedido.regalos.filter(surtido=False):
        surtir(regalo)


@transaction.atomic
def devolver_regalos(pedido):
    """Regresa los ml descontados y suelta los apartados. Idempotente."""
    for regalo in pedido.regalos.all():
        devolver(REFERENCIA, regalo.pk, nota=f"Regalo devuelto — {pedido.folio}")
    pedido.regalos.update(surtido=False)


@transaction.atomic
def asignar(regalo, perfume):
    if regalo.surtido and regalo.perfume_id == perfume.pk:
        return True
    devolver(REFERENCIA, regalo.pk, nota=f"Cambio de aroma — {regalo.pedido.folio}")
    regalo.perfume, regalo.surtido = perfume, False
    regalo.save(update_fields=["perfume", "surtido"])
    return surtir(regalo)


def calcular_apartado(pedido, lineas):
    """Promociones de un pedido manual, según las vigentes el día en que se creó."""
    if not pedido.aplicar_promociones:
        return Resultado(subtotal=sum((precio * n for _, n, precio in lineas), CERO))
    return calcular(lineas, hoy=timezone.localdate(pedido.fecha_creacion))


@transaction.atomic
def aplicar_a_apartado(pedido):
    """Recalcula descuento y regalos de un pedido manual; conserva los aromas ya elegidos."""
    elecciones = defaultdict(list)
    for regalo in pedido.regalos.all():
        elecciones[regalo.promocion_id].append(regalo.perfume_id)
    devolver_regalos(pedido)
    pedido.regalos.all().delete()
    items = pedido.items.filter(anulado=False).select_related("presentacion__perfume")
    r = calcular_apartado(pedido, [(i.presentacion, i.cantidad, i.precio_unitario) for i in items])
    pedido.descuento, pedido.descuento_nombre = r.descuento, r.descuento_nombre
    pedido.save(update_fields=["descuento", "descuento_nombre"])
    crear_regalos(r.regalos, elecciones, pedido_apartado=pedido)
    surtir_regalos(pedido)

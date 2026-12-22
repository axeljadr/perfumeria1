from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import (
    Inventario,
    MovimientoInventario,
    ReservaInventario,
    Promocion,
)


class SinExistencia(Exception):
    def __init__(self, faltantes):
        self.faltantes = faltantes  # [(nombre, necesita, disponible)]
        detalle = ", ".join(f"{n}: necesita {a}, hay {b}" for n, a, b in faltantes)
        super().__init__(f"Sin existencia suficiente: {detalle}")


class ArticuloInventarioAmbiguo(ValueError):
    pass


def disponible(inventario):
    return inventario.disponible()


def unidades_disponibles(presentaciones):
    """{presentacion.pk: unidades vendibles} con una sola consulta de reservas.

    Equivale a llamar `stock_disponible()` en cada una; pásalas con
    `select_related("inventario")`.
    """
    presentaciones = list(presentaciones)
    reservado = dict(
        ReservaInventario.objects.filter(
            inventario_id__in={p.inventario_id for p in presentaciones if p.inventario_id},
            estado="activa",
            expira_en__gt=timezone.now(),
        )
        .order_by()
        .values_list("inventario_id")
        .annotate(t=Sum("cantidad"))
    )
    unidades = {}
    for p in presentaciones:
        unidades[p.pk] = 0
        if not p.inventario_id:
            continue
        try:
            por_unidad = p.cantidad_inventario
        except InvalidOperation:  # volumen que no es un número
            continue
        libre = p.inventario.cantidad - reservado.get(p.inventario_id, Decimal("0"))
        if por_unidad > 0 and libre > 0:
            unidades[p.pk] = int(libre // por_unidad)
    return unidades


# ---------- Movimientos ----------
def _bloquear(ids):
    return {
        i.pk: i
        for i in Inventario.objects.select_for_update()
        .filter(pk__in=ids)
        .order_by("pk")
    }


@transaction.atomic
def registrar_movimiento(
    inventario_id,
    delta,
    motivo,
    tipo=None,
    referencia_tipo="",
    referencia_id=None,
    nota="",
    permitir_negativo=False,
):
    """Entrada/salida/ajuste. delta con signo. Es la ÚNICA vía para cambiar cantidad."""
    delta = Decimal(delta)
    inv = _bloquear([inventario_id])[inventario_id]
    nuevo = inv.cantidad + delta
    if nuevo < 0 and not permitir_negativo:
        raise SinExistencia([(inv.nombre, -delta, inv.cantidad)])
    inv.cantidad = nuevo
    inv.save(update_fields=["cantidad", "updated_at"])
    return MovimientoInventario.objects.create(
        inventario=inv,
        tipo=tipo or ("entrada" if delta >= 0 else "salida"),
        cantidad=delta,
        saldo_resultante=nuevo,
        motivo=motivo,
        referencia_tipo=referencia_tipo,
        referencia_id=referencia_id,
        nota=nota,
    )


# ---------- Requerimientos de una línea ----------
def requerimientos(lineas):
    """
    lineas: iterable de (presentacion, cantidad, con_insumos)
    Devuelve {inventario_id: Decimal}. Los insumos solo se suman si con_insumos=True.
    """
    req = {}
    for pres, cant, con_insumos in lineas:
        if pres.tipo in ("original", "decant"):
            pres.save(update_fields=["inventario"])
        if pres.inventario_id:
            req[pres.inventario_id] = (
                req.get(pres.inventario_id, Decimal("0"))
                + pres.cantidad_inventario * cant
            )
        if con_insumos:
            for r in pres.insumos.all():
                req[r.inventario_id] = (
                    req.get(r.inventario_id, Decimal("0")) + r.cantidad * cant
                )
    return req


# ---------- Reservas (1 hora desde que inicia el pago) ----------
@transaction.atomic
def reservar(referencia_tipo, referencia_id, lineas, minutos=60):
    req = requerimientos(lineas)
    invs = _bloquear(req.keys())
    faltantes = []
    for inv_id, necesario in req.items():
        inv = invs[inv_id]
        disp = inv.disponible()
        if disp < necesario:
            faltantes.append((inv.nombre, necesario, disp))
    if faltantes:
        raise SinExistencia(faltantes)

    expira = timezone.now() + timedelta(minutes=minutos)
    return [
        ReservaInventario.objects.create(
            inventario=invs[inv_id],
            cantidad=necesario,
            referencia_tipo=referencia_tipo,
            referencia_id=referencia_id,
            expira_en=expira,
        )
        for inv_id, necesario in req.items()
    ]


@transaction.atomic
def liberar(referencia_tipo, referencia_id):
    return ReservaInventario.objects.filter(
        referencia_tipo=referencia_tipo, referencia_id=referencia_id, estado="activa"
    ).update(estado="liberada")


@transaction.atomic
def consumir_reservas(referencia_tipo, referencia_id):
    """
    Pago aprobado: descuenta el stock. Si la reserva ya venció, revalida existencia.
    Lanza SinExistencia si falta algo (el llamador decide reembolsar). Idempotente.
    """
    reservas = list(
        ReservaInventario.objects.select_for_update()
        .filter(
            referencia_tipo=referencia_tipo,
            referencia_id=referencia_id,
            estado="activa",
        )
        .order_by("inventario_id")
    )
    invs = _bloquear({r.inventario_id for r in reservas})
    faltantes = []
    for r in reservas:
        inv = invs[r.inventario_id]
        # Una reserva vencida ya no cuenta en disponible(); una vigente sí, y es propia.
        extra = r.cantidad if r.vigente else Decimal("0")
        if inv.disponible() + extra < r.cantidad:
            faltantes.append((inv.nombre, r.cantidad, inv.disponible() + extra))
    if faltantes:
        raise SinExistencia(faltantes)

    for r in reservas:
        registrar_movimiento(
            r.inventario_id,
            -r.cantidad,
            "venta",
            referencia_tipo=referencia_tipo,
            referencia_id=referencia_id,
        )
        r.estado = "consumida"
        r.save(update_fields=["estado"])
    return len(reservas)


@transaction.atomic
def devolver(referencia_tipo, referencia_id, nota="Cancelación"):
    """Devuelve lo descontado por 'venta' que aún no se haya devuelto. Idempotente."""
    movs = MovimientoInventario.objects.filter(
        referencia_tipo=referencia_tipo, referencia_id=referencia_id
    )
    netos = {}
    for movimiento in movs:
        netos[movimiento.inventario_id] = (
            netos.get(movimiento.inventario_id, Decimal("0"))
            + movimiento.cantidad
        )
    for inv_id, neto in netos.items():
        if neto < 0:
            registrar_movimiento(
                inv_id,
                -neto,
                "devolucion",
                referencia_tipo=referencia_tipo,
                referencia_id=referencia_id,
                nota=nota,
            )
    liberar(referencia_tipo, referencia_id)


# ---------- Promociones (solo pedidos confirmados) ----------
def calcular_regalos(subtotal_pagado, originales_cantidad):
    """
    subtotal_pagado: suma de productos pagados (sin envío ni regalos).
    originales_cantidad: nº de perfumes originales completos en el pedido.
    Devuelve [{'promocion': obj, 'cantidad': n, 'ml': ml_regalo}].
    El aroma de cada muestra/decant lo elige el cliente o tú al armar el pedido.
    """
    hoy = timezone.localdate()
    resultado = []
    for p in Promocion.objects.filter(activa=True):
        if p.vigente_desde and hoy < p.vigente_desde:
            continue
        if p.vigente_hasta and hoy > p.vigente_hasta:
            continue
        if p.tipo == "por_monto" and p.monto_base > 0:
            n = int(Decimal(subtotal_pagado) // p.monto_base)  # $600 → 3 muestras
        elif p.tipo == "por_original":
            n = int(originales_cantidad)  # 1 por perfume completo
        else:
            n = 0
        if n > 0:
            resultado.append({"promocion": p, "cantidad": n, "ml": p.ml_regalo})
    return resultado


# ---------- Compras ----------
@transaction.atomic
def aplicar_compra(compra):
    """
    Suma al inventario de 'originales' del perfume cuando compra.estado == 'completada'.
    Idempotente: no vuelve a sumar si ya existe el movimiento de esa compra.
    Los ml para decants se agregan con 'abrir_botella' (conversión explícita).
    """
    if compra.estado != "completada":
        return None
    if MovimientoInventario.objects.filter(
        referencia_tipo="compra", referencia_id=compra.pk, motivo="compra"
    ).exists():
        return None
    inv = obtener_articulo(compra.perfume, "original")
    return registrar_movimiento(
        inv.pk,
        compra.cantidad_comprada,
        "compra",
        referencia_tipo="compra",
        referencia_id=compra.pk,
    )


def obtener_articulo(perfume, categoria):
    unidad = "ml" if categoria == "liquido" else "unidad"
    sufijo = "líquido" if categoria == "liquido" else "originales"
    nombre = f"{perfume.marca} - {perfume.nombre} – {sufijo}"[:100]
    articulos = list(
        Inventario.objects.filter(
            perfume=perfume,
            categoria=categoria,
        ).order_by("pk")
    )

    if articulos:
        con_existencia = [articulo for articulo in articulos if articulo.cantidad > 0]
        if len(con_existencia) == 1:
            inv = con_existencia[0]
        elif len(articulos) == 1:
            inv = articulos[0]
        else:
            ids = ", ".join(str(articulo.pk) for articulo in articulos)
            raise ArticuloInventarioAmbiguo(
                f"Hay varios artículos de inventario para {perfume} "
                f"({categoria}; IDs: {ids}). Deja uno solo asociado a ese perfume "
                "y categoría antes de continuar."
            )

        if inv.unidad != unidad:
            raise ArticuloInventarioAmbiguo(
                f'El artículo "{inv.nombre}" debe manejarse en {unidad}, '
                f'pero está configurado en {inv.unidad}.'
            )
        _sincronizar_presentaciones(perfume, categoria, inv)
        return inv

    inv, creado = Inventario.objects.get_or_create(
        nombre=nombre,
        defaults={"unidad": unidad, "categoria": categoria, "perfume": perfume},
    )
    if not creado and (
        inv.perfume_id not in (None, perfume.pk)
        or inv.categoria not in (categoria, "otro")
        or (inv.cantidad > 0 and inv.unidad != unidad)
    ):
        raise ArticuloInventarioAmbiguo(
            f'El nombre "{nombre}" ya pertenece a un artículo con otra '
            "configuración. Revisa su perfume, categoría y unidad."
        )
    if not creado and (
        inv.perfume_id is None or inv.categoria != categoria or inv.unidad != unidad
    ):
        inv.perfume = perfume
        inv.categoria = categoria
        inv.unidad = unidad
        inv.save(update_fields=["perfume", "categoria", "unidad", "updated_at"])
    _sincronizar_presentaciones(perfume, categoria, inv)
    return inv


def _sincronizar_presentaciones(perfume, categoria, inventario):
    from catalogo.models import Presentacion

    tipo = "decant" if categoria == "liquido" else "original"
    presentaciones = list(
        Presentacion.objects.filter(perfume=perfume, tipo=tipo).only(
            "id", "inventario_id"
        )
    )
    for presentacion in presentaciones:
        presentacion.inventario_id = inventario.pk
    if presentaciones:
        Presentacion.objects.bulk_update(
            presentaciones,
            ["inventario"],
        )


@transaction.atomic
def abrir_botella(
    perfume,
    ml_botella,
    nota="Botella abierta para decants",
    botellas=1,
):
    """Convierte botellas originales cerradas en ml de líquido."""
    ml_botella = Decimal(str(ml_botella))
    if botellas < 1 or ml_botella <= 0:
        raise ValueError("Indica una cantidad y un volumen de botella válidos.")

    orig = obtener_articulo(perfume, "original")
    liq = obtener_articulo(perfume, "liquido")
    registrar_movimiento(
        orig.pk, -botellas, "apertura", tipo="salida", nota=nota
    )
    registrar_movimiento(
        liq.pk,
        botellas * ml_botella,
        "apertura",
        tipo="entrada",
        nota=nota,
    )

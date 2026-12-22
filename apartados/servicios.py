from collections import defaultdict
from decimal import Decimal

from contabilidad.models import Concepto, Movimiento, MovimientoInventario, PresentacionInsumo
from contabilidad.servicios_inventario import registrar_movimiento, SinExistencia
from .models import PedidoApartado
from django.db import transaction
from django.utils import timezone


def _consumos_item(item, con_insumos):
    """{(inventario_id, motivo): cantidad} que descuenta una línea del pedido."""
    consumos = defaultdict(Decimal)
    p = item.presentacion
    if p.tipo in ("original", "decant"):
        p.save(update_fields=["inventario"])
    cantidad = (
        Decimal(item.cantidad)
        if p.tipo == "original"
        else p.cantidad_inventario * item.cantidad
    )
    if p.inventario_id and cantidad > 0:
        consumos[(p.inventario_id, "venta")] += cantidad
    if con_insumos:
        for r in PresentacionInsumo.objects.filter(presentacion=p):
            consumos[(r.inventario_id, "insumo_pedido")] += r.cantidad * item.cantidad
    return consumos


def descontar_pedido(pedido):
    """Descuenta del inventario cada línea que tenga existencia.

    Las líneas sin existencia suficiente quedan "por surtir" (surtido=False) y
    no se descuentan parcialmente. Devuelve la lista de líneas por surtir.
    Debe llamarse dentro de transaction.atomic. Es idempotente: solo toca
    líneas que todavía no están surtidas.
    """
    pedido = PedidoApartado.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado == "cancelado":
        return []

    por_surtir = []
    items = (
        pedido.items.select_for_update()
        .filter(anulado=False, surtido=False)
        .select_related("presentacion")
        .order_by("pk")
    )
    for item in items:
        consumos = _consumos_item(item, pedido.con_insumos)
        try:
            # Savepoint: si falta un artículo se revierte solo esta línea.
            with transaction.atomic():
                # Orden fijo por artículo para evitar bloqueos cruzados.
                for (inv_id, motivo), cantidad in sorted(consumos.items()):
                    registrar_movimiento(
                        inv_id,
                        -cantidad,
                        motivo,
                        tipo="salida",
                        referencia_tipo="pedido",
                        referencia_id=pedido.pk,
                        nota=f"Pedido {pedido.folio}",
                    )
        except SinExistencia:
            por_surtir.append(item)
            continue
        item.surtido = True
        item.save(update_fields=["surtido"])

    descontado = pedido.items.filter(anulado=False, surtido=True).exists()
    if pedido.inventario_descontado != descontado:
        pedido.inventario_descontado = descontado
        pedido.save(update_fields=["inventario_descontado"])
    return por_surtir


def surtir_pendientes(pedidos=None):
    """Reintenta descontar las líneas por surtir, del pedido más antiguo al más nuevo.

    Devuelve cuántas líneas se surtieron. Cada pedido va en su propia transacción.
    """
    if pedidos is None:
        pedidos = PedidoApartado.objects.filter(
            estado__in=("abierto", "liquidado"),
            items__anulado=False,
            items__surtido=False,
        ).distinct()
    surtidas = 0
    for pedido in pedidos.order_by("fecha_creacion", "pk"):
        with transaction.atomic():
            antes = pedido.items_por_surtir.count()
            despues = len(descontar_pedido(pedido))
            surtidas += antes - despues
    return surtidas


def devolver_pedido(pedido):
    """Revierte lo descontado, tomando como base el historial real."""
    pedido = PedidoApartado.objects.select_for_update().get(pk=pedido.pk)
    if not pedido.inventario_descontado:
        pedido.items.filter(surtido=True).update(surtido=False)
        return

    netos = defaultdict(Decimal)
    movs = MovimientoInventario.objects.filter(
        referencia_tipo="pedido",
        referencia_id=pedido.pk,
    )
    for m in movs:
        netos[m.inventario_id] += m.cantidad

    for inv_id, neto in sorted(netos.items()):
        if neto < 0:
            registrar_movimiento(
                inv_id,
                -neto,
                "devolucion_pedido",
                tipo="entrada",
                referencia_tipo="pedido",
                referencia_id=pedido.pk,
                nota=f"Devolución pedido {pedido.folio}",
            )

    pedido.items.filter(surtido=True).update(surtido=False)
    pedido.inventario_descontado = False
    pedido.save(update_fields=["inventario_descontado"])


def _concepto_financiero(nombre, tipo, descripcion):
    concepto, _ = Concepto.objects.get_or_create(
        nombre=nombre,
        defaults={"tipo": tipo, "descripcion": descripcion},
    )
    if concepto.tipo != tipo:
        raise ValueError(f'El concepto "{nombre}" debe ser de tipo {tipo}.')
    return concepto


def revertir_movimiento_pago(pago, estado="confirmado", descripcion=None):
    """Registra una contrapartida sin modificar el movimiento financiero original."""
    if pago.movimiento_reembolso_id:
        return pago.movimiento_reembolso
    movimiento_original = pago.movimiento_contable
    if movimiento_original is None:
        movimiento_original = pago.registrar_movimiento_contable()
    if movimiento_original.concepto.tipo != "ingreso":
        raise ValueError("El movimiento asociado al pago no es un ingreso.")

    concepto = _concepto_financiero(
        "Reembolso de pago de apartado",
        "egreso",
        "Reembolsos y anulaciones de pagos de pedidos.",
    )
    movimiento = Movimiento.objects.create(
        fecha=timezone.localdate(),
        concepto=concepto,
        monto=pago.monto,
        cantidad=1,
        descripcion=descripcion
        or f"Reembolso pago #{pago.pk} — Pedido {pago.pedido.folio}",
        estado=estado,
        movimiento_original=movimiento_original,
    )
    movimiento_original.corregido = True
    movimiento_original.save(update_fields=["corregido"])
    pago.movimiento_reembolso = movimiento
    pago.anulado = True
    pago.save(update_fields=["movimiento_reembolso", "anulado"])
    return movimiento


def corregir_pago_contable(pago):
    """Compensa el ingreso anterior antes de registrar los datos corregidos."""
    movimiento_original = pago.movimiento_contable
    if movimiento_original is None:
        movimiento_original = pago.registrar_movimiento_contable()
    if movimiento_original.concepto.tipo != "ingreso":
        raise ValueError("El movimiento asociado al pago no es un ingreso.")
    if movimiento_original.corregido:
        raise ValueError("El ingreso asociado al pago ya fue corregido.")

    concepto = _concepto_financiero(
        "Reverso de ingreso",
        "egreso",
        "Contrapartidas de correcciones contables.",
    )
    Movimiento.objects.create(
        fecha=timezone.localdate(),
        concepto=concepto,
        monto=movimiento_original.monto,
        cantidad=movimiento_original.cantidad,
        descripcion=f"Corrección de pago #{pago.pk} — Pedido {pago.pedido.folio}",
        estado="confirmado",
        movimiento_original=movimiento_original,
    )
    movimiento_original.corregido = True
    movimiento_original.save(update_fields=["corregido"])
    return movimiento_original

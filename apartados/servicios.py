from collections import defaultdict
from decimal import Decimal

from contabilidad.models import MovimientoInventario, PresentacionInsumo
from contabilidad.servicios_inventario import registrar_movimiento, SinExistencia  # noqa: F401
from .models import PedidoApartado


def descontar_pedido(pedido):
    """Descuenta del inventario las presentaciones ligadas y, si aplica, los insumos.
    Debe llamarse dentro de transaction.atomic. Es idempotente."""
    pedido = PedidoApartado.objects.select_for_update().get(pk=pedido.pk)
    if pedido.inventario_descontado:
        return

    consumos = defaultdict(Decimal)
    for item in pedido.items.select_related("presentacion"):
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
        if pedido.con_insumos:
            for r in PresentacionInsumo.objects.filter(presentacion=p):
                consumos[(r.inventario_id, "insumo_pedido")] += (
                    r.cantidad * item.cantidad
                )

    # Orden fijo por artículo para evitar bloqueos cruzados entre pedidos simultáneos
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

    pedido.inventario_descontado = True
    pedido.save(update_fields=["inventario_descontado"])


def devolver_pedido(pedido):
    """Revierte lo descontado, tomando como base el historial real."""
    pedido = PedidoApartado.objects.select_for_update().get(pk=pedido.pk)
    if not pedido.inventario_descontado:
        return

    netos = defaultdict(Decimal)
    movs = MovimientoInventario.objects.filter(
        referencia_tipo="pedido",
        referencia_id=pedido.pk,
    ).exclude(motivo="devolucion_pedido")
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

    pedido.inventario_descontado = False
    pedido.save(update_fields=["inventario_descontado"])

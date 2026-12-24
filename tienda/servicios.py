"""Reglas de negocio de la tienda en línea.

Inventario: se reutiliza contabilidad.servicios_inventario con
referencia_tipo="pedido_online" (reservar → consumir_reservas / liberar / devolver).
Contabilidad: cada pago, comisión, reembolso y guía genera su Movimiento.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from contabilidad import promociones
from contabilidad.models import Concepto, Movimiento, ReservaInventario
from contabilidad.servicios_inventario import (
    SinExistencia,
    consumir_reservas,
    devolver,
    liberar,
    reservar,
)

from . import notificaciones, pagos
from .models import (
    REFERENCIA_INVENTARIO,
    ConfiguracionTienda,
    Envio,
    PagoOnline,
    PedidoOnline,
    PedidoOnlineItem,
)

logger = logging.getLogger(__name__)

CAMPOS_CONTACTO = (
    "nombre",
    "email",
    "telefono",
    "calle",
    "numero",
    "colonia",
    "codigo_postal",
    "ciudad",
    "estado_mx",
    "referencias",
)

# Transiciones que el staff puede hacer a mano desde el panel.
TRANSICIONES_MANUALES = {
    "pagado": {"preparando", "enviado", "entregado"},
    "preparando": {"enviado", "entregado"},
    "enviado": {"entregado"},
}


class TransicionInvalida(ValueError):
    pass


# ---------------------------------------------------------------- Contabilidad
def _concepto(nombre, tipo, descripcion):
    concepto, _ = Concepto.objects.get_or_create(
        nombre=nombre, defaults={"tipo": tipo, "descripcion": descripcion}
    )
    if concepto.tipo != tipo:
        raise ValueError(f'El concepto "{nombre}" debe ser de tipo {tipo}.')
    return concepto


def _movimiento(nombre, tipo, descripcion_concepto, monto, descripcion, original=None):
    return Movimiento.objects.create(
        fecha=timezone.localdate(),
        concepto=_concepto(nombre, tipo, descripcion_concepto),
        monto=monto,
        cantidad=1,
        descripcion=descripcion[:255],
        estado="confirmado",
        movimiento_original=original,
    )


def _contabilizar_pago(pago):
    pedido = pago.pedido
    if pago.movimiento_contable_id is None:
        pago.movimiento_contable = _movimiento(
            "Venta en línea",
            "ingreso",
            "Pagos de pedidos de la tienda en línea (Mercado Pago).",
            pago.monto,
            f"Pedido {pedido.folio} — {pedido.nombre} — MP {pago.mp_payment_id}",
        )
    if pago.comision > 0 and pago.movimiento_comision_id is None:
        pago.movimiento_comision = _movimiento(
            "Comisión Mercado Pago",
            "egreso",
            "Comisiones cobradas por Mercado Pago.",
            pago.comision,
            f"Comisión pedido {pedido.folio} — MP {pago.mp_payment_id}",
        )
    pago.save(update_fields=["movimiento_contable", "movimiento_comision", "actualizado_en"])


def _contabilizar_reembolso(pago):
    if pago.movimiento_reembolso_id:
        return
    original = pago.movimiento_contable
    pago.movimiento_reembolso = _movimiento(
        "Reembolso venta en línea",
        "egreso",
        "Reembolsos de pedidos de la tienda en línea.",
        pago.monto,
        f"Reembolso pedido {pago.pedido.folio} — MP {pago.mp_payment_id}",
        original=original,
    )
    if original is not None and not original.corregido:
        original.corregido = True
        original.save(update_fields=["corregido"])
    pago.reembolsado = True
    pago.save(update_fields=["movimiento_reembolso", "reembolsado", "actualizado_en"])


# ---------------------------------------------------------------- Checkout
@transaction.atomic
def crear_pedido(lineas, datos, opcion, usuario=None, aromas=None):
    """Crea el pedido y aparta el inventario. Lanza SinExistencia si algo se agotó.

    lineas: [LineaCarrito]; datos: cleaned_data del checkout; opcion: OpcionEnvio;
    aromas: {promocion_id: [perfume_id]} que eligió el cliente para sus regalos.
    """
    if not lineas:
        raise ValueError("El carrito está vacío.")
    conf = ConfiguracionTienda.get_config()
    promos = promociones.calcular((l.presentacion, l.cantidad, l.precio) for l in lineas)
    costo_envio = Decimal(opcion.costo)

    pedido = PedidoOnline.objects.create(
        usuario=usuario if usuario and usuario.is_authenticated else None,
        **{campo: datos.get(campo, "") for campo in CAMPOS_CONTACTO},
        metodo_envio=opcion.metodo,
        paqueteria=opcion.paqueteria,
        servicio_envio=opcion.servicio,
        costo_envio=costo_envio,
        costo_envio_cotizado=Decimal(opcion.costo_cotizado),
        subtotal=promos.subtotal,
        descuento=promos.descuento,
        descuento_nombre=promos.descuento_nombre,
        total=promos.neto + costo_envio,
        expira_en=timezone.now() + timedelta(minutes=conf.minutos_reserva),
    )
    PedidoOnlineItem.objects.bulk_create(
        [
            PedidoOnlineItem(
                pedido=pedido,
                presentacion=l.presentacion,
                descripcion=l.descripcion[:255],
                cantidad=l.cantidad,
                precio_unitario=l.precio,
            )
            for l in lineas
        ]
    )
    reservar(
        REFERENCIA_INVENTARIO,
        pedido.pk,
        pedido.lineas_inventario(),
        minutos=conf.minutos_reserva,
    )
    for regalo in promociones.crear_regalos(promos.regalos, aromas, pedido_online=pedido):
        promociones.apartar(regalo, conf.minutos_reserva)
    return pedido


def asignar_preferencia(pedido):
    preference_id, url = pagos.crear_preferencia(pedido)
    pedido.mp_preference_id = preference_id
    pedido.mp_init_point = url or ""
    pedido.save(update_fields=["mp_preference_id", "mp_init_point"])
    return url


# ---------------------------------------------------------------- Pagos
def _asegurar_descuento(pedido):
    """Descuenta el inventario del pedido una sola vez.

    Si la reserva ya se liberó (p. ej. pago OXXO que llegó tarde) se vuelve a
    reservar, revalidando existencia. Lanza SinExistencia si ya no alcanza.
    """
    if pedido.inventario_descontado:
        return
    activas = ReservaInventario.objects.filter(
        referencia_tipo=REFERENCIA_INVENTARIO, referencia_id=pedido.pk, estado="activa"
    ).exists()
    if not activas:
        reservar(REFERENCIA_INVENTARIO, pedido.pk, pedido.lineas_inventario(), minutos=10)
    consumir_reservas(REFERENCIA_INVENTARIO, pedido.pk)
    pedido.inventario_descontado = True
    pedido.save(update_fields=["inventario_descontado"])
    promociones.surtir_regalos(pedido)


def procesar_notificacion_pago(payment_id):
    """Punto de entrada del webhook. Consulta el pago a MP (no confía en el body)."""
    pago_mp = pagos.obtener_pago(payment_id)
    return aplicar_pago_mp(pago_mp)


def aplicar_pago_mp(pago_mp):
    """Aplica un pago de Mercado Pago ya consultado a la API. Idempotente."""
    referencia = pago_mp.get("external_reference")
    try:
        pedido_id = PedidoOnline.objects.only("pk").get(token_publico=referencia).pk
    except (PedidoOnline.DoesNotExist, ValueError, TypeError):
        logger.warning("Pago MP %s con referencia desconocida: %s", pago_mp.get("id"), referencia)
        return None

    eventos = []
    with transaction.atomic():
        pedido = PedidoOnline.objects.select_for_update().get(pk=pedido_id)
        pago, _ = PagoOnline.objects.select_for_update().get_or_create(
            mp_payment_id=str(pago_mp["id"]),
            defaults={
                "pedido": pedido,
                "estado_mp": pago_mp.get("status", ""),
                "monto": Decimal(str(pago_mp.get("transaction_amount") or 0)),
            },
        )
        pago.estado_mp = pago_mp.get("status", "")
        pago.estado_detalle = pago_mp.get("status_detail", "") or ""
        pago.metodo = pago_mp.get("payment_method_id", "") or ""
        pago.tipo_metodo = pago_mp.get("payment_type_id", "") or ""
        pago.monto = Decimal(str(pago_mp.get("transaction_amount") or 0))
        pago.comision = pagos.comision_de(pago_mp)
        pago.raw = pago_mp
        pago.save()

        # El ingreso contable marca que el pago ya se aplicó (webhooks repetidos no duplican).
        if pago.estado_mp == "approved" and pago.movimiento_contable_id is None:
            eventos += _pago_aprobado(pedido, pago, pago_mp)
        elif pago.estado_mp in ("refunded", "charged_back") and not pago.reembolsado:
            _contabilizar_reembolso(pago)
            if pedido.inventario_descontado and pedido.estado not in ("enviado", "entregado"):
                devolver(REFERENCIA_INVENTARIO, pedido.pk, nota=f"Reembolso {pedido.folio}")
                promociones.devolver_regalos(pedido)
                pedido.inventario_descontado = False
            pedido.estado = "reembolsado"
            pedido.requiere_reembolso = False
            pedido.save(update_fields=["estado", "requiere_reembolso", "inventario_descontado"])
        # rejected/cancelled: no se hace nada; el cliente puede reintentar con otro
        # medio mientras la reserva siga vigente y expirar_vencidos() la libera después.

    for evento in eventos:
        transaction.on_commit(evento)
    return pedido


def _pago_aprobado(pedido, pago, pago_mp):
    eventos = []
    moneda = pago_mp.get("currency_id", "MXN")
    _contabilizar_pago(pago)

    if moneda != "MXN" or pago.monto + Decimal("0.01") < pedido.total:
        pedido.requiere_reembolso = True
        pedido.nota_staff += (
            f"\nPago MP {pago.mp_payment_id} por {pago.monto} {moneda} "
            f"no cubre el total {pedido.total} MXN."
        )
        pedido.save(update_fields=["requiere_reembolso", "nota_staff"])
        eventos.append(lambda: notificaciones.aviso_staff(pedido, "Pago con monto incorrecto"))
        return eventos

    if pedido.esta_pagado or pedido.estado == "reembolsado":
        # Pago duplicado sobre un pedido ya cubierto.
        pedido.requiere_reembolso = True
        pedido.nota_staff += f"\nPago duplicado MP {pago.mp_payment_id}; reembolsar."
        pedido.save(update_fields=["requiere_reembolso", "nota_staff"])
        eventos.append(lambda: notificaciones.aviso_staff(pedido, "Pago duplicado"))
        return eventos

    try:
        with transaction.atomic():
            _asegurar_descuento(pedido)
    except SinExistencia as error:
        pedido.estado = "sin_stock"
        pedido.requiere_reembolso = True
        pedido.nota_staff += f"\n{error}"
        pedido.pagado_en = timezone.now()
        pedido.save(update_fields=["estado", "requiere_reembolso", "nota_staff", "pagado_en"])
        eventos.append(lambda: notificaciones.aviso_staff(pedido, "Pago recibido SIN existencia"))
        return eventos

    pedido.estado = "pagado"
    pedido.pagado_en = timezone.now()
    pedido.save(update_fields=["estado", "pagado_en"])
    eventos.append(lambda: notificaciones.pago_confirmado(pedido))
    eventos.append(lambda: notificaciones.aviso_staff(pedido, "Nueva venta en línea"))
    return eventos


@transaction.atomic
def reembolsar_pedido(pedido):
    """Reembolsa en Mercado Pago todos los pagos aprobados y regresa el inventario."""
    pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado in ("enviado", "entregado"):
        raise TransicionInvalida("El pedido ya salió; gestiona la devolución del producto primero.")
    aprobados = list(
        pedido.pagos.select_for_update().filter(estado_mp="approved", reembolsado=False)
    )
    if not aprobados and pedido.estado == "pendiente_pago":
        raise TransicionInvalida("El pedido no tiene pagos; cancélalo en su lugar.")
    for pago in aprobados:
        pagos.reembolsar(pago.mp_payment_id)
        pago.estado_mp = "refunded"
        pago.save(update_fields=["estado_mp", "actualizado_en"])
        _contabilizar_reembolso(pago)
    if pedido.inventario_descontado:
        devolver(REFERENCIA_INVENTARIO, pedido.pk, nota=f"Reembolso {pedido.folio}")
        pedido.inventario_descontado = False
    liberar(REFERENCIA_INVENTARIO, pedido.pk)
    promociones.devolver_regalos(pedido)
    pedido.estado = "reembolsado"
    pedido.requiere_reembolso = False
    pedido.save(update_fields=["estado", "requiere_reembolso", "inventario_descontado"])
    return pedido


# ---------------------------------------------------------------- Estados
@transaction.atomic
def cancelar_sin_pago(pedido, estado="cancelado"):
    pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado != "pendiente_pago":
        raise TransicionInvalida("Solo se cancelan así pedidos pendientes de pago.")
    if pedido.pagos.filter(estado_mp="approved").exists():
        raise TransicionInvalida("El pedido tiene un pago aprobado; usa reembolsar.")
    liberar(REFERENCIA_INVENTARIO, pedido.pk)
    promociones.devolver_regalos(pedido)
    pedido.estado = estado
    pedido.save(update_fields=["estado"])
    return pedido


def expirar_vencidos(ahora=None):
    """Libera reservas de pedidos sin pago vencidos.

    Si hay un pago pendiente (OXXO/SPEI) se libera la reserva pero el pedido
    sigue pendiente: al aprobarse se revalida la existencia.
    """
    ahora = ahora or timezone.now()
    expirados = 0
    vencidos = PedidoOnline.objects.filter(estado="pendiente_pago", expira_en__lt=ahora)
    for pedido in vencidos:
        with transaction.atomic():
            pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
            if pedido.estado != "pendiente_pago":
                continue
            liberar(REFERENCIA_INVENTARIO, pedido.pk)
            promociones.devolver_regalos(pedido)
            pendiente = pedido.pagos.filter(estado_mp__in=("pending", "in_process", "authorized")).exists()
            if pendiente:
                continue
            pedido.estado = "expirado"
            pedido.save(update_fields=["estado"])
            expirados += 1
    return expirados


@transaction.atomic
def cambiar_estado(pedido, nuevo):
    pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
    if nuevo not in TRANSICIONES_MANUALES.get(pedido.estado, set()):
        raise TransicionInvalida(
            f"No se puede pasar de {pedido.get_estado_display()} a {dict(PedidoOnline.ESTADO_CHOICES).get(nuevo, nuevo)}."
        )
    pedido.estado = nuevo
    campos = ["estado"]
    if nuevo == "enviado":
        pedido.enviado_en = timezone.now()
        campos.append("enviado_en")
    if nuevo == "entregado":
        pedido.entregado_en = timezone.now()
        campos.append("entregado_en")
    pedido.save(update_fields=campos)
    if nuevo == "enviado":
        transaction.on_commit(lambda: notificaciones.pedido_enviado(pedido))
    elif nuevo == "entregado":
        transaction.on_commit(lambda: notificaciones.pedido_entregado(pedido))
    return pedido


@transaction.atomic
def reintentar_stock(pedido):
    """Para pedidos 'sin_stock' cuando ya llegó mercancía."""
    pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado != "sin_stock":
        raise TransicionInvalida("El pedido no está marcado sin existencia.")
    _asegurar_descuento(pedido)
    pedido.estado = "pagado"
    pedido.requiere_reembolso = False
    pedido.save(update_fields=["estado", "requiere_reembolso"])
    return pedido


@transaction.atomic
def registrar_envio(pedido, guia, paqueteria="", servicio="", url_rastreo="", url_etiqueta="", costo=Decimal("0"), raw=None):
    """Guarda la guía (comprada por API o capturada a mano), contabiliza su costo y marca enviado."""
    pedido = PedidoOnline.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in ("pagado", "preparando"):
        raise TransicionInvalida("Solo se envían pedidos pagados o en preparación.")
    envio, _ = Envio.objects.get_or_create(pedido=pedido)
    envio.paqueteria = paqueteria or pedido.paqueteria
    envio.servicio = servicio or pedido.servicio_envio
    envio.guia = guia
    envio.url_rastreo = url_rastreo
    envio.url_etiqueta = url_etiqueta
    envio.costo_real = costo or Decimal("0")
    envio.raw = raw or {}
    if envio.costo_real > 0 and envio.movimiento_contable_id is None:
        envio.movimiento_contable = _movimiento(
            "Envío paquetería",
            "egreso",
            "Guías de paquetería de pedidos en línea.",
            envio.costo_real,
            f"Guía {guia} — pedido {pedido.folio}",
        )
    envio.save()
    return cambiar_estado(pedido, "enviado")

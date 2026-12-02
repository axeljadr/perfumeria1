from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.contrib import messages
from django.db import transaction
from decimal import Decimal
from catalogo.models import Presentacion
from .models import PedidoApartado, PedidoApartadoItem, PagoApartado
from .forms import PedidoApartadoForm, PedidoApartadoItemFormSet, PagoApartadoForm
from django.contrib.auth.decorators import login_required
from django.utils import timezone
import uuid
from .servicios import (
    corregir_pago_contable,
    descontar_pedido,
    devolver_pedido,
    revertir_movimiento_pago,
)
from contabilidad.servicios_inventario import (
    ArticuloInventarioAmbiguo,
    SinExistencia,
)
from django_ratelimit.decorators import ratelimit


def obtener_ip_cliente(group, request):
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()

    return request.META.get('REMOTE_ADDR', '')


@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def lista_pedidos(request):
    estado = request.GET.get('estado')
    pedidos = (
        PedidoApartado.objects
        .prefetch_related('items', 'items__presentacion', 'items__presentacion__perfume', 'pagos')
    )
    if estado:
        pedidos = pedidos.filter(estado=estado)
    return render(request, 'apartados/lista.html', {
        'pedidos': pedidos,
        'estado_actual': estado,
    })


@staff_member_required
@transaction.atomic
def crear_pedido(request):
    if request.method == "POST":
        form = PedidoApartadoForm(request.POST)
        formset = PedidoApartadoItemFormSet(request.POST, prefix="items")
        if form.is_valid() and formset.is_valid():
            try:
                # El savepoint revierte el pedido completo si falta existencia
                with transaction.atomic():
                    pedido = form.save()
                    formset.instance = pedido
                    items = formset.save(commit=False)
                    for item in items:
                        item.pedido = pedido
                        if not item.precio_unitario:
                            item.precio_unitario = item.presentacion.precio
                        item.save()
                    for deleted in formset.deleted_objects:
                        deleted.delete()
                    descontar_pedido(pedido)
            except (SinExistencia, ArticuloInventarioAmbiguo) as e:
                form.add_error(None, str(e))
            else:
                if not pedido.codigo_qr:
                    pedido.generar_codigo_qr()
                    pedido.save(update_fields=["codigo_qr"])
                messages.success(
                    request, f"Pedido {pedido.folio} creado correctamente."
                )
                return redirect("apartados:detalle", pk=pedido.pk)
    else:
        form = PedidoApartadoForm()
        formset = PedidoApartadoItemFormSet(
            prefix="items", queryset=PedidoApartadoItem.objects.none()
        )

    presentaciones = Presentacion.objects.filter(activo=True).select_related("perfume")
    return render(
        request,
        "apartados/crear.html",
        {
            "form": form,
            "formset": formset,
            "presentaciones": presentaciones,
        },
    )


@staff_member_required
@transaction.atomic
def editar_pedido(request, pk):
    pedido = get_object_or_404(
        PedidoApartado.objects.select_for_update(), pk=pk
    )
    if pedido.estado in ("entregado", "cancelado"):
        messages.error(request, "No se pueden editar pedidos entregados o cancelados.")
        return redirect("apartados:detalle", pk=pedido.pk)

    con_insumos_original = pedido.con_insumos
    form = PedidoApartadoForm(request.POST or None, instance=pedido)
    formset = PedidoApartadoItemFormSet(
        request.POST or None,
        instance=pedido,
        prefix="items",
        queryset=pedido.items.filter(anulado=False),
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        nuevo_total = sum(
            (
                data["precio_unitario"] * data["cantidad"]
                for data in formset.cleaned_data
                if data and not data.get("DELETE") and data.get("presentacion")
            ),
            Decimal("0"),
        )
        if nuevo_total < pedido.total_pagado:
            form.add_error(
                None,
                "El nuevo total no puede ser menor a los pagos registrados. "
                "Cancela el pedido y registra el reembolso correspondiente.",
            )
        else:
            try:
                with transaction.atomic():
                    actualizo_items = (
                        formset.has_changed()
                        or form.cleaned_data["con_insumos"] != con_insumos_original
                    )
                    if actualizo_items:
                        devolver_pedido(pedido)
                        pedido.inventario_descontado = False

                    pedido = form.save()
                    if actualizo_items:
                        items = formset.save(commit=False)
                        for item in items:
                            item.pedido = pedido
                            item.save()
                        for eliminado in formset.deleted_objects:
                            eliminado.anulado = True
                            eliminado.save(update_fields=["anulado"])
                        descontar_pedido(pedido)
                    pedido.actualizar_estado_pago()
            except (SinExistencia, ArticuloInventarioAmbiguo) as error:
                form.add_error(None, str(error))
            else:
                messages.success(request, f"Pedido {pedido.folio} actualizado.")
                return redirect("apartados:detalle", pk=pedido.pk)

    presentaciones = Presentacion.objects.filter(activo=True).select_related("perfume")
    return render(
        request,
        "apartados/crear.html",
        {
            "form": form,
            "formset": formset,
            "presentaciones": presentaciones,
            "pedido": pedido,
            "edicion": True,
        },
    )


def detalle_pedido(request, pk):
    pedido = get_object_or_404(
        PedidoApartado.objects.prefetch_related(
            'items', 'items__presentacion', 'items__presentacion__perfume', 'pagos'
        ),
        pk=pk
    )
    return render(request, 'apartados/detalle.html', {
        'pedido': pedido,
    })


@staff_member_required
@transaction.atomic
def registrar_pago(request, pk):
    pedido = get_object_or_404(
        PedidoApartado.objects.select_for_update(), pk=pk
    )
    if pedido.estado in ['entregado', 'cancelado']:
        messages.error(request, 'No se pueden registrar pagos en pedidos entregados o cancelados.')
        return redirect('apartados:detalle', pk=pk)

    if request.method == 'POST':
        form = PagoApartadoForm(request.POST, request.FILES)
        if form.is_valid():
            if form.cleaned_data["monto"] > pedido.saldo:
                form.add_error("monto", "El pago no puede exceder el saldo pendiente.")
            else:
                pago = form.save(commit=False)
                pago.pedido = pedido
                pago.save()
                pago.registrar_movimiento_contable()
                pedido.actualizar_estado_pago()
                if pedido.saldo <= 0:
                    pedido.estado = 'liquidado'
                    pedido.save()
                    messages.success(request, 'Pago registrado. El pedido está liquidado.')
                else:
                    messages.success(request, 'Pago registrado.')
                return redirect('apartados:detalle', pk=pk)
    else:
        form = PagoApartadoForm()

    return render(request, 'apartados/registrar_pago.html', {
        'form': form,
        'pedido': pedido,
    })


@staff_member_required
def cambiar_estado(request, pk):
    pedido = get_object_or_404(PedidoApartado, pk=pk)

    if request.method != 'POST':
        return redirect('apartados:detalle', pk=pedido.pk)

    nuevo_estado = request.POST.get('estado')
    regenerar_qr = request.POST.get('regenerar_qr') == '1'

    # Permite regenerar el QR sin modificar el estado del pedido.
    if regenerar_qr:
        pedido.generar_codigo_qr()
        pedido.save(update_fields=['codigo_qr'])

        messages.success(
            request,
            f'Código QR del pedido {pedido.folio} generado correctamente.'
        )
        return redirect('apartados:detalle', pk=pedido.pk)

    estados_validos = dict(PedidoApartado.ESTADO_CHOICES)

    if nuevo_estado not in estados_validos:
        messages.error(request, "El estado seleccionado no es válido.")
        return redirect("apartados:detalle", pk=pedido.pk)

    if nuevo_estado == "cancelado":
        return redirect("apartados:cancelar_pedido", pk=pedido.pk)

    if pedido.estado == "cancelado" and nuevo_estado != "cancelado":
        messages.error(
            request, "Un pedido cancelado no se puede reabrir. Crea uno nuevo."
        )
        return redirect("apartados:detalle", pk=pedido.pk)
    if pedido.estado == "entregado" and nuevo_estado != "entregado":
        messages.error(request, "Un pedido entregado no se puede reabrir.")
        return redirect("apartados:detalle", pk=pedido.pk)
    if nuevo_estado in ("liquidado", "entregado") and pedido.total_pagado < pedido.total:
        messages.error(request, "El pedido debe estar completamente pagado.")
        return redirect("apartados:detalle", pk=pedido.pk)

    with transaction.atomic():
        pedido.estado = nuevo_estado
        if nuevo_estado == "entregado" and not pedido.codigo_qr:
            pedido.generar_codigo_qr()
            pedido.save(update_fields=["estado", "codigo_qr"])
        else:
            pedido.save(update_fields=["estado"])

    messages.success(
        request, f"Pedido {pedido.folio} actualizado a: {pedido.get_estado_display()}."
    )
    return redirect("apartados:detalle", pk=pedido.pk)


@staff_member_required
@transaction.atomic
def editar_pago(request, pk):
    pago = get_object_or_404(
        PagoApartado.objects.select_for_update().select_related("pedido"),
        pk=pk,
    )
    pedido = pago.pedido
    if pago.anulado or pedido.estado == "cancelado":
        messages.error(request, "No se pueden editar pagos anulados o de pedidos cancelados.")
        return redirect("apartados:detalle", pk=pedido.pk)

    monto_original = pago.monto
    if request.method == "POST":
        form = PagoApartadoForm(request.POST, request.FILES, instance=pago)
        if form.is_valid():
            otros_pagos = pedido.total_pagado - monto_original
            if otros_pagos + form.cleaned_data["monto"] > pedido.total:
                form.add_error(
                    "monto",
                    "El total de pagos no puede superar el total del pedido.",
                )
            else:
                try:
                    with transaction.atomic():
                        if form.has_changed():
                            movimiento_original = corregir_pago_contable(pago)
                            pago = form.save(commit=False)
                            pago.movimiento_contable = None
                            pago.save()
                            movimiento_nuevo = pago.registrar_movimiento_contable()
                            movimiento_nuevo.movimiento_original = movimiento_original
                            movimiento_nuevo.save(update_fields=["movimiento_original"])
                        pedido.actualizar_estado_pago()
                except ValueError as error:
                    form.add_error(None, str(error))
                else:
                    messages.success(
                        request,
                        "Pago actualizado; la corrección quedó registrada en movimientos.",
                    )
                    return redirect("apartados:detalle", pk=pedido.pk)
    else:
        form = PagoApartadoForm(instance=pago)

    return render(
        request,
        "apartados/registrar_pago.html",
        {"form": form, "pedido": pedido, "edicion": True},
    )


@staff_member_required
def eliminar_pago(request, pk):
    if request.method != "POST":
        return redirect("apartados:lista_pedidos")
    with transaction.atomic():
        pago = get_object_or_404(
            PagoApartado.objects.select_for_update().select_related("pedido"),
            pk=pk,
        )
        if pago.anulado:
            messages.warning(request, "Este pago ya fue anulado.")
            return redirect("apartados:detalle", pk=pago.pedido_id)
        refund_realizado = request.POST.get("reembolso_realizado") == "1"
        try:
            revertir_movimiento_pago(
                pago,
                estado="confirmado" if refund_realizado else "pendiente",
                descripcion=(
                    f"Reembolso pago #{pago.pk} — Pedido {pago.pedido.folio}"
                    if refund_realizado
                    else f"Reembolso pendiente pago #{pago.pk} — Pedido {pago.pedido.folio}"
                ),
            )
        except ValueError as error:
            messages.error(request, str(error))
            return redirect("apartados:detalle", pk=pago.pedido_id)
        pago.pedido.actualizar_estado_pago()
    messages.success(
        request,
        "Pago anulado; se registró el reembolso."
        if refund_realizado
        else "Pago anulado; el reembolso quedó pendiente en movimientos contables.",
    )
    return redirect("apartados:detalle", pk=pago.pedido_id)


@staff_member_required
@transaction.atomic
def cancelar_pedido(request, pk):
    pedido = get_object_or_404(
        PedidoApartado.objects.select_for_update(), pk=pk
    )
    if request.method != "POST":
        return redirect("apartados:detalle", pk=pedido.pk)
    if pedido.estado == "cancelado":
        messages.info(request, "El pedido ya estaba cancelado.")
        return redirect("apartados:detalle", pk=pedido.pk)
    if pedido.estado == "entregado":
        messages.error(
            request,
            "No se puede cancelar un pedido entregado porque el inventario ya salió.",
        )
        return redirect("apartados:detalle", pk=pedido.pk)

    reembolso_realizado = request.POST.get("reembolso_realizado") == "1"
    try:
        with transaction.atomic():
            devolver_pedido(pedido)
            pagos = pedido.pagos.select_for_update().filter(anulado=False)
            for pago in pagos:
                revertir_movimiento_pago(
                    pago,
                    estado="confirmado" if reembolso_realizado else "pendiente",
                    descripcion=(
                        f"Reembolso por cancelación — Pago #{pago.pk}, "
                        f"Pedido {pedido.folio}"
                        if reembolso_realizado
                        else f"Reembolso pendiente — Pago #{pago.pk}, "
                        f"Pedido {pedido.folio}"
                    ),
                )
            pedido.estado = "cancelado"
            pedido.save(update_fields=["estado"])
    except (SinExistencia, ValueError) as error:
        messages.error(request, str(error))
        return redirect("apartados:detalle", pk=pedido.pk)

    messages.success(
        request,
        "Pedido cancelado; los reembolsos quedaron registrados."
        if reembolso_realizado
        else "Pedido cancelado; los reembolsos quedaron pendientes de realizar.",
    )
    return redirect("apartados:detalle", pk=pedido.pk)


@staff_member_required
@transaction.atomic
def confirmar_reembolso(request, pk):
    pago = get_object_or_404(PagoApartado.objects.select_for_update(), pk=pk)
    if request.method != "POST":
        return redirect("apartados:detalle", pk=pago.pedido_id)
    movimiento = pago.movimiento_reembolso
    if movimiento is None or movimiento.estado != "pendiente":
        messages.error(request, "No hay un reembolso pendiente para confirmar.")
    else:
        movimiento.estado = "confirmado"
        movimiento.fecha = timezone.localdate()
        movimiento.save(update_fields=["estado", "fecha", "updated_at"])
        messages.success(request, "Reembolso confirmado en movimientos contables.")
    return redirect("apartados:detalle", pk=pago.pedido_id)


@staff_member_required
def buscar_presentaciones(request):
    termino = request.GET.get('q', '').strip()

    presentaciones = (
        Presentacion.objects
        .filter(activo=True)
        .select_related('perfume')
    )

    if termino:
        presentaciones = presentaciones.filter(
            perfume__nombre__icontains=termino
        ) | presentaciones.filter(
            perfume__marca__icontains=termino
        )

    presentaciones = presentaciones.order_by(
        'perfume__marca',
        'perfume__nombre',
        'volumen_ml',
    )[:15]

    resultados = []

    for presentacion in presentaciones:
        resultados.append({
            'id': presentacion.id,
            'nombre': (
                f'{presentacion.perfume.marca} — '
                f'{presentacion.perfume.nombre} · '
                f'{presentacion.get_tipo_display()} '
                f'{presentacion.volumen_ml} ml'
            ),
            'precio': str(presentacion.precio),
            'stock': float(presentacion.stock_disponible()),
        })

    return JsonResponse(resultados, safe=False)



@login_required
@transaction.atomic
def liquidar_pedido(request, pk):
    """
    Registra un pago por el saldo restante del pedido
    y lo contabiliza automáticamente.
    Solo acepta POST para evitar liquidaciones accidentales.
    """
    pedido = get_object_or_404(PedidoApartado.objects.select_for_update(), pk=pk)

    if request.method != 'POST':
        return redirect('apartados:detalle', pk=pk)

    saldo = pedido.saldo

    if saldo <= 0:
        messages.warning(request, 'Este pedido ya no tiene saldo pendiente.')
        return redirect('apartados:detalle', pk=pk)

    if pedido.estado in ['entregado', 'cancelado']:
        messages.error(request, 'No se puede liquidar un pedido entregado o cancelado.')
        return redirect('apartados:detalle', pk=pk)

    # Crea el pago por el saldo restante
    metodo = request.POST.get('metodo', 'efectivo')
    pago = PagoApartado.objects.create(
        pedido=pedido,
        fecha=timezone.now().date(),
        monto=saldo,
        metodo=metodo,
        observaciones='Liquidación total del saldo pendiente.'
    )

    # Registra en contabilidad y actualiza estado
    pago.registrar_movimiento_contable()
    pedido.actualizar_estado_pago()

    messages.success(
        request,
        f'Pedido {pedido.folio} liquidado correctamente. '
        f'Se registró un pago de ${saldo} por {pago.get_metodo_display().lower()}.'
    )
    return redirect('apartados:detalle', pk=pk)


@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def pedido_publico(request, token):
    pedido = get_object_or_404(
        PedidoApartado.objects.prefetch_related(
    'items',
    'items__presentacion',
    'items__presentacion__perfume',
    'items__presentacion__perfume__acordes',
    'items__presentacion__perfume__notas',
    'items__presentacion__perfume__familia_olfativa',
    ),
        token_publico=token,
    )

    return render(
        request,
        'apartados/pedido_publico.html',
        {'pedido': pedido},
    )

from datetime import date, timedelta

from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Count, Sum, F, DecimalField
from django.shortcuts import render
from django.utils import timezone

from .models import PedidoApartado, PedidoApartadoItem


def _parse_fecha(valor, default):
    try:
        return date.fromisoformat(valor)
    except (TypeError, ValueError):
        return default


@staff_member_required
def presentaciones_mas_vendidas(request):
    hoy = timezone.localdate()
    fecha_fin = _parse_fecha(request.GET.get("fecha_fin"), hoy)
    fecha_inicio = _parse_fecha(
        request.GET.get("fecha_inicio"), hoy - timedelta(days=30)
    )
    tipo = request.GET.get("tipo", "")
    incluir_abiertos = request.GET.get("incluir_abiertos") == "1"

    items = PedidoApartadoItem.objects.filter(
        pedido__fecha_creacion__date__range=(fecha_inicio, fecha_fin),
    ).exclude(pedido__estado="cancelado")

    # Por defecto solo cuenta pedidos con venta real (liquidado / entregado)
    if not incluir_abiertos:
        items = items.filter(pedido__estado__in=["liquidado", "entregado"])

    if tipo:
        items = items.filter(presentacion__tipo=tipo)

    ranking = (
        items.values(
            "presentacion_id",
            "presentacion__perfume__marca",
            "presentacion__perfume__nombre",
            "presentacion__tipo",
            "presentacion__volumen_ml",
        )
        .annotate(
            veces_en_pedidos=Count("pedido", distinct=True),
            unidades=Sum("cantidad"),
            ingresos=Sum(
                F("cantidad") * F("precio_unitario"),
                output_field=DecimalField(),
            ),
        )
        .order_by("-unidades", "-veces_en_pedidos")
    )

    return render(
        request,
        "apartados/mas_vendidas.html",
        {
            "ranking": ranking,
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "tipo": tipo,
            "incluir_abiertos": incluir_abiertos,
            "tipos": [
                ("decant", "Decant"),
                ("original", "Tamaño Original"),
                ("set", "Set"),
                ("miniatura", "Miniatura"),
                ("otro", "Otro"),
            ],
        },
    )


@staff_member_required
def reporte_semanal(request):
    hoy = timezone.localdate()
    referencia = _parse_fecha(request.GET.get("fecha"), hoy)
    lunes = referencia - timedelta(days=referencia.weekday())
    domingo = lunes + timedelta(days=6)

    pedidos = (
        PedidoApartado.objects.filter(fecha_creacion__date__range=(lunes, domingo))
        .exclude(estado="cancelado")
        .prefetch_related("items__presentacion__perfume", "pagos")
        .order_by("fecha_creacion")
    )

    total_semana = 0
    pagado_semana = 0
    for p in pedidos:
        items = list(p.items.all())  # usa el prefetch, sin queries extra
        p.total_calc = sum(i.precio_unitario * i.cantidad for i in items)
        p.pagado_calc = sum(pg.monto for pg in p.pagos.all())
        p.saldo_calc = p.total_calc - p.pagado_calc
        total_semana += p.total_calc
        pagado_semana += p.pagado_calc

    resumen = (
        PedidoApartadoItem.objects.filter(pedido__in=pedidos)
        .values(
            "presentacion__perfume__marca",
            "presentacion__perfume__nombre",
            "presentacion__tipo",
            "presentacion__volumen_ml",
        )
        .annotate(unidades=Sum("cantidad"), pedidos=Count("pedido", distinct=True))
        .order_by("-unidades")
    )

    return render(
        request,
        "apartados/reporte_semanal.html",
        {
            "pedidos": pedidos,
            "resumen": resumen,
            "lunes": lunes,
            "domingo": domingo,
            "semana_anterior": lunes - timedelta(days=7),
            "semana_siguiente": lunes + timedelta(days=7),
            "total_semana": total_semana,
            "pagado_semana": pagado_semana,
            "saldo_semana": total_semana - pagado_semana,
        },
    )
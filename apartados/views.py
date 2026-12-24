from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.contrib import messages
from django.db import transaction
from django.db.models.functions import Coalesce, Length
from datetime import date, timedelta
from django.db.models import (
    Case,
    Count,
    DecimalField,
    Exists,
    F,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from decimal import Decimal
from catalogo.models import FamiliaOlfativa, Perfume, Presentacion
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
    surtir_pendientes,
)
from contabilidad import promociones
from contabilidad.models import RegaloPedido
from contabilidad.servicios_inventario import (
    ArticuloInventarioAmbiguo,
    SinExistencia,
    unidades_disponibles,
)
from perfumeria.filtros import (
    Busqueda,
    ConjuntoFiltros,
    Interruptor,
    Opciones,
    RangoFechas,
    RangoNumero,
    buscar,
    filtro_marca,
    opciones_modelo,
    opciones_perfume,
    opciones_volumen,
)
from django_ratelimit.decorators import ratelimit


def obtener_ip_cliente(group, request):
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()

    return request.META.get('REMOTE_ADDR', '')

DINERO = DecimalField(max_digits=12, decimal_places=2)


def _suma(qs, expresion):
    """Subconsulta que suma por pedido sin multiplicar filas entre relaciones."""
    return Coalesce(
        Subquery(
            qs.filter(pedido=OuterRef("pk"), anulado=False)
            .order_by()
            .values("pedido")
            .annotate(t=Sum(expresion, output_field=DINERO))
            .values("t"),
            output_field=DINERO,
        ),
        Value(Decimal("0"), output_field=DINERO),
    )


def _pedidos_con_totales():
    """Pedidos con total, pagado, saldo y pendiente de surtir calculados en la base."""
    return (
        PedidoApartado.objects.annotate(
            total_calc=_suma(PedidoApartadoItem.objects.all(), F("precio_unitario") * F("cantidad"))
            - F("descuento"),
            pagado_calc=_suma(PagoApartado.objects.all(), F("monto")),
            regalo_pendiente=Exists(
                RegaloPedido.objects.filter(pedido_apartado=OuterRef("pk"), surtido=False)
            ),
            falta_surtir=Exists(
                PedidoApartadoItem.objects.filter(pedido=OuterRef("pk"), anulado=False, surtido=False)
            ),
        )
        .annotate(
            saldo_calc=Case(
                When(estado="cancelado", then=Value(Decimal("0"), output_field=DINERO)),
                default=F("total_calc") - F("pagado_calc"),
                output_field=DINERO,
            )
        )
    )


@staff_member_required
def lista_pedidos(request):
    con_ventas = Perfume.objects.filter(presentaciones__apartado_items__isnull=False).distinct()
    vigente = ~Q(estado="cancelado")
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=[
                    "folio",
                    "cliente_nombre",
                    "cliente_telefono",
                    "cliente_ref",
                    "notas",
                    "items__presentacion__perfume__nombre",
                    "items__presentacion__perfume__marca",
                ],
                placeholder="Folio, cliente, teléfono o perfume",
            ),
            Opciones("estado", "Estado", PedidoApartado.ESTADO_CHOICES, campo="estado", rapido=True),
            Opciones(
                "pago",
                "Pago",
                [
                    ("sin_pagos", "Sin pagos", vigente & Q(pagado_calc__lte=0)),
                    (
                        "parcial",
                        "Con anticipo",
                        vigente & Q(pagado_calc__gt=0, pagado_calc__lt=F("total_calc")),
                    ),
                    (
                        "pagado",
                        "Pagado completo",
                        vigente & Q(pagado_calc__gt=0, pagado_calc__gte=F("total_calc")),
                    ),
                ],
            ),
            Opciones(
                "surtido",
                "Surtido",
                [
                    ("pendiente", "Con productos por surtir", vigente & ~Q(estado="entregado") & Q(falta_surtir=True)),
                    ("completo", "Todo surtido", Q(falta_surtir=False) | Q(estado="entregado")),
                ],
            ),
            RangoFechas("fecha", "Fecha del pedido", campo="fecha_creacion__date"),
            RangoNumero("total", "Total", campo="total_calc"),
            RangoNumero("saldo", "Saldo", campo="saldo_calc"),
            Opciones("metodo", "Método de pago", PagoApartado.METODO_CHOICES, campo="pagos__metodo"),
            Opciones(
                "tipo",
                "Presentación",
                Presentacion.TIPO_CHOICES,
                campo="items__presentacion__tipo",
            ),
            Opciones(
                "perfume",
                "Perfume",
                opciones_perfume(con_ventas),
                campo="items__presentacion__perfume",
            ),
            Interruptor("insumos", "Con insumos", Q(con_insumos=True)),
        ],
        ordenes=[
            ("recientes", "Más recientes", ["-fecha_creacion", "-pk"]),
            ("antiguos", "Más antiguos", ["fecha_creacion", "pk"]),
            ("-saldo", "Mayor saldo", ["-saldo_calc", "-pk"]),
            ("-total", "Mayor total", ["-total_calc", "-pk"]),
            ("total", "Menor total", ["total_calc", "-pk"]),
            ("cliente", "Cliente A–Z", ["cliente_nombre", "-pk"]),
        ],
    )
    pedidos = filtros.aplicar(_pedidos_con_totales())
    resumen = pedidos.order_by().aggregate(
        cantidad=Count("pk"),
        total=Sum("total_calc", filter=vigente),
        pagado=Sum("pagado_calc", filter=vigente),
        saldo=Sum("saldo_calc"),
    )
    return render(request, 'apartados/lista.html', {
        'pedidos': filtros.paginar(pedidos, 30),
        'filtros': filtros,
        'resumen': resumen,
    })


def _avisar_por_surtir(request, por_surtir):
    if por_surtir:
        nombres = ", ".join(str(item.presentacion) for item in por_surtir)
        messages.warning(
            request,
            f"{len(por_surtir)} producto(s) sin existencia quedaron por surtir: {nombres}. "
            "Aparecerán en la lista de compras.",
        )


@staff_member_required
@transaction.atomic
def crear_pedido(request):
    if request.method == "POST":
        form = PedidoApartadoForm(request.POST)
        formset = PedidoApartadoItemFormSet(request.POST, prefix="items")
        if form.is_valid() and formset.is_valid():
            try:
                # El savepoint revierte el pedido completo si algo falla
                with transaction.atomic():
                    pedido = form.save()
                    formset.instance = pedido
                    items = formset.save(commit=False)
                    for item in items:
                        item.pedido = pedido
                        if not item.precio_unitario:
                            item.precio_unitario = item.presentacion.precio_final
                        item.save()
                    for deleted in formset.deleted_objects:
                        deleted.delete()
                    # Lo que no tenga existencia queda "por surtir"
                    por_surtir = descontar_pedido(pedido)
                    promociones.aplicar_a_apartado(pedido)
            except ArticuloInventarioAmbiguo as e:
                form.add_error(None, str(e))
            else:
                if not pedido.codigo_qr:
                    pedido.generar_codigo_qr()
                    pedido.save(update_fields=["codigo_qr"])
                messages.success(
                    request, f"Pedido {pedido.folio} creado correctamente."
                )
                _avisar_por_surtir(request, por_surtir)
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
        # Sin cambios de productos se respetan el descuento y los regalos ya dados.
        recalcular = formset.has_changed() or "aplicar_promociones" in form.changed_data
        nuevo_total = (
            promociones.calcular_apartado(
                pedido,
                [
                    (data["presentacion"], data["cantidad"], data["precio_unitario"])
                    for data in formset.cleaned_data
                    if data and not data.get("DELETE") and data.get("presentacion")
                ],
            ).neto
            if recalcular
            else pedido.total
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
                    por_surtir = []
                    if actualizo_items:
                        items = formset.save(commit=False)
                        for item in items:
                            item.pedido = pedido
                            # devolver_pedido() reinició las líneas; la copia
                            # en memoria aún puede decir surtido=True.
                            item.surtido = False
                            item.save()
                        for eliminado in formset.deleted_objects:
                            eliminado.anulado = True
                            eliminado.save(update_fields=["anulado"])
                        por_surtir = descontar_pedido(pedido)
                    if recalcular:
                        promociones.aplicar_a_apartado(pedido)
                    pedido.actualizar_estado_pago()
            except ArticuloInventarioAmbiguo as error:
                form.add_error(None, str(error))
            else:
                messages.success(request, f"Pedido {pedido.folio} actualizado.")
                _avisar_por_surtir(request, por_surtir)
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

@staff_member_required
def detalle_pedido(request, pk):
    pedido = get_object_or_404(
        PedidoApartado.objects.prefetch_related(
            'items', 'items__presentacion', 'items__presentacion__perfume', 'pagos'
        ),
        pk=pk
    )
    return render(request, 'apartados/detalle.html', {
        'pedido': pedido,
        'regalos': promociones.con_opciones(
            pedido.regalos.select_related('perfume', 'pedido_apartado')
        ),
    })


@staff_member_required
def surtir_pedido(request, pk):
    """Reintenta descontar las líneas por surtir de un pedido (ya llegó la mercancía)."""
    pedido = get_object_or_404(PedidoApartado, pk=pk)
    if request.method == "POST":
        try:
            surtidas = surtir_pendientes(PedidoApartado.objects.filter(pk=pedido.pk))
        except ArticuloInventarioAmbiguo as error:
            messages.error(request, str(error))
        else:
            pendientes = pedido.items_por_surtir.count()
            if surtidas and not pendientes:
                messages.success(request, "Listo: todos los productos quedaron surtidos.")
            elif surtidas:
                messages.warning(request, f"Se surtieron {surtidas}; faltan {pendientes} por llegar.")
            else:
                messages.error(request, "Todavía no hay existencia suficiente para surtir.")
    return redirect("apartados:detalle", pk=pedido.pk)


@staff_member_required
def por_surtir(request):
    """Lista de compras: lo que falta comprar para surtir pedidos ya apartados."""
    if request.method == "POST":
        try:
            surtidas = surtir_pendientes()
        except ArticuloInventarioAmbiguo as error:
            messages.error(request, str(error))
        else:
            if surtidas:
                messages.success(request, f"Se surtieron {surtidas} producto(s) con la existencia actual.")
            else:
                messages.info(request, "No hubo nada que surtir con la existencia actual.")
        return redirect("apartados:por_surtir")

    pendientes = PedidoApartadoItem.objects.filter(
        anulado=False,
        surtido=False,
        pedido__estado__in=("abierto", "liquidado"),
    )
    perfumes = Perfume.objects.filter(presentaciones__apartado_items__in=pendientes).distinct()
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=[
                    "presentacion__perfume__nombre",
                    "presentacion__perfume__marca",
                    "pedido__folio",
                    "pedido__cliente_nombre",
                    "pedido__cliente_telefono",
                ],
                placeholder="Perfume, marca, cliente o folio",
            ),
            # Se resuelve sobre los grupos ya calculados, no en la consulta
            Opciones(
                "situacion",
                "Situación",
                [("falta", "Falta comprar"), ("alcanza", "Ya alcanza")],
                rapido=True,
            ),
            filtro_marca(perfumes, campo="presentacion__perfume__marca"),
            Opciones(
                "tipo", "Presentación", Presentacion.TIPO_CHOICES, campo="presentacion__tipo"
            ),
            Opciones(
                "estado",
                "Estado del pedido",
                [("abierto", "Abierto"), ("liquidado", "Liquidado (ya pagó)")],
                campo="pedido__estado",
            ),
            RangoFechas("fecha", "Fecha del pedido", campo="pedido__fecha_creacion__date"),
        ],
        ordenes=[
            ("faltante", "Mayor faltante", []),
            ("antiguos", "Espera más larga", []),
            ("clientes", "Más clientes esperando", []),
            ("marca", "Marca A–Z", []),
        ],
    )
    # El faltante se calcula con TODOS los pedidos que esperan ese perfume; el
    # filtro solo decide qué perfumes se muestran.
    coinciden = set(filtros.aplicar(pendientes).values_list("pk", flat=True))

    items = (
        pendientes
        .select_related("pedido", "presentacion__perfume", "presentacion__inventario")
        .order_by("pedido__fecha_creacion", "pk")
    )

    grupos = {}
    for item in items:
        presentacion = item.presentacion
        clave = presentacion.inventario_id or f"p{presentacion.pk}"
        grupo = grupos.setdefault(
            clave,
            {
                "perfume": presentacion.perfume,
                "inventario": presentacion.inventario,
                "es_ml": presentacion.tipo == "decant",
                "requerido": Decimal("0"),
                "lineas": [],
            },
        )
        grupo["requerido"] += presentacion.cantidad_inventario * item.cantidad
        grupo["lineas"].append(item)

    for grupo in grupos.values():
        inventario = grupo["inventario"]
        grupo["disponible"] = max(inventario.disponible(), Decimal("0")) if inventario else Decimal("0")
        grupo["faltante"] = max(grupo["requerido"] - grupo["disponible"], Decimal("0"))
        grupo["clientes"] = len({linea.pedido_id for linea in grupo["lineas"]})

    situacion = filtros["situacion"].valores
    lista = [
        g
        for g in grupos.values()
        if any(linea.pk in coinciden for linea in g["lineas"])
        and (not situacion or ("falta" if g["faltante"] > 0 else "alcanza") in situacion)
    ]
    lista.sort(key=lambda g: (g["perfume"].marca.casefold(), g["perfume"].nombre.casefold()))
    if filtros.orden == "faltante":
        lista.sort(key=lambda g: -g["faltante"])
    elif filtros.orden == "clientes":
        lista.sort(key=lambda g: -g["clientes"])
    elif filtros.orden == "antiguos":
        lista.sort(key=lambda g: g["lineas"][0].pedido.fecha_creacion)
    return render(
        request,
        "apartados/por_surtir.html",
        {
            "grupos": lista,
            "total_lineas": sum(len(g["lineas"]) for g in lista),
            "hay_pendientes": bool(grupos),
            "se_puede_surtir": any(g["disponible"] > 0 for g in grupos.values()),
            "filtros": filtros,
        },
    )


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
    if nuevo_estado == "entregado" and pedido.pendiente_surtir:
        messages.error(
            request,
            "Este pedido tiene productos por surtir. Surte lo pendiente antes de entregarlo.",
        )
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
            promociones.devolver_regalos(pedido)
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
        .select_related('perfume', 'inventario')
    )

    # Permite combinar palabras: "khamrah decant 5ml"
    presentaciones = buscar(
        presentaciones,
        termino,
        ['perfume__nombre', 'perfume__marca', 'perfume__inspirado_en', 'tipo'],
        exactos=['volumen_ml'],
    ).order_by(
        'perfume__marca',
        'perfume__nombre',
        'perfume_id',
        'tipo',
        # volumen_ml es texto: por longitud primero, 3 y 5 van antes que 10
        Length('volumen_ml'),
        'volumen_ml',
    )[:15]

    unidades = unidades_disponibles(presentaciones)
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
            'marca': presentacion.perfume.marca,
            'perfume': presentacion.perfume.nombre,
            'presentacion': (
                f'{presentacion.get_tipo_display()} '
                f'{presentacion.volumen_ml} ml'
            ),
            'precio': str(presentacion.precio_final),
            'stock': float(unidades[presentacion.pk]),
        })

    return JsonResponse(resultados, safe=False)



@staff_member_required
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


def _parse_fecha(valor, default):
    try:
        return date.fromisoformat(valor)
    except (TypeError, ValueError):
        return default


@staff_member_required
def presentaciones_mas_vendidas(request):
    hoy = timezone.localdate()
    vendidos = Perfume.objects.filter(presentaciones__apartado_items__isnull=False).distinct()
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=["presentacion__perfume__nombre", "presentacion__perfume__marca"],
                placeholder="Perfume o marca",
            ),
            RangoFechas(
                "fecha",
                "Fecha del pedido",
                campo="pedido__fecha_creacion__date",
                inicial=(hoy - timedelta(days=30), hoy),
            ),
            Opciones(
                "estado",
                "Estado del pedido",
                [(v, n) for v, n in PedidoApartado.ESTADO_CHOICES if v != "cancelado"],
                campo="pedido__estado",
                inicial=("liquidado", "entregado"),
            ),
            Opciones(
                "tipo", "Presentación", Presentacion.TIPO_CHOICES, campo="presentacion__tipo"
            ),
            Opciones(
                "ml",
                "Tamaño",
                opciones_volumen(Presentacion.objects.filter(apartado_items__isnull=False)),
                campo="presentacion__volumen_ml",
            ),
            filtro_marca(vendidos, campo="presentacion__perfume__marca"),
            Opciones(
                "genero", "Género", Perfume.GENERO_CHOICES, campo="presentacion__perfume__genero"
            ),
            Opciones(
                "familia",
                "Familia olfativa",
                opciones_modelo(FamiliaOlfativa.objects.filter(perfumes__in=vendidos).distinct()),
                campo="presentacion__perfume__familia_olfativa",
            ),
        ],
        ordenes=[
            ("unidades", "Más unidades", []),
            ("ingresos", "Más ingresos", []),
            ("pedidos", "En más pedidos", []),
        ],
    )
    # El orden se aplica sobre el ranking agrupado
    items = filtros.aplicar(PedidoApartadoItem.objects.exclude(pedido__estado="cancelado"))
    criterio = {
        "unidades": ("-unidades", "-veces_en_pedidos"),
        "ingresos": ("-ingresos", "-unidades"),
        "pedidos": ("-veces_en_pedidos", "-unidades"),
    }[filtros.orden]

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
        .order_by(*criterio, "presentacion_id")
    )

    return render(
        request,
        "apartados/mas_vendidas.html",
        {
            "ranking": ranking,
            "filtros": filtros,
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
        p.total_calc = sum(i.precio_unitario * i.cantidad for i in items) - p.descuento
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
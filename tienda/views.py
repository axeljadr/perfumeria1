import json
import logging

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from contabilidad import promociones
from contabilidad.models import RegaloPedido
from contabilidad.servicios_inventario import ArticuloInventarioAmbiguo, SinExistencia
from perfumeria.filtros import (
    Busqueda,
    ConjuntoFiltros,
    Interruptor,
    Opciones,
    RangoFechas,
    RangoNumero,
    opciones_texto,
)

from . import envios, pagos, servicios
from .carrito import Carrito, presentaciones_vendibles
from .envios import ErrorPaqueteria, OpcionEnvio
from .forms import CheckoutForm, GuiaManualForm
from .models import ESTADOS_MX, ConfiguracionTienda, PedidoOnline
from .servicios import TransicionInvalida

logger = logging.getLogger(__name__)

SESSION_CHECKOUT = "checkout_tienda"
SESSION_PEDIDO_PENDIENTE = "pedido_online_pendiente"
SESSION_AROMAS = "aromas_regalo"


def obtener_ip_cliente(group, request):
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def _quiere_json(request):
    return (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
    )


def _entero(valor, default=0):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return default


# ================================================================ Carrito
def _promos(lineas):
    return promociones.calcular((l.presentacion, l.cantidad, l.precio) for l in lineas)


def _aromas(request):
    """{promocion_id: [perfume_id | None]} elegidos en el carrito."""
    return {int(pk): ids for pk, ids in request.session.get(SESSION_AROMAS, {}).items()}


def _regalos_del_carrito(request, promos):
    """Lo que necesita la plantilla para mostrar cada regalo y dejar elegir su aroma."""
    aromas, regalos = _aromas(request), []
    for promo, cantidad in promos.regalos:
        elegidos = (aromas.get(promo.pk, []) + [None] * cantidad)[:cantidad]
        regalos.append(
            {
                "promo": promo,
                "cantidad": cantidad,
                "elegidos": elegidos,
                "opciones": []
                if promo.perfume_regalo_id
                else list(
                    promociones.perfumes_para_regalo(promo.ml_regalo, promo.categoria_regalo).values()
                ),
            }
        )
    return regalos


@require_POST
def carrito_regalos(request):
    aromas = {}
    for promo, cantidad in _promos(Carrito(request).lineas()).regalos:
        if promo.perfume_regalo_id:
            continue
        validos = promociones.perfumes_para_regalo(promo.ml_regalo, promo.categoria_regalo)
        enviados = [_entero(v) for v in request.POST.getlist(f"regalo_{promo.pk}")[:cantidad]]
        aromas[str(promo.pk)] = [pk if pk in validos else None for pk in enviados]
    request.session[SESSION_AROMAS] = aromas
    return redirect("tienda:carrito")


@ensure_csrf_cookie
def carrito_ver(request):
    carrito = Carrito(request)
    lineas = carrito.lineas()
    conf = ConfiguracionTienda.get_config()
    promos = _promos(lineas)
    faltante_envio_gratis = (
        conf.envio_gratis_desde - promos.neto
        if conf.envio_gratis_desde and promos.neto < conf.envio_gratis_desde
        else None
    )
    return render(
        request,
        "tienda/carrito.html",
        {
            "lineas": lineas,
            "subtotal": promos.subtotal,
            "promos": promos,
            "regalos": _regalos_del_carrito(request, promos),
            "hay_problemas": any(l.sin_stock_suficiente for l in lineas),
            "faltante_envio_gratis": faltante_envio_gratis,
            "tienda_abierta": conf.tienda_abierta,
        },
    )


@require_POST
@ratelimit(key=obtener_ip_cliente, rate="60/m", block=True)
def carrito_agregar(request):
    presentacion = get_object_or_404(
        presentaciones_vendibles(), pk=_entero(request.POST.get("presentacion_id"))
    )
    carrito = Carrito(request)
    pedida = max(1, _entero(request.POST.get("cantidad"), 1))
    antes = carrito.cantidad_de(presentacion.pk)
    final = carrito.agregar(presentacion, pedida)
    agregadas = final - antes

    if agregadas <= 0:
        ok, mensaje = False, "No hay más existencia disponible de esta presentación."
    elif agregadas < pedida:
        ok, mensaje = True, f"Solo pudimos agregar {agregadas}; es lo que hay en existencia."
    else:
        ok, mensaje = True, "Agregado al carrito."

    if _quiere_json(request):
        return JsonResponse(
            {"ok": ok, "mensaje": mensaje, "cantidad": final, "total_piezas": carrito.total_piezas},
            status=200 if ok else 409,
        )
    (messages.success if ok else messages.error)(request, mensaje)
    return redirect("tienda:carrito")


@require_POST
def carrito_actualizar(request):
    presentacion = get_object_or_404(
        presentaciones_vendibles(), pk=_entero(request.POST.get("presentacion_id"))
    )
    carrito = Carrito(request)
    pedida = _entero(request.POST.get("cantidad"))
    final = carrito.actualizar(presentacion, pedida)
    if final < pedida:
        messages.warning(request, f"Ajustamos la cantidad a {final} por existencia.")
    if _quiere_json(request):
        return JsonResponse({"ok": True, "cantidad": final, "total_piezas": carrito.total_piezas})
    return redirect("tienda:carrito")


@require_POST
def carrito_quitar(request):
    Carrito(request).quitar(_entero(request.POST.get("presentacion_id")))
    return redirect("tienda:carrito")


# ================================================================ Checkout
def _firma_carrito(carrito):
    return json.dumps(carrito.datos, sort_keys=True)


def _validar_carrito_para_checkout(request):
    """Devuelve (carrito, lineas) o una respuesta de redirección si algo impide pagar."""
    conf = ConfiguracionTienda.get_config()
    if not conf.tienda_abierta:
        messages.error(request, "La tienda en línea está cerrada temporalmente.")
        return None, None, redirect("tienda:carrito")
    carrito = Carrito(request)
    lineas = carrito.lineas()
    if not lineas:
        messages.info(request, "Tu carrito está vacío.")
        return None, None, redirect("catalogo")
    if any(l.sin_stock_suficiente for l in lineas):
        messages.error(request, "Algunos productos ya no tienen existencia suficiente. Ajusta tu carrito.")
        return None, None, redirect("tienda:carrito")
    return carrito, lineas, None


@ensure_csrf_cookie
@ratelimit(key=obtener_ip_cliente, rate="30/m", block=True)
def checkout(request):
    carrito, lineas, respuesta = _validar_carrito_para_checkout(request)
    if respuesta:
        return respuesta
    promos = _promos(lineas)

    guardado = request.session.get(SESSION_CHECKOUT, {})
    if request.method == "POST":
        form = CheckoutForm(request.POST)
        if form.is_valid():
            datos = {k: v for k, v in form.cleaned_data.items() if k != "acepta_terminos"}
            opciones = envios.opciones_envio(datos, lineas, promos.neto)
            request.session[SESSION_CHECKOUT] = {
                "datos": datos,
                "opciones": [o.a_dict() for o in opciones],
                "firma_carrito": _firma_carrito(carrito),
            }
            return redirect("tienda:checkout_envio")
    else:
        inicial = dict(guardado.get("datos", {}))
        if not inicial and request.user.is_authenticated:
            inicial = {"nombre": request.user.get_full_name(), "email": request.user.email}
        form = CheckoutForm(initial=inicial)

    return render(
        request,
        "tienda/checkout.html",
        {"form": form, "lineas": lineas, "subtotal": promos.subtotal, "promos": promos, "paso": 1},
    )


@ensure_csrf_cookie
@ratelimit(key=obtener_ip_cliente, rate="20/m", block=True)
def checkout_envio(request):
    carrito, lineas, respuesta = _validar_carrito_para_checkout(request)
    if respuesta:
        return respuesta
    guardado = request.session.get(SESSION_CHECKOUT) or {}
    if not guardado.get("datos") or guardado.get("firma_carrito") != _firma_carrito(carrito):
        # El carrito cambió desde la cotización: volver a cotizar.
        return redirect("tienda:checkout")

    opciones = [OpcionEnvio(**o) for o in guardado.get("opciones", [])]
    promos = _promos(lineas)
    error = None

    if request.method == "POST":
        elegida = next((o for o in opciones if o.id == request.POST.get("opcion")), None)
        if elegida is None:
            error = "Elige una forma de envío."
        else:
            _cancelar_pedido_pendiente_de_sesion(request)
            try:
                pedido = servicios.crear_pedido(
                    lineas, guardado["datos"], elegida, request.user, _aromas(request)
                )
            except SinExistencia:
                messages.error(request, "Alguien se adelantó y se agotó un producto. Revisa tu carrito.")
                return redirect("tienda:carrito")
            except ArticuloInventarioAmbiguo:
                logger.exception("Inventario ambiguo en checkout")
                error = "No pudimos apartar tu pedido. Escríbenos y te ayudamos."
            else:
                request.session[SESSION_PEDIDO_PENDIENTE] = pedido.pk
                try:
                    url_pago = servicios.asignar_preferencia(pedido)
                except pagos.ErrorMercadoPago:
                    logger.exception("No se pudo crear la preferencia de MP para %s", pedido.folio)
                    servicios.cancelar_sin_pago(pedido)
                    request.session.pop(SESSION_PEDIDO_PENDIENTE, None)
                    error = "No pudimos conectar con Mercado Pago. Intenta de nuevo en unos minutos."
                else:
                    return redirect(url_pago)

    return render(
        request,
        "tienda/checkout_envio.html",
        {
            "lineas": lineas,
            "subtotal": promos.subtotal,
            "promos": promos,
            "datos": guardado["datos"],
            "opciones": opciones,
            "error": error,
            "paso": 2,
        },
    )


def _cancelar_pedido_pendiente_de_sesion(request):
    """Si el cliente regresa y vuelve a pagar, libera el stock del intento anterior."""
    pk = request.session.pop(SESSION_PEDIDO_PENDIENTE, None)
    if not pk:
        return
    pedido = PedidoOnline.objects.filter(pk=pk, estado="pendiente_pago").first()
    if pedido and not pedido.pagos.exclude(estado_mp__in=("rejected", "cancelled")).exists():
        try:
            servicios.cancelar_sin_pago(pedido)
        except TransicionInvalida:
            pass


def pago_retorno(request, resultado):
    if resultado not in ("exito", "pendiente", "fallo"):
        raise Http404
    pedido = None
    referencia = request.GET.get("external_reference")
    if referencia:
        try:
            pedido = PedidoOnline.objects.filter(token_publico=referencia).first()
        except (ValueError, TypeError):
            pedido = None
    if pedido is None:
        pk = request.session.get(SESSION_PEDIDO_PENDIENTE)
        pedido = PedidoOnline.objects.filter(pk=pk).first() if pk else None

    if resultado in ("exito", "pendiente"):
        Carrito(request).limpiar()
        request.session.pop(SESSION_CHECKOUT, None)
        request.session.pop(SESSION_AROMAS, None)
        request.session.pop(SESSION_PEDIDO_PENDIENTE, None)

    return render(request, "tienda/pago_retorno.html", {"resultado": resultado, "pedido": pedido})


# ================================================================ Webhook
@csrf_exempt
@require_POST
def webhook_mercadopago(request):
    tipo = request.GET.get("type") or request.GET.get("topic")
    data_id = request.GET.get("data.id") or request.GET.get("id")
    if not data_id:
        try:
            cuerpo = json.loads(request.body or b"{}")
        except ValueError:
            cuerpo = {}
        tipo = tipo or cuerpo.get("type")
        data_id = (cuerpo.get("data") or {}).get("id")

    if tipo != "payment" or not data_id:
        return HttpResponse(status=200)  # otros avisos (merchant_order, etc.) no se usan
    if not pagos.firma_valida(request, data_id):
        logger.warning("Webhook MP con firma inválida (data.id=%s)", data_id)
        return HttpResponse(status=401)

    try:
        servicios.procesar_notificacion_pago(data_id)
    except pagos.ErrorMercadoPago:
        logger.exception("Error consultando pago %s", data_id)
        return HttpResponse(status=502)  # MP reintentará
    return HttpResponse(status=200)


# ================================================================ Cliente
@ratelimit(key=obtener_ip_cliente, rate="40/m", block=True)
def seguimiento(request, token):
    pedido = get_object_or_404(
        PedidoOnline.objects.prefetch_related("items__presentacion__perfume", "regalos__perfume"), token_publico=token
    )
    return render(
        request,
        "tienda/seguimiento.html",
        {"pedido": pedido, "envio": getattr(pedido, "envio", None)},
    )


PAGINAS_LEGALES = {
    "privacidad": "Aviso de privacidad",
    "terminos": "Términos y condiciones",
    "envios": "Política de envíos",
    "devoluciones": "Cambios y devoluciones",
}


def legal(request, pagina):
    if pagina not in PAGINAS_LEGALES:
        raise Http404
    return render(
        request,
        f"tienda/legal/{pagina}.html",
        {"titulo": PAGINAS_LEGALES[pagina], "paginas": PAGINAS_LEGALES, "actual": pagina},
    )


# ================================================================ Panel staff
@staff_member_required
def panel_lista(request):
    regalo_pendiente = Exists(
        RegaloPedido.objects.filter(pedido_online=OuterRef("pk"), surtido=False)
    )
    atencion = (
        Q(requiere_reembolso=True)
        | Q(estado="sin_stock")
        | Q(estado__in=("pagado", "preparando"), regalo_pendiente=True)
    )
    en_uso = PedidoOnline.objects.order_by()
    estados_mx = set(en_uso.values_list("estado_mx", flat=True).distinct())
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=[
                    "folio",
                    "nombre",
                    "email",
                    "telefono",
                    "ciudad",
                    "nota_staff",
                    "items__descripcion",
                    "envio__guia",
                ],
                placeholder="Folio, cliente, correo, producto o guía",
            ),
            Interruptor("atencion", "Requieren atención", atencion, rapido=True),
            Opciones("estado", "Estado", PedidoOnline.ESTADO_CHOICES, campo="estado", rapido=True),
            RangoFechas("fecha", "Fecha del pedido", campo="creado_en__date"),
            RangoNumero("total", "Total", campo="total"),
            Opciones(
                "envio", "Método de envío", PedidoOnline.METODO_ENVIO_CHOICES, campo="metodo_envio"
            ),
            Opciones(
                "paqueteria",
                "Paquetería",
                [
                    (v, v.upper())
                    for v, _ in opciones_texto(en_uso.values_list("paqueteria", flat=True).distinct())
                ],
                campo="paqueteria",
            ),
            Opciones(
                "destino",
                "Estado de entrega",
                [(v, n) for v, n in ESTADOS_MX if v in estados_mx],
                campo="estado_mx",
            ),
            Opciones(
                "guia",
                "Guía",
                [("con", "Con guía", Q(envio__guia__gt="")), ("sin", "Sin guía", ~Q(envio__guia__gt=""))],
            ),
        ],
        ordenes=[
            ("recientes", "Más recientes", ["-creado_en", "-pk"]),
            ("antiguos", "Más antiguos", ["creado_en", "pk"]),
            ("-total", "Mayor total", ["-total", "-pk"]),
            ("total", "Menor total", ["total", "-pk"]),
            ("cliente", "Cliente A–Z", ["nombre", "-pk"]),
        ],
    )
    pedidos = filtros.aplicar(PedidoOnline.objects.annotate(regalo_pendiente=regalo_pendiente))
    return render(
        request,
        "tienda/panel/lista.html",
        {
            "pedidos": filtros.paginar(pedidos, 30),
            "filtros": filtros,
            "resumen": pedidos.order_by().aggregate(cantidad=Count("pk"), total=Sum("total")),
            "por_atender": PedidoOnline.objects.filter(
                Q(estado__in=("pagado", "preparando")) | Q(requiere_reembolso=True)
            ).count(),
        },
    )


@staff_member_required
def panel_detalle(request, pk):
    pedido = get_object_or_404(
        PedidoOnline.objects.prefetch_related("items__presentacion__perfume", "pagos"), pk=pk
    )
    return render(
        request,
        "tienda/panel/detalle.html",
        {
            "pedido": pedido,
            "regalos": promociones.con_opciones(
                pedido.regalos.select_related("perfume", "pedido_online")
            ),
            "envio": getattr(pedido, "envio", None),
            "guia_form": GuiaManualForm(initial={"paqueteria": pedido.paqueteria}),
            "transiciones": [
                (estado, nombre)
                for estado, nombre in PedidoOnline.ESTADO_CHOICES
                if estado in servicios.TRANSICIONES_MANUALES.get(pedido.estado, set())
            ],
        },
    )


@staff_member_required
@require_POST
def panel_accion(request, pk):
    pedido = get_object_or_404(PedidoOnline, pk=pk)
    accion = request.POST.get("accion", "")
    try:
        if accion == "estado":
            servicios.cambiar_estado(pedido, request.POST.get("estado", ""))
            messages.success(request, "Estado actualizado.")
        elif accion == "generar_guia":
            datos = envios.generar_guia(pedido)
            servicios.registrar_envio(
                pedido,
                datos["guia"],
                paqueteria=datos["paqueteria"],
                servicio=datos["servicio"],
                url_rastreo=datos["url_rastreo"],
                url_etiqueta=datos["url_etiqueta"],
                costo=datos["costo"],
                raw=datos["raw"],
            )
            messages.success(request, f"Guía {datos['guia']} generada; el pedido quedó como enviado.")
        elif accion == "guia_manual":
            form = GuiaManualForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Revisa los datos de la guía.")
            else:
                d = form.cleaned_data
                servicios.registrar_envio(
                    pedido,
                    d["guia"],
                    paqueteria=d["paqueteria"],
                    url_rastreo=d["url_rastreo"],
                    costo=d["costo"] or 0,
                )
                messages.success(request, "Envío registrado.")
        elif accion == "reembolsar":
            servicios.reembolsar_pedido(pedido)
            messages.success(request, "Reembolso realizado en Mercado Pago e inventario devuelto.")
        elif accion == "cancelar":
            servicios.cancelar_sin_pago(pedido)
            messages.success(request, "Pedido cancelado y existencia liberada.")
        elif accion == "reintentar_stock":
            servicios.reintentar_stock(pedido)
            messages.success(request, "Inventario descontado; el pedido quedó como pagado.")
        elif accion == "sincronizar_pago":
            encontrados = pagos.buscar_pagos(str(pedido.token_publico))
            for pago_mp in encontrados:
                servicios.aplicar_pago_mp(pago_mp)
            messages.success(request, f"{len(encontrados)} pago(s) sincronizados con Mercado Pago.")
        elif accion == "nota":
            pedido.nota_staff = request.POST.get("nota_staff", "")
            pedido.save(update_fields=["nota_staff"])
            messages.success(request, "Nota guardada.")
        else:
            messages.error(request, "Acción no reconocida.")
    except (TransicionInvalida, SinExistencia, ErrorPaqueteria, pagos.ErrorMercadoPago) as error:
        messages.error(request, str(error))
    return redirect("tienda:panel_detalle", pk=pedido.pk)

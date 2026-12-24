"""Panel de ofertas, promociones y avisos."""

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from catalogo.models import Perfume, Presentacion
from perfumeria.filtros import Busqueda, ConjuntoFiltros, Opciones, filtro_marca

from .forms import AvisoForm, OfertaForm, PromocionForm
from .models import Aviso, Promocion, RegaloPedido
from .promociones import asignar
from .servicios_inventario import unidades_disponibles


@staff_member_required
def ofertas(request):
    """Botellas completas con existencia; cada fila guarda su propio precio de oferta."""
    con_error = None
    if request.method == "POST":
        presentacion = get_object_or_404(Presentacion, pk=request.POST.get("presentacion"), tipo="original")
        form = OfertaForm(request.POST, instance=presentacion)
        if form.is_valid():
            oferta = form.cleaned_data["precio_oferta"]
            # update(): solo este campo, sin tocar el vínculo de inventario de save().
            Presentacion.objects.filter(pk=presentacion.pk).update(precio_oferta=oferta)
            messages.success(
                request,
                f"{presentacion}: oferta de ${oferta}." if oferta else f"{presentacion}: sin oferta.",
            )
            return redirect(request.get_full_path())
        con_error = (presentacion.pk, request.POST.get("precio_oferta"), form.errors["precio_oferta"][0])

    originales = Presentacion.objects.filter(tipo="original").select_related("perfume", "inventario")
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(campos=["perfume__nombre", "perfume__marca"], placeholder="Perfume o marca"),
            filtro_marca(Perfume.objects.filter(presentaciones__tipo="original"), campo="perfume__marca"),
        ],
        ordenes=[("perfume", "Perfume A–Z", ["perfume__marca", "perfume__nombre", "pk"])],
    )
    presentaciones = list(
        filtros.aplicar(originales).filter(Q(inventario__cantidad__gt=0) | Q(precio_oferta__isnull=False))
    )
    unidades = unidades_disponibles(presentaciones)
    for p in presentaciones:
        p.unidades = unidades[p.pk]
        p.valor = p.precio_oferta
        if con_error and con_error[0] == p.pk:
            _, p.valor, p.error = con_error
    # Las agotadas solo aparecen si conservan una oferta que quitar.
    presentaciones = [p for p in presentaciones if p.unidades or p.precio_oferta is not None]
    return render(
        request, "contabilidad/promociones/ofertas.html", {"presentaciones": presentaciones, "filtros": filtros}
    )


@staff_member_required
def categorias(request):
    """Clasifica varios perfumes a la vez en árabe, diseñador o nicho."""
    if request.method == "POST":
        cambios = 0
        for categoria, _ in Perfume.CATEGORIA_CHOICES:
            pks = [
                clave[4:]
                for clave, valor in request.POST.items()
                if clave.startswith("cat_") and clave[4:].isdigit() and valor == categoria
            ]
            # update(): save() volvería a descargar la foto para sacar su color.
            cambios += Perfume.objects.filter(pk__in=pks).exclude(categoria=categoria).update(categoria=categoria)
        messages.success(request, f"{cambios} perfume(s) cambiaron de categoría.")
        return redirect(request.get_full_path())
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(campos=["nombre", "marca"], placeholder="Perfume o marca"),
            Opciones("categoria", "Categoría", Perfume.CATEGORIA_CHOICES, campo="categoria", rapido=True),
            filtro_marca(Perfume.objects.all()),
        ],
        ordenes=[("marca", "Marca A–Z", ["marca", "nombre", "pk"])],
    )
    return render(
        request,
        "contabilidad/promociones/categorias.html",
        {
            "perfumes": filtros.aplicar(Perfume.objects.all()),
            "filtros": filtros,
            "categorias": Perfume.CATEGORIA_CHOICES,
        },
    )


def _formulario(request, clase_form, objeto, titulo, volver):
    form = clase_form(request.POST or None, request.FILES or None, instance=objeto)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Guardado.")
        return redirect(volver)
    return render(
        request, "contabilidad/promociones/form.html", {"form": form, "titulo": titulo, "volver": volver}
    )


def _alternar(modelo, pk, volver):
    objeto = get_object_or_404(modelo, pk=pk)
    objeto.activa = not objeto.activa
    objeto.save(update_fields=["activa"])
    return redirect(volver)


@staff_member_required
def promocion_list(request):
    promociones = Promocion.objects.select_related("perfume_regalo").order_by("-activa", "-pk")
    return render(request, "contabilidad/promociones/promociones.html", {"promociones": promociones})


@staff_member_required
def promocion_form(request, pk=None):
    objeto = get_object_or_404(Promocion, pk=pk) if pk else None
    titulo = "Editar promoción" if pk else "Nueva promoción"
    return _formulario(request, PromocionForm, objeto, titulo, "contabilidad:promocion_list")


@staff_member_required
@require_POST
def promocion_alternar(request, pk):
    return _alternar(Promocion, pk, "contabilidad:promocion_list")


@staff_member_required
def aviso_list(request):
    return render(request, "contabilidad/promociones/avisos.html", {"avisos": Aviso.objects.all()})


@staff_member_required
def aviso_form(request, pk=None):
    objeto = get_object_or_404(Aviso, pk=pk) if pk else None
    titulo = "Editar aviso" if pk else "Nuevo aviso"
    return _formulario(request, AvisoForm, objeto, titulo, "contabilidad:aviso_list")


@staff_member_required
@require_POST
def aviso_alternar(request, pk):
    return _alternar(Aviso, pk, "contabilidad:aviso_list")


@staff_member_required
@require_POST
def regalo_asignar(request, pk):
    """Elige o cambia el aroma de un regalo, o reintenta descontarlo."""
    regalo = get_object_or_404(
        RegaloPedido.objects.select_related("pedido_online", "pedido_apartado"), pk=pk
    )
    if regalo.pedido_online_id:
        destino = redirect("tienda:panel_detalle", pk=regalo.pedido_online_id)
    else:
        destino = redirect("apartados:detalle", pk=regalo.pedido_apartado_id)
    if not regalo.editable:
        messages.error(request, "El regalo ya no se puede cambiar en este pedido.")
        return destino
    elegido = request.POST.get("perfume", "")
    if not elegido.isdigit():
        messages.error(request, "Elige un aroma.")
        return destino
    perfume = get_object_or_404(Perfume, pk=elegido)
    if asignar(regalo, perfume):
        messages.success(request, f"Regalo surtido: {regalo}.")
    else:
        messages.warning(request, f"No hay {regalo.ml} ml libres de {perfume}; el regalo sigue pendiente.")
    return destino

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Q, Case, When, Value, BooleanField, Min, Prefetch, Count, Exists, F, OuterRef
from .models import EN_OFERTA, Perfume, FamiliaOlfativa, Acorde, Nota, Presentacion, precio_venta_sql
from .forms import PerfumeForm, FamiliaOlfativaForm, AcordeForm, NotaForm, PresentacionForm
from contabilidad.servicios_inventario import ArticuloInventarioAmbiguo, unidades_disponibles
from perfumeria.filtros import (
    Busqueda,
    ConjuntoFiltros,
    Interruptor,
    Opciones,
    RangoNumero,
    buscar,
    filtro_marca,
    opciones_modelo,
    opciones_volumen,
)
from django.shortcuts import render
from django.utils import timezone
from datetime import timedelta
from django.utils.http import url_has_allowed_host_and_scheme
from urllib.parse import urlencode
from django_ratelimit.decorators import ratelimit
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie

def obtener_ip_cliente(group, request):
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()

    return request.META.get('REMOTE_ADDR', '')

CAMPOS_BUSQUEDA_PERFUME = ["nombre", "marca", "inspirado_en"]


def _en_uso(modelo, perfumes):
    """Familias, acordes o notas que tiene al menos un perfume del catálogo."""
    return modelo.objects.filter(perfumes__in=perfumes).distinct()


def _filtros_catalogo(request, hace_7_dias):
    activos = Perfume.objects.filter(activo=True)
    presentaciones = Presentacion.objects.filter(activo=True, perfume__activo=True)
    tipos_en_uso = set(presentaciones.order_by().values_list("tipo", flat=True).distinct())
    return ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=CAMPOS_BUSQUEDA_PERFUME
                + ["descripcion", "familia_olfativa__nombre", "acordes__nombre", "notas__nombre"],
                placeholder="Perfume, marca, nota o acorde",
            ),
            Opciones("categoria", "Categoría", Perfume.CATEGORIA_CHOICES, campo="categoria", rapido=True),
            Opciones("genero", "Género", Perfume.GENERO_CHOICES, campo="genero", rapido=True),
            filtro_marca(activos),
            RangoNumero("precio", "Precio"),
            Opciones(
                "tipo",
                "Presentación",
                [(v, n) for v, n in Presentacion.TIPO_CHOICES if v in tipos_en_uso],
            ),
            Opciones("ml", "Tamaño", opciones_volumen(presentaciones)),
            Opciones(
                "disponibilidad",
                "Disponibilidad",
                [("existencia", "Entrega inmediata"), ("pedido", "Por pedido")],
            ),
            Opciones(
                "familia",
                "Familia olfativa",
                opciones_modelo(_en_uso(FamiliaOlfativa, activos)),
                campo="familia_olfativa",
            ),
            Opciones(
                "acorde",
                "Acordes",
                opciones_modelo(_en_uso(Acorde, activos)),
                campo="acordes",
                permite_todas=True,
            ),
            Opciones(
                "nota",
                "Notas",
                opciones_modelo(_en_uso(Nota, activos)),
                campo="notas",
                permite_todas=True,
            ),
            Opciones("longevidad", "Longevidad", Perfume.LONGEVIDAD_CHOICES, campo="longevidad"),
            Opciones("estela", "Estela", Perfume.ESTELA_CHOICES, campo="estela"),
            Opciones("uso", "Uso", Perfume.USO_CHOICES, campo="uso"),
            Interruptor("oferta", "En oferta", rapido=True),
            Interruptor("nuevo", "Novedades (últimos 7 días)", Q(creado_en__gte=hace_7_dias)),
        ],
        ordenes=[
            ("-creado_en", "Más nuevos", ["-creado_en", "-id"]),
            ("creado_en", "Más antiguos", ["creado_en", "id"]),
            ("precio_desde", "Precio: menor a mayor", [F("precio_desde").asc(nulls_last=True), "-id"]),
            ("-precio_desde", "Precio: mayor a menor", [F("precio_desde").desc(nulls_last=True), "-id"]),
            ("nombre", "Nombre A–Z", ["nombre", "-id"]),
            ("-nombre", "Nombre Z–A", ["-nombre", "-id"]),
            ("marca", "Marca A–Z", ["marca", "nombre", "-id"]),
            ("-marca", "Marca Z–A", ["-marca", "nombre", "-id"]),
        ],
    )


def _filtrar_por_presentacion(perfumes, filtros):
    """Tipo, tamaño, precio, oferta y existencia deben cumplirse en la MISMA presentación."""
    tipos, tamanos = filtros["tipo"].valores, filtros["ml"].valores
    precio = filtros["precio"]
    disponibilidad = filtros["disponibilidad"].valores
    oferta = filtros["oferta"].activo
    if not (tipos or tamanos or precio.activo or oferta or len(disponibilidad) == 1):
        return perfumes

    candidatas = Presentacion.objects.filter(activo=True)
    if tipos:
        candidatas = candidatas.filter(tipo__in=tipos)
    if tamanos:
        candidatas = candidatas.filter(volumen_ml__in=tamanos)
    if precio.activo:
        candidatas = candidatas.annotate(precio_venta=precio_venta_sql()).filter(
            precio.condicion("precio_venta")
        )
    if oferta:
        candidatas = candidatas.filter(EN_OFERTA)
    if len(disponibilidad) == 1:
        unidades = unidades_disponibles(candidatas.select_related("inventario"))
        con_existencia = [pk for pk, cantidad in unidades.items() if cantidad > 0]
        if disponibilidad == ["existencia"]:
            candidatas = candidatas.filter(pk__in=con_existencia)
        else:
            candidatas = candidatas.exclude(pk__in=con_existencia)
    return perfumes.filter(Exists(candidatas.order_by().filter(perfume=OuterRef("pk"))))


@ensure_csrf_cookie  # la vista rápida agrega al carrito por fetch
@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def catalogo(request):
    hace_7_dias = timezone.now() - timedelta(days=7)
    filtros = _filtros_catalogo(request, hace_7_dias)

    # Perfumes activos con sus presentaciones activas en una sola consulta
    perfumes = Perfume.objects.filter(activo=True).prefetch_related(
        Prefetch(
            "presentaciones",
            queryset=Presentacion.objects.filter(activo=True).select_related("inventario"),
            to_attr="presentaciones_activas",
        )
    ).annotate(
        precio_desde=Min(precio_venta_sql("presentaciones__"), filter=Q(presentaciones__activo=True)),
        es_nuevo=Case(
            When(creado_en__gte=hace_7_dias, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )
    perfumes = _filtrar_por_presentacion(filtros.aplicar(perfumes), filtros)
    page_obj = filtros.paginar(perfumes, 20)

    unidades = unidades_disponibles(
        p for perfume in page_obj for p in perfume.presentaciones_activas
    )
    for perfume in page_obj:
        perfume.foto_card = _foto(perfume, ancho=600, alto=750)
        perfume.hay_disponible = any(unidades[p.pk] for p in perfume.presentaciones_activas)
        perfume.oferta = next(
            (p for p in perfume.presentaciones_activas if p.en_oferta and unidades[p.pk]), None
        )

    return render(
        request,
        "catalogo.html",
        {"perfumes": page_obj, "page_obj": page_obj, "filtros": filtros},
    )

@ensure_csrf_cookie
@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def detalle_perfume(request, pk):
    perfume = get_object_or_404(
        Perfume.objects.select_related("familia_olfativa").prefetch_related("acordes", "notas"),
        pk=pk,
        activo=True,
    )
    # volumen_ml es texto: se ordena numéricamente (5, 10, 100) y decants primero
    presentaciones = sorted(
        perfume.presentaciones.filter(activo=True).select_related("inventario"),
        key=lambda p: (p.tipo != "decant", _ml(p)),
    )
    presentaciones_admin = perfume.presentaciones.all().order_by('tipo', 'volumen_ml')
    return render(request, 'perfum_detail.html', {
        'perfume': perfume,
        'presentaciones': presentaciones,
        'presentaciones_admin': presentaciones_admin,
    })


@staff_member_required
def crear_perfume(request):
    if request.method == 'POST':
        form = PerfumeForm(request.POST, request.FILES)
        print(request.FILES)
        if form.is_valid():
            perfume = form.save()
            return redirect('detalle_perfume', pk=perfume.pk)
    else:
        form = PerfumeForm()

    return render(request, 'perfum_create.html', {
        'form': form,
        'editando': False,
    })


@staff_member_required
def editar_perfume(request, pk):
    perfume = get_object_or_404(Perfume, pk=pk)
    if request.method == 'POST':
        form = PerfumeForm(request.POST, request.FILES, instance=perfume)
        if form.is_valid():
            form.save()
            next_url = request.GET.get('next')

            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(f'{next_url}?{urlencode({"perfume_id": perfume.pk})}')

            return redirect('detalle_perfume', pk=perfume.pk)
    else:
        form = PerfumeForm(instance=perfume)

    return render(request, 'perfum_create.html', {
        'form': form,
        'editando': True,
        'perfume': perfume,
    })
@staff_member_required
def eliminar_perfume(request, pk):
    perfume = get_object_or_404(Perfume, pk=pk)
    if request.method == 'POST':
        perfume.delete()
        return redirect('catalogo')
    return redirect('detalle_perfume', pk=pk)

from django.http import JsonResponse

@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def buscar_familia(request):
    q = request.GET.get('q', '').strip()
    resultados = buscar(FamiliaOlfativa.objects.order_by('nombre'), q, ['nombre']).values('id', 'nombre')[:10]
    return JsonResponse(list(resultados), safe=False)

@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def buscar_acorde(request):
    q = request.GET.get('q', '').strip()
    resultados = buscar(Acorde.objects.order_by('nombre'), q, ['nombre']).values('id', 'nombre')[:10]
    return JsonResponse(list(resultados), safe=False)

@ratelimit(key=obtener_ip_cliente, rate='40/m', block=True)
def buscar_nota(request):
    q = request.GET.get('q', '').strip()
    resultados = buscar(Nota.objects.order_by('nombre'), q, ['nombre']).values('id', 'nombre')[:10]
    return JsonResponse(list(resultados), safe=False)

@staff_member_required
def crear_familia(request):
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        if nombre:
            obj, _ = FamiliaOlfativa.objects.get_or_create(nombre__iexact=nombre, defaults={'nombre': nombre})
            return JsonResponse({'id': obj.id, 'nombre': obj.nombre})
    return JsonResponse({'error': 'Nombre requerido'}, status=400)

@staff_member_required
def crear_acorde(request):
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        if nombre:
            obj, _ = Acorde.objects.get_or_create(nombre__iexact=nombre, defaults={'nombre': nombre})
            return JsonResponse({'id': obj.id, 'nombre': obj.nombre})
    return JsonResponse({'error': 'Nombre requerido'}, status=400)

@staff_member_required
def crear_nota(request):
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        if nombre:
            obj, _ = Nota.objects.get_or_create(nombre__iexact=nombre, defaults={'nombre': nombre})
            return JsonResponse({'id': obj.id, 'nombre': obj.nombre})
    return JsonResponse({'error': 'Nombre requerido'}, status=400)
# ── FAMILIAS OLFATIVAS ──────────────────────────────────────────

def _filtros_clasificacion(request, extra=()):
    """Familias, acordes y notas comparten búsqueda, uso y orden."""
    return ConjuntoFiltros(
        request,
        [
            Busqueda(campos=["nombre"], placeholder="Buscar por nombre"),
            Opciones(
                "uso",
                "Uso en el catálogo",
                [
                    ("en_uso", "Con perfumes", Q(total_perfumes__gt=0)),
                    ("sin_uso", "Sin perfumes", Q(total_perfumes=0)),
                ],
                rapido=True,
            ),
            *extra,
        ],
        ordenes=[
            ("recientes", "Más recientes", ["-id"]),
            ("nombre", "Nombre A–Z", ["nombre", "id"]),
            ("-nombre", "Nombre Z–A", ["-nombre", "id"]),
            ("mas_usadas", "Más usadas", ["-total_perfumes", "nombre"]),
        ],
    )


def _filtro_imagen(campo):
    sin_imagen = Q(**{campo: ""}) | Q(**{f"{campo}__isnull": True})
    return Opciones(
        "imagen", "Imagen", [("con", "Con imagen", ~sin_imagen), ("sin", "Sin imagen", sin_imagen)]
    )


@staff_member_required
def familias_lista(request):
    filtros = _filtros_clasificacion(request, [_filtro_imagen('imagen_fondo')])
    familias = filtros.aplicar(FamiliaOlfativa.objects.annotate(total_perfumes=Count('perfumes')))
    form = FamiliaOlfativaForm()

    if request.method == 'POST':
        form = FamiliaOlfativaForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            return redirect('familias_lista')

    return render(request, 'familias.html', {
        'familias': familias,
        'filtros': filtros,
        'form': form,
    })


@staff_member_required
def familia_editar(request, pk):
    familia = get_object_or_404(FamiliaOlfativa, pk=pk)
    form = FamiliaOlfativaForm(request.POST or None, request.FILES or None, instance=familia)
    if form.is_valid():
        form.save()
        return redirect('familias_lista')
    return render(request, 'edit_item.html', {
        'form': form,
        'titulo': f'Editar familia: {familia.nombre}',
        'cancelar_url': 'familias_lista',
    })


@staff_member_required
def familia_eliminar(request, pk):
    familia = get_object_or_404(FamiliaOlfativa, pk=pk)
    if request.method == 'POST':
        familia.delete()
        return redirect('familias_lista')
    return render(request, 'confirmar_eliminar.html', {
        'objeto': familia.nombre,
        'cancelar_url': 'familias_lista',
    })


# ── ACORDES ─────────────────────────────────────────────────────

@staff_member_required
def acordes_lista(request):
    filtros = _filtros_clasificacion(request)
    acordes = filtros.aplicar(Acorde.objects.annotate(total_perfumes=Count('perfumes')))
    form = AcordeForm()

    if request.method == 'POST':
        form = AcordeForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('acordes_lista')

    return render(request, 'acordes.html', {
        'acordes': acordes,
        'filtros': filtros,
        'form': form,
    })


@staff_member_required
def acorde_editar(request, pk):
    acorde = get_object_or_404(Acorde, pk=pk)
    form = AcordeForm(request.POST or None, instance=acorde)
    if form.is_valid():
        form.save()
        return redirect('acordes_lista')
    return render(request, 'edit_item.html', {
        'form': form,
        'titulo': f'Editar acorde: {acorde.nombre}',
        'cancelar_url': 'acordes_lista',
    })


@staff_member_required
def acorde_eliminar(request, pk):
    acorde = get_object_or_404(Acorde, pk=pk)
    if request.method == 'POST':
        acorde.delete()
        return redirect('acordes_lista')
    return render(request, 'confirmar_eliminar.html', {
        'objeto': acorde.nombre,
        'cancelar_url': 'acordes_lista',
    })


# ── NOTAS ────────────────────────────────────────────────────────

@staff_member_required
def notas_lista(request):
    filtros = _filtros_clasificacion(request, [_filtro_imagen('imagen')])
    notas = filtros.aplicar(Nota.objects.annotate(total_perfumes=Count('perfumes')))
    form = NotaForm()

    if request.method == 'POST':
        form = NotaForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            return redirect('notas_lista')

    return render(request, 'notas.html', {
        'notas': notas,
        'filtros': filtros,
        'form': form,
    })


@staff_member_required
def nota_editar(request, pk):
    nota = get_object_or_404(Nota, pk=pk)
    form = NotaForm(request.POST or None, request.FILES or None, instance=nota)
    if form.is_valid():
        form.save()
        return redirect('notas_lista')
    return render(request, 'edit_item.html', {
        'form': form,
        'titulo': f'Editar nota: {nota.nombre}',
        'cancelar_url': 'notas_lista',
    })


@staff_member_required
def nota_eliminar(request, pk):
    nota = get_object_or_404(Nota, pk=pk)
    if request.method == 'POST':
        nota.delete()
        return redirect('notas_lista')
    return render(request, 'confirmar_eliminar.html', {
        'objeto': nota.nombre,
        'cancelar_url': 'notas_lista',
    })






@staff_member_required
def presentacion_crear(request, perfume_pk):
    perfume = get_object_or_404(Perfume, pk=perfume_pk)
    if request.method == 'POST':
        form = PresentacionForm(request.POST)
        if form.is_valid():
            presentacion = form.save(commit=False)
            presentacion.perfume = perfume
            try:
                presentacion.save()
            except ArticuloInventarioAmbiguo as e:
                form.add_error(None, str(e))
            else:
                return redirect('detalle_perfume', pk=perfume.pk)
    else:
        form = PresentacionForm()
    return render(request, 'presentacion_form.html', {
        'form': form,
        'perfume': perfume,
        'editando': False,
    })


@staff_member_required
def presentacion_editar(request, pk):
    presentacion = get_object_or_404(Presentacion, pk=pk)
    perfume = presentacion.perfume
    if request.method == 'POST':
        form = PresentacionForm(request.POST, instance=presentacion)
        if form.is_valid():
            try:
                form.save()
            except ArticuloInventarioAmbiguo as e:
                form.add_error(None, str(e))
            else:
                return redirect('detalle_perfume', pk=perfume.pk)
    else:
        form = PresentacionForm(instance=presentacion)
    return render(request, 'presentacion_form.html', {
        'form': form,
        'perfume': perfume,
        'editando': True,
        'presentacion': presentacion,
    })


@staff_member_required
def presentacion_eliminar(request, pk):
    presentacion = get_object_or_404(Presentacion, pk=pk)
    perfume = presentacion.perfume
    if request.method == 'POST':
        presentacion.delete()
        return redirect('detalle_perfume', pk=perfume.pk)
    return render(request, 'confirmar_eliminar.html', {
        'objeto': f'{presentacion.get_tipo_display()} {presentacion.volumen_ml}',
        'cancelar_url': 'detalle_perfume',
        'cancelar_pk': perfume.pk,
    })

def _foto(perfume, ancho=120, alto=120):
    if not perfume.imagen_portada:
        return ""
    try:
        return perfume.imagen_portada.build_url(
            width=ancho, height=alto, crop="fill", quality="auto", fetch_format="auto",
            secure=True,
        )
    except Exception:
        return perfume.imagen_portada.url


def _ml(p):
    try:
        return float(p.volumen_ml)
    except (TypeError, ValueError):
        return 0

 
def api_buscar_perfumes(request):
    q = request.GET.get("q", "").strip()
    qs = Perfume.objects.filter(activo=True).prefetch_related("presentaciones__inventario")
    qs = buscar(qs, q, CAMPOS_BUSQUEDA_PERFUME).order_by("marca", "nombre")[:10]
    unidades = unidades_disponibles(p for perfume in qs for p in perfume.presentaciones.all())

    resultados = []
    for perfume in qs:
        pres = sorted(
            (p for p in perfume.presentaciones.all() if p.activo),
            key=_ml,
        )
        serializar = lambda p: {
            "id": p.id,
            "ml": p.volumen_ml,
            "precio": float(p.precio_final),
            "precio_antes": float(p.precio) if p.en_oferta else None,
            "stock": unidades[p.pk],
            "tipo": p.get_tipo_display(),
        }
        decants = [serializar(p) for p in pres if p.tipo == 'decant']
        originales = [serializar(p) for p in pres if p.tipo != 'decant']
        todos = decants + originales

        resultados.append({
            'id': perfume.id,
            'nombre': perfume.nombre,
            'marca': perfume.marca,
            'foto': _foto(perfume),
            'url': reverse('detalle_perfume', args=[perfume.pk]),
            'desde': min((p['precio'] for p in todos), default=None),
            'precio_original': originales[0]['precio'] if originales else None,
            'originales': originales,
            'decants': decants,
        })

    return JsonResponse({"resultados": resultados})

def _tag(obj):
    return {
        "nombre": obj.nombre,
        "color": getattr(obj, "color", "") or "",
        "color_texto": getattr(obj, "color_texto", "") or "",
        "color_borde": getattr(obj, "color_borde", "") or "",
    }

def api_detalle_perfume(request, pk):
    # Público: el catálogo no exige login
    perfume = get_object_or_404(
        Perfume.objects.select_related("familia_olfativa").prefetch_related(
            "acordes", "notas", "presentaciones"
        ),
        pk=pk,
        activo=True,
    )

    def ml(p):
        try:
            return float(p.volumen_ml)
        except (TypeError, ValueError):
            return 0

    pres = sorted(
        (p for p in perfume.presentaciones.all() if p.activo),
        key=lambda p: (p.tipo != "decant", ml(p)),
    )

    return JsonResponse(
        {
            "id": perfume.id,
            "nombre": perfume.nombre,
            "marca": perfume.marca,
            "genero": perfume.get_genero_display(),
            "inspirado_en": perfume.inspirado_en,
            "descripcion": perfume.descripcion,
            "foto": perfume.imagen_portada.url if perfume.imagen_portada else "",
            "url": reverse("detalle_perfume", args=[perfume.pk]),
            "familia": perfume.familia_olfativa.nombre
            if perfume.familia_olfativa
            else "",
            "acordes": [_tag(a) for a in perfume.acordes.all()],
            "notas": [_tag(n) for n in perfume.notas.all()],
            "longevidad": {
                "texto": perfume.get_longevidad_display(),
                "nivel": perfume.longevidad_nivel,
            },
            "estela": {
                "texto": perfume.get_estela_display(),
                "nivel": perfume.estela_nivel,
            },
            "uso": perfume.get_uso_display(),
            "presentaciones": [
                {
                    "id": p.id,
                    "tipo": p.get_tipo_display(),
                    "ml": p.volumen_ml,
                    "precio": float(p.precio_final),
                    "precio_antes": float(p.precio) if p.en_oferta else None,
                    "disponible": p.stock > 0,
                }
                for p in pres
            ],
        }
    )
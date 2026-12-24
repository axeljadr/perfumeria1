from django.shortcuts import render, redirect, get_object_or_404 
from django.contrib import messages
from django.db.models import (
    Case,
    Count,
    DecimalField,
    F,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Length
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.urls import reverse

from .servicios_inventario import (
    ArticuloInventarioAmbiguo,
    abrir_botella,
    registrar_movimiento,
    obtener_articulo,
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
    filtro_marca,
    opciones_modelo,
    opciones_perfume,
    opciones_texto,
    opciones_volumen,
)
from django.utils import timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from django.http import JsonResponse, HttpResponse
import math
from datetime import datetime, timedelta

from .models import (
    Compra, Presentacion, Movimiento, Concepto, 
    ConfiguracionDecant, Perfume, Inventario, MovimientoInventario,
    PresentacionInsumo, ReservaInventario,
)
from catalogo.models import Perfume, FamiliaOlfativa
from .forms import (
    CompraForm,
    CompraProcesarForm,
    PresentacionForm,
    PresentacionInsumoFormSet,
    PresentacionBatchForm,
    MovimientoForm,
    ConfiguracionDecantForm,
    ReporteForm,
    InventarioForm,
    AjusteInventarioForm,
    AbrirBotellaForm,
    MovimientoInventarioCorreccionForm,
)
from .utils import get_balance, get_resumen_mensual


# ============================================================
# DASHBOARD PRINCIPAL
# ============================================================

@staff_member_required
def dashboard(request):
    """Dashboard: números del mes y lo que hay que atender hoy."""
    from django.db.models import F

    from apartados.models import PedidoApartado
    from tienda.models import PedidoOnline

    resumen_mes = get_resumen_mensual()

    ultimos_movimientos = Movimiento.objects.filter(
        estado='confirmado'
    ).select_related('concepto')[:8]

    compras_pendientes = Compra.objects.filter(estado='en_proceso').count()

    stock_bajo_qs = Inventario.objects.filter(
        activo=True, stock_minimo__gt=0, cantidad__lte=F("stock_minimo")
    ).exclude(categoria="regalo").order_by("cantidad", "nombre")

    pedidos_activos = PedidoApartado.objects.filter(estado__in=("abierto", "liquidado"))
    por_surtir = (
        pedidos_activos.filter(items__anulado=False, items__surtido=False).distinct().count()
    )
    listos_entregar = (
        pedidos_activos.filter(estado="liquidado")
        .exclude(items__anulado=False, items__surtido=False)
        .count()
    )
    pedidos_web = PedidoOnline.objects.filter(
        Q(estado__in=("pagado", "preparando", "sin_stock")) | Q(requiere_reembolso=True)
    ).count()
    reembolsos_pendientes = Movimiento.objects.filter(
        estado="pendiente", concepto__tipo="egreso"
    ).count()

    pendientes = [
        {
            "titulo": "Pedidos por surtir",
            "detalle": "Apartados sin existencia: revisa la lista de compras",
            "cantidad": por_surtir,
            "url": reverse("apartados:por_surtir"),
            "tono": "ambar",
        },
        {
            "titulo": "Listos para entregar",
            "detalle": "Pagados y con todo surtido",
            "cantidad": listos_entregar,
            "url": reverse("apartados:lista_pedidos") + "?estado=liquidado&surtido=completo",
            "tono": "verde",
        },
        {
            "titulo": "Pedidos web por atender",
            "detalle": "Pagados, en preparación o que requieren revisión",
            "cantidad": pedidos_web,
            "url": reverse("tienda:panel_lista"),
            "tono": "azul",
        },
        {
            "titulo": "Compras en proceso",
            "detalle": "Procésalas cuando llegue la mercancía",
            "cantidad": compras_pendientes,
            "url": reverse("contabilidad:compra_list") + "?estado=en_proceso",
            "tono": "azul",
        },
        {
            "titulo": "Reembolsos pendientes",
            "detalle": "Egresos marcados como pendientes",
            "cantidad": reembolsos_pendientes,
            "url": reverse("contabilidad:movimiento_list") + "?estado=pendiente&tipo=egreso",
            "tono": "rojo",
        },
        {
            "titulo": "Inventario bajo",
            "detalle": "Artículos en o por debajo de su mínimo",
            "cantidad": stock_bajo_qs.count(),
            "url": reverse("contabilidad:inventario_list") + "?existencia=bajo",
            "tono": "rojo",
        },
    ]

    context = {
        'resumen_mes': resumen_mes,
        'hoy': timezone.localdate(),
        'ultimos_movimientos': ultimos_movimientos,
        'compras_pendientes': compras_pendientes,
        'stock_bajo': stock_bajo_qs.select_related("perfume")[:8],
        'pendientes': [p for p in pendientes if p["cantidad"]],
        'total_perfumes': Perfume.objects.filter(activo=True).count(),
    }

    return render(request, 'contabilidad/dashboard.html', context)


# ============================================================
# VISTAS DE COMPRAS
# ============================================================
@staff_member_required
def adquisicion_nueva(request):
    return render(request, 'contabilidad/compras/adquisicion_tipo.html')


@staff_member_required
def compra_list(request):
    """Lista de compras con filtros"""
    comprados = Perfume.objects.filter(compras__isnull=False).distinct()
    proveedores = Compra.objects.order_by().values_list('proveedor', flat=True).distinct()
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=['perfume__nombre', 'perfume__marca', 'proveedor', 'notas'],
                exactos=['pk'],
                placeholder='Perfume, proveedor, nota o # de compra',
            ),
            Opciones('estado', 'Estado', Compra.ESTADO_CHOICES, campo='estado', rapido=True),
            RangoFechas('fecha', 'Fecha de compra', campo='fecha_compra'),
            RangoNumero('costo', 'Costo total', campo='costo_total'),
            Opciones('proveedor', 'Proveedor', opciones_texto(proveedores), campo='proveedor'),
            filtro_marca(comprados, campo='perfume__marca'),
            Opciones('perfume', 'Perfume', opciones_perfume(comprados), campo='perfume'),
        ],
        ordenes=[
            ('recientes', 'Últimas registradas', ['-pk']),
            ('-fecha', 'Fecha: más reciente', ['-fecha_compra', '-pk']),
            ('fecha', 'Fecha: más antigua', ['fecha_compra', 'pk']),
            ('-costo', 'Mayor costo', ['-costo_total', '-pk']),
            ('costo', 'Menor costo', ['costo_total', '-pk']),
            ('perfume', 'Perfume A–Z', ['perfume__marca', 'perfume__nombre', '-pk']),
        ],
    )
    compras = filtros.aplicar(Compra.objects.select_related('perfume', 'movimiento_contable'))
    resumen = compras.order_by().aggregate(
        cantidad=Count('pk'), invertido=Sum('costo_total'), piezas=Sum('cantidad_comprada')
    )

    context = {
        'compras': filtros.paginar(compras, 30),
        'filtros': filtros,
        'total_compras': resumen['cantidad'],
        'total_invertido': resumen['invertido'] or 0,
        'total_piezas': resumen['piezas'] or 0,
        'compras_pendientes': Compra.objects.filter(estado='en_proceso').count(),
    }

    return render(request, 'contabilidad/compras/compra_list.html', context)


@staff_member_required
def compra_create(request):
    perfume_id = request.GET.get('perfume_id')

    initial = {}
    if perfume_id and Perfume.objects.filter(pk=perfume_id, activo=True).exists():
        initial['perfume'] = perfume_id

    if request.method == 'POST':
        form = CompraForm(request.POST)

        if form.is_valid():
            compra = form.save(commit=False)
            compra.costo_total = (
                compra.cantidad_comprada * compra.precio_unitario
            )
            compra.save()

            messages.success(
                request,
                f'Compra de perfume #{compra.id} creada correctamente.'
            )
            return redirect('contabilidad:compra_detail', pk=compra.pk)
    else:
        form = CompraForm(initial=initial)

    return render(request, 'contabilidad/compras/compra_form.html', {
        'form': form,
        'action': 'crear',
        'perfumes': Perfume.objects.filter(activo=True).order_by('marca', 'nombre'),
    })

@staff_member_required
def compra_update(request, pk):
    compra = get_object_or_404(Compra, pk=pk)

    if compra.estado == 'completada':
        messages.error(request, 'No se puede modificar una compra ya completada.')
        return redirect('contabilidad:compra_detail', pk=pk)

    if request.method == 'POST':
        form = CompraForm(request.POST, instance=compra)
        if form.is_valid():
            compra = form.save(commit=False)
            compra.costo_total = compra.cantidad_comprada * compra.precio_unitario
            compra.save()
            messages.success(request, f'Compra #{compra.id} actualizada correctamente.')
            return redirect('contabilidad:compra_detail', pk=compra.pk)
    else:
        form = CompraForm(instance=compra)

    return render(request, 'contabilidad/compras/compra_form.html', {
        'form': form,
        'action': 'editar',
        'compra': compra,
        'perfumes': Perfume.objects.filter(activo=True).order_by('marca', 'nombre'),
    })


@staff_member_required
def compra_detail(request, pk):
    """Detalle y confirmación de una compra."""

    compra = get_object_or_404(
        Compra.objects.select_related('perfume', 'movimiento_contable'),
        pk=pk
    )

    if request.method == 'POST':
        if compra.estado == 'completada':
            messages.warning(request, 'Esta compra ya fue procesada.')
            return redirect('contabilidad:compra_detail', pk=compra.pk)

        if compra.estado == 'cancelada':
            messages.error(request, 'No se puede procesar una compra cancelada.')
            return redirect('contabilidad:compra_detail', pk=compra.pk)

        try:
            compra.procesar_compra()

            messages.success(
                request,
                f'Compra #{compra.id} procesada correctamente. '
                f'Se creó el movimiento contable asociado.'
            )
        except ValueError as error:
            messages.error(request, str(error))
        except Exception as e:
            import traceback
            traceback.print_exc()   # <-- imprime el error completo en la consola del servidor
            messages.error(
                request,
                f'Error al procesar: {str(e)}'  # muestra el error real en pantalla
            )

        return redirect('contabilidad:compra_detail', pk=compra.pk)

    presentaciones = compra.perfume.presentaciones.filter(
        activo=True
    ).order_by('tipo', 'volumen_ml')

    return render(request, 'contabilidad/compras/compra_detail.html', {
        'compra': compra,
        'presentaciones': presentaciones,
        'puede_procesar': compra.estado == 'en_proceso',
    })


@staff_member_required
def compra_delete(request, pk):
    """Eliminar una compra (solo si está en proceso)"""
    compra = get_object_or_404(Compra, pk=pk)
    
    if compra.estado == 'completada':
        messages.error(request, ' No se puede eliminar una compra completada')
        return redirect('contabilidad:compra_detail', pk=pk)
    
    if request.method == 'POST':
        compra.delete()
        messages.success(request, ' Compra eliminada exitosamente')
        return redirect('contabilidad:compra_list')
    
    return render(request, 'confirmar_eliminar.html', {'compra': compra})


# ============================================================
# VISTAS DE PRESENTACIONES
# ============================================================

@staff_member_required
def presentacion_list(request):
    """Lista de presentaciones con filtros"""
    perfumes = Perfume.objects.filter(presentaciones__isnull=False).distinct()
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=['perfume__nombre', 'perfume__marca', 'perfume__inspirado_en', 'tipo'],
                exactos=['volumen_ml'],
                placeholder='Perfume, marca, tipo o tamaño (ej. yara decant 5ml)',
            ),
            Opciones('tipo', 'Tipo', Presentacion.TIPO_CHOICES, campo='tipo', rapido=True),
            Opciones('ml', 'Tamaño', opciones_volumen(Presentacion.objects.all()), campo='volumen_ml'),
            RangoNumero('precio', 'Precio', campo='precio'),
            # La existencia se calcula en Python: depende del volumen y las reservas
            Opciones(
                'existencia',
                'Existencia',
                [('sin', 'Agotado'), ('bajo', 'Quedan menos de 5'), ('suficiente', '5 o más')],
            ),
            Opciones(
                'activo',
                'Visibilidad',
                [('si', 'Activas', Q(activo=True)), ('no', 'Inactivas', Q(activo=False))],
                inicial=('si',),
            ),
            filtro_marca(perfumes, campo='perfume__marca'),
            Opciones('perfume', 'Perfume', opciones_perfume(perfumes), campo='perfume'),
            Opciones('genero', 'Género', Perfume.GENERO_CHOICES, campo='perfume__genero'),
            Opciones(
                'familia',
                'Familia olfativa',
                opciones_modelo(FamiliaOlfativa.objects.all()),
                campo='perfume__familia_olfativa',
            ),
            Interruptor('automatico', 'Precio automático', Q(precio_automatico=True)),
        ],
        ordenes=[
            # volumen_ml es texto: por longitud primero, 5 va antes que 10
            ('perfume', 'Perfume A–Z',
             ['perfume__marca', 'perfume__nombre', 'tipo', Length('volumen_ml'), 'volumen_ml']),
            ('precio', 'Menor precio', ['precio', 'pk']),
            ('-precio', 'Mayor precio', ['-precio', 'pk']),
            ('existencia', 'Menor existencia', ['perfume__marca', 'perfume__nombre', 'pk']),
            ('-existencia', 'Mayor existencia', ['perfume__marca', 'perfume__nombre', 'pk']),
        ],
    )
    presentaciones = list(
        filtros.aplicar(Presentacion.objects.select_related('perfume', 'inventario'))
    )
    unidades = unidades_disponibles(presentaciones)
    for p in presentaciones:
        p.unidades = unidades[p.pk]

    niveles = filtros['existencia'].valores
    if niveles:
        def nivel(cantidad):
            return 'sin' if cantidad <= 0 else 'bajo' if cantidad < 5 else 'suficiente'

        presentaciones = [p for p in presentaciones if nivel(p.unidades) in niveles]
    if filtros.orden == 'existencia':
        presentaciones.sort(key=lambda p: p.unidades)
    elif filtros.orden == '-existencia':
        presentaciones.sort(key=lambda p: -p.unidades)

    context = {
        'presentaciones': filtros.paginar(presentaciones, 50),
        'filtros': filtros,
        'total_presentaciones': len(presentaciones),
        'total_stock': sum(p.unidades for p in presentaciones),
    }

    return render(request, 'contabilidad/presentaciones/presentacion_list.html', context)


@staff_member_required
def presentacion_update(request, pk):
    presentacion = get_object_or_404(
        Presentacion.objects.select_related("perfume", "inventario"), pk=pk
    )
    form = PresentacionForm(request.POST or None, instance=presentacion)
    formset = PresentacionInsumoFormSet(request.POST or None, instance=presentacion)

    if request.method == "POST" and form.is_valid() and formset.is_valid():
        try:
            with transaction.atomic():
                form.save()
                formset.save()
        except ArticuloInventarioAmbiguo as e:
            form.add_error(None, str(e))
        else:
            messages.success(request, "Presentación actualizada.")
            return redirect("contabilidad:presentacion_list")

    return render(
        request,
        "contabilidad/presentacion_form.html",
        {
            "form": form,
            "formset": formset,
            "presentacion": presentacion,
        },
    )



@staff_member_required
def presentacion_batch_create(request):
    perfumes = Perfume.objects.filter(activo=True).order_by('marca', 'nombre')
    perfume_preseleccionado_id = request.GET.get('perfume_id')

    perfumes_sin_presentaciones = Perfume.objects.filter(
        activo=True,
        presentaciones__isnull=True,
    ).distinct()

    configuracion_decant = ConfiguracionDecant.get_config()

    if request.method == 'POST':
        perfume_id = request.POST.get('perfume')

        # Campos reales que se guardan en Presentacion.
        ids = request.POST.getlist('pres_id[]')
        tipos = request.POST.getlist('tipo[]')
        volumenes = request.POST.getlist('volumen_ml[]')
        precios = request.POST.getlist('precio[]')
        activos = request.POST.getlist('activo[]')
        eliminados = request.POST.getlist('eliminar[]')

        errores = []

        try:
            perfume = Perfume.objects.get(pk=perfume_id, activo=True)
        except (Perfume.DoesNotExist, ValueError, TypeError):
            perfume = None
            errores.append('Selecciona un perfume válido.')

        if not errores:
            # Solo permite eliminar presentaciones que correspondan al perfume seleccionado.
            if eliminados:
                Presentacion.objects.filter(
                    pk__in=eliminados,
                    perfume=perfume,
                ).delete()

            creadas = 0
            actualizadas = 0

            filas = zip(
                ids,
                tipos,
                volumenes,
                precios,
                activos,
            )

            for i, (pres_id, tipo, volumen, precio, activo) in enumerate(filas, start=1):
                volumen = str(volumen).strip()

                try:
                    volumen_val = int(volumen)

                    if volumen_val <= 0:
                        raise ValueError
                except (ValueError, TypeError):
                    errores.append(
                        f'Fila {i}: el volumen "{volumen}" debe ser un número entero mayor que cero.'
                    )
                    continue

                try:
                    precio_val = Decimal(str(precio).strip())

                    if precio_val < 0:
                        raise ValueError
                except (InvalidOperation, ValueError, TypeError):
                    errores.append(f'Fila {i}: el precio de venta no es válido.')
                    continue

                activo_val = activo == '1'

                if pres_id:
                    try:
                        presentacion = Presentacion.objects.get(
                            pk=pres_id,
                            perfume=perfume,
                        )

                        presentacion.tipo = tipo
                        presentacion.volumen_ml = volumen_val
                        presentacion.precio = precio_val
                        presentacion.activo = activo_val

                        # No se modifica precio_automatico aquí:
                        # el usuario puede haber editado manualmente el precio final.
                        presentacion.save()

                        actualizadas += 1

                    except Presentacion.DoesNotExist:
                        errores.append(
                            f'Fila {i}: la presentación seleccionada no pertenece a este perfume.'
                        )
                    except ArticuloInventarioAmbiguo as e:
                        errores.append(f"Fila {i}: {e}")

                else:
                    # No se guardan costos de bolsa, jeringa, líquido ni porcentaje.
                    # Solo se guarda el precio final de venta que quedó en la tabla.
                    try:
                        _, creada = Presentacion.objects.get_or_create(
                            perfume=perfume,
                            tipo=tipo,
                            volumen_ml=volumen_val,
                            defaults={
                                'precio': precio_val,
                                'activo': activo_val,
                                'precio_automatico': False,
                            },
                        )
                    except ArticuloInventarioAmbiguo as e:
                        errores.append(f"Fila {i}: {e}")
                        continue

                    if creada:
                        creadas += 1
                    else:
                        errores.append(
                            f'Fila {i}: ya existe una presentación de {volumen_val} ml '
                            f'con tipo "{tipo}".'
                        )

            if not errores:
                messages.success(
                    request,
                    f'✅ {creadas} presentación(es) creada(s) y '
                    f'{actualizadas} actualizada(s).'
                )
                return redirect('contabilidad:presentacion_list')

    else:
        errores = []

    return render(
        request,
        'contabilidad/presentaciones/presentacion_batch.html',
        {
            'perfumes': perfumes,
            'perfumes_sin_presentaciones': perfumes_sin_presentaciones,
            'configuracion_decant': configuracion_decant,
            'perfume_preseleccionado_id': perfume_preseleccionado_id,
            'errores': errores,
        },
    )


@staff_member_required
def presentacion_get_by_perfume(request):
    perfume_id = request.GET.get('perfume_id')

    if not perfume_id:
        return JsonResponse(
            {
                'error': 'Debes indicar un perfume.',
                'presentaciones': [],
            },
            status=400,
        )

    try:
        perfume = Perfume.objects.get(pk=perfume_id, activo=True)
    except (Perfume.DoesNotExist, ValueError, TypeError):
        return JsonResponse(
            {
                'error': 'Perfume no encontrado.',
                'presentaciones': [],
            },
            status=404,
        )

    presentaciones = []

    for presentacion in perfume.presentaciones.all().order_by('volumen_ml'):
        presentaciones.append({
            'id': presentacion.pk,
            'tipo': presentacion.tipo,
            'volumen_ml': presentacion.volumen_ml,
            'precio': str(presentacion.precio),
            'stock': presentacion.stock,
            'activo': presentacion.activo,
            'precio_automatico': presentacion.precio_automatico,
        })

    return JsonResponse({
        'presentaciones': presentaciones,
    })
import re
from django.template.loader import render_to_string
from xhtml2pdf import pisa



def _extraer_ml(volumen_str):
    """Extrae el número de ml de un texto como '3', '3 ml', '3ml'."""
    match = re.search(r'\d+', volumen_str or '')
    return int(match.group()) if match else None


def _filtros_lista_precios(request):
    perfumes = Perfume.objects.all()
    return ConjuntoFiltros(
        request,
        [
            Busqueda(campos=['nombre', 'marca', 'inspirado_en'], placeholder='Perfume o marca'),
            Opciones('categoria', 'Categoría', Perfume.CATEGORIA_CHOICES, campo='categoria'),
            Opciones('genero', 'Género', Perfume.GENERO_CHOICES, campo='genero'),
            filtro_marca(perfumes),
            Opciones(
                'familia_olfativa',
                'Familia olfativa',
                opciones_modelo(FamiliaOlfativa.objects.all()),
                campo='familia_olfativa',
            ),
            Opciones(
                'tipo',
                'Tiene presentación',
                Presentacion.TIPO_CHOICES,
                campo='presentaciones__tipo',
            ),
            Opciones(
                'activo',
                'Visibilidad',
                [
                    ('si', 'En el catálogo', Q(activo=True)),
                    ('no', 'Ocultos', Q(activo=False)),
                ],
            ),
        ],
        ordenes=[
            ('marca', 'Marca A–Z', ['marca', 'nombre', 'pk']),
            ('nombre', 'Nombre A–Z', ['nombre', 'marca', 'pk']),
            ('recientes', 'Más nuevos', ['-creado_en', '-pk']),
        ],
    )


@staff_member_required
def lista_precios_selector(request):
    """Paso 1: filtrar y seleccionar fragancias"""
    return render(
        request,
        'contabilidad/presentaciones/lista_precios.html',
        {'filtros': _filtros_lista_precios(request)},
    )


@staff_member_required
def lista_precios_pdf(request):
    """Paso 2: generar el PDF con las fragancias seleccionadas"""
    if request.method != 'POST':
        return redirect('contabilidad:lista_precios_selector')

    perfume_ids = request.POST.getlist('perfumes')
    if not perfume_ids:
        messages.error(request, 'Selecciona al menos una fragancia.')
        return redirect('contabilidad:lista_precios_selector')

    perfumes = (
        Perfume.objects.filter(pk__in=perfume_ids)
        .order_by('marca', 'nombre')
        .prefetch_related('presentaciones')
    )

    filas = []
    for perfume in perfumes:
        precios_decant = {3: '', 5: '', 10: ''}
        precio_original = ''

        for p in perfume.presentaciones.all():
            if p.tipo == 'decant':
                ml = _extraer_ml(p.volumen_ml)
                if ml in precios_decant:
                    precios_decant[ml] = p.precio_final
            elif p.tipo == 'original':
                precio_original = p.precio_final

        filas.append({
            'nombre': f'{perfume.marca} - {perfume.nombre}',
            'ml3': precios_decant[3],
            'ml5': precios_decant[5],
            'ml10': precios_decant[10],
            'original': precio_original,
        })

    context = {
        'filas': filas,
        'fecha': timezone.now().date(),
    }

    html = render_to_string('contabilidad/presentaciones/lista_precios_pdf.html', context)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="lista_precios.pdf"'

    pisa_status = pisa.CreatePDF(html, dest=response)
    if pisa_status.err:
        return HttpResponse('Error al generar el PDF', status=500)

    return response

@staff_member_required
def lista_precios_perfumes_json(request):
    """Devuelve perfumes filtrados en JSON para actualizar la tabla sin recargar"""
    perfumes = _filtros_lista_precios(request).aplicar(Perfume.objects.all())

    data = [{
        'id': p.id,
        'marca': p.marca,
        'nombre': p.nombre,
        'genero': p.get_genero_display(),
    } for p in perfumes]

    return JsonResponse({'perfumes': data})


@staff_member_required
def calcular_decants_ajax(request):
    try:
        precio_orig = Decimal(request.GET.get('precio', '0'))
        vol_orig = Decimal(request.GET.get('volumen', '100'))
    except:
        return JsonResponse({'error': 'Datos inválidos'}, status=400)

    config = ConfiguracionDecant.get_config()
    precio_por_ml = precio_orig / vol_orig

    decants = []
    for ml in [3, 5, 10]:
        costo_liquido = (precio_por_ml * Decimal(ml)).quantize(Decimal('0.01'))
        decants.append({
            'ml': ml,
            'costo_liquido': str(costo_liquido),
            'bolsa': str(config.bolsa_costo),
            'jeringa': str(config.jeringa_costo),
        })

    return JsonResponse({
        'decants': decants,
        'ganancia_default': str(config.porcentaje_ganancia),
        'redondeo': config.redondeo_terminacion
    })
# ============================================================
# VISTAS DE MOVIMIENTOS CONTABLES
# ============================================================

def _movimiento_tiene_origen(movimiento):
    return (
        hasattr(movimiento, "pago_apartado")
        or movimiento.compras_asociadas.exists()
        or hasattr(movimiento, "reembolso_pago_apartado")
        or hasattr(movimiento, "pago_online")
        or hasattr(movimiento, "comision_pago_online")
        or hasattr(movimiento, "reembolso_pago_online")
        or hasattr(movimiento, "envio_online")
    )


def _crear_reversion_movimiento(movimiento):
    if movimiento.estado != "confirmado":
        raise ValueError("Solo se pueden revertir movimientos confirmados.")
    if movimiento.corregido:
        raise ValueError("Este movimiento ya fue corregido.")
    tipo = "egreso" if movimiento.es_ingreso else "ingreso"
    nombre = "Reverso de ingreso" if movimiento.es_ingreso else "Reverso de egreso"
    concepto, _ = Concepto.objects.get_or_create(
        nombre=nombre,
        defaults={"tipo": tipo, "descripcion": "Contrapartida de una corrección."},
    )
    if concepto.tipo != tipo:
        raise ValueError(f'El concepto "{nombre}" debe ser de tipo {tipo}.')
    reverso = Movimiento.objects.create(
        fecha=timezone.localdate(),
        concepto=concepto,
        monto=movimiento.monto,
        cantidad=movimiento.cantidad,
        descripcion=f"Reverso del movimiento #{movimiento.pk}",
        estado="confirmado",
        movimiento_original=movimiento,
    )
    movimiento.corregido = True
    movimiento.save(update_fields=["corregido"])
    return reverso


@staff_member_required
def movimiento_list(request):
    """Lista de movimientos contables con filtros"""
    de_pedido = Q(pago_apartado__isnull=False) | Q(reembolso_pago_apartado__isnull=False)
    de_tienda = (
        Q(pago_online__isnull=False)
        | Q(comision_pago_online__isnull=False)
        | Q(reembolso_pago_online__isnull=False)
        | Q(envio_online__isnull=False)
    )
    # Subconsulta: un movimiento puede estar ligado a varias compras
    de_compra = Q(pk__in=Compra.objects.filter(movimiento_contable__isnull=False).values('movimiento_contable'))
    con_origen = de_pedido | de_tienda | de_compra

    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=['descripcion', 'concepto__nombre'],
                exactos=['pk'],
                placeholder='Descripción, concepto, folio o # de movimiento',
            ),
            Opciones('tipo', 'Tipo', Concepto.TIPO_CHOICES, campo='concepto__tipo', rapido=True),
            Opciones('estado', 'Estado', Movimiento.ESTADO_CHOICES, campo='estado', rapido=True),
            RangoFechas('fecha', 'Fecha', campo='fecha'),
            RangoNumero('monto', 'Monto', campo='monto'),
            Opciones(
                'concepto', 'Concepto', opciones_modelo(Concepto.objects.all()), campo='concepto'
            ),
            Opciones(
                'origen',
                'Origen',
                [
                    ('pedido', 'Pedidos apartados', de_pedido),
                    ('tienda', 'Tienda en línea', de_tienda),
                    ('compra', 'Compras', de_compra),
                    ('manual', 'Registro manual', ~con_origen),
                ],
            ),
            Opciones(
                'correccion',
                'Correcciones',
                [
                    ('sin', 'Sin corregir', Q(corregido=False, movimiento_original__isnull=True)),
                    ('corregido', 'Corregidos', Q(corregido=True)),
                    ('reemplazo', 'Son corrección de otro', Q(movimiento_original__isnull=False)),
                ],
            ),
        ],
        ordenes=[
            ('-fecha', 'Más recientes', ['-fecha', '-created_at', '-pk']),
            ('fecha', 'Más antiguos', ['fecha', 'created_at', 'pk']),
            ('-monto', 'Mayor monto', ['-monto', '-pk']),
            ('monto', 'Menor monto', ['monto', '-pk']),
            ('concepto', 'Concepto A–Z', ['concepto__nombre', '-fecha', '-pk']),
        ],
    )
    movimientos = filtros.aplicar(Movimiento.objects.select_related('concepto'))
    confirmado = Q(estado='confirmado')
    totales = movimientos.order_by().aggregate(
        cantidad=Count('pk'),
        ingresos=Sum('monto', filter=confirmado & Q(concepto__tipo='ingreso')),
        egresos=Sum('monto', filter=confirmado & Q(concepto__tipo='egreso')),
    )
    total_ingresos = totales['ingresos'] or 0
    total_egresos = totales['egresos'] or 0
    pagina = filtros.paginar(movimientos, 50)

    context = {
        'movimientos': pagina,
        'filtros': filtros,
        'total_movimientos': totales['cantidad'],
        'total_ingresos': total_ingresos,
        'total_egresos': total_egresos,
        'balance': total_ingresos - total_egresos,
        'movimientos_con_origen': set(
            Movimiento.objects.filter(con_origen, pk__in=[m.pk for m in pagina])
            .values_list('pk', flat=True)
        ),
    }

    return render(request, 'contabilidad/movimientos/movimiento_list.html', context)


@staff_member_required
def movimiento_create(request):
    """Crear un nuevo movimiento contable"""
    if request.method == 'POST':
        form = MovimientoForm(request.POST)
        if form.is_valid():
            movimiento = form.save()
            messages.success(request, f' Movimiento creado: {movimiento}')
            return redirect('contabilidad:movimiento_list')
    else:
        form = MovimientoForm()
    
    return render(request, 'contabilidad/movimientos/movimiento_form.html', {'form': form, 'action': 'crear'})


@staff_member_required
def movimiento_update(request, pk):
    """Actualizar un movimiento contable"""
    movimiento = get_object_or_404(
        Movimiento.objects.select_related("concepto"), pk=pk
    )

    if _movimiento_tiene_origen(movimiento):
        messages.error(
            request,
            "Este movimiento pertenece a un pago o compra; corrígelo desde su registro.",
        )
        return redirect("contabilidad:movimiento_list")
    if movimiento.corregido:
        messages.warning(request, "Este movimiento ya fue corregido.")
        return redirect('contabilidad:movimiento_list')
    if movimiento.estado == "cancelado":
        messages.warning(request, "No se puede editar un movimiento cancelado.")
        return redirect("contabilidad:movimiento_list")
    estado_original = movimiento.estado
    movimiento_id = movimiento.pk
    
    if request.method == 'POST':
        form = MovimientoForm(request.POST, instance=movimiento)
        if form.is_valid():
            try:
                with transaction.atomic():
                    if estado_original == "confirmado":
                        original = Movimiento.objects.get(pk=movimiento_id)
                        _crear_reversion_movimiento(original)
                        nuevo = form.save(commit=False)
                        nuevo.pk = None
                        nuevo._state.adding = True
                        nuevo.corregido = False
                        nuevo.movimiento_original = original
                        nuevo.save()
                    else:
                        form.save()
            except ValueError as error:
                messages.error(request, str(error))
                return redirect("contabilidad:movimiento_list")
            messages.success(
                request,
                "Corrección registrada en el historial."
                if estado_original == "confirmado"
                else "Movimiento actualizado.",
            )
            return redirect('contabilidad:movimiento_list')
    else:
        form = MovimientoForm(instance=movimiento)
    
    return render(request, 'contabilidad/movimientos/movimiento_form.html', {
        'form': form,
        'movimiento': movimiento,
        'action': 'editar'
    })


@staff_member_required
def movimiento_delete(request, pk):
    """Cancelar pendientes o compensar movimientos confirmados sin borrarlos."""
    movimiento = get_object_or_404(Movimiento, pk=pk)
    if _movimiento_tiene_origen(movimiento):
        messages.error(
            request,
            "Este movimiento pertenece a un pago o compra; corrígelo desde su registro.",
        )
        return redirect('contabilidad:movimiento_list')
    if movimiento.corregido:
        messages.warning(request, "Este movimiento ya fue corregido.")
        return redirect("contabilidad:movimiento_list")
    
    if request.method == 'POST':
        try:
            with transaction.atomic():
                if movimiento.estado == "confirmado":
                    _crear_reversion_movimiento(movimiento)
                    mensaje = "Se registró el movimiento compensatorio."
                else:
                    movimiento.estado = "cancelado"
                    movimiento.save(update_fields=["estado", "updated_at"])
                    mensaje = "El movimiento pendiente fue cancelado."
        except ValueError as error:
            messages.error(request, str(error))
            return redirect("contabilidad:movimiento_list")
        messages.success(request, mensaje)
        return redirect('contabilidad:movimiento_list')
    
    return render(
        request,
        "contabilidad/movimientos/movimiento_confirm_delete.html",
        {"movimiento": movimiento},
    )


# ============================================================
# VISTAS DE CONFIGURACIÓN
# ============================================================

@staff_member_required
def configuracion_edit(request):
    """Editar configuración de decants"""
    config = ConfiguracionDecant.get_config()
    
    if request.method == 'POST':
        form = ConfiguracionDecantForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, ' Configuración actualizada exitosamente')
            return redirect('contabilidad:dashboard')
    else:
        form = ConfiguracionDecantForm(instance=config)
    
    return render(request, 'contabilidad/configuracion_form.html', {'form': form})



@staff_member_required
def reportes(request):
    """Generación de reportes"""
    hoy = timezone.now().date()

    if request.GET.get('tipo'):
        return generar_reporte(request, request.GET)

    if request.method == 'POST':
        form = ReporteForm(request.POST)
        if form.is_valid():
            tipo_reporte = form.cleaned_data['tipo_reporte']
            formato = form.cleaned_data['formato']
            fecha_inicio = form.cleaned_data['fecha_inicio']
            fecha_fin = form.cleaned_data['fecha_fin']

            if formato == 'html':
                params = {
                    'tipo': tipo_reporte,
                    'inicio': fecha_inicio.strftime('%Y-%m-%d'),
                    'fin': fecha_fin.strftime('%Y-%m-%d'),
                }
                return generar_reporte(request, params)
            else:
                messages.info(request, f'Formato {formato} en desarrollo')
                return redirect('contabilidad:reportes')
    else:
        form = ReporteForm(initial={
            'fecha_inicio': hoy.replace(day=1),
            'fecha_fin': hoy
        })

    context = {
        'form': form,
        'hoy': hoy,
    }

    return render(request, 'contabilidad/reportes/reportes.html', context)


def generar_reporte(request, params):
    """Genera el reporte según los parámetros"""
    tipo = params.get('tipo')
    fecha_inicio = params.get('inicio')
    fecha_fin = params.get('fin')
    
    # Convertir fechas
    try:
        fecha_inicio = datetime.strptime(fecha_inicio, '%Y-%m-%d').date()
        fecha_fin = datetime.strptime(fecha_fin, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        hoy = timezone.now().date()
        fecha_inicio = hoy.replace(day=1)
        fecha_fin = hoy
    
    context = {
        'fecha_inicio': fecha_inicio,
        'fecha_fin': fecha_fin,
        'hoy': timezone.now().date(),
        'tipo_reporte': tipo,
    }
    
    if tipo == 'compras':
        compras = Compra.objects.filter(
            fecha_compra__range=[fecha_inicio, fecha_fin]
        ).select_related('perfume')
        
        context.update({
            'titulo': 'Reporte de Compras',
            'datos': compras,
            'totales': {
                'cantidad': compras.count(),
                'total': compras.aggregate(Sum('costo_total'))['costo_total__sum'] or 0,
            }
        })
        template = 'contabilidad/reportes/reporte_resultado.html'
    
    elif tipo == 'movimientos':
        movimientos = Movimiento.objects.filter(
            fecha__range=[fecha_inicio, fecha_fin],
            estado='confirmado'
        ).select_related('concepto')
        
        ingresos = movimientos.filter(concepto__tipo='ingreso').aggregate(Sum('monto'))['monto__sum'] or 0
        egresos = movimientos.filter(concepto__tipo='egreso').aggregate(Sum('monto'))['monto__sum'] or 0
        
        context.update({
            'titulo': 'Reporte de Movimientos',
            'datos': movimientos,
            'totales': {
                'ingresos': ingresos,
                'egresos': egresos,
                'balance': ingresos - egresos,
            }
        })
        template = 'contabilidad/reportes/reporte_resultado.html'
    
    elif tipo == 'inventario':
        presentaciones = list(
            Presentacion.objects.filter(activo=True)
            .select_related('perfume', 'inventario')
        )
        stock_bajo = [p for p in presentaciones if p.stock < 5]
        
        context.update({
            'titulo': 'Reporte de Inventario',
            'datos': presentaciones,
            'stock_bajo': stock_bajo,
            'totales': {
                'stock_total': sum(p.stock for p in presentaciones),
                'valor_total': 0,  # Calcular según tu lógica
            }
        })
        template = 'contabilidad/reportes/reporte_resultado.html'
    
    elif tipo == 'utilidades':
        movimientos = Movimiento.objects.filter(
            fecha__range=[fecha_inicio, fecha_fin],
            estado='confirmado'
        ).select_related('concepto')
        
        ingresos = movimientos.filter(concepto__tipo='ingreso')
        egresos = movimientos.filter(concepto__tipo='egreso')
        
        ingresos_por_concepto = ingresos.values('concepto__nombre').annotate(total=Sum('monto'))
        egresos_por_concepto = egresos.values('concepto__nombre').annotate(total=Sum('monto'))
        
        total_ingresos = ingresos.aggregate(Sum('monto'))['monto__sum'] or 0
        total_egresos = egresos.aggregate(Sum('monto'))['monto__sum'] or 0
        
        context.update({
            'titulo': 'Reporte de Utilidades',
            'datos': movimientos,
            'ingresos_por_concepto': ingresos_por_concepto,
            'egresos_por_concepto': egresos_por_concepto,
            'totales': {
                'ingresos': total_ingresos,
                'egresos': total_egresos,
                'utilidad': total_ingresos - total_egresos,
            }
        })
        template = 'contabilidad/reportes/reporte_resultado.html'
    
    else:
        context.update({
            'titulo': 'Reporte',
            'datos': []
        })
        template = 'contabilidad/reportes/reporte_resultado.html'
    
    return render(request, template, context)


CANTIDAD = DecimalField(max_digits=12, decimal_places=2)


def _inventario_con_disponible():
    """Artículos con `apartado` y `libre` calculados en una sola consulta."""
    reservado = Subquery(
        ReservaInventario.objects.filter(
            inventario=OuterRef("pk"), estado="activa", expira_en__gt=timezone.now()
        )
        .order_by()
        .values("inventario")
        .annotate(t=Sum("cantidad"))
        .values("t"),
        output_field=CANTIDAD,
    )
    return (
        Inventario.objects.select_related("perfume")
        .annotate(
            apartado=Coalesce(reservado, Value(Decimal("0"), output_field=CANTIDAD), output_field=CANTIDAD)
        )
        .annotate(libre=Cast(F("cantidad") - F("apartado"), CANTIDAD))
    )


@staff_member_required
def inventario_list(request):
    bajo = Q(stock_minimo__gt=0, libre__lte=F("stock_minimo"))
    perfumes = Perfume.objects.filter(inventarios__isnull=False).distinct()
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=["nombre", "descripcion", "perfume__nombre", "perfume__marca"],
                placeholder="Artículo, perfume o marca",
            ),
            Opciones(
                "categoria", "Categoría", Inventario.CATEGORIA_CHOICES, campo="categoria", rapido=True
            ),
            Opciones(
                "existencia",
                "Existencia",
                [
                    ("bajo", "Stock bajo", bajo),
                    ("agotado", "Agotado", Q(libre__lte=0)),
                    ("disponible", "Con disponible", Q(libre__gt=0)),
                    ("apartado", "Con unidades apartadas", Q(apartado__gt=0)),
                    ("sin_minimo", "Sin mínimo definido", Q(stock_minimo=0)),
                ],
            ),
            RangoNumero("cantidad", "Disponible", campo="libre", prefijo=""),
            Opciones("unidad", "Unidad", Inventario.UNIDAD_CHOICES, campo="unidad"),
            filtro_marca(perfumes, campo="perfume__marca"),
            Opciones(
                "activo",
                "Estado",
                [("si", "Activos", Q(activo=True)), ("no", "Inactivos", Q(activo=False))],
                inicial=("si",),
            ),
        ],
        ordenes=[
            ("nombre", "Nombre A–Z", ["nombre"]),
            ("libre", "Menor disponible", ["libre", "nombre"]),
            ("-libre", "Mayor disponible", ["-libre", "nombre"]),
            ("categoria", "Categoría", ["categoria", "nombre"]),
            ("recientes", "Últimos modificados", ["-updated_at", "nombre"]),
        ],
    )
    articulos = filtros.aplicar(
        _inventario_con_disponible().annotate(
            es_bajo=Case(When(bajo, then=Value(True)), default=Value(False))
        )
    )
    return render(
        request,
        "contabilidad/inventario/lista.html",
        {
            "articulos": filtros.paginar(articulos, 50),
            "filtros": filtros,
            "resumen": articulos.order_by().aggregate(
                cantidad=Count("pk"),
                bajos=Count("pk", filter=Q(es_bajo=True)),
                agotados=Count("pk", filter=Q(libre__lte=0)),
            ),
        },
    )


@staff_member_required
def inventario_create(request):
    form = InventarioForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            inv = form.save()
            inicial = form.cleaned_data.get("cantidad_inicial") or Decimal("0")
            if inicial > 0:
                registrar_movimiento(
                    inv.pk,
                    inicial,
                    "saldo_inicial",
                    tipo="ajuste",
                    nota="Saldo inicial",
                )
        messages.success(request, f'Artículo "{inv.nombre}" creado.')
        return redirect("contabilidad:inventario_list")
    return render(
        request,
        "contabilidad/inventario/form.html",
        {"form": form, "titulo": "Nuevo artículo"},
    )


@staff_member_required
def inventario_update(request, pk):
    inv = get_object_or_404(Inventario, pk=pk)
    form = InventarioForm(request.POST or None, instance=inv)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Artículo actualizado.")
        return redirect("contabilidad:inventario_list")
    return render(
        request,
        "contabilidad/inventario/form.html",
        {"form": form, "titulo": f"Editar: {inv.nombre}", "inv": inv},
    )


@staff_member_required
@transaction.atomic
def inventario_delete(request, pk):
    inv = get_object_or_404(
        Inventario.objects.select_for_update(), pk=pk
    )
    if request.method != "POST":
        return redirect("contabilidad:inventario_list")

    tiene_historial = inv.movimientos.exists()
    tiene_reservas = inv.reservas.exists()
    tiene_referencias = (
        inv.presentaciones.exists() or PresentacionInsumo.objects.filter(inventario=inv).exists()
    )
    se_puede_borrar = (
        not tiene_historial
        and not tiene_reservas
        and not tiene_referencias
        and inv.cantidad == 0
    )
    if se_puede_borrar:
        nombre = inv.nombre
        inv.delete()
        messages.success(request, f'Artículo "{nombre}" eliminado.')
    else:
        inv.activo = False
        inv.save(update_fields=["activo", "updated_at"])
        messages.warning(
            request,
            f'El artículo "{inv.nombre}" tiene stock, referencias o historial; '
            "se desactivó para conservar esos registros.",
        )
    return redirect("contabilidad:inventario_list")


@staff_member_required
def inventario_movimiento_correccion(request, pk):
    movimiento = get_object_or_404(
        MovimientoInventario.objects.select_related("inventario"), pk=pk
    )
    if movimiento.corregido:
        messages.warning(request, "Este movimiento ya fue corregido.")
        return redirect(f"{reverse('contabilidad:inventario_historial')}?inventario={movimiento.inventario_id}")

    form = MovimientoInventarioCorreccionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        cantidad = form.cleaned_data["cantidad"]
        nota = form.cleaned_data["nota"]
        try:
            with transaction.atomic():
                movimiento = MovimientoInventario.objects.select_for_update().get(pk=pk)
                if movimiento.corregido:
                    raise ValueError("Este movimiento ya fue corregido.")
                if movimiento.cantidad:
                    reverso = registrar_movimiento(
                        movimiento.inventario_id,
                        -movimiento.cantidad,
                        "correccion",
                        tipo="ajuste",
                        referencia_tipo=movimiento.referencia_tipo,
                        referencia_id=movimiento.referencia_id,
                        nota=f"Reverso del movimiento #{movimiento.pk}. {nota}",
                    )
                    reverso.movimiento_original = movimiento
                    reverso.save(update_fields=["movimiento_original"])
                if cantidad:
                    reemplazo = registrar_movimiento(
                        movimiento.inventario_id,
                        cantidad,
                        "correccion",
                        tipo="ajuste",
                        referencia_tipo=movimiento.referencia_tipo,
                        referencia_id=movimiento.referencia_id,
                        nota=f"Corrección del movimiento #{movimiento.pk}. {nota}",
                    )
                    reemplazo.movimiento_original = movimiento
                    reemplazo.save(update_fields=["movimiento_original"])
                movimiento.corregido = True
                movimiento.save(update_fields=["corregido"])
        except (SinExistencia, ValueError) as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Corrección registrada en el historial.")
            return redirect(
                f"{reverse('contabilidad:inventario_historial')}?inventario={movimiento.inventario_id}"
            )
    return render(
        request,
        "contabilidad/inventario/corregir_movimiento.html",
        {"form": form, "movimiento": movimiento},
    )


@staff_member_required
def inventario_ajuste(request, pk=None):
    form = AjusteInventarioForm(
        request.POST or None, initial={"inventario": pk} if pk else None
    )
    if request.method == "POST" and form.is_valid():
        inv = form.cleaned_data["inventario"]
        modo = form.cleaned_data["modo"]
        cant = form.cleaned_data["cantidad"]
        motivo = form.cleaned_data["motivo"]
        nota = form.cleaned_data["nota"]
        try:
            with transaction.atomic():
                if modo == "entrada":
                    delta, tipo = cant, "entrada"
                elif modo == "salida":
                    delta, tipo = -cant, "salida"
                else:
                    actual = (
                        Inventario.objects.select_for_update().get(pk=inv.pk).cantidad
                    )
                    delta, tipo = cant - actual, "ajuste"
                if delta == 0:
                    messages.info(request, "La cantidad ya coincide, no hubo cambios.")
                    return redirect("contabilidad:inventario_list")
                registrar_movimiento(inv.pk, delta, motivo, tipo=tipo, nota=nota)
        except SinExistencia as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f'Inventario de "{inv.nombre}" actualizado.')
            return redirect("contabilidad:inventario_list")
    return render(request, "contabilidad/inventario/ajuste.html", {"form": form})


@staff_member_required
def inventario_historial(request):
    en_uso = MovimientoInventario.objects.order_by()
    motivos = en_uso.values_list("motivo", flat=True).distinct()
    referencias = {"compra": "Compra", "pedido": "Pedido apartado", "pedido_online": "Pedido web", "regalo": "Regalo de promoción"}
    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(
                campos=[
                    "inventario__nombre",
                    "inventario__perfume__nombre",
                    "inventario__perfume__marca",
                    "motivo",
                    "nota",
                ],
                exactos=["pk", "referencia_id"],
                placeholder="Artículo, motivo, nota o # de referencia",
            ),
            Opciones(
                "sentido",
                "Entradas y salidas",
                [
                    ("entrada", "Suman", Q(cantidad__gt=0)),
                    ("salida", "Restan", Q(cantidad__lt=0)),
                ],
                rapido=True,
            ),
            Opciones("tipo", "Tipo", MovimientoInventario.TIPO_CHOICES, campo="tipo"),
            RangoFechas("fecha", "Fecha", campo="creado_en__date"),
            Opciones(
                "motivo",
                "Motivo",
                [(v, v.replace("_", " ").capitalize()) for v, _ in opciones_texto(motivos)],
                campo="motivo",
            ),
            Opciones(
                "referencia",
                "Origen",
                [(v, n, Q(referencia_tipo=v)) for v, n in referencias.items()]
                + [("manual", "Sin referencia", Q(referencia_tipo=""))],
            ),
            Opciones(
                "categoria",
                "Categoría",
                Inventario.CATEGORIA_CHOICES,
                campo="inventario__categoria",
            ),
            Opciones(
                "inventario",
                "Artículo",
                opciones_modelo(Inventario.objects.all()),
                campo="inventario",
            ),
            Interruptor("corregidos", "Solo corregidos", Q(corregido=True)),
        ],
        ordenes=[
            ("recientes", "Más recientes", ["-creado_en", "-id"]),
            ("antiguos", "Más antiguos", ["creado_en", "id"]),
            ("articulo", "Artículo A–Z", ["inventario__nombre", "-creado_en", "-id"]),
        ],
    )
    movimientos = filtros.aplicar(MovimientoInventario.objects.select_related("inventario"))
    return render(
        request,
        "contabilidad/inventario/historial.html",
        {"page": filtros.paginar(movimientos, 50), "filtros": filtros},
    )


@staff_member_required
def inventario_abrir_botella(request):
    form = AbrirBotellaForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        perfume = form.cleaned_data["perfume"]
        n = form.cleaned_data["botellas"]
        ml = form.cleaned_data["ml_por_botella"]
        nota = form.cleaned_data["nota"] or "Botella abierta para decants"
        try:
            abrir_botella(perfume, ml, nota=nota, botellas=n)
        except (SinExistencia, ArticuloInventarioAmbiguo) as e:
            messages.error(request, str(e))
        else:
            messages.success(
                request,
                f"{n} botella(s) de {perfume.nombre} abiertas: +{n * ml} ml de líquido.",
            )
            return redirect("contabilidad:inventario_list")
    return render(request, "contabilidad/inventario/abrir_botella.html", {"form": form})
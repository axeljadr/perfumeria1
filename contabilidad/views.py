from django.shortcuts import render, redirect, get_object_or_404 
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum, Q
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.db import transaction
from django.urls import reverse

from .servicios_inventario import (
    ArticuloInventarioAmbiguo,
    abrir_botella,
    registrar_movimiento,
    obtener_articulo,
    SinExistencia,
)
from django.utils import timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from django.http import JsonResponse, HttpResponse
import math
from datetime import datetime, timedelta

from .models import (
    Compra, Presentacion, Movimiento, Concepto, 
    ConfiguracionDecant, Perfume, Inventario, MovimientoInventario,
    PresentacionInsumo,
)
from catalogo.models import Perfume, FamiliaOlfativa
from .forms import (
    CompraForm,
    CompraProcesarForm,
    PresentacionForm,
    PresentacionInsumoFormSet,
    PresentacionBatchForm,
    MovimientoForm,
    MovimientoFiltroForm,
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

@login_required
def dashboard(request):
    """Dashboard principal de gestión"""
    # Balance general
    balance = get_balance()
    resumen_mes = get_resumen_mensual()
    
    # Últimos movimientos
    ultimos_movimientos = Movimiento.objects.filter(
        estado='confirmado'
    ).select_related('concepto')[:10]
    
    # Últimas compras
    ultimas_compras = Compra.objects.filter(
        estado='completada'
    ).select_related('perfume')[:5]
    
    # Compras pendientes
    compras_pendientes = Compra.objects.filter(
        estado='en_proceso'
    ).count()
    
    stock_bajo = [
        presentacion
        for presentacion in Presentacion.objects.filter(
            activo=True
        ).select_related("perfume", "inventario")
        if presentacion.stock < 5
    ][:10]
    
    # Totales
    total_perfumes = Perfume.objects.filter(activo=True).count()
    total_presentaciones = Presentacion.objects.filter(activo=True).count()
    
    context = {
        'balance': balance,
        'resumen_mes': resumen_mes,
        'ultimos_movimientos': ultimos_movimientos,
        'ultimas_compras': ultimas_compras,
        'compras_pendientes': compras_pendientes,
        'stock_bajo': stock_bajo,
        'total_perfumes': total_perfumes,
        'total_presentaciones': total_presentaciones,
    }
    
    return render(request, 'contabilidad/dashboard.html', context)


# ============================================================
# VISTAS DE COMPRAS
# ============================================================
@login_required
def adquisicion_nueva(request):
    return render(request, 'contabilidad/compras/adquisicion_tipo.html')


@login_required
def compra_list(request):
    """Lista de compras con filtros"""
    compras = Compra.objects.select_related('perfume', 'movimiento_contable').all()
    
    # Filtros
    estado = request.GET.get('estado')
    if estado:
        compras = compras.filter(estado=estado)
    
    perfume_id = request.GET.get('perfume')
    if perfume_id:
        compras = compras.filter(perfume_id=perfume_id)
    
    fecha_inicio = request.GET.get('fecha_inicio')
    if fecha_inicio:
        compras = compras.filter(fecha_compra__gte=fecha_inicio)
    
    fecha_fin = request.GET.get('fecha_fin')
    if fecha_fin:
        compras = compras.filter(fecha_compra__lte=fecha_fin)
    
    context = {
        'compras': compras,
        'perfumes': Perfume.objects.filter(activo=True),
        'total_compras': compras.count(),
        'total_invertido': compras.aggregate(Sum('costo_total'))['costo_total__sum'] or 0,
    }
    
    return render(request, 'contabilidad/compras/compra_list.html', context)


@login_required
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

@login_required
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


@login_required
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


@login_required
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

@login_required
def presentacion_list(request):
    """Lista de presentaciones con filtros"""
    presentaciones = Presentacion.objects.select_related('perfume', 'inventario').filter(activo=True)
    
    perfume_id = request.GET.get('perfume')
    if perfume_id:
        presentaciones = presentaciones.filter(perfume_id=perfume_id)
    
    tipo = request.GET.get('tipo')
    if tipo:
        presentaciones = presentaciones.filter(tipo=tipo)
    
    presentaciones = list(presentaciones)
    context = {
        'presentaciones': presentaciones,
        'perfumes': Perfume.objects.filter(activo=True),
        'total_stock': sum(p.stock for p in presentaciones),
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



@login_required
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


@login_required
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


@login_required
def lista_precios_selector(request):
    """Paso 1: filtrar y seleccionar fragancias"""
    perfumes = Perfume.objects.all().order_by('marca', 'nombre')

    genero = request.GET.get('genero')
    if genero:
        perfumes = perfumes.filter(genero=genero)

    familia_id = request.GET.get('familia_olfativa')
    if familia_id:
        perfumes = perfumes.filter(familia_olfativa_id=familia_id)

    marca = request.GET.get('marca')
    if marca:
        perfumes = perfumes.filter(marca__icontains=marca)

    nombre = request.GET.get('nombre')
    if nombre:
        perfumes = perfumes.filter(nombre__icontains=nombre)

    context = {
        'perfumes': perfumes,
        'familias': FamiliaOlfativa.objects.all().order_by('nombre'),
        'generos': Perfume.GENERO_CHOICES,
    }
    return render(request, 'contabilidad/presentaciones/lista_precios.html', context)


@login_required
def lista_precios_pdf(request):
    """Paso 2: generar el PDF con las fragancias seleccionadas"""
    if request.method != 'POST':
        return redirect('contabilidad:lista_precios_selector')

    perfume_ids = request.POST.getlist('perfumes')
    if not perfume_ids:
        messages.error(request, 'Selecciona al menos una fragancia.')
        return redirect('contabilidad:lista_precios_selector')

    perfumes = Perfume.objects.filter(pk__in=perfume_ids).order_by('marca', 'nombre')

    filas = []
    for perfume in perfumes:
        precios_decant = {3: '', 5: '', 10: ''}
        precio_original = ''

        for p in perfume.presentaciones.all():
            if p.tipo == 'decant':
                ml = _extraer_ml(p.volumen_ml)
                if ml in precios_decant:
                    precios_decant[ml] = p.precio
            elif p.tipo == 'original':
                precio_original = p.precio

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

@login_required
def lista_precios_perfumes_json(request):
    """Devuelve perfumes filtrados en JSON para actualizar la tabla sin recargar"""
    perfumes = Perfume.objects.all().order_by('marca', 'nombre')

    genero = request.GET.get('genero')
    if genero:
        perfumes = perfumes.filter(genero=genero)

    familia_id = request.GET.get('familia_olfativa')
    if familia_id:
        perfumes = perfumes.filter(familia_olfativa_id=familia_id)

    marca = request.GET.get('marca')
    if marca:
        perfumes = perfumes.filter(marca__icontains=marca)

    nombre = request.GET.get('nombre')
    if nombre:
        perfumes = perfumes.filter(nombre__icontains=nombre)

    data = [{
        'id': p.id,
        'marca': p.marca,
        'nombre': p.nombre,
        'genero': p.get_genero_display(),
    } for p in perfumes]

    return JsonResponse({'perfumes': data})


@login_required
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


@login_required
def movimiento_list(request):
    """Lista de movimientos contables con filtros"""
    movimientos = Movimiento.objects.select_related('concepto').all()
    
    # Filtros
    filtro_form = MovimientoFiltroForm(request.GET)
    if filtro_form.is_valid():
        fecha_inicio = filtro_form.cleaned_data.get('fecha_inicio')
        if fecha_inicio:
            movimientos = movimientos.filter(fecha__gte=fecha_inicio)
        
        fecha_fin = filtro_form.cleaned_data.get('fecha_fin')
        if fecha_fin:
            movimientos = movimientos.filter(fecha__lte=fecha_fin)
        
        concepto = filtro_form.cleaned_data.get('concepto')
        if concepto:
            movimientos = movimientos.filter(concepto=concepto)
        
        tipo = filtro_form.cleaned_data.get('tipo')
        if tipo:
            movimientos = movimientos.filter(concepto__tipo=tipo)
        
        estado = filtro_form.cleaned_data.get('estado')
        if estado:
            movimientos = movimientos.filter(estado=estado)
    
    # Totales
    total_ingresos = movimientos.filter(concepto__tipo='ingreso', estado='confirmado').aggregate(Sum('monto'))['monto__sum'] or 0
    total_egresos = movimientos.filter(concepto__tipo='egreso', estado='confirmado').aggregate(Sum('monto'))['monto__sum'] or 0
    
    context = {
        'movimientos': movimientos,
        'filtro_form': filtro_form,
        'total_ingresos': total_ingresos,
        'total_egresos': total_egresos,
        'balance': total_ingresos - total_egresos,
        "movimientos_con_origen": set(
            Movimiento.objects.filter(
                Q(pago_apartado__isnull=False)
                | Q(compras_asociadas__isnull=False)
                | Q(reembolso_pago_apartado__isnull=False)
            ).values_list("pk", flat=True)
        ),
    }
    
    return render(request, 'contabilidad/movimientos/movimiento_list.html', context)


@login_required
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


@login_required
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


@login_required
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

@login_required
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



@login_required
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


@staff_member_required
def inventario_list(request):
    qs = Inventario.objects.select_related("perfume")
    q = request.GET.get("q", "").strip()
    categoria = request.GET.get("categoria", "")
    solo_bajo = request.GET.get("bajo") == "1"
    inactivos = request.GET.get("inactivos") == "1"

    if not inactivos:
        qs = qs.filter(activo=True)
    if q:
        qs = qs.filter(
            Q(nombre__icontains=q)
            | Q(perfume__nombre__icontains=q)
            | Q(perfume__marca__icontains=q)
        )
    if categoria:
        qs = qs.filter(categoria=categoria)

    filas = []
    for inv in qs:
        reservado = inv.reservado()
        disponible = inv.cantidad - reservado
        bajo = inv.stock_minimo > 0 and disponible <= inv.stock_minimo
        if solo_bajo and not bajo:
            continue
        filas.append(
            {"inv": inv, "reservado": reservado, "disponible": disponible, "bajo": bajo}
        )

    return render(
        request,
        "contabilidad/inventario/lista.html",
        {
            "filas": filas,
            "q": q,
            "categoria": categoria,
            "solo_bajo": solo_bajo,
            "inactivos": inactivos,
            "categorias": Inventario.CATEGORIA_CHOICES,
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
    qs = MovimientoInventario.objects.select_related("inventario")
    inv_id = request.GET.get("inventario", "")
    motivo = request.GET.get("motivo", "")
    if inv_id.isdigit():
        qs = qs.filter(inventario_id=inv_id)
    if motivo:
        qs = qs.filter(motivo=motivo)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    return render(
        request,
        "contabilidad/inventario/historial.html",
        {
            "page": page,
            "inventarios": Inventario.objects.order_by("nombre"),
            "inv_id": inv_id,
            "motivo": motivo,
            "motivos": (
                MovimientoInventario.objects.order_by()
                .values_list("motivo", flat=True)
                .distinct()
            ),
        },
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
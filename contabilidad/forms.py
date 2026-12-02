from django import forms
from django.utils import timezone
from .models import (
    Compra,
    Inventario,
    Presentacion,
    Movimiento,
    Concepto,
    ConfiguracionDecant,
    PresentacionInsumo
    
)
from catalogo.models import Perfume, Presentacion
from decimal import Decimal, InvalidOperation
from django.forms import inlineformset_factory
from .servicios_inventario import obtener_articulo


# ============================================================
# FORMULARIOS DE COMPRAS
# ============================================================

class CompraForm(forms.ModelForm):
    class Meta:
        model = Compra
        fields = [
            'perfume', 'proveedor', 'cantidad_comprada',
            'precio_unitario', 'fecha_compra', 'notas'
        ]
        widgets = {
            'perfume': forms.HiddenInput(),
            'fecha_compra': forms.DateInput(attrs={'type': 'date'}),
            'notas': forms.Textarea(
                attrs={'rows': 3, 'placeholder': 'Notas adicionales...'}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['perfume'].queryset = Perfume.objects.filter(activo=True)

        if not self.instance.pk:
            self.fields['fecha_compra'].initial = timezone.now().date()
    
    def clean(self):
        cleaned_data = super().clean()
        cantidad = cleaned_data.get('cantidad_comprada')
        precio_unitario = cleaned_data.get('precio_unitario')
        
        if cantidad and precio_unitario:
            # Calcular costo total automáticamente
            cleaned_data['costo_total'] = cantidad * precio_unitario
        
        return cleaned_data

class CompraProcesarForm(forms.Form):
    """Formulario para procesar una compra (confirmar)"""
    confirmar = forms.BooleanField(
        required=True,
        label='Confirmar procesamiento',
        help_text='Al procesar la compra se actualizará el inventario y se crearán los movimientos contables'
    )
    notas = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2}),
        label='Notas adicionales'
    )


class PresentacionForm(forms.ModelForm):
    """Formulario para gestionar presentaciones"""

    controlar_inventario = forms.BooleanField(
        required=False,
        label="Controlar con inventario",
        help_text='Originales usan "originales" del perfume; decants usan su líquido (ml).',
    )

    class Meta:
        model = Presentacion
        fields = [
            "tipo",
            "volumen_ml",
            "precio",
            "stock",
            "activo",
            "inventario",
            "consumo",
        ]
        widgets = {
            "volumen_ml": forms.TextInput(attrs={"placeholder": "Ej: 3, 5, 10, 100"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["inventario"].required = False
        self.fields["inventario"].queryset = Inventario.objects.filter(
            activo=True
        ).order_by("nombre")
        self.fields["consumo"].required = False
        if self.instance.pk:
            self.fields["controlar_inventario"].initial = bool(
                self.instance.inventario_id
            )
        for name, f in self.fields.items():
            if isinstance(f.widget, forms.CheckboxInput):
                f.widget.attrs["class"] = "form-check-input"
            elif isinstance(f.widget, forms.Select):
                f.widget.attrs["class"] = "form-select"
            else:
                f.widget.attrs["class"] = "form-control"

    def clean_volumen_ml(self):
        volumen = (self.cleaned_data.get("volumen_ml") or "").strip()
        try:
            int(volumen)
        except ValueError:
            raise forms.ValidationError("El volumen debe ser un número entero")
        return volumen

    def clean(self):
        data = super().clean()
        if not data.get("controlar_inventario"):
            return data
        tipo = data.get("tipo")
        if tipo == "decant":
            try:
                if Decimal(str(data.get("volumen_ml"))) <= 0:
                    raise InvalidOperation
            except InvalidOperation:
                self.add_error(
                    "volumen_ml", "Volumen inválido para ligar al inventario."
                )
        elif tipo != "original":
            # set / miniatura / otro: el artículo se elige a mano
            if not data.get("inventario"):
                self.add_error(
                    "inventario", "Elige el artículo de inventario (Avanzado)."
                )
            if not data.get("consumo") or data["consumo"] <= 0:
                self.add_error("consumo", "Indica cuánto consume cada unidad vendida.")
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        if not self.cleaned_data.get("controlar_inventario"):
            obj.inventario = None
        elif obj.tipo == "original":
            obj.inventario = obtener_articulo(obj.perfume, "original")
            obj.consumo = Decimal("1")
        elif obj.tipo == "decant":
            obj.inventario = obtener_articulo(obj.perfume, "liquido")
            obj.consumo = Decimal(str(obj.volumen_ml))
        elif obj.consumo is None:
            obj.consumo = Decimal("1")
        # Si el precio se edita a mano deja de ser el calculado automáticamente
        if "precio" in self.changed_data:
            obj.precio_automatico = False
        if commit:
            obj.save()
        return obj

class PresentacionBatchForm(forms.Form):
    """Formulario para crear múltiples presentaciones a la vez"""
    perfume = forms.ModelChoiceField(
        queryset=Perfume.objects.filter(activo=True),
        label='Perfume'
    )
    precios = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 4}),
        help_text='Ingresa los precios en el formato: ml:precio (uno por línea)<br>Ejemplo:<br>3:45<br>5:60<br>10:105<br>100:650'
    )
    stock_inicial = forms.IntegerField(
        initial=0,
        required=False,
        label='Stock inicial (opcional)'
    )
    
    def clean_precios(self):
        data = self.cleaned_data.get('precios')
        lineas = data.strip().split('\n')
        precios = {}
        
        for linea in lineas:
            if ':' not in linea:
                raise forms.ValidationError(f'Formato incorrecto en: "{linea}". Usa ml:precio')
            try:
                ml, precio = linea.split(':')
                ml = int(ml.strip())
                precio = float(precio.strip())
                precios[ml] = precio
            except ValueError:
                raise forms.ValidationError(f'Error en: "{linea}". Asegúrate de usar números válidos')
        
        if not precios:
            raise forms.ValidationError('Debes ingresar al menos un precio')
        
        return precios

class PresentacionInsumoForm(forms.ModelForm):
    class Meta:
        model = PresentacionInsumo
        fields = ["inventario", "cantidad"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["inventario"].queryset = (
            Inventario.objects.filter(activo=True)
            .exclude(categoria__in=["original", "liquido"])
            .order_by("nombre")
        )
        self.fields["inventario"].widget.attrs["class"] = "form-select"
        self.fields["cantidad"].widget.attrs["class"] = "form-control"


PresentacionInsumoFormSet = inlineformset_factory(
    Presentacion,
    PresentacionInsumo,
    form=PresentacionInsumoForm,
    extra=3,
    can_delete=True,
)


# ============================================================
# FORMULARIOS DE CONTABILIDAD
# ============================================================

class MovimientoForm(forms.ModelForm):
    """Formulario para crear movimientos contables"""
    
    class Meta:
        model = Movimiento
        fields = ['fecha', 'concepto', 'monto', 'cantidad', 'descripcion', 'estado']
        widgets = {
            'fecha': forms.DateInput(attrs={'type': 'date'}),
            'descripcion': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Descripción del movimiento...'}),
        }
        labels = {
            'fecha': 'Fecha',
            'concepto': 'Concepto',
            'monto': 'Monto ($)',
            'cantidad': 'Cantidad',
            'descripcion': 'Descripción',
            'estado': 'Estado',
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['concepto'].queryset = Concepto.objects.all()
        if not self.instance.pk:
            self.fields['fecha'].initial = timezone.now().date()
            self.fields['estado'].initial = 'confirmado'


class MovimientoFiltroForm(forms.Form):
    """Formulario para filtrar movimientos"""
    fecha_inicio = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}),
        label='Fecha inicio'
    )
    fecha_fin = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}),
        label='Fecha fin'
    )
    concepto = forms.ModelChoiceField(
        queryset=Concepto.objects.all(),
        required=False,
        label='Concepto'
    )
    tipo = forms.ChoiceField(
        choices=[('', 'Todos')] + Concepto.TIPO_CHOICES,
        required=False,
        label='Tipo'
    )
    estado = forms.ChoiceField(
        choices=[('', 'Todos')] + Movimiento.ESTADO_CHOICES,
        required=False,
        label='Estado'
    )


# ============================================================
# FORMULARIOS DE CONFIGURACIÓN
# ============================================================

class ConfiguracionDecantForm(forms.ModelForm):
    """Formulario para configurar los decants"""
    
    class Meta:
        model = ConfiguracionDecant
        fields = ['bolsa_costo', 'jeringa_costo', 'porcentaje_ganancia', 'redondeo_terminacion']
        labels = {
            'bolsa_costo': 'Costo de bolsa ($)',
            'jeringa_costo': 'Costo de jeringa ($)',
            'porcentaje_ganancia': 'Porcentaje de ganancia (%)',
            'redondeo_terminacion': 'Tipo de redondeo',
        }
        help_texts = {
            'bolsa_costo': 'Costo unitario de la bolsa para decant',
            'jeringa_costo': 'Costo unitario de la jeringa para decant',
            'porcentaje_ganancia': 'Porcentaje a agregar sobre el costo total',
            'redondeo_terminacion': 'Terminación para redondear los precios finales',
        }


# ============================================================
# FORMULARIOS DE REPORTES
# ============================================================

class ReporteForm(forms.Form):
    """Formulario para generar reportes"""
    TIPO_CHOICES = [
        ('compras', 'Reporte de Compras'),
        ('movimientos', 'Reporte de Movimientos'),
        ('inventario', 'Reporte de Inventario'),
        ('utilidades', 'Reporte de Utilidades'),
    ]
    FORMATO_CHOICES = [
        ('html', 'HTML'),
        ('pdf', 'PDF'),
        ('excel', 'Excel'),
    ]
    
    tipo_reporte = forms.ChoiceField(choices=TIPO_CHOICES, label='Tipo de reporte')
    formato = forms.ChoiceField(choices=FORMATO_CHOICES, label='Formato')
    fecha_inicio = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}),
        label='Fecha inicio'
    )
    fecha_fin = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}),
        label='Fecha fin'
    )
    
    def clean(self):
        cleaned_data = super().clean()
        fecha_inicio = cleaned_data.get('fecha_inicio')
        fecha_fin = cleaned_data.get('fecha_fin')
        
        if fecha_inicio and fecha_fin and fecha_inicio > fecha_fin:
            raise forms.ValidationError('La fecha de inicio no puede ser mayor a la fecha fin')
        
        return cleaned_data
    
def _estilo(form):
    for f in form.fields.values():
        if isinstance(f.widget, forms.CheckboxInput):
            f.widget.attrs["class"] = "form-check-input"
        elif isinstance(f.widget, forms.Select):
            f.widget.attrs["class"] = "form-select"
        else:
            f.widget.attrs["class"] = "form-control"


class InventarioForm(forms.ModelForm):
    cantidad_inicial = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=12,
        decimal_places=2,
        label="Cantidad inicial",
        help_text='Solo al crear. Se registra como "saldo inicial" en el historial.',
    )

    class Meta:
        model = Inventario
        fields = [
            "nombre",
            "categoria",
            "perfume",
            "unidad",
            "stock_minimo",
            "descripcion",
            "activo",
        ]
        widgets = {"descripcion": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["perfume"].queryset = Perfume.objects.order_by("marca", "nombre")
        self.fields["perfume"].required = False
        if self.instance.pk:
            del self.fields["cantidad_inicial"]
        _estilo(self)


class AjusteInventarioForm(forms.Form):
    MODO_CHOICES = [
        ("entrada", "Entrada (suma)"),
        ("salida", "Salida (resta)"),
        ("conteo", "Conteo físico (fijar cantidad real)"),
    ]
    MOTIVO_CHOICES = [
        ("compra_manual", "Compra / entrada"),
        ("muestra", "Muestra al público"),
        ("uso_interno", "Uso interno"),
        ("merma", "Merma / daño / pérdida"),
        ("ajuste", "Ajuste de inventario"),
    ]

    inventario = forms.ModelChoiceField(
        queryset=Inventario.objects.filter(activo=True).order_by("nombre"),
        label="Artículo",
    )
    modo = forms.ChoiceField(choices=MODO_CHOICES, label="Operación")
    cantidad = forms.DecimalField(
        min_value=0, max_digits=12, decimal_places=2, label="Cantidad"
    )
    motivo = forms.ChoiceField(choices=MOTIVO_CHOICES)
    nota = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _estilo(self)

    def clean(self):
        data = super().clean()
        if data.get("modo") in ("entrada", "salida") and data.get("cantidad") == 0:
            self.add_error("cantidad", "La cantidad debe ser mayor a 0.") 

class AbrirBotellaForm(forms.Form):
    perfume = forms.ModelChoiceField(queryset=Perfume.objects.none(), label='Perfume')
    botellas = forms.IntegerField(min_value=1, initial=1, label='Botellas a abrir')
    ml_por_botella = forms.DecimalField(
        min_value=1, max_digits=8, decimal_places=2, initial=100, label='ml por botella'
    )
    nota = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['perfume'].queryset = Perfume.objects.filter(activo=True).order_by('marca', 'nombre')
        self.fields['perfume'].label_from_instance = lambda p: f'{p.marca} — {p.nombre}'
        _estilo(self)
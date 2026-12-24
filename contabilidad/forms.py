from django import forms
from django.utils import timezone
from .models import (
    Aviso,
    Compra,
    Inventario,
    Presentacion,
    Movimiento,
    Concepto,
    ConfiguracionDecant,
    PresentacionInsumo,
    Promocion,
)
from catalogo.models import Perfume, Presentacion
from decimal import Decimal, InvalidOperation
from django.forms import inlineformset_factory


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

    class Meta:
        model = Presentacion
        fields = [
            "tipo",
            "volumen_ml",
            "precio",
            "activo",
            "inventario",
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
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        if obj.tipo not in ("original", "decant"):
            obj.inventario = self.cleaned_data.get("inventario")
        # Si el precio se edita a mano deja de ser el calculado automáticamente
        if "precio" in self.changed_data:
            obj.precio_automatico = False
        if commit:
            obj.save()
        return obj


class OfertaForm(forms.ModelForm):
    class Meta:
        model = Presentacion
        fields = ["precio_oferta"]

    def clean_precio_oferta(self):
        oferta = self.cleaned_data["precio_oferta"]
        if oferta is not None and not 0 < oferta < self.instance.precio:
            raise forms.ValidationError(
                f"La oferta debe ser mayor a $0 y menor al precio normal (${self.instance.precio})."
            )
        return oferta


class _VigenciaForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nombre in ("vigente_desde", "vigente_hasta"):
            self.fields[nombre].widget = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
            self.fields[nombre].help_text = "Opcional."
        for f in self.fields.values():
            if isinstance(f.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                f.widget.attrs["class"] = "form-check-input"
            elif isinstance(f.widget, forms.Select):
                f.widget.attrs["class"] = "form-select"
            else:
                f.widget.attrs["class"] = "form-control"

    def clean(self):
        data = super().clean()
        desde, hasta = data.get("vigente_desde"), data.get("vigente_hasta")
        if desde and hasta and hasta < desde:
            self.add_error("vigente_hasta", "Debe ser posterior a la fecha de inicio.")
        return data


class PromocionForm(_VigenciaForm):
    _regalo = [
        "ml_regalo", "cantidad_regalos", "maximo_regalos",
        "categoria_regalo", "perfume_regalo", "categoria_compra",
    ]
    campos_por_tipo = {
        "por_monto": ["monto_base", *_regalo],
        "por_original": _regalo,
        "descuento_total": ["monto_base", "descuento_tipo", "descuento_valor"],
        "descuento_perfume": ["descuento_valor", "perfumes"],
    }

    class Meta:
        model = Promocion
        fields = [
            "nombre", "tipo", "monto_base", "ml_regalo", "cantidad_regalos", "maximo_regalos",
            "categoria_regalo", "perfume_regalo", "categoria_compra", "descuento_tipo", "descuento_valor", "perfumes",
            "vigente_desde", "vigente_hasta", "activa",
        ]
        widgets = {"perfumes": forms.CheckboxSelectMultiple()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        perfumes = Perfume.objects.order_by("marca", "nombre")
        self.fields["perfumes"].queryset = perfumes
        self.fields["perfume_regalo"].queryset = perfumes
        self.fields["perfume_regalo"].empty_label = "Lo elige el cliente"
        for nombre in ("categoria_regalo", "categoria_compra"):
            self.fields[nombre].choices = [("", "Todas las categorías"), *Perfume.CATEGORIA_CHOICES]

    def clean(self):
        data = super().clean()
        tipo, valor = data.get("tipo"), data.get("descuento_valor")
        monto = data.get("monto_base")
        if tipo in Promocion.TIPOS_REGALO:
            if tipo == "por_monto" and monto is not None and monto < 1:
                self.add_error("monto_base", "Debe ser de al menos $1.")
            for campo in ("ml_regalo", "cantidad_regalos"):
                if data.get(campo) is not None and data[campo] <= 0:
                    self.add_error(campo, "Debe ser mayor a 0.")
        elif tipo:
            en_pesos = tipo == "descuento_total" and data.get("descuento_tipo") == "pesos"
            if valor is None or valor <= 0:
                self.add_error("descuento_valor", "Indica el descuento.")
            elif not en_pesos and valor >= 100:
                self.add_error("descuento_valor", "El porcentaje debe ser menor a 100.")
            elif en_pesos and monto is not None and valor >= monto:
                self.add_error("descuento_valor", "Debe ser menor al monto de compra.")
            if tipo == "descuento_total" and monto is not None and monto < 0:
                self.add_error("monto_base", "No puede ser negativo.")
            if tipo == "descuento_perfume" and not data.get("perfumes"):
                self.add_error("perfumes", "Marca al menos un perfume.")
        return data


class AvisoForm(_VigenciaForm):
    class Meta:
        model = Aviso
        fields = [
            "tipo", "titulo", "texto", "imagen", "enlace", "orden",
            "vigente_desde", "vigente_hasta", "activa",
        ]
        widgets = {
            "texto": forms.Textarea(attrs={"rows": 2}),
            "enlace": forms.TextInput(attrs={"list": "enlaces-sugeridos"}),
        }

    enlaces_sugeridos = [
        ("/?oferta=1&disponibilidad=existencia", "Ofertas"),
        ("/?categoria=arabe", "Perfumes árabes"),
        ("/?categoria=disenador", "Perfumes de diseñador"),
        ("/?categoria=nicho", "Perfumes nicho"),
        ("/", "Todo el catálogo"),
    ]

    def clean_imagen(self):
        imagen = self.cleaned_data["imagen"]
        # Solo una imagen recién subida trae content_type; pedir el tamaño de la guardada la descarga.
        if hasattr(imagen, "content_type") and imagen.size > 10 * 1024 * 1024:
            raise forms.ValidationError("La imagen pesa más de 10 MB. Expórtala más ligera.")
        return imagen

    def clean_enlace(self):
        enlace = self.cleaned_data["enlace"].strip()
        interno = enlace.startswith("/") and not enlace.startswith("//")
        if enlace and not interno and not enlace.startswith(("https://", "http://")):
            raise forms.ValidationError("Usa una ruta que empiece con / o una dirección https://")
        return enlace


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
    monto = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
    )
    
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


class MovimientoInventarioCorreccionForm(forms.Form):
    cantidad = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        label="Cantidad corregida (con signo)",
        help_text="Usa positivo para entradas y negativo para salidas.",
    )
    nota = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Motivo de la corrección",
    )

class AbrirBotellaForm(forms.Form):
    perfume = forms.ModelChoiceField(
        queryset=Perfume.objects.filter(
            inventarios__cantidad__gt=0
        ).distinct(),
        label='Perfume'
    )
    botellas = forms.IntegerField(min_value=1, initial=1, label='Botellas a abrir')
    ml_por_botella = forms.DecimalField(
        min_value=1, max_digits=8, decimal_places=2, initial=100, label='ml por botella'
    )
    nota = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['perfume'].queryset = Perfume.objects.filter(
            activo=True,
            inventarios__categoria="original",
            inventarios__unidad="unidad",
            inventarios__cantidad__gt=0,
        ).distinct().order_by('marca', 'nombre')
        self.fields['perfume'].label_from_instance = lambda p: f'{p.marca} — {p.nombre}'
        _estilo(self)
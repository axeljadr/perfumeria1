from django import forms
from django.db.models import Q
from decimal import Decimal
from .models import PedidoApartado, PedidoApartadoItem, PagoApartado
from catalogo.models import Presentacion


class PedidoApartadoForm(forms.ModelForm):
    class Meta:
        model = PedidoApartado
        fields = [
            "cliente_nombre",
            "cliente_telefono",
            "cliente_ref",
            "notas",
            "con_insumos",
            "aplicar_promociones",
        ]
        widgets = {
            "cliente_nombre": forms.TextInput(
                attrs={"placeholder": "Nombre completo del cliente"}
            ),
            "cliente_telefono": forms.TextInput(
                attrs={"placeholder": "WhatsApp / Teléfono"}
            ),
            "cliente_ref": forms.TextInput(
                attrs={"placeholder": "Facebook, Instagram, referido por..."}
            ),
            "notas": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Observaciones generales del pedido"}
            ),
            "con_insumos": forms.CheckboxInput(),
        }


class PedidoApartadoItemForm(forms.ModelForm):
    class Meta:
        model = PedidoApartadoItem
        fields = ['presentacion', 'cantidad', 'precio_unitario']
        widgets = {
            'presentacion': forms.Select(attrs={
                'class': 'presentacion-select-oculto'
            }),
            'cantidad': forms.NumberInput(attrs={
                'min': 1,
                'value': 1,
            }),
            'precio_unitario': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0',
                'placeholder': '0.00',
                'class': 'item-precio',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['presentacion'].queryset = (
            Presentacion.objects
            .filter(Q(activo=True) | Q(pk=self.instance.presentacion_id))
            .select_related('perfume')
            .order_by(
                'perfume__marca',
                'perfume__nombre',
                'volumen_ml',
            )
        )

PedidoApartadoItemFormSet = forms.inlineformset_factory(
    PedidoApartado,
    PedidoApartadoItem,
    form=PedidoApartadoItemForm,
    extra=0,
    can_delete=True,
    min_num=1,
    validate_min=True
)


class PagoApartadoForm(forms.ModelForm):
    monto = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=10,
        decimal_places=2,
    )

    class Meta:
        model = PagoApartado
        fields = ['fecha', 'monto', 'metodo', 'comprobante', 'observaciones']
        widgets = {
            'fecha': forms.DateInput(attrs={'type': 'date'}),
            'monto': forms.NumberInput(attrs={
                'step': '0.01', 'placeholder': '0.00'
            }),
            'observaciones': forms.Textarea(attrs={
                'rows': 2, 'placeholder': 'Opcional'
            }),
        }

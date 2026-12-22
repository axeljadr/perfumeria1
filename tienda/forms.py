import re

from django import forms

from .models import ESTADOS_MX


class CheckoutForm(forms.Form):
    nombre = forms.CharField(label="Nombre completo", max_length=150)
    email = forms.EmailField(label="Correo electrónico")
    telefono = forms.CharField(label="Teléfono (10 dígitos)", max_length=20)
    calle = forms.CharField(max_length=150)
    numero = forms.CharField(label="Número (ext/int)", max_length=20)
    colonia = forms.CharField(max_length=100)
    codigo_postal = forms.CharField(label="Código postal", max_length=5)
    ciudad = forms.CharField(max_length=100)
    estado_mx = forms.ChoiceField(label="Estado", choices=[("", "Selecciona…")] + ESTADOS_MX)
    referencias = forms.CharField(
        label="Referencias (opcional)",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Entre calles, color de fachada…"}),
    )
    acepta_terminos = forms.BooleanField(label="Acepto los términos y el aviso de privacidad")

    def clean_telefono(self):
        digitos = re.sub(r"\D", "", self.cleaned_data["telefono"])
        if len(digitos) == 12 and digitos.startswith("52"):
            digitos = digitos[2:]
        if len(digitos) != 10:
            raise forms.ValidationError("Escribe un teléfono de 10 dígitos.")
        return digitos

    def clean_codigo_postal(self):
        cp = self.cleaned_data["codigo_postal"].strip()
        if not re.fullmatch(r"\d{5}", cp):
            raise forms.ValidationError("El código postal debe tener 5 dígitos.")
        return cp

    def clean_nombre(self):
        return " ".join(self.cleaned_data["nombre"].split())


class GuiaManualForm(forms.Form):
    """Para entregas locales o guías compradas fuera de la API."""

    paqueteria = forms.CharField(max_length=50, required=False)
    guia = forms.CharField(label="Número de guía / referencia", max_length=100)
    url_rastreo = forms.URLField(label="URL de rastreo", required=False, max_length=500)
    costo = forms.DecimalField(label="Costo real del envío", min_value=0, decimal_places=2, required=False)

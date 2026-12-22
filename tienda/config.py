"""Lectura centralizada de credenciales y opciones de la tienda.

Primero busca el valor en settings.py y, si no existe, en las variables de
entorno. Así la app funciona sin tener que tocar settings.py para cada clave.
"""
import os

from django.conf import settings


def valor(nombre, default=""):
    return getattr(settings, nombre, None) or os.getenv(nombre) or default


def booleano(nombre, default=False):
    v = valor(nombre, "")
    if v == "":
        return default
    return str(v).lower() in ("1", "true", "si", "sí", "yes")


def site_url():
    """URL pública sin diagonal final, p. ej. https://arabesenreynosa.com"""
    return valor("SITE_URL", "https://arabesenreynosa.onrender.com").rstrip("/")


def mp_access_token():
    return valor("MP_ACCESS_TOKEN")


def mp_webhook_secret():
    return valor("MP_WEBHOOK_SECRET")


def mp_sandbox():
    return booleano("MP_SANDBOX", default=False)


def envia_api_key():
    return valor("ENVIA_API_KEY")


def envia_sandbox():
    return booleano("ENVIA_SANDBOX", default=True)


def email_staff():
    """Correos (separados por coma) que reciben avisos de nuevas ventas."""
    return [c.strip() for c in valor("TIENDA_EMAIL_STAFF").split(",") if c.strip()]

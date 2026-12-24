"""Cliente mínimo de la API REST de Mercado Pago (Checkout Pro).

Se usa `requests` directamente para no agregar dependencias y poder simular
las respuestas en los tests.
Docs: https://www.mercadopago.com.mx/developers/es/docs/checkout-pro
"""
import hashlib
import hmac
import logging
from decimal import Decimal

import requests
from django.urls import reverse

from . import config

logger = logging.getLogger(__name__)

API_URL = "https://api.mercadopago.com"
TIMEOUT = 15


class ErrorMercadoPago(Exception):
    pass


def _headers(idempotency_key=None):
    token = config.mp_access_token()
    if not token:
        raise ErrorMercadoPago("Falta configurar MP_ACCESS_TOKEN.")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    return headers


def _request(metodo, ruta, idempotency_key=None, **kwargs):
    try:
        respuesta = requests.request(
            metodo,
            f"{API_URL}{ruta}",
            headers=_headers(idempotency_key),
            timeout=TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as error:
        raise ErrorMercadoPago(f"No se pudo conectar con Mercado Pago: {error}") from error
    if respuesta.status_code >= 400:
        logger.error("Mercado Pago %s %s → %s %s", metodo, ruta, respuesta.status_code, respuesta.text)
        raise ErrorMercadoPago(f"Mercado Pago respondió {respuesta.status_code}.")
    return respuesta.json()


def crear_preferencia(pedido):
    """Crea la preferencia de pago y devuelve (preference_id, url_de_pago)."""
    base = config.site_url()
    items = [
        {
            "id": str(item.presentacion_id),
            "title": item.descripcion[:250],
            "quantity": item.cantidad,
            "unit_price": float(item.precio_unitario),
            "currency_id": "MXN",
        }
        for item in pedido.items.all()
    ]
    if pedido.descuento > 0:
        # MP no acepta renglones negativos: se cobra un solo renglón ya descontado.
        items = [
            {
                "id": pedido.folio,
                "title": f"Pedido {pedido.folio} ({pedido.descuento_nombre})"[:250],
                "quantity": 1,
                "unit_price": float(pedido.subtotal - pedido.descuento),
                "currency_id": "MXN",
            }
        ]
    if pedido.costo_envio > 0:
        items.append(
            {
                "id": "envio",
                "title": f"Envío ({pedido.get_metodo_envio_display()})",
                "quantity": 1,
                "unit_price": float(pedido.costo_envio),
                "currency_id": "MXN",
            }
        )

    nombre, _, apellido = pedido.nombre.partition(" ")
    cuerpo = {
        "items": items,
        "payer": {
            "name": nombre,
            "surname": apellido,
            "email": pedido.email,
            "phone": {"number": pedido.telefono},
        },
        "external_reference": str(pedido.token_publico),
        "back_urls": {
            "success": base + reverse("tienda:pago_retorno", args=["exito"]),
            "pending": base + reverse("tienda:pago_retorno", args=["pendiente"]),
            "failure": base + reverse("tienda:pago_retorno", args=["fallo"]),
        },
        "auto_return": "approved",
        "notification_url": base + reverse("tienda:webhook_mercadopago"),
        "statement_descriptor": "ARABES REYNOSA",
        "metadata": {"folio": pedido.folio},
    }
    if pedido.expira_en:
        # El link de pago vence junto con la reserva de inventario.
        cuerpo["expires"] = True
        cuerpo["expiration_date_to"] = pedido.expira_en.isoformat(timespec="milliseconds")

    datos = _request(
        "POST",
        "/checkout/preferences",
        idempotency_key=f"pref-{pedido.token_publico}",
        json=cuerpo,
    )
    url = datos.get("sandbox_init_point") if config.mp_sandbox() else datos.get("init_point")
    return datos["id"], url or datos.get("init_point")


def obtener_pago(payment_id):
    return _request("GET", f"/v1/payments/{payment_id}")


def buscar_pagos(external_reference):
    """Pagos asociados a un pedido (útil si un webhook nunca llegó)."""
    datos = _request(
        "GET",
        "/v1/payments/search",
        params={"external_reference": external_reference, "sort": "date_created", "criteria": "desc"},
    )
    return datos.get("results") or []


def reembolsar(payment_id):
    """Reembolso total. Idempotente del lado de Mercado Pago por la llave."""
    return _request(
        "POST",
        f"/v1/payments/{payment_id}/refunds",
        idempotency_key=f"refund-{payment_id}",
        json={},
    )


def comision_de(pago_mp):
    return sum(
        (Decimal(str(f.get("amount", 0))) for f in pago_mp.get("fee_details") or []),
        Decimal("0"),
    )


def firma_valida(request, data_id):
    """Valida el header x-signature del webhook.

    Plantilla oficial: "id:{data.id};request-id:{x-request-id};ts:{ts};"
    firmada con HMAC-SHA256 usando la clave secreta del webhook.
    """
    secreto = config.mp_webhook_secret()
    if not secreto:
        logger.error("Webhook de Mercado Pago recibido sin MP_WEBHOOK_SECRET configurado.")
        return False

    firma = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")
    partes = dict(
        p.strip().split("=", 1) for p in firma.split(",") if "=" in p
    )
    ts, v1 = partes.get("ts"), partes.get("v1")
    if not ts or not v1:
        return False

    data_id = str(data_id or "")
    if data_id.isalnum():
        data_id = data_id.lower()

    manifiesto = ""
    if data_id:
        manifiesto += f"id:{data_id};"
    if request_id:
        manifiesto += f"request-id:{request_id};"
    manifiesto += f"ts:{ts};"

    esperado = hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, v1)

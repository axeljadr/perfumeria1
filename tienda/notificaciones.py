"""Correos al cliente y al staff. Un fallo de correo nunca rompe el flujo de pago."""
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string

from . import config

logger = logging.getLogger(__name__)


def _enviar(asunto, plantilla, destinatarios, contexto):
    destinatarios = [d for d in destinatarios if d]
    if not destinatarios:
        return
    contexto = {"site_url": config.site_url(), **contexto}
    try:
        send_mail(
            subject=asunto,
            message=render_to_string(f"tienda/emails/{plantilla}.txt", contexto),
            html_message=render_to_string(f"tienda/emails/{plantilla}.html", contexto),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=destinatarios,
        )
    except Exception:  # el correo es secundario al pedido
        logger.exception("No se pudo enviar el correo '%s' a %s", asunto, destinatarios)


def pago_confirmado(pedido):
    _enviar(
        f"Recibimos tu pago — pedido {pedido.folio}",
        "pago_confirmado",
        [pedido.email],
        {"pedido": pedido},
    )


def pedido_enviado(pedido):
    _enviar(
        f"Tu pedido {pedido.folio} va en camino",
        "pedido_enviado",
        [pedido.email],
        {"pedido": pedido, "envio": getattr(pedido, "envio", None)},
    )


def pedido_entregado(pedido):
    _enviar(
        f"Pedido {pedido.folio} entregado",
        "pedido_entregado",
        [pedido.email],
        {"pedido": pedido},
    )


def aviso_staff(pedido, motivo):
    _enviar(
        f"[Tienda] {motivo} — {pedido.folio}",
        "aviso_staff",
        config.email_staff(),
        {"pedido": pedido, "motivo": motivo},
    )

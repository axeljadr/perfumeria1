"""Cotización y guías de paquetería.

Las vistas solo usan `opciones_envio()` y `generar_guia()`. Para cambiar de
proveedor (p. ej. Skydropx) basta con reemplazar las funciones `_envia_*`.
Docs Envia.com: https://docs.envia.com
"""
import hashlib
import logging
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, Decimal

import requests
from django.core.cache import cache

from . import config
from .models import ConfiguracionTienda

logger = logging.getLogger(__name__)

TIMEOUT = 20
CACHE_SEGUNDOS = 15 * 60


class ErrorPaqueteria(Exception):
    pass


@dataclass
class OpcionEnvio:
    id: str
    metodo: str  # "local" | "paqueteria"
    paqueteria: str
    servicio: str
    descripcion: str
    costo: str  # lo que se le cobra al cliente (str para poder guardarlo en sesión)
    costo_cotizado: str  # lo que cuesta realmente
    dias: str = ""

    @property
    def costo_decimal(self):
        return Decimal(self.costo)

    def a_dict(self):
        return asdict(self)


def _base_url():
    return "https://api-test.envia.com" if config.envia_sandbox() else "https://api.envia.com"


def _paquete(conf, lineas):
    gramos = conf.peso_caja_g + sum(
        conf.peso_presentacion_g(l.presentacion) * l.cantidad for l in lineas
    )
    kg = (Decimal(gramos) / Decimal(1000)).quantize(Decimal("0.1"), rounding=ROUND_CEILING)
    valor = sum((l.subtotal for l in lineas), Decimal("0"))
    return {
        "content": "Perfumes",
        "amount": 1,
        "type": "box",
        "weight": float(max(kg, Decimal("0.1"))),
        "weightUnit": "KG",
        "lengthUnit": "CM",
        "insurance": 0,
        "declaredValue": float(valor),
        "dimensions": {
            "length": conf.caja_largo_cm,
            "width": conf.caja_ancho_cm,
            "height": conf.caja_alto_cm,
        },
    }


def _origen(conf):
    return {
        "name": conf.origen_nombre,
        "company": conf.origen_nombre,
        "email": conf.origen_email,
        "phone": conf.origen_telefono,
        "street": conf.origen_calle,
        "number": conf.origen_numero,
        "district": conf.origen_colonia,
        "city": conf.origen_ciudad,
        "state": conf.origen_estado,
        "country": "MX",
        "postalCode": conf.origen_cp,
    }


def _destino(datos):
    return {
        "name": datos["nombre"],
        "email": datos.get("email", ""),
        "phone": datos.get("telefono", ""),
        "street": datos.get("calle", ""),
        "number": datos.get("numero", ""),
        "district": datos.get("colonia", ""),
        "city": datos["ciudad"],
        "state": datos["estado_mx"],
        "country": "MX",
        "postalCode": datos["codigo_postal"],
        "reference": datos.get("referencias", ""),
    }


def _envia_post(ruta, cuerpo):
    api_key = config.envia_api_key()
    if not api_key:
        raise ErrorPaqueteria("Falta configurar ENVIA_API_KEY.")
    try:
        respuesta = requests.post(
            f"{_base_url()}{ruta}",
            json=cuerpo,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=TIMEOUT,
        )
    except requests.RequestException as error:
        raise ErrorPaqueteria(f"No se pudo conectar con la paquetería: {error}") from error
    try:
        datos = respuesta.json()
    except ValueError as error:
        raise ErrorPaqueteria("Respuesta inválida de la paquetería.") from error
    if respuesta.status_code >= 400 or datos.get("meta") == "error":
        logger.warning("Envia %s → %s %s", ruta, respuesta.status_code, datos)
        mensaje = (datos.get("error") or {}).get("message") if isinstance(datos.get("error"), dict) else None
        raise ErrorPaqueteria(mensaje or f"La paquetería respondió {respuesta.status_code}.")
    return datos


def _envia_cotizar(conf, datos_destino, lineas):
    opciones = []
    paquete = _paquete(conf, lineas)
    for carrier in conf.lista_paqueterias():
        cuerpo = {
            "origin": _origen(conf),
            "destination": _destino(datos_destino),
            "packages": [paquete],
            "shipment": {"carrier": carrier, "type": 1},
            "settings": {"currency": "MXN"},
        }
        try:
            respuesta = _envia_post("/ship/rate/", cuerpo)
        except ErrorPaqueteria as error:
            logger.info("Sin cotización de %s: %s", carrier, error)
            continue
        for tarifa in respuesta.get("data") or []:
            precio = tarifa.get("totalPrice")
            if precio is None:
                continue
            opciones.append(
                {
                    "paqueteria": tarifa.get("carrier", carrier),
                    "servicio": tarifa.get("service", ""),
                    "descripcion": tarifa.get("serviceDescription") or tarifa.get("service", ""),
                    "costo": str(Decimal(str(precio)).quantize(Decimal("0.01"))),
                    "dias": str(tarifa.get("deliveryEstimate") or ""),
                }
            )
    return sorted(opciones, key=lambda o: Decimal(o["costo"]))


def _cotizacion_cacheada(conf, datos_destino, lineas):
    llave_cruda = "|".join(
        [
            datos_destino["codigo_postal"],
            datos_destino["estado_mx"],
            conf.paqueterias,
            ",".join(f"{l.presentacion.pk}x{l.cantidad}" for l in lineas),
        ]
    )
    llave = "tienda:cotizacion:" + hashlib.sha256(llave_cruda.encode()).hexdigest()
    resultado = cache.get(llave)
    if resultado is None:
        resultado = _envia_cotizar(conf, datos_destino, lineas)
        if resultado:
            cache.set(llave, resultado, CACHE_SEGUNDOS)
    return resultado


def opciones_envio(datos_destino, lineas, subtotal):
    """Opciones disponibles para el cliente según su dirección.

    datos_destino: cleaned_data del formulario de checkout.
    """
    conf = ConfiguracionTienda.get_config()
    gratis = conf.aplica_envio_gratis(subtotal)
    opciones = []

    if conf.es_entrega_local(datos_destino["ciudad"]):
        costo = Decimal("0") if gratis else conf.costo_entrega_local
        opciones.append(
            OpcionEnvio(
                id="local",
                metodo="local",
                paqueteria="",
                servicio="local",
                descripcion=f"Entrega local en {datos_destino['ciudad'].strip().title()}",
                costo=str(costo),
                costo_cotizado=str(conf.costo_entrega_local),
                dias="1-2 días",
            )
        )

    try:
        cotizadas = _cotizacion_cacheada(conf, datos_destino, lineas)
    except ErrorPaqueteria as error:
        logger.warning("Cotización de paquetería falló: %s", error)
        cotizadas = []

    for i, c in enumerate(cotizadas):
        opciones.append(
            OpcionEnvio(
                id=f"paq-{i}",
                metodo="paqueteria",
                paqueteria=c["paqueteria"],
                servicio=c["servicio"],
                descripcion=f"{c['paqueteria'].upper()} — {c['descripcion']}",
                costo="0" if gratis else c["costo"],
                costo_cotizado=c["costo"],
                dias=c["dias"],
            )
        )

    if not cotizadas and not opciones:
        # Respaldo: la API no respondió y no hay entrega local.
        costo = Decimal("0") if gratis else conf.tarifa_paqueteria_respaldo
        opciones.append(
            OpcionEnvio(
                id="paq-respaldo",
                metodo="paqueteria",
                paqueteria="",
                servicio="estandar",
                descripcion="Envío nacional estándar (paquetería asignada al empacar)",
                costo=str(costo),
                costo_cotizado=str(conf.tarifa_paqueteria_respaldo),
                dias="3-7 días",
            )
        )
    return opciones


def generar_guia(pedido):
    """Compra la guía en Envia.com y devuelve dict con guia, url_rastreo, url_etiqueta, costo, paqueteria, servicio, raw."""
    if not pedido.paqueteria or not pedido.servicio_envio or pedido.servicio_envio == "estandar":
        raise ErrorPaqueteria(
            "Este pedido no tiene una paquetería cotizada; captura la guía manualmente."
        )
    conf = ConfiguracionTienda.get_config()

    class _Linea:  # adapta los items del pedido al formato de _paquete()
        def __init__(self, item):
            self.presentacion = item.presentacion
            self.cantidad = item.cantidad
            self.subtotal = item.subtotal

    lineas = [_Linea(i) for i in pedido.items.select_related("presentacion")]
    destino = {
        "nombre": pedido.nombre,
        "email": pedido.email,
        "telefono": pedido.telefono,
        "calle": pedido.calle,
        "numero": pedido.numero,
        "colonia": pedido.colonia,
        "ciudad": pedido.ciudad,
        "estado_mx": pedido.estado_mx,
        "codigo_postal": pedido.codigo_postal,
        "referencias": pedido.referencias,
    }
    cuerpo = {
        "origin": _origen(conf),
        "destination": _destino(destino),
        "packages": [_paquete(conf, lineas)],
        "shipment": {"carrier": pedido.paqueteria, "service": pedido.servicio_envio, "type": 1},
        "settings": {"printFormat": "PDF", "printSize": "STOCK_4X6", "currency": "MXN"},
    }
    respuesta = _envia_post("/ship/generate/", cuerpo)
    datos = (respuesta.get("data") or [{}])[0]
    if not datos.get("trackingNumber"):
        raise ErrorPaqueteria("La paquetería no devolvió número de guía.")
    return {
        "paqueteria": datos.get("carrier", pedido.paqueteria),
        "servicio": datos.get("service", pedido.servicio_envio),
        "guia": datos["trackingNumber"],
        "url_rastreo": datos.get("trackUrl", ""),
        "url_etiqueta": datos.get("label", ""),
        "costo": Decimal(str(datos.get("totalPrice") or pedido.costo_envio_cotizado)),
        "raw": respuesta,
    }

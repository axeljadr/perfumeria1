import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.urls import reverse

from catalogo.models import Presentacion

from . import config

REFERENCIA_INVENTARIO = "pedido_online"

ESTADOS_MX = [
    ("AG", "Aguascalientes"),
    ("BC", "Baja California"),
    ("BS", "Baja California Sur"),
    ("CM", "Campeche"),
    ("CS", "Chiapas"),
    ("CH", "Chihuahua"),
    ("CX", "Ciudad de México"),
    ("CO", "Coahuila"),
    ("CL", "Colima"),
    ("DG", "Durango"),
    ("EM", "Estado de México"),
    ("GT", "Guanajuato"),
    ("GR", "Guerrero"),
    ("HG", "Hidalgo"),
    ("JA", "Jalisco"),
    ("MI", "Michoacán"),
    ("MO", "Morelos"),
    ("NA", "Nayarit"),
    ("NL", "Nuevo León"),
    ("OA", "Oaxaca"),
    ("PU", "Puebla"),
    ("QT", "Querétaro"),
    ("QR", "Quintana Roo"),
    ("SL", "San Luis Potosí"),
    ("SI", "Sinaloa"),
    ("SO", "Sonora"),
    ("TB", "Tabasco"),
    ("TM", "Tamaulipas"),
    ("TL", "Tlaxcala"),
    ("VE", "Veracruz"),
    ("YU", "Yucatán"),
    ("ZA", "Zacatecas"),
]


class ConfiguracionTienda(models.Model):
    """Registro único con las reglas de venta en línea (mismo patrón que ConfiguracionDecant)."""

    tienda_abierta = models.BooleanField(
        default=True, help_text="Si se desactiva, nadie puede iniciar un checkout."
    )
    minutos_reserva = models.PositiveIntegerField(
        default=60, help_text="Tiempo que se aparta el stock mientras el cliente paga."
    )

    # Entrega local
    costo_entrega_local = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("60"))
    ciudades_entrega_local = models.CharField(
        max_length=255,
        default="Reynosa",
        help_text="Ciudades con entrega local, separadas por coma.",
    )
    envio_gratis_desde = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Subtotal a partir del cual el envío es gratis. Vacío = nunca.",
    )

    # Paquetería
    paqueterias = models.CharField(
        max_length=255,
        default="estafeta,fedex,dhl",
        help_text="Paqueterías a cotizar en Envia.com, separadas por coma.",
    )
    tarifa_paqueteria_respaldo = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("180"),
        help_text="Se ofrece si la API de paquetería no responde.",
    )

    # Origen de los envíos
    origen_nombre = models.CharField(max_length=100, default="Arabes en Reynosa")
    origen_telefono = models.CharField(max_length=20, blank=True)
    origen_email = models.EmailField(blank=True)
    origen_calle = models.CharField(max_length=150, blank=True)
    origen_numero = models.CharField(max_length=20, blank=True)
    origen_colonia = models.CharField(max_length=100, blank=True)
    origen_cp = models.CharField(max_length=5, blank=True)
    origen_ciudad = models.CharField(max_length=100, default="Reynosa")
    origen_estado = models.CharField(max_length=2, choices=ESTADOS_MX, default="TM")

    # Paquete
    peso_decant_g = models.PositiveIntegerField(default=60)
    peso_original_g = models.PositiveIntegerField(default=450)
    peso_otro_g = models.PositiveIntegerField(default=300)
    peso_caja_g = models.PositiveIntegerField(default=150)
    caja_largo_cm = models.PositiveIntegerField(default=20)
    caja_ancho_cm = models.PositiveIntegerField(default=15)
    caja_alto_cm = models.PositiveIntegerField(default=10)

    class Meta:
        verbose_name = "configuración de la tienda"
        verbose_name_plural = "configuración de la tienda"

    def __str__(self):
        return "Configuración de la tienda"

    def save(self, *args, **kwargs):
        if not self.pk and ConfiguracionTienda.objects.exists():
            raise ValueError("Ya existe una configuración. Edita la existente.")
        super().save(*args, **kwargs)

    @classmethod
    def get_config(cls):
        config_obj = cls.objects.first()
        if not config_obj:
            config_obj = cls.objects.create()
        return config_obj

    def lista_ciudades_locales(self):
        return [c.strip().lower() for c in self.ciudades_entrega_local.split(",") if c.strip()]

    def lista_paqueterias(self):
        return [p.strip().lower() for p in self.paqueterias.split(",") if p.strip()]

    def es_entrega_local(self, ciudad):
        return (ciudad or "").strip().lower() in self.lista_ciudades_locales()

    def aplica_envio_gratis(self, subtotal):
        return self.envio_gratis_desde is not None and subtotal >= self.envio_gratis_desde

    def peso_presentacion_g(self, presentacion):
        if presentacion.tipo == "decant":
            return self.peso_decant_g
        if presentacion.tipo == "original":
            return self.peso_original_g
        return self.peso_otro_g


class PedidoOnline(models.Model):
    ESTADO_CHOICES = [
        ("pendiente_pago", "Pendiente de pago"),
        ("pagado", "Pagado"),
        ("sin_stock", "Pagado sin stock (revisar)"),
        ("preparando", "Preparando"),
        ("enviado", "Enviado"),
        ("entregado", "Entregado"),
        ("cancelado", "Cancelado"),
        ("expirado", "Expirado"),
        ("reembolsado", "Reembolsado"),
    ]
    ESTADOS_PAGADOS = ("pagado", "sin_stock", "preparando", "enviado", "entregado")

    METODO_ENVIO_CHOICES = [
        ("local", "Entrega local"),
        ("paqueteria", "Paquetería"),
    ]

    folio = models.CharField(max_length=20, unique=True, null=True, editable=False)
    token_publico = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pedidos_online",
    )

    # Contacto
    nombre = models.CharField(max_length=150)
    email = models.EmailField()
    telefono = models.CharField(max_length=20)

    # Dirección
    calle = models.CharField(max_length=150)
    numero = models.CharField(max_length=20)
    colonia = models.CharField(max_length=100)
    codigo_postal = models.CharField(max_length=5)
    ciudad = models.CharField(max_length=100)
    estado_mx = models.CharField("estado", max_length=2, choices=ESTADOS_MX)
    referencias = models.CharField(max_length=255, blank=True)

    # Envío elegido (congelado al confirmar)
    metodo_envio = models.CharField(max_length=20, choices=METODO_ENVIO_CHOICES)
    paqueteria = models.CharField(max_length=50, blank=True)
    servicio_envio = models.CharField(max_length=100, blank=True)
    costo_envio = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    costo_envio_cotizado = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Lo que cotizó la paquetería (aunque al cliente se le cobre 0 por envío gratis).",
    )

    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    descuento = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0"), db_default=Decimal("0")
    )
    descuento_nombre = models.CharField(max_length=255, blank=True, default="", db_default="")
    total = models.DecimalField(max_digits=10, decimal_places=2)

    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default="pendiente_pago")
    inventario_descontado = models.BooleanField(default=False, editable=False)
    requiere_reembolso = models.BooleanField(default=False)
    mp_preference_id = models.CharField(max_length=100, blank=True)
    mp_init_point = models.URLField(max_length=500, blank=True)
    nota_staff = models.TextField(blank=True)

    creado_en = models.DateTimeField(auto_now_add=True)
    expira_en = models.DateTimeField(null=True, blank=True)
    pagado_en = models.DateTimeField(null=True, blank=True)
    enviado_en = models.DateTimeField(null=True, blank=True)
    entregado_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "pedido en línea"
        verbose_name_plural = "pedidos en línea"
        ordering = ["-creado_en"]
        indexes = [models.Index(fields=["estado", "expira_en"])]

    def __str__(self):
        return f"{self.folio or 'WEB-?'} — {self.nombre}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.folio:
            self.folio = f"WEB-{self.pk:05d}"
            super().save(update_fields=["folio"])

    def get_absolute_url(self):
        return reverse("tienda:seguimiento", kwargs={"token": self.token_publico})

    def url_publica(self):
        return f"{config.site_url()}{self.get_absolute_url()}"

    @property
    def esta_pagado(self):
        return self.estado in self.ESTADOS_PAGADOS

    @property
    def direccion_completa(self):
        partes = [
            f"{self.calle} {self.numero}",
            self.colonia,
            f"CP {self.codigo_postal}",
            self.ciudad,
            self.get_estado_mx_display(),
        ]
        return ", ".join(p for p in partes if p.strip())

    def lineas_inventario(self):
        """Formato que espera servicios_inventario.reservar(): (presentacion, cantidad, con_insumos)."""
        return [
            (item.presentacion, item.cantidad, False)
            for item in self.items.select_related("presentacion")
        ]


class PedidoOnlineItem(models.Model):
    pedido = models.ForeignKey(PedidoOnline, on_delete=models.CASCADE, related_name="items")
    presentacion = models.ForeignKey(
        Presentacion, on_delete=models.PROTECT, related_name="pedido_online_items"
    )
    descripcion = models.CharField(max_length=255)
    cantidad = models.PositiveIntegerField()
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        verbose_name = "producto del pedido en línea"
        verbose_name_plural = "productos del pedido en línea"

    @property
    def subtotal(self):
        return self.precio_unitario * self.cantidad

    def __str__(self):
        return f"{self.descripcion} x{self.cantidad}"


class PagoOnline(models.Model):
    pedido = models.ForeignKey(PedidoOnline, on_delete=models.PROTECT, related_name="pagos")
    mp_payment_id = models.CharField(max_length=50, unique=True)
    estado_mp = models.CharField(max_length=30)
    estado_detalle = models.CharField(max_length=100, blank=True)
    metodo = models.CharField(max_length=50, blank=True)
    tipo_metodo = models.CharField(max_length=50, blank=True)
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    comision = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    raw = models.JSONField(default=dict, blank=True)

    movimiento_contable = models.OneToOneField(
        "contabilidad.Movimiento",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pago_online",
    )
    movimiento_comision = models.OneToOneField(
        "contabilidad.Movimiento",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="comision_pago_online",
    )
    movimiento_reembolso = models.OneToOneField(
        "contabilidad.Movimiento",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reembolso_pago_online",
    )
    reembolsado = models.BooleanField(default=False)

    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "pago en línea"
        verbose_name_plural = "pagos en línea"
        ordering = ["-creado_en"]

    def __str__(self):
        return f"MP {self.mp_payment_id} — {self.estado_mp} — ${self.monto}"


class Envio(models.Model):
    pedido = models.OneToOneField(PedidoOnline, on_delete=models.CASCADE, related_name="envio")
    paqueteria = models.CharField(max_length=50, blank=True)
    servicio = models.CharField(max_length=100, blank=True)
    guia = models.CharField(max_length=100, blank=True)
    url_rastreo = models.URLField(max_length=500, blank=True)
    url_etiqueta = models.URLField(max_length=500, blank=True)
    costo_real = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    raw = models.JSONField(default=dict, blank=True)
    movimiento_contable = models.OneToOneField(
        "contabilidad.Movimiento",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="envio_online",
    )
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "envío"
        verbose_name_plural = "envíos"

    def __str__(self):
        return f"{self.paqueteria} {self.guia}".strip() or f"Envío {self.pedido}"

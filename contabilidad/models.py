from django.db import models
from django.utils import timezone
from decimal import Decimal
import math
from django.db import models, transaction
from catalogo.models import Perfume, Presentacion



# ========== TABLA 1: INVENTARIO ==========
class Inventario(models.Model):
    UNIDAD_CHOICES = [
        ('unidad', 'Unidad'),
        ('ml', 'Mililitro'),
    ]
    CATEGORIA_CHOICES = [
        ("original", "Perfume original"),
        ("liquido", "Líquido para decants"),
        ("insumo", "Insumo"),
        ("empaque", "Empaque"),
        ("regalo", "Regalo / muestra"),
        ("otro", "Otro"),
    ]
    categoria = models.CharField(
        max_length=20, choices=CATEGORIA_CHOICES, default="otro"
    )
    perfume = models.ForeignKey(
        Perfume,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="inventarios",
    )

    def reservado(self):
        return self.reservas.filter(
            estado="activa", expira_en__gt=timezone.now()
        ).aggregate(t=models.Sum("cantidad"))["t"] or Decimal("0")

    def disponible(self):
        return self.cantidad - self.reservado()
    
    nombre = models.CharField(max_length=100, unique=True)
    cantidad = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    unidad = models.CharField(max_length=20, choices=UNIDAD_CHOICES, default='unidad')
    descripcion = models.TextField(blank=True, null=True)
    stock_minimo = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "inventario"
        verbose_name_plural = "inventarios"
        ordering = ['nombre']

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Las ofertas son hasta agotar existencias: al reponer vuelve el precio normal.
        if self.categoria == "original" and self.cantidad <= 0:
            self.presentaciones.filter(precio_oferta__isnull=False).update(precio_oferta=None)

    def __str__(self):
        return f"{self.nombre} - {self.cantidad} {self.get_unidad_display()}"



class ConfiguracionDecant(models.Model):
    bolsa_costo = models.DecimalField(max_digits=10, decimal_places=2, default=10.00)
    jeringa_costo = models.DecimalField(max_digits=10, decimal_places=2, default=10.00)
    porcentaje_ganancia = models.DecimalField(max_digits=5, decimal_places=2, default=25.00)  # 25%
    redondeo_terminacion = models.CharField(max_length=1, default='5')  # '5' o '0'
    
    class Meta:
        verbose_name = "Configuración de Decants"
        verbose_name_plural = "Configuración de Decants"
    
    def __str__(self):
        return f"Configuración: Bolsa ${self.bolsa_costo}, Jeringa ${self.jeringa_costo}, {self.porcentaje_ganancia}%"
    
    def save(self, *args, **kwargs):
        """Asegura que solo exista un registro"""
        if not self.pk and ConfiguracionDecant.objects.exists():
            raise ValueError("Ya existe una configuración. Edita la existente.")
        super().save(*args, **kwargs)
    
    @classmethod
    def get_config(cls):
        """Obtiene la configuración o crea una por defecto"""
        config = cls.objects.first()
        if not config:
            config = cls.objects.create(
                bolsa_costo=10.00,
                jeringa_costo=10.00,
                porcentaje_ganancia=25.00,
                redondeo_terminacion='5',
            )
        return config



# ============================================================
# 3. COMPRAS (referencia a tu Perfume)
# ============================================================

class Compra(models.Model):
    ESTADO_CHOICES = [
        ('en_proceso', 'En Proceso'),
        ('completada', 'Completada'),
        ('cancelada', 'Cancelada'),
    ]
    
    perfume = models.ForeignKey(
        Perfume,  # ← Tu modelo de catalogo
        on_delete=models.PROTECT, 
        related_name='compras'
    )
    proveedor = models.CharField(max_length=200, blank=True, null=True)
    cantidad_comprada = models.PositiveIntegerField(
        help_text="Número de perfumes completos comprados"
    )
    precio_unitario = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        help_text="Precio de compra por unidad"
    )
    costo_total = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        help_text="Costo total de la compra"
    )
    fecha_compra = models.DateField(default=timezone.now)
    estado = models.CharField(
        max_length=20, 
        choices=ESTADO_CHOICES, 
        default='en_proceso'
    )
    notas = models.TextField(blank=True, null=True)
    
    # Relación con contabilidad
    movimiento_contable = models.ForeignKey(
        'Movimiento', 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name='compras_asociadas'
    )
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "compra"
        verbose_name_plural = "compras"
        ordering = ["-fecha_compra"]
    
    def __str__(self):
        return f"Compra #{self.id} - {self.perfume.nombre} - {self.cantidad_comprada} unidades"
    
    def _redondear_precio(self, precio):
        config = ConfiguracionDecant.get_config()
        if config.redondeo_terminacion == '5':
            return math.ceil(precio / 5) * 5
        else:
            return math.ceil(precio / 10) * 10
    
    def calcular_precios_decants(self):
        """Calcula los precios automáticamente usando la configuración global"""
        config = ConfiguracionDecant.get_config()
        
        # Usar el precio_venta_completo de tu modelo Perfume
        # Asumiendo que tu modelo tiene este campo
        if hasattr(self.perfume, 'precio_venta_completo'):
            precio_ml = self.perfume.precio_venta_completo / 100
        else:
            # Fallback: si no tiene el campo, usa el precio de la presentación original
            original = self.perfume.presentaciones.filter(tipo='original', volumen_ml='100').first()
            if original:
                precio_ml = original.precio / 100
            else:
                raise ValueError("No se puede calcular precio por ml")
        
        insumos = config.bolsa_costo + config.jeringa_costo
        porcentaje = config.porcentaje_ganancia / 100
        
        precios = {}
        for ml in [3, 5, 10]:
            costo_base = (precio_ml * ml) + insumos
            precio_final = costo_base * (1 + porcentaje)
            precio_redondeado = self._redondear_precio(precio_final)
            precios[ml] = precio_redondeado
        
        return precios

    def movimiento_inventario(self):
        return (
            MovimientoInventario.objects.filter(
                referencia_tipo="compra", referencia_id=self.pk, motivo="compra"
            )
            .select_related("inventario")
            .first()
        )
    
    def procesar_compra(self):
        if self.estado == 'completada':
            raise ValueError('Esta compra ya fue procesada.')
        if self.estado == 'cancelada':
            raise ValueError('No se puede procesar una compra cancelada.')

        from .servicios_inventario import aplicar_compra  # import local: evita ciclo

        with transaction.atomic():
            concepto, _ = Concepto.objects.get_or_create(
                nombre='Compra de perfume',
                defaults={
                    'tipo': 'egreso',
                    'descripcion': 'Adquisición de perfumes para inventario',
                }
            )

            movimiento = Movimiento.objects.create(
                concepto=concepto,
                monto=self.costo_total,
                descripcion=(
                    f'Compra #{self.id} - '
                    f'{self.perfume.marca} - {self.perfume.nombre}'
                ),
                fecha=self.fecha_compra,
            )

            self.movimiento_contable = movimiento
            self.estado = 'completada'
            self.save(update_fields=['movimiento_contable', 'estado'])

            # Suma las unidades al inventario de originales (idempotente)
            aplicar_compra(self)

        return movimiento


# ============================================================
# 4. CONTABILIDAD (Conceptos y Movimientos)
# ============================================================

class Concepto(models.Model):
    TIPO_CHOICES = [
        ('ingreso', 'Ingreso'),
        ('egreso', 'Egreso'),
    ]
    
    nombre = models.CharField(max_length=100, unique=True)
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    descripcion = models.CharField(max_length=255, blank=True, null=True)
    
    class Meta:
        verbose_name = "concepto"
        verbose_name_plural = "conceptos"
        ordering = ['tipo', 'nombre']
    
    def __str__(self):
        return f"{self.get_tipo_display()} - {self.nombre}"


class Movimiento(models.Model):
    ESTADO_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('confirmado', 'Confirmado'),
        ('cancelado', 'Cancelado'),
    ]
    
    fecha = models.DateField(default=timezone.now)
    concepto = models.ForeignKey(
        Concepto, 
        on_delete=models.PROTECT, 
        related_name="movimientos"
    )
    monto = models.DecimalField(max_digits=12, decimal_places=2)
    cantidad = models.DecimalField(max_digits=12, decimal_places=2, default=1)
    descripcion = models.CharField(max_length=255, blank=True, null=True)
    estado = models.CharField(
        max_length=20, 
        choices=ESTADO_CHOICES, 
        default='confirmado'
    )
    movimiento_original = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="correcciones",
    )
    corregido = models.BooleanField(default=False)
    
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "movimiento"
        verbose_name_plural = "movimientos"
        ordering = ["-fecha", "-created_at"]
        indexes = [
            models.Index(fields=['fecha']),
            models.Index(fields=['concepto', 'estado']),
        ]
    
    def __str__(self):
        return f"{self.fecha} | {self.concepto.nombre} | ${self.monto}"
    
    @property
    def clase(self):
        """Familia del concepto, para darle su color (ver css/estados.css)."""
        nombre = self.concepto.nombre.lower()
        for raiz, clase in (
            ("reembolso", "reembolso"),
            ("reverso", "reembolso"),
            ("comisi", "comision"),
            ("envío", "envio"),
            ("compra", "compra"),
            ("pago", "pago"),
            ("venta", "venta"),
        ):
            if raiz in nombre:
                return clase
        return self.concepto.tipo

    @property
    def es_ingreso(self):
        return self.concepto.tipo == 'ingreso'
    
    @property
    def es_egreso(self):
        return self.concepto.tipo == 'egreso'



class MovimientoInventario(models.Model):
    TIPO_CHOICES = [("entrada", "Entrada"), ("salida", "Salida"), ("ajuste", "Ajuste")]

    inventario = models.ForeignKey(
        Inventario, on_delete=models.PROTECT, related_name="movimientos"
    )
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES)
    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="Con signo: positivo suma, negativo resta.",
    )
    saldo_resultante = models.DecimalField(max_digits=12, decimal_places=2)
    motivo = models.CharField(
        max_length=40
    )  # compra, venta, devolucion, saldo_inicial, muestra, ajuste...
    referencia_tipo = models.CharField(
        max_length=30, blank=True
    )  # 'compra', 'pedido'...
    referencia_id = models.PositiveIntegerField(null=True, blank=True)
    nota = models.TextField(blank=True)
    movimiento_original = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="correcciones",
    )
    corregido = models.BooleanField(default=False)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-creado_en", "-id"]
        indexes = [models.Index(fields=["referencia_tipo", "referencia_id"])]

    @property
    def motivo_texto(self):
        return self.motivo.replace("_", " ").capitalize()

    def __str__(self):
        return f"{self.inventario.nombre}: {self.cantidad} ({self.motivo})"


class ReservaInventario(models.Model):
    ESTADO_CHOICES = [
        ("activa", "Activa"),
        ("consumida", "Consumida"),
        ("liberada", "Liberada"),
    ]

    inventario = models.ForeignKey(
        Inventario, on_delete=models.PROTECT, related_name="reservas"
    )
    cantidad = models.DecimalField(max_digits=12, decimal_places=2)
    referencia_tipo = models.CharField(max_length=30)
    referencia_id = models.PositiveIntegerField()
    expira_en = models.DateTimeField()
    estado = models.CharField(max_length=10, choices=ESTADO_CHOICES, default="activa")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["referencia_tipo", "referencia_id", "estado"])]

    @property
    def vigente(self):
        return self.estado == "activa" and self.expira_en > timezone.now()


class PresentacionInsumo(models.Model):
    """Receta opcional: insumos que consume una presentación cuando se marca 'con insumos'."""

    presentacion = models.ForeignKey(
        Presentacion, on_delete=models.CASCADE, related_name="insumos"
    )
    inventario = models.ForeignKey(
        Inventario, on_delete=models.PROTECT, related_name="usos_en_presentaciones"
    )
    cantidad = models.DecimalField(max_digits=8, decimal_places=2, default=1)

    class Meta:
        unique_together = ("presentacion", "inventario")

    def __str__(self):
        return f"{self.presentacion} → {self.inventario.nombre} x{self.cantidad}"


class VigenciaQuerySet(models.QuerySet):
    def vigentes(self, hoy=None):
        hoy = hoy or timezone.localdate()
        return self.filter(
            models.Q(vigente_desde=None) | models.Q(vigente_desde__lte=hoy),
            models.Q(vigente_hasta=None) | models.Q(vigente_hasta__gte=hoy),
            activa=True,
        )


class Vigencia(models.Model):
    activa = models.BooleanField(default=True)
    vigente_desde = models.DateField(null=True, blank=True)
    vigente_hasta = models.DateField(null=True, blank=True)

    objects = VigenciaQuerySet.as_manager()

    class Meta:
        abstract = True

    @property
    def situacion(self):
        hoy = timezone.localdate()
        if not self.activa:
            return "Pausada"
        if self.vigente_desde and hoy < self.vigente_desde:
            return "Programada"
        if self.vigente_hasta and hoy > self.vigente_hasta:
            return "Terminada"
        return "Activa"


class Promocion(Vigencia):
    TIPO_CHOICES = [
        ("por_monto", "Muestra por cada X de compra"),
        ("por_original", "Decant por cada perfume original"),
        ("descuento_total", "Descuento por total del pedido"),
        ("descuento_perfume", "Descuento a perfumes elegidos"),
    ]
    TIPOS_REGALO = ("por_monto", "por_original")

    nombre = models.CharField(max_length=100, help_text="Así la verá el cliente.")
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    monto_base = models.DecimalField(
        "Monto de compra",
        max_digits=10,
        decimal_places=2,
        default=200,
        help_text="Regalo: uno por cada múltiplo de este monto. Descuento: compra mínima.",
    )
    ml_regalo = models.DecimalField("ml de cada regalo", max_digits=6, decimal_places=2, default=2)
    cantidad_regalos = models.PositiveSmallIntegerField(
        "Regalos cada vez", default=1, help_text="Cuántos decants se dan cada vez que se cumple."
    )
    maximo_regalos = models.PositiveSmallIntegerField(
        "Máximo de regalos por pedido", null=True, blank=True, help_text="Vacío = sin límite."
    )
    perfume_regalo = models.ForeignKey(
        Perfume,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="Aroma del regalo",
        help_text="Vacío = lo elige el cliente en el carrito.",
    )
    categoria_regalo = models.CharField(
        "Aromas que puede elegir",
        max_length=10,
        choices=Perfume.CATEGORIA_CHOICES,
        blank=True,
        default="arabe",
        db_default="arabe",
        help_text="De qué categoría son los decants de regalo.",
    )
    categoria_compra = models.CharField(
        "Compras que cuentan",
        max_length=10,
        choices=Perfume.CATEGORIA_CHOICES,
        blank=True,
        default="",
        db_default="",
        help_text="Qué productos suman para ganar el regalo.",
    )
    descuento_tipo = models.CharField(
        "Descuento en",
        max_length=10,
        choices=[("porcentaje", "Porcentaje (%)"), ("pesos", "Pesos ($)")],
        default="porcentaje",
    )
    descuento_valor = models.DecimalField(
        "Descuento", max_digits=10, decimal_places=2, null=True, blank=True
    )
    perfumes = models.ManyToManyField(
        Perfume, blank=True, related_name="promociones", verbose_name="Perfumes con descuento"
    )

    def __str__(self):
        return self.nombre

    @property
    def es_regalo(self):
        return self.tipo in self.TIPOS_REGALO

    @property
    def resumen(self):
        monto = f"${self.monto_base:,.2f}"
        if self.es_regalo:
            regalo = f"{self.cantidad_regalos} decant(s) de {self.ml_regalo.normalize():f} ml"
            cada = f"cada {monto}" if self.tipo == "por_monto" else "cada perfume completo"
            tope = f", máximo {self.maximo_regalos}" if self.maximo_regalos else ""
            return f"{regalo} por {cada}{tope}"
        if self.tipo == "descuento_perfume":
            return f"{self.descuento_valor.normalize():f}% en perfumes elegidos"
        if self.descuento_tipo == "pesos":
            return f"${self.descuento_valor:,.2f} de descuento desde {monto}"
        return f"{self.descuento_valor.normalize():f}% de descuento desde {monto}"


class RegaloPedido(models.Model):
    """Un decant de regalo dentro de un pedido (web o manual), congelado al crearlo."""

    pedido_online = models.ForeignKey(
        "tienda.PedidoOnline", null=True, on_delete=models.CASCADE, related_name="regalos"
    )
    pedido_apartado = models.ForeignKey(
        "apartados.PedidoApartado", null=True, on_delete=models.CASCADE, related_name="regalos"
    )
    promocion = models.ForeignKey(Promocion, null=True, on_delete=models.SET_NULL, related_name="+")
    nombre = models.CharField(max_length=100)
    ml = models.DecimalField(max_digits=6, decimal_places=2)
    perfume = models.ForeignKey(
        Perfume, null=True, on_delete=models.SET_NULL, related_name="+", help_text="Vacío = por elegir."
    )
    surtido = models.BooleanField(default=False, help_text="Ya se descontó del inventario.")

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return f"{self.perfume or 'Aroma por elegir'} · {self.ml.normalize():f} ml"

    @property
    def pedido(self):
        return self.pedido_online or self.pedido_apartado

    @property
    def editable(self):
        """Se puede cambiar el aroma mientras el pedido esté confirmado y no haya salido."""
        if self.pedido_online_id:
            return self.pedido_online.estado in ("pagado", "preparando")
        return self.pedido_apartado.estado in ("abierto", "liquidado")


class Aviso(Vigencia):
    TIPO_CHOICES = [
        ("popup", "Ventana emergente"),
        ("banner", "Banner (arriba del catálogo)"),
        ("importante", "Importante (en toda la tienda)"),
    ]
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES, default="popup")
    titulo = models.CharField(
        "Título", max_length=100, help_text="Con imagen no se muestra: sirve como texto alternativo."
    )
    texto = models.CharField(max_length=300, blank=True)
    imagen = models.ImageField(
        upload_to="avisos/", blank=True, null=True, help_text="Tu diseño ya terminado. Sugerido: vertical, 1080 × 1350 px y menos de 500 KB.",
    )
    enlace = models.CharField(
        max_length=300, blank=True, help_text="A dónde lleva al tocarlo. Elige una sugerencia o pega una dirección https://…",
    )
    orden = models.PositiveSmallIntegerField(default=0, help_text="Los números menores salen primero.")

    class Meta:
        ordering = ["orden", "-pk"]

    def __str__(self):
        return self.titulo

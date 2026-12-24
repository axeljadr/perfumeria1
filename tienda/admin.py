from django.contrib import admin

from .models import ConfiguracionTienda, Envio, PagoOnline, PedidoOnline, PedidoOnlineItem


@admin.register(ConfiguracionTienda)
class ConfiguracionTiendaAdmin(admin.ModelAdmin):
    fieldsets = (
        ("General", {"fields": ("tienda_abierta", "minutos_reserva")}),
        (
            "Envíos",
            {
                "fields": (
                    "costo_entrega_local",
                    "ciudades_entrega_local",
                    "envio_gratis_desde",
                    "paqueterias",
                    "tarifa_paqueteria_respaldo",
                )
            },
        ),
        (
            "Dirección de origen",
            {
                "fields": (
                    "origen_nombre",
                    "origen_telefono",
                    "origen_email",
                    "origen_calle",
                    "origen_numero",
                    "origen_colonia",
                    "origen_cp",
                    "origen_ciudad",
                    "origen_estado",
                )
            },
        ),
        (
            "Paquete",
            {
                "fields": (
                    "peso_decant_g",
                    "peso_original_g",
                    "peso_otro_g",
                    "peso_caja_g",
                    "caja_largo_cm",
                    "caja_ancho_cm",
                    "caja_alto_cm",
                )
            },
        ),
    )

    def has_add_permission(self, request):
        return not ConfiguracionTienda.objects.exists()


class ItemInline(admin.TabularInline):
    model = PedidoOnlineItem
    extra = 0
    readonly_fields = ("presentacion", "descripcion", "cantidad", "precio_unitario")
    can_delete = False


class PagoInline(admin.TabularInline):
    model = PagoOnline
    extra = 0
    fields = ("mp_payment_id", "estado_mp", "metodo", "monto", "comision", "reembolsado")
    readonly_fields = fields
    can_delete = False


@admin.register(PedidoOnline)
class PedidoOnlineAdmin(admin.ModelAdmin):
    list_display = ("folio", "nombre", "email", "estado", "total", "metodo_envio", "creado_en")
    list_filter = ("estado", "metodo_envio", "requiere_reembolso")
    search_fields = ("folio", "nombre", "email", "telefono")
    inlines = (ItemInline, PagoInline)
    # Los cambios de estado pasan por el panel (/tienda/panel/) para mantener
    # inventario y contabilidad consistentes.
    readonly_fields = (
        "folio",
        "token_publico",
        "estado",
        "subtotal",
        "descuento",
        "descuento_nombre",
        "costo_envio",
        "costo_envio_cotizado",
        "total",
        "inventario_descontado",
        "mp_preference_id",
        "creado_en",
        "expira_en",
        "pagado_en",
    )


@admin.register(Envio)
class EnvioAdmin(admin.ModelAdmin):
    list_display = ("pedido", "paqueteria", "guia", "costo_real", "creado_en")
    search_fields = ("guia", "pedido__folio")

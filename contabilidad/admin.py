from django.contrib import admin
from .models import (
    MovimientoInventario,
    ReservaInventario,
    PresentacionInsumo,
    Promocion,
)


@admin.register(MovimientoInventario)
class MovimientoInventarioAdmin(admin.ModelAdmin):
    list_display = (
        "creado_en",
        "inventario",
        "tipo",
        "cantidad",
        "saldo_resultante",
        "motivo",
    )
    list_filter = ("tipo", "motivo")
    search_fields = ("inventario__nombre",)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReservaInventario)
class ReservaAdmin(admin.ModelAdmin):
    list_display = (
        "inventario",
        "cantidad",
        "referencia_tipo",
        "referencia_id",
        "estado",
        "expira_en",
    )
    list_filter = ("estado",)


admin.site.register(PresentacionInsumo)
admin.site.register(Promocion)

from django.urls import path
from . import views, views_promociones
app_name = 'contabilidad'


urlpatterns = [
    # Dashboard
    path("Dashboard/", views.dashboard, name="dashboard"),
    # Compras
    path("compras/", views.compra_list, name="compra_list"),
    path("compras/nueva/", views.compra_create, name="compra_create"),
    path("compras/<int:pk>/", views.compra_detail, name="compra_detail"),
    path("compras/<int:pk>/editar/", views.compra_update, name="compra_update"),
    path("compras/<int:pk>/eliminar/", views.compra_delete, name="compra_delete"),
    # Nueva adquisición: pantalla para elegir categoría
    path("compras/nueva/", views.adquisicion_nueva, name="adquisicion_nueva"),
    path("compras/perfume/nueva/", views.compra_create, name="compra_create"),
    # Presentaciones
    path("presentaciones/", views.presentacion_list, name="presentacion_list"),
    path(
        "presentaciones/<int:pk>/editar/",
        views.presentacion_update,
        name="presentacion_update",
    ),
    path(
        "presentaciones/crear-multiple/",
        views.presentacion_batch_create,
        name="presentacion_batch_create",
    ),
    path(
        "presentaciones/get-by-perfume/",
        views.presentacion_get_by_perfume,
        name="presentacion_get_by_perfume",
    ),
    path(
        "presentaciones/calcular-decants/",
        views.calcular_decants_ajax,
        name="calcular_decants_ajax",
    ),
    # Lista de precios PDF
    path(
        "presentaciones/lista-precios/",
        views.lista_precios_selector,
        name="lista_precios_selector",
    ),
    path(
        "presentaciones/lista-precios/pdf/",
        views.lista_precios_pdf,
        name="lista_precios_pdf",
    ),
    path(
        "presentaciones/lista-precios/json/",
        views.lista_precios_perfumes_json,
        name="lista_precios_perfumes_json",
    ),
    # Ofertas, promociones y avisos
    path("ofertas/", views_promociones.ofertas, name="ofertas"),
    path("categorias/", views_promociones.categorias, name="categorias"),
    path("promociones/", views_promociones.promocion_list, name="promocion_list"),
    path("promociones/nueva/", views_promociones.promocion_form, name="promocion_create"),
    path("promociones/<int:pk>/editar/", views_promociones.promocion_form, name="promocion_update"),
    path("promociones/<int:pk>/alternar/", views_promociones.promocion_alternar, name="promocion_alternar"),
    path("avisos/", views_promociones.aviso_list, name="aviso_list"),
    path("avisos/nuevo/", views_promociones.aviso_form, name="aviso_create"),
    path("avisos/<int:pk>/editar/", views_promociones.aviso_form, name="aviso_update"),
    path("avisos/<int:pk>/alternar/", views_promociones.aviso_alternar, name="aviso_alternar"),
    path("regalos/<int:pk>/asignar/", views_promociones.regalo_asignar, name="regalo_asignar"),
    # Movimientos contables
    path("movimientos/", views.movimiento_list, name="movimiento_list"),
    path("movimientos/nuevo/", views.movimiento_create, name="movimiento_create"),
    path(
        "movimientos/<int:pk>/editar/",
        views.movimiento_update,
        name="movimiento_update",
    ),
    path(
        "movimientos/<int:pk>/eliminar/",
        views.movimiento_delete,
        name="movimiento_delete",
    ),
    path("inventario/", views.inventario_list, name="inventario_list"),
    path("inventario/nuevo/", views.inventario_create, name="inventario_create"),
    path(
        "inventario/<int:pk>/editar/", views.inventario_update, name="inventario_update"
    ),
    path(
        "inventario/<int:pk>/eliminar/",
        views.inventario_delete,
        name="inventario_delete",
    ),
    path("inventario/ajuste/", views.inventario_ajuste, name="inventario_ajuste"),
    path(
        "inventario/<int:pk>/ajuste/",
        views.inventario_ajuste,
        name="inventario_ajuste_item",
    ),
    path(
        "inventario/historial/", views.inventario_historial, name="inventario_historial"
    ),
    path(
        "inventario/movimientos/<int:pk>/corregir/",
        views.inventario_movimiento_correccion,
        name="inventario_movimiento_correccion",
    ),
    path(
        "inventario/abrir-botella/",
        views.inventario_abrir_botella,
        name="inventario_abrir_botella",
    ),
    # Configuración
    path("configuracion/", views.configuracion_edit, name="configuracion"),
    # Reportes
    path("reportes/", views.reportes, name="reportes"),
]
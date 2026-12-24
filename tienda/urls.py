from django.urls import path

from . import views

app_name = "tienda"

urlpatterns = [
    # Carrito
    path("carrito/", views.carrito_ver, name="carrito"),
    path("carrito/agregar/", views.carrito_agregar, name="carrito_agregar"),
    path("carrito/actualizar/", views.carrito_actualizar, name="carrito_actualizar"),
    path("carrito/quitar/", views.carrito_quitar, name="carrito_quitar"),
    path("carrito/regalos/", views.carrito_regalos, name="carrito_regalos"),
    # Checkout
    path("checkout/", views.checkout, name="checkout"),
    path("checkout/envio/", views.checkout_envio, name="checkout_envio"),
    path("pago/<str:resultado>/", views.pago_retorno, name="pago_retorno"),
    path("webhooks/mercadopago/", views.webhook_mercadopago, name="webhook_mercadopago"),
    # Cliente
    path("pedido/<uuid:token>/", views.seguimiento, name="seguimiento"),
    path("legal/<slug:pagina>/", views.legal, name="legal"),
    # Panel staff
    path("panel/", views.panel_lista, name="panel_lista"),
    path("panel/<int:pk>/", views.panel_detalle, name="panel_detalle"),
    path("panel/<int:pk>/accion/", views.panel_accion, name="panel_accion"),
]

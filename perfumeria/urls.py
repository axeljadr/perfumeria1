from django.urls import path, include
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static

urlpatterns = [
    path("sitiodeladiminstrador12345678/", admin.site.urls),
    path("", include("catalogo.urls")),
    path("apartados/", include("apartados.urls")),
    path("contabilidad/", include("contabilidad.urls")),
    path("tienda/", include("tienda.urls")),
    #   path('api/', include('api.urls')),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
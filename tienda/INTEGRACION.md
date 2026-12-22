# Conectar la app `tienda`

La app es autocontenida. Para activarla solo hay que tocar estos archivos compartidos.

## 1. `perfumeria/settings.py`

```python
INSTALLED_APPS = [
    # ...
    "apartados",
    "tienda",          # ← agregar
    "rest_framework",
]

TEMPLATES[0]["OPTIONS"]["context_processors"] += [
    "tienda.context_processors.carrito",   # contador del carrito en la navbar
]

# Tienda en línea (todas se pueden poner solo en el .env / Render)
SITE_URL = os.getenv("SITE_URL", "https://arabesenreynosa.onrender.com")
MP_ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN")
MP_WEBHOOK_SECRET = os.getenv("MP_WEBHOOK_SECRET")
ENVIA_API_KEY = os.getenv("ENVIA_API_KEY")
TIENDA_EMAIL_STAFF = os.getenv("TIENDA_EMAIL_STAFF", "")

# Correo (ejemplo SMTP; Brevo, Resend o Gmail con contraseña de aplicación)
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "Arabes en Reynosa <no-reply@tudominio.com>")

SESSION_COOKIE_AGE = 60 * 60 * 24 * 30   # el carrito dura 30 días
```

## 2. `perfumeria/urls.py`

```python
path("tienda/", include("tienda.urls")),
```

## 3. `templates/base.html`

En `<head>`, después de `base.css`:

```html
<link rel="stylesheet" href="{% static 'css/tienda.css' %}">
```

En la navbar (`<ul class="nav-links">`):

```html
<li>
    <a href="{% url 'tienda:carrito' %}" class="nav-carrito" aria-label="Carrito">
        Carrito
        <span class="nav-carrito-contador" data-carrito-contador
              data-vacio="{% if carrito_total_piezas %}false{% else %}true{% endif %}">{{ carrito_total_piezas }}</span>
    </a>
</li>
{% if request.user.is_staff %}
    <li><a href="{% url 'tienda:panel_lista' %}">Pedidos web</a></li>
{% endif %}
```

En el footer:

```html
<nav>
    <a href="{% url 'tienda:legal' 'envios' %}">Envíos</a> ·
    <a href="{% url 'tienda:legal' 'devoluciones' %}">Devoluciones</a> ·
    <a href="{% url 'tienda:legal' 'terminos' %}">Términos</a> ·
    <a href="{% url 'tienda:legal' 'privacidad' %}">Aviso de privacidad</a>
</nav>
```

Antes de `{% block extra_js %}`:

```html
<script>window.TIENDA_URL_CARRITO = "{% url 'tienda:carrito' %}";</script>
<script src="{% static 'js/tienda.js' %}"></script>
```

(Si lo agregas en `base.html`, quita esas dos líneas del bloque `extra_js` de `templates/tienda/base_tienda.html` para no cargarlo dos veces.)

## 4. `templates/perfum_detail.html`: botón "Agregar al carrito"

A cada botón de presentación agrégale `data-id`:

```html
<button class="btn-presentacion ..." data-id="{{ p.pk }}" data-precio="{{ p.precio }}" data-stock="{{ p.stock }}" ...>
```

Debajo de `<div class="precio-seleccionado">…</div>`:

```html
<form class="t-agregar" method="post" action="{% url 'tienda:carrito_agregar' %}" data-agregar-carrito data-sincronizar>
    {% csrf_token %}
    <input type="hidden" name="presentacion_id" value="{{ presentaciones.0.pk }}">
    <input type="number" name="cantidad" value="1" min="1" max="{{ presentaciones.0.stock|default:1 }}" aria-label="Cantidad">
    <button class="t-btn" type="submit" {% if not presentaciones.0.disponible %}disabled{% endif %}>
        {% if presentaciones.0.disponible %}Agregar al carrito{% else %}Agotado{% endif %}
    </button>
</form>
```

`tienda.js` cambia la presentación del formulario cuando el cliente elige otra.

## 5. `contabilidad/views.py`: proteger los movimientos de la tienda

Para que nadie edite o borre a mano los movimientos que genera la tienda:

```python
def _movimiento_tiene_origen(movimiento):
    return (
        hasattr(movimiento, "pago_apartado")
        or movimiento.compras_asociadas.exists()
        or hasattr(movimiento, "reembolso_pago_apartado")
        or hasattr(movimiento, "pago_online")
        or hasattr(movimiento, "comision_pago_online")
        or hasattr(movimiento, "reembolso_pago_online")
        or hasattr(movimiento, "envio_online")
    )
```

Y en `movimiento_list`, en `movimientos_con_origen`, agrega al `Q(...)`:

```python
| Q(pago_online__isnull=False)
| Q(comision_pago_online__isnull=False)
| Q(reembolso_pago_online__isnull=False)
| Q(envio_online__isnull=False)
```

## 6. Base de datos

```bash
python manage.py migrate tienda
```

Luego, en el admin → **Configuración de la tienda**, llena la dirección de origen, los pesos y el costo de entrega local.

## 7. Mercado Pago

1. Entra a https://www.mercadopago.com.mx/developers → *Tus integraciones* → crea una aplicación (Checkout Pro).
2. Copia el **Access Token** (primero el de prueba) a `MP_ACCESS_TOKEN`.
3. En *Webhooks*, configura la URL `https://TU-DOMINIO/tienda/webhooks/mercadopago/`, marca el evento **Pagos** y copia la **clave secreta** a `MP_WEBHOOK_SECRET`.
4. Prueba con las tarjetas de prueba de Mercado Pago (aprobada, rechazada) y con un pago OXXO.

## 8. Envia.com

1. Crea una cuenta en https://envia.com y genera un API key (empieza con el entorno de pruebas: `ENVIA_SANDBOX=true`).
2. Pon el key en `ENVIA_API_KEY`. En producción, `ENVIA_SANDBOX=false` y recarga saldo.
3. Revisa en pruebas que las cotizaciones y la guía funcionen con tu dirección de origen. Los nombres de campos de la API (`/ship/rate/`, `/ship/generate/`) están en `tienda/envios.py`. Si algún campo cambió, se ajusta solo ahí.
4. Si la API falla, el checkout ofrece la tarifa de respaldo configurada y tú capturas la guía a mano desde el panel.

## 9. Render

- **Cron Job** cada 10 minutos: `python manage.py expirar_pedidos_online`. Libera el stock de quien no pagó.
- Variables de entorno: las de la sección 1 + `ENVIA_SANDBOX`, `MP_SANDBOX` (opcional).
- Usa un plan sin *sleep* para que los webhooks no lleguen con el servidor dormido. Mercado Pago reintenta, pero tarda.

## Correr los tests de la tienda

Sin tocar la base de producción (SQLite en memoria):

```bash
DATABASE_URL=sqlite:///:memory: python manage.py test tienda
```

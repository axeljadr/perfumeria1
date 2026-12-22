from .carrito import SESSION_KEY


def carrito(request):
    """Piezas en el carrito para el contador de la navbar (sin consultar la BD)."""
    datos = request.session.get(SESSION_KEY) if hasattr(request, "session") else None
    total = 0
    if isinstance(datos, dict):
        total = sum(int(c) for c in datos.values() if str(c).isdigit())
    return {"carrito_total_piezas": total}

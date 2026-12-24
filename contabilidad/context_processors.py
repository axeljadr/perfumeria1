from .models import Aviso


def avisos(request):
    """Avisos vigentes. Son consultas diferidas: solo corren si la plantilla las usa."""
    vigentes = Aviso.objects.vigentes()
    return {
        "avisos_popup": vigentes.filter(tipo="popup"),
        "avisos_banner": vigentes.filter(tipo="banner"),
        "avisos_importantes": vigentes.filter(tipo="importante"),
    }

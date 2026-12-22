"""Motor de filtros compartido por el catálogo y todos los paneles.

Cada vista declara sus filtros y el motor se encarga de leer la URL, validar,
filtrar el queryset y dar a la plantilla lo que necesita (`filtros/panel.html`).

    filtros = ConjuntoFiltros(
        request,
        [
            Busqueda(campos=["folio", "cliente_nombre"]),
            Opciones("estado", "Estado", Pedido.ESTADO_CHOICES, campo="estado"),
            RangoFechas("fecha", "Fecha", campo="fecha_creacion__date"),
        ],
        ordenes=[("recientes", "Más recientes", ["-fecha_creacion", "-pk"])],
    )
    pedidos = filtros.aplicar(Pedido.objects.all())

Dentro de un filtro las opciones se suman (O); entre filtros se cruzan (Y).
"""

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.paginator import Paginator
from django.db.models import Q

_VARIANTES = {
    "a": "aáàäâã",
    "e": "eéèëê",
    "i": "iíìïî",
    "o": "oóòöôõ",
    "u": "uúùüû",
    "n": "nñ",
    "c": "cç",
}
_CLASES = {base: f"[{v}{v.upper()}]" for base, v in _VARIANTES.items()}

MAX_TERMINOS = 8
MAX_TEXTO = 120


# ---------- Búsqueda de texto ----------
def _sin_acentos(texto):
    return "".join(
        c for c in unicodedata.normalize("NFD", texto) if not unicodedata.combining(c)
    )


def patron_flexible(termino):
    """Regex que ignora acentos ("jazmin" encuentra "Jazmín"). Sirve en Postgres y SQLite."""
    return "".join(
        _CLASES.get(_sin_acentos(c).lower()) or re.escape(c) for c in termino
    )


def terminos_de(texto):
    texto = (texto or "").replace("\x00", "")[:MAX_TEXTO]
    # "5ml" y "5 ml" se buscan como "5"
    texto = re.sub(r"\b(\d+)\s*ml\b", r"\1", texto, flags=re.IGNORECASE)
    return texto.split()[:MAX_TERMINOS]


def buscar(qs, texto, campos, exactos=()):
    """Cada palabra debe aparecer en alguno de los campos, en cualquier orden.

    `exactos` son campos que solo se comparan con palabras numéricas (id, ml).
    """
    for termino in terminos_de(texto):
        patron = patron_flexible(termino)
        condicion = Q()
        for campo in campos:
            condicion |= Q(**{f"{campo}__iregex": patron})
        numero = termino.lstrip("#")
        if exactos and re.fullmatch(r"[0-9]{1,9}", numero):
            for campo in exactos:
                condicion |= Q(**{campo: numero})
        qs = _filtrar_por_pk(qs, condicion)
    return qs


def _filtrar_por_pk(qs, condicion):
    """Filtra con subconsulta: cruzar relaciones no duplica filas ni altera sumas."""
    coincidencias = qs.model._default_manager.filter(condicion).order_by().values("pk")
    return qs.filter(pk__in=coincidencias)


# ---------- Filtros ----------
class Filtro:
    tipo = ""

    def __init__(self, clave, etiqueta, *, rapido=False):
        self.clave = clave
        self.etiqueta = etiqueta
        self.rapido = rapido
        self.con_inicial = False

    @property
    def claves(self):
        return [self.clave]

    def valores_iniciales(self):
        return {}

    def leer(self, params):
        raise NotImplementedError

    @property
    def activo(self):
        raise NotImplementedError

    def filtrar(self, qs):
        return qs

    def fichas(self):
        """[(texto, {clave: valor a quitar, o None para quitarla completa})]"""
        return []


class Busqueda(Filtro):
    tipo = "busqueda"

    def __init__(self, clave="q", etiqueta="Buscar", *, campos=(), exactos=(), placeholder="Buscar"):
        super().__init__(clave, etiqueta)
        self.campos = campos
        self.exactos = exactos
        self.placeholder = placeholder
        self.valor = ""

    def leer(self, params):
        self.valor = params.get(self.clave, "").replace("\x00", "").strip()[:MAX_TEXTO]

    @property
    def activo(self):
        return bool(self.valor)

    def filtrar(self, qs):
        return buscar(qs, self.valor, self.campos, self.exactos) if self.campos else qs

    def fichas(self):
        return [(f"“{self.valor}”", {self.clave: None})] if self.valor else []


class Opciones(Filtro):
    """Selección múltiple.

    `opciones`: (valor, etiqueta) para comparar contra `campo`, o
    (valor, etiqueta, Q) si cada opción tiene su propia condición. Sin campo ni Q
    la vista decide qué hacer con `valores`.
    `permite_todas`: en relaciones M2M deja elegir entre "cualquiera" y "todas".
    """

    tipo = "opciones"

    def __init__(self, clave, etiqueta, opciones, *, campo=None, permite_todas=False,
                 rapido=False, inicial=()):
        super().__init__(clave, etiqueta, rapido=rapido)
        self.condiciones = {}
        self.opciones = []
        for opcion in opciones:
            valor = str(opcion[0])
            self.opciones.append((valor, str(opcion[1])))
            if len(opcion) > 2:
                self.condiciones[valor] = opcion[2]
        self.campo = campo
        self.permite_todas = permite_todas
        self.inicial = [str(v) for v in inicial]
        self.con_inicial = bool(self.inicial)
        self.valores = []
        self.todas = False

    @property
    def clave_modo(self):
        return f"{self.clave}_modo"

    @property
    def claves(self):
        return [self.clave, self.clave_modo] if self.permite_todas else [self.clave]

    def valores_iniciales(self):
        return {self.clave: self.inicial} if self.inicial else {}

    def leer(self, params):
        pedidos = set(params.getlist(self.clave))
        self.valores = [v for v, _ in self.opciones if v in pedidos]
        self.todas = self.permite_todas and params.get(self.clave_modo) == "todas"

    @property
    def activo(self):
        return bool(self.valores)

    @property
    def con_buscador(self):
        return len(self.opciones) > 8

    @property
    def items(self):
        return [(v, e, v in self.valores) for v, e in self.opciones]

    def filtrar(self, qs):
        if not self.valores:
            return qs
        if self.condiciones:
            condicion = Q()
            for valor in self.valores:
                condicion |= self.condiciones[valor]
            return qs.filter(condicion)
        if not self.campo:
            return qs
        if self.todas:
            for valor in self.valores:
                qs = _filtrar_por_pk(qs, Q(**{self.campo: valor}))
            return qs
        condicion = Q(**{f"{self.campo}__in": self.valores})
        return _filtrar_por_pk(qs, condicion) if "__" in self.campo or self.permite_todas else qs.filter(condicion)

    def fichas(self):
        nombres = dict(self.opciones)
        return [(f"{self.etiqueta}: {nombres[v]}", {self.clave: v}) for v in self.valores]


class Interruptor(Filtro):
    """Casilla sí/no. `condicion` se aplica cuando está encendida."""

    tipo = "interruptor"

    def __init__(self, clave, etiqueta, condicion=None, *, rapido=False):
        super().__init__(clave, etiqueta, rapido=rapido)
        self.condicion = condicion
        self.valor = False

    def leer(self, params):
        self.valor = params.get(self.clave) == "1"

    @property
    def activo(self):
        return self.valor

    @property
    def items(self):
        return [("1", self.etiqueta, self.valor)]

    def filtrar(self, qs):
        return qs.filter(self.condicion) if self.valor and self.condicion is not None else qs

    def fichas(self):
        return [(self.etiqueta, {self.clave: None})] if self.valor else []


class _Rango(Filtro):
    def __init__(self, clave, etiqueta, *, campo=None, claves=None, inicial=(None, None)):
        super().__init__(clave, etiqueta)
        self.campo = campo
        self.clave_min, self.clave_max = claves or self._claves_por_defecto(clave)
        self.inicial = inicial
        self.con_inicial = any(v is not None for v in inicial)
        self.minimo = self.maximo = None

    @property
    def claves(self):
        return [self.clave_min, self.clave_max]

    def valores_iniciales(self):
        pares = zip(self.claves, self.inicial)
        return {clave: [str(valor)] for clave, valor in pares if valor is not None}

    def leer(self, params):
        self.minimo = self._convertir(params.get(self.clave_min))
        self.maximo = self._convertir(params.get(self.clave_max))
        if self.minimo is not None and self.maximo is not None and self.minimo > self.maximo:
            self.minimo, self.maximo = self.maximo, self.minimo

    @property
    def activo(self):
        return self.minimo is not None or self.maximo is not None

    def condicion(self, campo=None):
        campo = campo or self.campo
        condicion = Q()
        if self.minimo is not None:
            condicion &= Q(**{f"{campo}__gte": self.minimo})
        if self.maximo is not None:
            condicion &= Q(**{f"{campo}__lte": self.maximo})
        return condicion

    def filtrar(self, qs):
        return qs.filter(self.condicion()) if self.campo and self.activo else qs

    def fichas(self):
        fichas = []
        if self.minimo is not None:
            fichas.append((f"{self.etiqueta} desde {self._texto(self.minimo)}", {self.clave_min: None}))
        if self.maximo is not None:
            fichas.append((f"{self.etiqueta} hasta {self._texto(self.maximo)}", {self.clave_max: None}))
        return fichas


class RangoFechas(_Rango):
    """Para un DateTimeField usa `campo="creado_en__date"`."""

    tipo = "fechas"

    @staticmethod
    def _claves_por_defecto(clave):
        return f"{clave}_inicio", f"{clave}_fin"

    @staticmethod
    def _convertir(texto):
        try:
            return date.fromisoformat((texto or "").strip())
        except ValueError:
            return None

    @staticmethod
    def _texto(valor):
        return valor.strftime("%d/%m/%Y")

    @property
    def minimo_iso(self):
        return self.minimo.isoformat() if self.minimo else ""

    @property
    def maximo_iso(self):
        return self.maximo.isoformat() if self.maximo else ""


class RangoNumero(_Rango):
    tipo = "numeros"

    def __init__(self, clave, etiqueta, *, prefijo="$", **kwargs):
        super().__init__(clave, etiqueta, **kwargs)
        self.prefijo = prefijo

    @staticmethod
    def _claves_por_defecto(clave):
        return f"{clave}_min", f"{clave}_max"

    @staticmethod
    def _convertir(texto):
        try:
            valor = Decimal((texto or "").strip().replace(",", ""))
        except InvalidOperation:
            return None
        if not valor.is_finite() or abs(valor) >= 10**8:
            return None
        return valor.quantize(Decimal("0.01"))

    def _texto(self, valor):
        return f"{self.prefijo}{self._plano(valor)}"

    @staticmethod
    def _plano(valor):
        return f"{valor:f}".rstrip("0").rstrip(".") if valor is not None else ""

    @property
    def minimo_texto(self):
        return self._plano(self.minimo)

    @property
    def maximo_texto(self):
        return self._plano(self.maximo)


# ---------- Conjunto ----------
class ConjuntoFiltros:
    def __init__(self, request, filtros, ordenes=(), clave_orden="orden"):
        self.accion = request.path
        self.filtros = list(filtros)
        self.clave_orden = clave_orden
        self._por_clave = {f.clave: f for f in self.filtros}

        self.params = request.GET.copy()
        self.pagina = self.params.get("page")
        self.params.pop("page", None)
        for filtro in self.filtros:
            # Los valores iniciales solo aplican si la URL no menciona el filtro
            if not any(clave in self.params for clave in filtro.claves):
                for clave, valores in filtro.valores_iniciales().items():
                    self.params.setlist(clave, valores)
            filtro.leer(self.params)

        self.ordenes = [(clave, etiqueta) for clave, etiqueta, _ in ordenes]
        self._campos_orden = {clave: campos for clave, _, campos in ordenes}
        orden = self.params.get(clave_orden, "")
        self.orden = orden if orden in self._campos_orden else (self.ordenes[0][0] if self.ordenes else "")

    def __getitem__(self, clave):
        return self._por_clave[clave]

    def aplicar(self, qs, excepto=()):
        for filtro in self.filtros:
            if filtro.activo and filtro.clave not in excepto:
                qs = filtro.filtrar(qs)
        return qs.order_by(*self._campos_orden[self.orden]) if self.orden else qs

    def paginar(self, objetos, por_pagina):
        return Paginator(objetos, por_pagina).get_page(self.pagina)

    # --- Para la plantilla ---
    @property
    def busqueda(self):
        return next((f for f in self.filtros if f.tipo == "busqueda"), None)

    @property
    def en_panel(self):
        return [f for f in self.filtros if f.tipo not in ("busqueda", "interruptor")]

    @property
    def interruptores(self):
        return [f for f in self.filtros if f.tipo == "interruptor"]

    @property
    def total_activos(self):
        return sum(len(f.fichas()) for f in self.filtros if f.tipo != "busqueda")

    @property
    def hay_activos(self):
        return any(f.activo for f in self.filtros)

    @property
    def querystring(self):
        return self.params.urlencode()

    @property
    def prefijo_pagina(self):
        return f"?{self.querystring}&page=" if self.params else "?page="

    def _url(self, params):
        return f"?{params.urlencode()}" if params else self.accion

    def _url_sin(self, cambios):
        params = self.params.copy()
        for clave, valor in cambios.items():
            restantes = [] if valor is None else [v for v in params.getlist(clave) if v != valor]
            if restantes:
                params.setlist(clave, restantes)
            elif self._tiene_inicial(clave):
                params[clave] = ""  # presente pero vacío: "sin límite" en vez del valor inicial
            else:
                params.pop(clave, None)
        return self._url(params)

    def _tiene_inicial(self, clave):
        return any(f.con_inicial and clave in f.claves for f in self.filtros)

    @property
    def fichas(self):
        return [
            {"texto": texto, "url": self._url_sin(cambios)}
            for filtro in self.filtros
            for texto, cambios in filtro.fichas()
        ]

    @property
    def rapidos(self):
        """Atajos de un toque: cada uno enciende o apaga una opción."""
        atajos = []
        for filtro in self.filtros:
            if not filtro.rapido:
                continue
            for valor, etiqueta, elegido in filtro.items:
                if elegido:
                    url = self._url_sin({filtro.clave: valor})
                else:
                    params = self.params.copy()
                    params.setlist(filtro.clave, [v for v in params.getlist(filtro.clave) if v] + [valor])
                    url = self._url(params)
                atajos.append({"texto": etiqueta, "url": url, "activo": elegido})
        return atajos


# ---------- Opciones habituales ----------
def filtro_marca(perfumes, *, campo="marca", clave="marca", etiqueta="Marca"):
    """Marcas en uso; junta las que solo difieren en mayúsculas, acentos o espacios."""
    grupos = {}
    for marca in perfumes.order_by("marca").values_list("marca", flat=True).distinct():
        grupos.setdefault(_sin_acentos(marca).strip().casefold(), []).append(marca)
    opciones = sorted(
        ((variantes[0].strip(), variantes[0].strip(), Q(**{f"{campo}__in": variantes}))
         for clave_grupo, variantes in grupos.items() if clave_grupo),
        key=lambda opcion: _sin_acentos(opcion[0]).casefold(),
    )
    return Opciones(clave, etiqueta, opciones)


def opciones_modelo(qs, campo="nombre"):
    return [(str(pk), nombre) for pk, nombre in qs.order_by(campo).values_list("pk", campo)]


def opciones_perfume(perfumes):
    return [
        (str(pk), f"{marca} — {nombre}")
        for pk, marca, nombre in perfumes.order_by("marca", "nombre").values_list("pk", "marca", "nombre")
    ]


def opciones_texto(valores):
    """Valores distintos de un campo de texto libre, sin vacíos."""
    return [(v, v) for v in sorted({v for v in valores if v and v.strip()}, key=str.casefold)]


def opciones_volumen(presentaciones):
    def numero(texto):
        try:
            return float(texto)
        except ValueError:
            return float("inf")

    volumenes = presentaciones.order_by().values_list("volumen_ml", flat=True).distinct()
    return [(v, f"{v} ml") for v in sorted(volumenes, key=lambda v: (numero(v), v))]

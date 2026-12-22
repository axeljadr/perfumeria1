/* Comportamiento de la barra de filtros (templates/filtros/panel.html).
 * Sin JS el formulario sigue funcionando: es un GET normal con el panel abierto. */
(function () {
    "use strict";

    const movil = window.matchMedia("(max-width: 767px)");
    const normalizar = (t) => t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
    const iso = (f) => `${f.getFullYear()}-${String(f.getMonth() + 1).padStart(2, "0")}-${String(f.getDate()).padStart(2, "0")}`;

    function periodo(nombre) {
        const hoy = new Date();
        const [a, m, d] = [hoy.getFullYear(), hoy.getMonth(), hoy.getDate()];
        switch (nombre) {
            case "hoy": return [hoy, hoy];
            case "7": return [new Date(a, m, d - 6), hoy];
            case "30": return [new Date(a, m, d - 29), hoy];
            case "mes": return [new Date(a, m, 1), hoy];
            case "mes-pasado": return [new Date(a, m - 1, 1), new Date(a, m, 0)];
            default: return [new Date(a, 0, 1), hoy];
        }
    }

    function contar(form) {
        let total = 0;
        form.querySelectorAll("[data-fl-panel] input[name]").forEach((c) => {
            if (c.type === "hidden" || "flModo" in c.dataset) return;
            if (c.type === "checkbox" ? c.checked : c.value) total += 1;
        });
        const contador = form.querySelector("[data-fl-contador]");
        contador.textContent = total;
        contador.hidden = total === 0;
    }

    // Campos vacíos (o con el orden por defecto) no viajan en la URL.
    function sobra(campo, form) {
        if ("conservar" in campo.dataset) return false;
        if (campo.dataset.omitir !== undefined) return campo.value === campo.dataset.omitir;
        if ("flModo" in campo.dataset) {
            const clave = campo.name.replace(/_modo$/, "");
            return !form.querySelector(`input[name="${clave}"]:checked`);
        }
        return campo.value === "";
    }

    document.querySelectorAll("form[data-filtros]").forEach((form) => {
        const boton = form.querySelector("[data-fl-alternar]");
        const panel = form.querySelector("[data-fl-panel]");
        form.dataset.listo = "";

        function alternar(abrir) {
            panel.classList.toggle("abierto", abrir);
            boton.setAttribute("aria-expanded", String(abrir));
        }

        boton.addEventListener("click", () => alternar(!panel.classList.contains("abierto")));
        form.addEventListener("keydown", (e) => {
            if (e.key === "Escape" && panel.classList.contains("abierto")) {
                alternar(false);
                boton.focus();
            }
        });

        // En móvil solo se despliegan los grupos en uso; en escritorio, todos.
        const grupos = form.querySelectorAll("[data-fl-grupo]");
        const acomodar = () => grupos.forEach((g) => { g.open = !movil.matches || "activo" in g.dataset; });
        acomodar();
        movil.addEventListener("change", acomodar);

        form.querySelectorAll("[data-fl-buscar-opcion]").forEach((entrada) => {
            const opciones = entrada.parentElement.querySelectorAll(".fl-opciones .fl-opcion");
            entrada.addEventListener("input", () => {
                const termino = normalizar(entrada.value.trim());
                opciones.forEach((o) => { o.hidden = !normalizar(o.textContent).includes(termino); });
            });
            entrada.addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
        });

        form.querySelectorAll("[data-fl-periodos]").forEach((caja) => {
            caja.hidden = false;
            caja.addEventListener("click", (e) => {
                const elegido = e.target.closest("button[data-periodo]");
                if (!elegido) return;
                const [desde, hasta] = periodo(elegido.dataset.periodo);
                const grupo = caja.closest("[data-fl-grupo]");
                grupo.querySelector("[data-fl-desde]").value = iso(desde);
                const campoHasta = grupo.querySelector("[data-fl-hasta]");
                campoHasta.value = iso(hasta);
                campoHasta.dispatchEvent(new Event("change", { bubbles: true }));
            });
        });

        form.addEventListener("change", (e) => {
            contar(form);
            if (e.target.matches("[data-fl-orden]")) form.requestSubmit();
        });

        form.addEventListener("submit", () => {
            const omitidos = [...form.elements].filter((c) => c.name && !c.disabled && sobra(c, form));
            omitidos.forEach((c) => { c.disabled = true; });
            // Se reactivan enseguida: el navegador ya tomó los datos del envío.
            setTimeout(() => omitidos.forEach((c) => { c.disabled = false; }), 0);
        });
    });
})();

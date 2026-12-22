/* Tienda en línea: agregar al carrito sin recargar la página.
 *
 * Mejora progresiva: cualquier <form data-agregar-carrito> funciona sin JS
 * (POST normal). Con JS se envía por fetch, se actualiza el contador de la
 * navbar ([data-carrito-contador]) y se muestra un aviso.
 */
(function () {
    "use strict";

    function obtenerCookie(nombre) {
        const par = document.cookie.split("; ").find((c) => c.startsWith(nombre + "="));
        return par ? decodeURIComponent(par.split("=")[1]) : "";
    }

    function actualizarContador(total) {
        document.querySelectorAll("[data-carrito-contador]").forEach((el) => {
            el.textContent = total;
            el.dataset.vacio = total > 0 ? "false" : "true";
        });
    }

    let toastTimer;
    function mostrarToast(mensaje, conLink) {
        let toast = document.querySelector(".t-toast");
        if (!toast) {
            toast = document.createElement("div");
            toast.className = "t-toast";
            toast.setAttribute("role", "status");
            document.body.appendChild(toast);
        }
        toast.textContent = mensaje;
        if (conLink && window.TIENDA_URL_CARRITO) {
            const a = document.createElement("a");
            a.href = window.TIENDA_URL_CARRITO;
            a.textContent = "Ver carrito";
            toast.appendChild(a);
        }
        toast.classList.add("visible");
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toast.classList.remove("visible"), 3500);
    }

    async function agregar(form) {
        const boton = form.querySelector("button[type=submit]");
        if (boton) boton.disabled = true;
        try {
            const respuesta = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                headers: {
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRFToken": obtenerCookie("csrftoken"),
                    Accept: "application/json",
                },
                credentials: "same-origin",
            });
            const datos = await respuesta.json().catch(() => ({}));
            if (typeof datos.total_piezas === "number") actualizarContador(datos.total_piezas);
            mostrarToast(datos.mensaje || (respuesta.ok ? "Agregado al carrito." : "No se pudo agregar."), respuesta.ok);
        } catch (error) {
            form.submit(); // sin red/JS roto: envío normal
            return;
        } finally {
            if (boton) boton.disabled = false;
        }
    }

    document.addEventListener("submit", (evento) => {
        const form = evento.target.closest("form[data-agregar-carrito]");
        if (!form) return;
        evento.preventDefault();
        agregar(form);
    });

    // Detalle de perfume: al elegir una presentación (.btn-presentacion con
    // data-id y data-stock) se actualiza el formulario de agregar al carrito.
    function sincronizarPresentacion(btn) {
        const form = document.querySelector("form[data-agregar-carrito][data-sincronizar]");
        if (!form || !btn.dataset.id) return;
        const stock = parseInt(btn.dataset.stock, 10) || 0;
        form.querySelector('[name="presentacion_id"]').value = btn.dataset.id;
        const cantidad = form.querySelector('[name="cantidad"]');
        if (cantidad) {
            cantidad.max = Math.max(stock, 1);
            cantidad.value = 1;
        }
        const boton = form.querySelector("button[type=submit]");
        if (boton) {
            boton.disabled = stock <= 0;
            boton.textContent = stock > 0 ? "Agregar al carrito" : "Agotado";
        }
    }

    document.addEventListener("click", (evento) => {
        const btn = evento.target.closest(".btn-presentacion[data-id]");
        if (btn) sincronizarPresentacion(btn);
    });

    document.addEventListener("DOMContentLoaded", () => {
        const activo = document.querySelector(".btn-presentacion.activo[data-id]");
        if (activo) sincronizarPresentacion(activo);
    });

    // API para otros scripts (p. ej. la vista rápida, que arma su HTML en JS).
    window.Tienda = { agregar, actualizarContador, mostrarToast, obtenerCookie };
})();

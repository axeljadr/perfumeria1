/* Menú lateral (drawer) accesible: botón, overlay, Escape y cierre al navegar. */
(function () {
    "use strict";

    const navToggle = document.getElementById("navToggle");
    const navLinks = document.getElementById("navLinks");
    const navOverlay = document.getElementById("navOverlay");
    const navCerrar = document.getElementById("navCerrar");
    if (!navToggle || !navLinks || !navOverlay) return;

    function abrir() {
        navOverlay.hidden = false;
        requestAnimationFrame(() => navOverlay.classList.add("activo"));
        navLinks.classList.add("open");
        navLinks.setAttribute("aria-hidden", "false");
        navToggle.setAttribute("aria-expanded", "true");
        document.body.classList.add("menu-open");
        const primero = navLinks.querySelector("a, button");
        if (primero) primero.focus();
    }

    function cerrar() {
        if (!navLinks.classList.contains("open")) return;
        navLinks.classList.remove("open");
        navLinks.setAttribute("aria-hidden", "true");
        navOverlay.classList.remove("activo");
        navToggle.setAttribute("aria-expanded", "false");
        document.body.classList.remove("menu-open");
        setTimeout(() => { navOverlay.hidden = true; }, 200);
        navToggle.focus();
    }

    navToggle.addEventListener("click", () => (navLinks.classList.contains("open") ? cerrar() : abrir()));
    navOverlay.addEventListener("click", cerrar);
    if (navCerrar) navCerrar.addEventListener("click", cerrar);
    navLinks.querySelectorAll("a").forEach((a) => a.addEventListener("click", cerrar));
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") cerrar(); });
    window.addEventListener("resize", () => { if (window.innerWidth >= 992) cerrar(); });
})();

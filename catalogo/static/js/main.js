function seleccionarPresentacion(btn) {
  // Quitar activo de todos
  document
    .querySelectorAll(".btn-presentacion")
    .forEach((b) => b.classList.remove("activo"));
  btn.classList.add("activo");

  // Actualizar precio y stock
  const precio = btn.dataset.precio;
  const stock = parseInt(btn.dataset.stock);

  const dinero = (n) =>
    `$${parseFloat(n).toLocaleString("es-MX", { minimumFractionDigits: 2 })}`;
  document.getElementById("precio-display").textContent = dinero(precio);
  const antes = document.getElementById("precio-antes");
  antes.hidden = !btn.dataset.antes;
  if (btn.dataset.antes) antes.textContent = dinero(btn.dataset.antes);
  document.getElementById("stock-display").textContent =
    stock > 0 ? "En stock" : "Disponible por pedido";
}

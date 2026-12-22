from django.core.management.base import BaseCommand

from tienda.servicios import expirar_vencidos


class Command(BaseCommand):
    help = "Libera el inventario de pedidos en línea que no se pagaron a tiempo (correr cada 10-15 min)."

    def handle(self, *args, **options):
        total = expirar_vencidos()
        self.stdout.write(self.style.SUCCESS(f"Pedidos expirados: {total}"))

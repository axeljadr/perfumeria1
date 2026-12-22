from django.db import migrations, models


def marcar_surtidos(apps, schema_editor):
    """Los pedidos que ya descontaron inventario tienen todas sus líneas surtidas."""
    PedidoApartadoItem = apps.get_model("apartados", "PedidoApartadoItem")
    PedidoApartadoItem.objects.filter(pedido__inventario_descontado=True).update(surtido=True)


class Migration(migrations.Migration):

    dependencies = [
        ("apartados", "0006_pagoapartado_anulado_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="pedidoapartadoitem",
            name="surtido",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Ya se descontó del inventario. Si es falso, la línea está por surtir.",
            ),
        ),
        migrations.RunPython(marcar_surtidos, migrations.RunPython.noop),
    ]

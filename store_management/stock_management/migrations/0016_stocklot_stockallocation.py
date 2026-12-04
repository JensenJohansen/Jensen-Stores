from datetime import datetime

from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


def backfill_stock_lots(apps, schema_editor):
    Goods = apps.get_model("stock_management", "Goods")
    PurchaseOrderItem = apps.get_model("stock_management", "PurchaseOrderItem")
    StockLot = apps.get_model("stock_management", "StockLot")
    opening_time = timezone.make_aware(datetime(2000, 1, 1))

    for goods in Goods.objects.all().iterator():
        items = (
            PurchaseOrderItem.objects.filter(
                goods_id=goods.id,
                purchase_order__status="received",
            )
            .select_related("purchase_order")
            .order_by("purchase_order__received_at", "id")
        )
        layers = []
        for item in items:
            received_at = item.purchase_order.received_at or item.date_added or timezone.now()
            layers.append((item.id, item.quantity or 0, item.unit_cost or 0, received_at))

        received_total = sum(layer[1] for layer in layers)
        on_hand = goods.goods_quantity or 0
        if on_hand > received_total:
            layers.insert(
                0,
                (None, on_hand - received_total, goods.buying_price or 0, opening_time),
            )

        left = on_hand
        oldest_cost = None
        for purchase_item_id, quantity, unit_cost, received_at in layers:
            remaining = min(quantity, max(left, 0))
            left -= remaining
            if remaining > 0 and oldest_cost is None:
                oldest_cost = unit_cost
            StockLot.objects.create(
                goods_id=goods.id,
                purchase_item_id=purchase_item_id,
                store_id=goods.store_id,
                unit_cost=unit_cost,
                quantity_received=quantity,
                quantity_remaining=remaining,
                received_at=received_at,
                source="purchase" if purchase_item_id else "opening",
            )

        if not layers and on_hand > 0:
            oldest_cost = goods.buying_price or 0
            StockLot.objects.create(
                goods_id=goods.id,
                purchase_item_id=None,
                store_id=goods.store_id,
                unit_cost=oldest_cost,
                quantity_received=on_hand,
                quantity_remaining=on_hand,
                received_at=opening_time,
                source="opening",
            )

        if oldest_cost is not None:
            goods.buying_price = int(round(oldest_cost))
            goods.save(update_fields=["buying_price"])


class Migration(migrations.Migration):

    dependencies = [
        ("order_management", "0006_order_authorization_status_enum"),
        ("stock_management", "0015_alter_goodstype_goods_type_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="StockLot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("unit_cost", models.FloatField(verbose_name="unit cost")),
                ("quantity_received", models.IntegerField(verbose_name="quantity received")),
                ("quantity_remaining", models.IntegerField(verbose_name="quantity remaining")),
                ("received_at", models.DateTimeField(verbose_name="received at")),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("purchase", "Purchase"),
                            ("opening", "Opening balance"),
                            ("transfer", "Transfer"),
                            ("return", "Return"),
                        ],
                        default="purchase",
                        max_length=20,
                        verbose_name="source",
                    ),
                ),
                (
                    "goods",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="stock_lots",
                        to="stock_management.goods",
                        verbose_name="goods",
                    ),
                ),
                (
                    "purchase_item",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="stock_lots",
                        to="stock_management.purchaseorderitem",
                        verbose_name="purchase item",
                    ),
                ),
                (
                    "store",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="stock_lots",
                        to="stock_management.store",
                        verbose_name="store",
                    ),
                ),
            ],
            options={
                "verbose_name": "Stock lot",
                "verbose_name_plural": "Stock lots",
                "ordering": ["received_at", "id"],
            },
        ),
        migrations.CreateModel(
            name="StockAllocation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quantity", models.IntegerField(verbose_name="quantity")),
                ("unit_cost", models.FloatField(verbose_name="unit cost")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="created at")),
                (
                    "goods_order",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="cost_allocations",
                        to="order_management.goodsorder",
                        verbose_name="goods order",
                    ),
                ),
                (
                    "lot",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="allocations",
                        to="stock_management.stocklot",
                        verbose_name="stock lot",
                    ),
                ),
            ],
            options={
                "verbose_name": "Stock allocation",
                "verbose_name_plural": "Stock allocations",
            },
        ),
        migrations.RunPython(backfill_stock_lots, migrations.RunPython.noop),
    ]

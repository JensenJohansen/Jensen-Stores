from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import GoodsUpdate, StockAllocation, StockLot


def sync_displayed_cost(goods):
    oldest = (
        StockLot.objects.filter(goods=goods, quantity_remaining__gt=0)
        .order_by("received_at", "id")
        .first()
    )
    if oldest is None:
        return
    goods.buying_price = int(round(oldest.unit_cost or 0))
    goods.save(update_fields=["buying_price"])


def ensure_lots_cover(goods, quantity):
    lot_count = StockLot.objects.filter(goods=goods).count()
    if lot_count == 0 and (goods.goods_quantity or 0) > 0:
        StockLot.objects.create(
            goods=goods,
            store=goods.store,
            unit_cost=goods.buying_price or 0,
            quantity_received=goods.goods_quantity,
            quantity_remaining=goods.goods_quantity,
            received_at=timezone.now(),
            source="opening",
        )

    covered = (
        StockLot.objects.filter(goods=goods, quantity_remaining__gt=0).aggregate(
            total=Sum("quantity_remaining")
        )["total"]
        or 0
    )
    shortfall = quantity - covered
    if shortfall > 0:
        StockLot.objects.create(
            goods=goods,
            store=goods.store,
            unit_cost=goods.buying_price or 0,
            quantity_received=shortfall,
            quantity_remaining=shortfall,
            received_at=timezone.now(),
            source="opening",
        )


def consume_lots(goods, quantity):
    if quantity <= 0:
        return []

    ensure_lots_cover(goods, quantity)
    remaining = quantity
    taken = []
    lots = (
        StockLot.objects.select_for_update()
        .filter(goods=goods, quantity_remaining__gt=0)
        .order_by("received_at", "id")
    )
    for lot in lots:
        if remaining <= 0:
            break
        take = min(lot.quantity_remaining, remaining)
        lot.quantity_remaining -= take
        lot.save(update_fields=["quantity_remaining"])
        taken.append((lot, take, lot.unit_cost))
        remaining -= take

    if remaining > 0:
        raise ValidationError("Not enough stock layers to cover this quantity.")

    sync_displayed_cost(goods)
    return taken


def allocate_sale(goods_order):
    if goods_order.cost_allocations.exists():
        return
    slices = consume_lots(goods_order.goods, goods_order.goods_quantity)
    StockAllocation.objects.bulk_create(
        [
            StockAllocation(
                goods_order=goods_order,
                lot=lot,
                quantity=qty,
                unit_cost=cost,
            )
            for lot, qty, cost in slices
        ]
    )


def restore_sale(goods_order):
    allocations = list(goods_order.cost_allocations.select_related("lot"))
    if allocations:
        for allocation in allocations:
            lot = StockLot.objects.select_for_update().get(id=allocation.lot_id)
            lot.quantity_remaining += allocation.quantity
            lot.save(update_fields=["quantity_remaining"])
        goods_order.cost_allocations.all().delete()
    else:
        goods = goods_order.goods
        StockLot.objects.create(
            goods=goods,
            store=goods.store,
            unit_cost=goods.buying_price or 0,
            quantity_received=goods_order.goods_quantity,
            quantity_remaining=goods_order.goods_quantity,
            received_at=timezone.now(),
            source="return",
        )
    sync_displayed_cost(goods_order.goods)


def restore_returned_quantity(goods_order, quantity):
    left = quantity
    allocations = goods_order.cost_allocations.select_related("lot").order_by("-id")
    for allocation in allocations:
        if left <= 0:
            break
        lot = StockLot.objects.select_for_update().get(id=allocation.lot_id)
        room = max(lot.quantity_received - lot.quantity_remaining, 0)
        put = min(room, left, allocation.quantity)
        if put <= 0:
            continue
        lot.quantity_remaining += put
        lot.save(update_fields=["quantity_remaining"])
        left -= put

    if left > 0:
        goods = goods_order.goods
        StockLot.objects.create(
            goods=goods,
            store=goods.store,
            unit_cost=goods.buying_price or 0,
            quantity_received=left,
            quantity_remaining=left,
            received_at=timezone.now(),
            source="return",
        )
    sync_displayed_cost(goods_order.goods)


def release_purchase_lot(lot, quantity):
    if quantity <= 0:
        return
    if quantity > (lot.quantity_remaining or 0):
        raise ValidationError("Only unsold units from this purchase can be returned.")
    lot.quantity_remaining -= quantity
    lot.save(update_fields=["quantity_remaining"])
    sync_displayed_cost(lot.goods)


def transfer_lots(source_goods, target_goods, quantity):
    slices = consume_lots(source_goods, quantity)
    for lot, qty, cost in slices:
        StockLot.objects.create(
            goods=target_goods,
            store=target_goods.store,
            unit_cost=cost,
            quantity_received=qty,
            quantity_remaining=qty,
            received_at=lot.received_at,
            source="transfer",
        )
    sync_displayed_cost(target_goods)


def receive_purchase_item(item, received_at, acting_user):
    from .models import Goods

    goods = Goods.objects.select_for_update().get(id=item.goods_id)
    quantity_available = goods.goods_quantity
    goods.goods_quantity = quantity_available + item.quantity
    goods.save(update_fields=["goods_quantity"])
    StockLot.objects.create(
        goods=goods,
        purchase_item=item,
        store=goods.store,
        unit_cost=item.unit_cost,
        quantity_received=item.quantity,
        quantity_remaining=item.quantity,
        received_at=received_at,
        source="purchase",
    )
    sync_displayed_cost(goods)
    GoodsUpdate.objects.create(
        goods=goods,
        updated_by=acting_user,
        authorized_by=acting_user,
        quantity_available=quantity_available,
        quantity_added=item.quantity,
        goods_update_reason="purchase_order_receipt",
    )

import math
from collections import defaultdict
from datetime import datetime, time, timedelta
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from knox.auth import TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from user_management.permissions import IsShopOwner

from .models import Goods, Leakage, SalesReturn, StockAllocation

BUY_COVER_DAYS = 14
TARGET_COVER_DAYS = 30
ALLOWED_DAYS = (7, 30, 90)


def _end_day(raw_date):
    parsed = parse_date(raw_date) if raw_date else None
    return parsed or timezone.localdate()


def _window_days(raw_days):
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        return 30
    return days if days in ALLOWED_DAYS else 30


def _local_day(value):
    if value is None:
        return None
    if timezone.is_aware(value):
        return timezone.localtime(value).date()
    return value.date()


def _bucket_day(day, weekly):
    if not weekly:
        return day
    return day - timedelta(days=day.weekday())


def _money(value):
    return f"TZS {value:,.0f}"


def _cover_label(cover):
    if cover is None:
        return "No sales"
    if cover < 1:
        return "Under 1 day left"
    return f"{cover:g} days of stock left"


def build_stock_insights(user, end_day, days, store_id=None):
    start_day = end_day - timedelta(days=days - 1)
    start = timezone.make_aware(datetime.combine(start_day, time.min))
    end = timezone.make_aware(datetime.combine(end_day + timedelta(days=1), time.min))
    weekly = days > 45
    company_id = getattr(user, "user_company_id", None)

    goods = Goods.objects.select_related("goods_type", "store")
    if company_id:
        goods = goods.filter(store__company_id=company_id)
    goods = list(goods)
    stores = sorted(
        {item.store_id: item.store.store_name for item in goods if item.store_id}.items(),
        key=lambda pair: (pair[1] or "").lower(),
    )
    if store_id is not None:
        goods = [item for item in goods if item.store_id == store_id]

    sold = defaultdict(lambda: {"quantity": 0, "sales_value": 0})
    trend_totals = defaultdict(lambda: {"quantity": 0, "sales_value": 0})
    allocations = StockAllocation.objects.filter(
        created_at__gte=start,
        created_at__lt=end,
        goods_order__issued_status=True,
    ).select_related("goods_order")
    if company_id:
        allocations = allocations.filter(goods_order__goods__store__company_id=company_id)
    if store_id is not None:
        allocations = allocations.filter(goods_order__goods__store_id=store_id)

    for allocation in allocations:
        quantity = allocation.quantity or 0
        sales_value = quantity * (allocation.goods_order.price or 0)
        goods_id = allocation.goods_order.goods_id
        sold[goods_id]["quantity"] += quantity
        sold[goods_id]["sales_value"] += sales_value
        bucket = _bucket_day(_local_day(allocation.created_at), weekly)
        trend_totals[bucket]["quantity"] += quantity
        trend_totals[bucket]["sales_value"] += sales_value

    returns = SalesReturn.objects.filter(date_added__gte=start, date_added__lt=end).select_related("goods_order")
    if company_id:
        returns = returns.filter(goods_order__goods__store__company_id=company_id)
    if store_id is not None:
        returns = returns.filter(goods_order__goods__store_id=store_id)
    for item in returns:
        quantity = item.returned_quantity or 0
        sales_value = quantity * (item.goods_order.price or 0)
        goods_id = item.goods_order.goods_id
        sold[goods_id]["quantity"] -= quantity
        sold[goods_id]["sales_value"] -= sales_value
        bucket = _bucket_day(_local_day(item.date_added), weekly)
        trend_totals[bucket]["quantity"] -= quantity
        trend_totals[bucket]["sales_value"] -= sales_value

    leaked = defaultdict(int)
    leakages = Leakage.objects.filter(broken_date__gte=start, broken_date__lt=end)
    if company_id:
        leakages = leakages.filter(goods__store__company_id=company_id)
    if store_id is not None:
        leakages = leakages.filter(goods__store_id=store_id)
    for item in leakages:
        leaked[item.goods_id] += item.amount_broken or 0

    products = []
    for item in goods:
        movement = sold.get(item.id, {"quantity": 0, "sales_value": 0})
        sold_quantity = max(int(movement["quantity"]), 0)
        sales_value = round(max(movement["sales_value"], 0), 2)
        on_hand = item.goods_quantity or 0
        leakage_quantity = leaked.get(item.id, 0)
        if on_hand <= 0 and sold_quantity <= 0 and leakage_quantity <= 0:
            continue
        buying_price = item.buying_price or 0
        daily_rate = sold_quantity / days
        cover = round(on_hand / daily_rate, 1) if daily_rate > 0 else None
        buy_quantity = 0
        if daily_rate > 0 and (cover is None or cover < BUY_COVER_DAYS):
            buy_quantity = max(math.ceil(daily_rate * TARGET_COVER_DAYS) - on_hand, 0)
        products.append(
            {
                "goods_name": item.goods_name,
                "goods_number": item.goods_number,
                "store": item.store.store_name if item.store_id else "",
                "type": item.goods_type.goods_type if item.goods_type_id else "No type",
                "on_hand": on_hand,
                "sold_quantity": sold_quantity,
                "sales_value": sales_value,
                "daily_rate": round(daily_rate, 2),
                "cover_days": cover,
                "stock_value": on_hand * buying_price,
                "buying_price": buying_price,
                "leakage_quantity": leakage_quantity,
                "buy_quantity": buy_quantity,
                "buy_value": buy_quantity * buying_price,
            }
        )

    fast = sorted(
        [row for row in products if row["sold_quantity"] > 0],
        key=lambda row: (-row["sold_quantity"], -row["sales_value"], (row["goods_name"] or "").lower()),
    )
    slow = sorted(
        [row for row in products if row["on_hand"] > 0 and row["sold_quantity"] == 0],
        key=lambda row: (-row["stock_value"], -row["on_hand"], (row["goods_name"] or "").lower()),
    )
    buy = sorted(
        [row for row in products if row["buy_quantity"] > 0],
        key=lambda row: (-row["buy_quantity"], -row["sold_quantity"], (row["goods_name"] or "").lower()),
    )
    sold_total = sum(row["sold_quantity"] for row in products)
    for row in fast:
        row["share"] = round((row["sold_quantity"] / sold_total) * 100, 1) if sold_total else 0

    trend = []
    cursor = _bucket_day(start_day, weekly)
    while cursor <= end_day:
        point = trend_totals.get(cursor, {"quantity": 0, "sales_value": 0})
        trend.append(
            {
                "date": cursor.isoformat(),
                "quantity": max(int(point["quantity"]), 0),
                "sales_value": round(max(point["sales_value"], 0), 2),
            }
        )
        cursor += timedelta(days=7 if weekly else 1)

    totals = {
        "sold_quantity": sold_total,
        "sales_value": round(sum(row["sales_value"] for row in products), 2),
        "stock_quantity": sum(max(row["on_hand"], 0) for row in products),
        "stock_value": round(sum(max(row["stock_value"], 0) for row in products), 2),
        "leakage_quantity": sum(row["leakage_quantity"] for row in products),
        "leakage_value": round(sum(row["leakage_quantity"] * row["buying_price"] for row in products), 2),
        "buy_quantity": sum(row["buy_quantity"] for row in buy),
        "buy_value": round(sum(row["buy_value"] for row in buy), 2),
        "slow_value": round(sum(row["stock_value"] for row in slow if row["stock_value"] > 0), 2),
        "slow_count": len(slow),
        "buy_count": len(buy),
    }
    insights = _insights(days, totals, fast[:1], slow[:1])
    return {
        "start_date": start_day.isoformat(),
        "end_date": end_day.isoformat(),
        "days": days,
        "weekly": weekly,
        "store_id": store_id,
        "stores": [{"id": store_id_value, "name": name} for store_id_value, name in stores],
        "totals": totals,
        "insights": insights,
        "trend": trend,
        "fast": fast[:8],
        "slow": slow[:8],
        "buy": buy[:12],
        "products": products,
    }


def _insights(days, totals, fast, slow):
    notes = [
        f"In {days} days the store sold {totals['sold_quantity']} units for {_money(totals['sales_value'])}.",
        f"Stock on hand is worth {_money(totals['stock_value'])}.",
    ]
    if fast:
        leader = fast[0]
        notes.append(
            f"{leader['goods_name']} is the fastest, with {leader['sold_quantity']} sold"
            f" ({leader['share']}% of units). {_cover_label(leader['cover_days'])}."
        )
    else:
        notes.append("No issued sales were recorded in this period, so nothing can be ranked as fast moving yet.")
    if totals["slow_count"]:
        notes.append(
            f"{totals['slow_count']} items have stock and no sales in this period, worth {_money(totals['slow_value'])}."
        )
    if totals["buy_count"]:
        notes.append(
            f"Buy {totals['buy_quantity']} units across {totals['buy_count']} products"
            f" to hold about {TARGET_COVER_DAYS} days of the current sales pace."
            f" That purchase is about {_money(totals['buy_value'])} at today's buying prices."
        )
    else:
        notes.append("Nothing needs buying for the current sales pace. Selling items still have at least 14 days of stock.")
    if totals["leakage_quantity"]:
        notes.append(
            f"Leakage in this period is {totals['leakage_quantity']} units, about {_money(totals['leakage_value'])} at buying price."
        )
    return notes


def _excel_response(report):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Stock insights"
    sheet["A1"] = f"Stock insights {report['start_date']} to {report['end_date']}"
    sheet["A1"].font = Font(bold=True, size=14)
    sheet.append([])
    headers = [
        "Goods",
        "Number",
        "Store",
        "Type",
        "On hand",
        "Sold",
        "Sales value",
        "Per day",
        "Days of cover",
        "Stock value",
        "Leakage",
        "Buy quantity",
        "Buy value",
    ]
    sheet.append(headers)
    for cell in sheet[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="121660")
    for row in sorted(report["products"], key=lambda item: (-item["sold_quantity"], (item["goods_name"] or "").lower())):
        sheet.append([
            row["goods_name"],
            row["goods_number"],
            row["store"],
            row["type"],
            row["on_hand"],
            row["sold_quantity"],
            row["sales_value"],
            row["daily_rate"],
            row["cover_days"] if row["cover_days"] is not None else "No sales",
            row["stock_value"],
            row["leakage_quantity"],
            row["buy_quantity"],
            row["buy_value"],
        ])
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 16
    sheet.column_dimensions["A"].width = 28

    buffer = BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    filename = f"stock-insights-{report['end_date']}.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


class StockInsightsAPIView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated, IsShopOwner]
    required_permissions = ["order_management.view_order"]

    def get(self, request):
        end_day = _end_day(request.query_params.get("date"))
        days = _window_days(request.query_params.get("days"))
        raw_store = request.query_params.get("store")
        store_id = None
        if raw_store not in (None, "", "all"):
            try:
                store_id = int(raw_store)
            except (TypeError, ValueError):
                store_id = None
        report = build_stock_insights(request.user, end_day, days, store_id)
        export_format = (request.query_params.get("export") or "json").lower()
        if export_format in ("xlsx", "excel"):
            return _excel_response(report)
        report.pop("products", None)
        return Response(report)

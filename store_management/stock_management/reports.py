from io import BytesIO

from django.db.models import Min, Sum
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from knox.auth import TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from user_management.permissions import IsShopOwner

from .models import Goods, GoodsUpdate, StockLot

NO_TYPE = "No type"


def _report_day(raw_date):
    parsed = parse_date(raw_date) if raw_date else None
    return parsed or timezone.localdate()


def _lot_day(value):
    if value is None:
        return None
    if timezone.is_aware(value):
        return timezone.localtime(value).date()
    return value.date()


def _existed_on(day, today, first_update, first_lot):
    lot_day = _lot_day(first_lot)
    if lot_day is not None and lot_day <= day:
        return True
    if first_update is not None and first_update <= day:
        return True
    return lot_day is None and first_update is None and day >= today


def build_stock_on_hand(user, day):
    goods = Goods.objects.select_related("goods_type", "store")
    company_id = getattr(user, "user_company_id", None)
    if company_id:
        goods = goods.filter(store__company_id=company_id)
    goods = list(goods)
    goods_ids = [item.id for item in goods]

    future_deltas = {
        row["goods_id"]: row["delta"] or 0
        for row in GoodsUpdate.objects.filter(goods_id__in=goods_ids, updated_on__gt=day)
        .values("goods_id")
        .annotate(delta=Sum("quantity_added"))
    }
    first_updates = {
        row["goods_id"]: row["first_on"]
        for row in GoodsUpdate.objects.filter(goods_id__in=goods_ids)
        .values("goods_id")
        .annotate(first_on=Min("updated_on"))
    }
    first_lots = {
        row["goods_id"]: row["first_on"]
        for row in StockLot.objects.filter(goods_id__in=goods_ids)
        .values("goods_id")
        .annotate(first_on=Min("received_at"))
    }

    today = timezone.localdate()
    grouped = {}
    for item in goods:
        if not _existed_on(day, today, first_updates.get(item.id), first_lots.get(item.id)):
            continue
        quantity = (item.goods_quantity or 0) - future_deltas.get(item.id, 0)
        if quantity <= 0:
            continue
        buying_price = item.buying_price or 0
        type_name = item.goods_type.goods_type if item.goods_type_id else NO_TYPE
        bucket = grouped.setdefault(
            type_name,
            {"type": type_name, "quantity": 0, "value": 0, "rows": []},
        )
        bucket["rows"].append(
            {
                "goods_name": item.goods_name,
                "goods_number": item.goods_number,
                "store": item.store.store_name if item.store_id else "",
                "quantity": quantity,
                "buying_price": buying_price,
                "value": quantity * buying_price,
            }
        )
        bucket["quantity"] += quantity
        bucket["value"] += quantity * buying_price

    groups = sorted(grouped.values(), key=lambda group: (group["type"] == NO_TYPE, group["type"].lower()))
    for group in groups:
        group["rows"].sort(key=lambda row: ((row["goods_name"] or "").lower(), (row["store"] or "").lower()))
        group["value"] = round(group["value"], 2)
        for row in group["rows"]:
            row["buying_price"] = round(row["buying_price"], 2)
            row["value"] = round(row["value"], 2)

    totals = {
        "quantity": sum(group["quantity"] for group in groups),
        "value": round(sum(group["value"] for group in groups), 2),
        "types": len(groups),
    }
    return groups, totals


def _money(value):
    return f"TZS {value:,.2f}"


def _title(day):
    return f"Stock on hand {day.strftime('%d %b %Y')}"


def _pdf_response(day, groups, totals):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        title=_title(day),
        leftMargin=28,
        rightMargin=28,
        topMargin=28,
        bottomMargin=28,
    )
    styles = getSampleStyleSheet()
    story = [
        Paragraph(_title(day), styles["Title"]),
        Paragraph("Quantity on hand at the end of the day, grouped by type.", styles["Normal"]),
        Spacer(1, 12),
    ]
    table_rows = [["Goods", "Store", "Qty", "Buying price", "Value"]]
    group_rows = []
    for group in groups:
        group_rows.append(len(table_rows))
        table_rows.append([group["type"], "", str(group["quantity"]), "", _money(group["value"])])
        for row in group["rows"]:
            table_rows.append([
                row["goods_name"] or row["goods_number"],
                row["store"],
                str(row["quantity"]),
                _money(row["buying_price"]),
                _money(row["value"]),
            ])
    table_rows.append(["Total", "", str(totals["quantity"]), "", _money(totals["value"])])

    table = Table(table_rows, repeatRows=1, colWidths=[220, 140, 70, 120, 130])
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#121660")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#e4f5ef")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#ecedf4")),
        ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]
    for index in group_rows:
        style.extend([
            ("SPAN", (0, index), (1, index)),
            ("BACKGROUND", (0, index), (-1, index), colors.HexColor("#eef1fb")),
            ("FONTNAME", (0, index), (-1, index), "Helvetica-Bold"),
        ])
    table.setStyle(TableStyle(style))
    story.append(table)
    document.build(story)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="stock-on-hand-{day.isoformat()}.pdf"'
    return response


def _excel_response(day, groups, totals):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Stock"
    sheet["A1"] = _title(day)
    sheet["A1"].font = Font(bold=True, size=14)
    sheet.append([])
    sheet.append(["Type", "Goods", "Goods number", "Store", "Quantity", "Buying price", "Value"])
    for cell in sheet[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="121660")

    type_fill = PatternFill("solid", fgColor="EEF1FB")
    for group in groups:
        sheet.append([group["type"], "", "", "", group["quantity"], "", group["value"]])
        for cell in sheet[sheet.max_row]:
            cell.font = Font(bold=True)
            cell.fill = type_fill
        for row in group["rows"]:
            sheet.append([
                group["type"],
                row["goods_name"],
                row["goods_number"],
                row["store"],
                row["quantity"],
                row["buying_price"],
                row["value"],
            ])
    sheet.append(["", "Total", "", "", totals["quantity"], "", totals["value"]])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 18
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 28

    buffer = BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="stock-on-hand-{day.isoformat()}.xlsx"'
    return response


class StockOnHandReportAPIView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated, IsShopOwner]
    required_permissions = ["order_management.view_order"]

    def get(self, request):
        day = _report_day(request.query_params.get("date"))
        groups, totals = build_stock_on_hand(request.user, day)
        export_format = (request.query_params.get("export") or "json").lower()
        if export_format == "pdf":
            return _pdf_response(day, groups, totals)
        if export_format in ("xlsx", "excel"):
            return _excel_response(day, groups, totals)
        return Response(
            {
                "as_of": day.isoformat(),
                "groups": groups,
                "totals": totals,
            }
        )

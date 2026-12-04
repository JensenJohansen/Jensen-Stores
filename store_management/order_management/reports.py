from datetime import datetime, time, timedelta
from io import BytesIO

from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from knox.auth import TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from stock_management.models import SalesReturn, StockAllocation
from user_management.permissions import IsShopOwner


def _report_day(raw_date):
    parsed = parse_date(raw_date) if raw_date else None
    return parsed or timezone.localdate()


def report_window(anchor, period):
    if period == "weekly":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=7)
    elif period == "monthly":
        start = anchor.replace(day=1)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    else:
        start = anchor
        end = anchor + timedelta(days=1)
    return start, end


def build_daily_sales(user, day, period="daily"):
    start_day, end_day = report_window(day, period)
    start = timezone.make_aware(datetime.combine(start_day, time.min))
    end = timezone.make_aware(datetime.combine(end_day, time.min))
    allocations = StockAllocation.objects.filter(
        created_at__gte=start,
        created_at__lt=end,
        goods_order__issued_status=True,
    ).select_related("goods_order__goods", "lot__purchase_item")

    company_id = getattr(user, "user_company_id", None)
    if company_id:
        allocations = allocations.filter(goods_order__goods__store__company_id=company_id)

    grouped = {}
    for allocation in allocations.order_by("created_at", "id"):
        line = allocation.goods_order
        goods = line.goods
        bucket = grouped.setdefault(
            line.id,
            {
                "order_no": line.order_id,
                "goods_name": goods.goods_name if goods is not None else "",
                "goods_number": goods.goods_number if goods is not None else "",
                "quantity": 0,
                "sell_unit_price": line.price or 0,
                "buy_total": 0,
            },
        )
        bucket["quantity"] += allocation.quantity
        bucket["buy_total"] += allocation.quantity * (allocation.unit_cost or 0)

    if grouped:
        returns = SalesReturn.objects.filter(
            goods_order_id__in=grouped.keys(),
            date_added__gte=start,
            date_added__lt=end,
        )
        if company_id:
            returns = returns.filter(goods_order__goods__store__company_id=company_id)
        returned_by_line = returns.values("goods_order_id").annotate(total=Sum("returned_quantity"))
        for returned in returned_by_line:
            bucket = grouped.get(returned["goods_order_id"])
            if bucket is None or bucket["quantity"] <= 0:
                continue
            take = min(returned["total"] or 0, bucket["quantity"])
            unit_buy = bucket["buy_total"] / bucket["quantity"]
            bucket["quantity"] -= take
            bucket["buy_total"] -= unit_buy * take

    rows = []
    for bucket in grouped.values():
        quantity = bucket["quantity"]
        if quantity <= 0:
            continue
        buy_total = bucket["buy_total"]
        sell_unit_price = bucket["sell_unit_price"] or 0
        sell_total = sell_unit_price * quantity
        rows.append(
            {
                "order_no": bucket["order_no"],
                "goods_name": bucket["goods_name"],
                "goods_number": bucket["goods_number"],
                "quantity": quantity,
                "buy_unit_price": round(buy_total / quantity, 2),
                "sell_unit_price": round(sell_unit_price, 2),
                "buy_total": round(buy_total, 2),
                "sell_total": round(sell_total, 2),
                "profit": round(sell_total - buy_total, 2),
            }
        )

    totals = {
        "quantity": sum(row["quantity"] for row in rows),
        "buy_total": round(sum(row["buy_total"] for row in rows), 2),
        "sell_total": round(sum(row["sell_total"] for row in rows), 2),
        "profit": round(sum(row["profit"] for row in rows), 2),
    }
    return rows, totals, start_day, end_day - timedelta(days=1)


def _money(value):
    return f"TZS {value:,.2f}"


def _period_title(period, start_day, end_day):
    label = {"daily": "Daily", "weekly": "Weekly", "monthly": "Monthly"}.get(period, "Daily")
    if start_day == end_day:
        return f"{label} profit {start_day.strftime('%d %b %Y')}"
    return f"{label} profit {start_day.strftime('%d %b %Y')} to {end_day.strftime('%d %b %Y')}"


def _pdf_response(period, start_day, end_day, rows, totals):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    title = _period_title(period, start_day, end_day)
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        title=title,
        leftMargin=28,
        rightMargin=28,
        topMargin=28,
        bottomMargin=28,
    )
    styles = getSampleStyleSheet()
    story = [
        Paragraph(title, styles["Title"]),
        Paragraph("Sold goods with the purchase cost used, the selling price, and the profit.", styles["Normal"]),
        Spacer(1, 12),
    ]
    table_rows = [[
        "Order",
        "Goods",
        "Qty",
        "Buy price",
        "Sell price",
        "Buy total",
        "Sell total",
        "Profit",
    ]]
    for row in rows:
        table_rows.append([
            str(row["order_no"]),
            row["goods_name"] or row["goods_number"],
            str(row["quantity"]),
            _money(row["buy_unit_price"]),
            _money(row["sell_unit_price"]),
            _money(row["buy_total"]),
            _money(row["sell_total"]),
            _money(row["profit"]),
        ])
    table_rows.append([
        "",
        "Total",
        str(totals["quantity"]),
        "",
        "",
        _money(totals["buy_total"]),
        _money(totals["sell_total"]),
        _money(totals["profit"]),
    ])
    table = Table(
        table_rows,
        repeatRows=1,
        colWidths=[50, 150, 40, 80, 80, 85, 85, 80],
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#121660")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#e4f5ef")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#ecedf4")),
        ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(table)
    document.build(story)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    filename = f"profit-{period}-{start_day.isoformat()}-to-{end_day.isoformat()}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _excel_response(period, start_day, end_day, rows, totals):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Profit"
    sheet["A1"] = _period_title(period, start_day, end_day)
    sheet["A1"].font = Font(bold=True, size=14)
    headers = [
        "Order",
        "Goods",
        "Goods number",
        "Quantity",
        "Buy price",
        "Sell price",
        "Buy total",
        "Sell total",
        "Profit",
    ]
    sheet.append([])
    sheet.append(headers)
    for cell in sheet[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="121660")
    for row in rows:
        sheet.append([
            row["order_no"],
            row["goods_name"],
            row["goods_number"],
            row["quantity"],
            row["buy_unit_price"],
            row["sell_unit_price"],
            row["buy_total"],
            row["sell_total"],
            row["profit"],
        ])
    sheet.append([
        "",
        "Total",
        "",
        totals["quantity"],
        "",
        "",
        totals["buy_total"],
        totals["sell_total"],
        totals["profit"],
    ])
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 16
    sheet.column_dimensions["B"].width = 28

    buffer = BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    filename = f"profit-{period}-{start_day.isoformat()}-to-{end_day.isoformat()}.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


class DailySalesReportAPIView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated, IsShopOwner]
    required_permissions = ["order_management.view_order"]

    def get(self, request):
        day = _report_day(request.query_params.get("date"))
        period = request.query_params.get("period") or "daily"
        if period not in ("daily", "weekly", "monthly"):
            period = "daily"
        rows, totals, start_day, end_day = build_daily_sales(request.user, day, period)
        export_format = (request.query_params.get("export") or "json").lower()
        if export_format == "pdf":
            return _pdf_response(period, start_day, end_day, rows, totals)
        if export_format in ("xlsx", "excel"):
            return _excel_response(period, start_day, end_day, rows, totals)
        return Response(
            {
                "period": period,
                "start_date": start_day.isoformat(),
                "end_date": end_day.isoformat(),
                "rows": rows,
                "totals": totals,
            }
        )

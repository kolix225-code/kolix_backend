# app/api/v1/endpoints/analytics.py
import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Optional, Tuple
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.core.database import get_db
from app.core.dependencies import get_current_shop
from app.models.order import Order
from app.models.product import Product
from app.models.shop import Shop, StoreCustomization
from app.schemas.common import StandardResponse

router = APIRouter(prefix="/analytics", tags=["Analytics & Reporting"])


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sum_tracked_metrics(offer_config: Optional[dict], start_date: date, end_date: date) -> Tuple[int, int, int]:
    """Additionne les visites boutique, vues produit et formulaires ouverts réels entre start_date et end_date inclus."""
    if not isinstance(offer_config, dict):
        return 0, 0, 0
    daily = offer_config.get("analytics_daily")
    if not isinstance(daily, dict):
        return 0, 0, 0

    visits = 0
    views = 0
    forms = 0
    for date_str, entry in daily.items():
        if not isinstance(entry, dict):
            continue
        try:
            d = date.fromisoformat(date_str[:10])
        except Exception:
            continue
        if start_date <= d <= end_date:
            visits += int(entry.get("store_visits", 0) or 0)
            views += int(entry.get("product_views", 0) or 0)
            forms += int(entry.get("forms_opened", 0) or 0)
    return visits, views, forms


def _calc_trend(current: float, previous: float, is_pts: bool = False) -> Tuple[str, bool]:
    if previous <= 0:
        if current <= 0:
            return ("0 pt" if is_pts else "+0 %"), True
        val = f"{current:.1f}".replace(".", ",").rstrip("0").rstrip(",")
        return (f"+{val} pt" if is_pts else "+100 %"), True

    if is_pts:
        diff = current - previous
        sign = "+" if diff >= 0 else "−"
        val = f"{abs(diff):.1f}".replace(".", ",").replace(",0", "")
        return f"{sign}{val} pt", diff >= 0

    pct = ((current - previous) / previous) * 100.0
    sign = "+" if pct >= 0 else "−"
    val = f"{abs(pct):.1f}".replace(".", ",").replace(",0", "")
    return f"{sign}{val} %", pct >= 0


@router.get("/dashboard")
async def get_dashboard_analytics(
    shop: Annotated[Shop, Depends(get_current_shop)],
    db: Annotated[AsyncSession, Depends(get_db)],
    period: str = Query("mois")
):
    """Statistiques consolidées filtrées dynamiquement par période (jour, semaine, mois) à partir des données réelles."""
    stmt_orders = (
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.shop_id == shop.id, Order.is_deleted == False)
        .order_by(Order.created_at.desc())
    )
    res = await db.execute(stmt_orders)
    all_orders = res.scalars().all()

    cust_res = await db.execute(select(StoreCustomization).where(StoreCustomization.shop_id == shop.id))
    customization = cust_res.scalar_one_or_none()
    offer_cfg = customization.offer_config if customization else None

    now_utc = datetime.now(timezone.utc)
    today_date = now_utc.date()
    today_start = datetime(today_date.year, today_date.month, today_date.day, tzinfo=timezone.utc)

    # 1. Fenêtres temporelles strictes selon le filtre (jour / semaine / mois)
    if period == "jour":
        period_label = "Aujourd’hui"
        start_dt = today_start
        end_dt = now_utc + timedelta(seconds=1)
        prev_start_dt = today_start - timedelta(days=1)
        prev_end_dt = today_start
        start_date = today_date
        end_date = today_date
        prev_start_date = today_date - timedelta(days=1)
        prev_end_date = today_date - timedelta(days=1)
    elif period == "semaine":
        period_label = "7 derniers jours"
        start_dt = today_start - timedelta(days=6)
        end_dt = now_utc + timedelta(seconds=1)
        prev_start_dt = start_dt - timedelta(days=7)
        prev_end_dt = start_dt
        start_date = today_date - timedelta(days=6)
        end_date = today_date
        prev_start_date = start_date - timedelta(days=7)
        prev_end_date = start_date - timedelta(days=1)
    else:  # "mois"
        period_label = "30 derniers jours"
        start_dt = today_start - timedelta(days=29)
        end_dt = now_utc + timedelta(seconds=1)
        prev_start_dt = start_dt - timedelta(days=30)
        prev_end_dt = start_dt
        start_date = today_date - timedelta(days=29)
        end_date = today_date
        prev_start_date = start_date - timedelta(days=30)
        prev_end_date = start_date - timedelta(days=1)

    filtered_orders = []
    prev_orders = []
    for o in all_orders:
        cdt = _to_utc(o.created_at)
        if not cdt:
            continue
        if start_dt <= cdt < end_dt:
            filtered_orders.append(o)
        elif prev_start_dt <= cdt < prev_end_dt:
            prev_orders.append(o)

    # 2. Métriques réelles de la période courante et précédente
    delivered_orders = [o for o in filtered_orders if o.status == "Livrée"]
    prev_delivered = [o for o in prev_orders if o.status == "Livrée"]

    effective_ca = sum(float(o.total_amount) for o in delivered_orders)
    prev_ca = sum(float(o.total_amount) for o in prev_delivered)

    effective_orders = len(filtered_orders)
    prev_orders_count = len(prev_orders)

    effective_sales = len(delivered_orders)
    prev_sales_count = len(prev_delivered)

    effective_visits, _, _ = _sum_tracked_metrics(offer_cfg, start_date, end_date)
    prev_visits, _, _ = _sum_tracked_metrics(offer_cfg, prev_start_date, prev_end_date)

    # Taux de conversion visite -> commande livrée (ou 0 % si aucune visite enregistrée)
    conv_pct = round((effective_sales / effective_visits) * 100, 1) if effective_visits > 0 else 0.0
    prev_conv_pct = round((prev_sales_count / prev_visits) * 100, 1) if prev_visits > 0 else 0.0

    # Taux de livraison affiché au centre du Donut ("livrées")
    delivery_rate_pct = round((effective_sales / effective_orders) * 100) if effective_orders > 0 else 0

    t_ca, pos_ca = _calc_trend(effective_ca, prev_ca)
    t_vis, pos_vis = _calc_trend(effective_visits, prev_visits)
    t_ord, pos_ord = _calc_trend(effective_orders, prev_orders_count)
    t_sal, pos_sal = _calc_trend(effective_sales, prev_sales_count)
    t_conv, pos_conv = _calc_trend(conv_pct, prev_conv_pct, is_pts=True)

    # 3. Séries graphiques réelles pour la période choisie
    chart_data = []
    if period == "jour":
        # 6 tranches de 4 heures pour aujourd'hui
        slots = [
            ("00h–04h", 0, 4),
            ("04h–08h", 4, 8),
            ("08h–12h", 8, 12),
            ("12h–16h", 12, 16),
            ("16h–20h", 16, 20),
            ("20h–24h", 20, 24),
        ]
        for lbl, h_start, h_end in slots:
            slot_orders = [
                o for o in delivered_orders
                if (cdt := _to_utc(o.created_at)) and h_start <= cdt.hour < h_end
            ]
            val_ca = round(sum(float(o.total_amount) for o in slot_orders))
            val_ventes = len(slot_orders)
            fmt_ca = f"{val_ca / 1000000:.1f} M".replace(".", ",") if val_ca >= 1000000 else f"{round(val_ca / 1000)} k"
            chart_data.append({"label": lbl, "ca": val_ca, "ventes": val_ventes, "formattedCa": fmt_ca})
    elif period == "semaine":
        jours_fr = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
        for offset in range(6, -1, -1):
            d = today_date - timedelta(days=offset)
            lbl = f"{jours_fr[d.weekday()]} {d.day:02d}"
            day_orders = [
                o for o in delivered_orders
                if (cdt := _to_utc(o.created_at)) and cdt.date() == d
            ]
            val_ca = round(sum(float(o.total_amount) for o in day_orders))
            val_ventes = len(day_orders)
            fmt_ca = f"{val_ca / 1000000:.1f} M".replace(".", ",") if val_ca >= 1000000 else f"{round(val_ca / 1000)} k"
            chart_data.append({"label": lbl, "ca": val_ca, "ventes": val_ventes, "formattedCa": fmt_ca})
    else:  # "mois" -> 5 tranches de 6 jours sur les 30 derniers jours
        for idx in range(5):
            b_start = start_date + timedelta(days=idx * 6)
            b_end = min(end_date, b_start + timedelta(days=5))
            lbl = f"{b_start.day:02d}–{b_end.day:02d}"
            bucket_orders = [
                o for o in delivered_orders
                if (cdt := _to_utc(o.created_at)) and b_start <= cdt.date() <= b_end
            ]
            val_ca = round(sum(float(o.total_amount) for o in bucket_orders))
            val_ventes = len(bucket_orders)
            fmt_ca = f"{val_ca / 1000000:.1f} M".replace(".", ",") if val_ca >= 1000000 else f"{round(val_ca / 1000)} k"
            chart_data.append({"label": lbl, "ca": val_ca, "ventes": val_ventes, "formattedCa": fmt_ca})

    # 4. Les 5 Cartes KPIs
    conv_display = f"{conv_pct:.1f}".replace(".", ",").replace(",0", "") + " %"
    kpis = [
        {
            "id": "ca",
            "label": "Chiffre d’affaires (FCFA)",
            "value": f"{int(effective_ca):,}".replace(",", " "),
            "rawValue": effective_ca,
            "trend": t_ca,
            "isPositive": pos_ca,
            "iconName": "DollarSign",
            "iconBg": "#E9E3FD",
            "iconFg": "#4B2FC9"
        },
        {
            "id": "visites",
            "label": "Visites boutique",
            "value": f"{int(effective_visits):,}".replace(",", " "),
            "rawValue": effective_visits,
            "trend": t_vis,
            "isPositive": pos_vis,
            "iconName": "Eye",
            "iconBg": "#E3EEFF",
            "iconFg": "#1F4FA8"
        },
        {
            "id": "commandes",
            "label": "Commandes reçues",
            "value": f"{int(effective_orders):,}".replace(",", " "),
            "rawValue": effective_orders,
            "trend": t_ord,
            "isPositive": pos_ord,
            "iconName": "ShoppingBag",
            "iconBg": "#FFEBDD",
            "iconFg": "#8A3D0A"
        },
        {
            "id": "ventes",
            "label": "Ventes effectives",
            "value": f"{int(effective_sales):,}".replace(",", " "),
            "rawValue": effective_sales,
            "trend": t_sal,
            "isPositive": pos_sal,
            "iconName": "CheckCircle2",
            "iconBg": "#E9E3FD",
            "iconFg": "#4B2FC9"
        },
        {
            "id": "conversion",
            "label": "Taux de conversion",
            "value": conv_display,
            "rawValue": conv_pct,
            "trend": t_conv,
            "isPositive": pos_conv,
            "iconName": "TrendingUp",
            "iconBg": "#E3EEFF",
            "iconFg": "#1F4FA8"
        }
    ]

    # 5. Donut Répartition des statuts filtré par période
    st_counts = {"Livrée": 0, "En cours": 0, "Reportée": 0, "Annulée": 0, "Injoignable": 0, "Contestée": 0}
    for o in filtered_orders:
        s = (o.status or "En cours").strip()
        if s in st_counts:
            st_counts[s] += 1
        else:
            st_counts["En cours"] += 1

    tot_o = len(filtered_orders)
    status_distribution = []
    st_configs = [
        ("Livrée", "#241D5E"),
        ("En cours", "#6C4CF1"),
        ("Reportée", "#A99BFA"),
        ("Annulée", "#D6CFF7"),
        ("Injoignable", "#8B869C"),
        ("Contestée", "#E3807A")
    ]
    for st_label, color in st_configs:
        cnt = st_counts[st_label]
        pct = round((cnt / tot_o * 100)) if tot_o > 0 else 0
        status_distribution.append({
            "label": st_label,
            "count": cnt,
            "pct": pct,
            "color": color
        })

    # 6. Ventes par zone filtrées par période
    zone_counts = {}
    for o in filtered_orders:
        c = (o.city or "").strip()
        if not c:
            continue
        if "Abidjan" in c or c.lower() in ["cocody", "yopougon", "marcory", "plateau", "treichville", "koumassi", "port-bouët", "adjamé", "attécoubé", "abobo"]:
            c = "Abidjan"
        zone_counts[c] = zone_counts.get(c, 0) + 1

    sorted_zones = sorted(zone_counts.items(), key=lambda x: x[1], reverse=True)
    zones = []
    tot_zone_orders = sum(zone_counts.values())
    for c_name, count in sorted_zones:
        pct = round((count / tot_zone_orders * 100)) if tot_zone_orders > 0 else 0
        zones.append({
            "name": c_name,
            "percentage": pct,
            "formattedPercentage": f"{pct} %"
        })

    # 7. Top Produits filtrés par période (ventes livrées en priorité, sinon commandes de la période)
    prod_agg = {}
    source_for_top = delivered_orders if len(delivered_orders) > 0 else filtered_orders
    for o in source_for_top:
        pname = o.items[0].product_name if (o.items and len(o.items) > 0 and o.items[0].product_name) else (o.offer_label or "Produit")
        if pname not in prod_agg:
            prod_agg[pname] = {"sales": 0, "ca": 0.0}
        prod_agg[pname]["sales"] += (o.quantity or 1)
        prod_agg[pname]["ca"] += float(o.total_amount)

    sorted_prods = sorted(prod_agg.items(), key=lambda x: (x[1]["ca"], x[1]["sales"]), reverse=True)
    top_products = []
    for rank, (pname, pinfo) in enumerate(sorted_prods[:5], 1):
        if pinfo["sales"] > 0 or pinfo["ca"] > 0:
            top_products.append({
                "rank": rank,
                "name": pname,
                "salesCount": str(pinfo["sales"]),
                "caFormatted": f"{int(pinfo['ca']):,}".replace(",", " ") + " FCFA"
            })

    # 8. Calendrier des livraisons dynamique (mois en cours)
    today_day = now_utc.day
    today_month = now_utc.month
    today_year = now_utc.year
    months_fr = ["Janvier", "Février", "Mars", "Avril", "Mai", "Juin", "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre"]
    calendar_month_label = f"{months_fr[today_month - 1]} {today_year}"

    reported_days = set()
    for o in all_orders:
        cdt = _to_utc(o.created_at)
        if o.status == "Reportée" and cdt and cdt.month == today_month and cdt.year == today_year:
            reported_days.add(cdt.day)

    first_weekday, num_days = calendar.monthrange(today_year, today_month)
    calendar_days = []
    for _ in range(first_weekday):
        calendar_days.append({"day": "", "dayNumber": None, "isToday": False, "hasReported": False, "hasPostponed": False, "isCurrentMonth": False, "isPast": False})
    for d in range(1, num_days + 1):
        calendar_days.append({
            "day": str(d),
            "dayNumber": d,
            "isToday": (d == today_day),
            "hasReported": (d in reported_days),
            "hasPostponed": (d in reported_days),
            "isCurrentMonth": True,
            "isPast": (d < today_day)
        })
    while len(calendar_days) % 7 != 0:
        calendar_days.append({"day": "", "dayNumber": None, "isToday": False, "hasReported": False, "hasPostponed": False, "isCurrentMonth": False, "isPast": False})

    return StandardResponse(
        data={
            "period": period,
            "periodLabel": period_label,
            "calendarMonth": calendar_month_label,
            "conversionRate": f"{delivery_rate_pct} %",
            "kpis": kpis,
            "chartData": chart_data,
            "status_distribution": status_distribution,
            "zones": zones,
            "topProducts": top_products,
            "calendarDays": calendar_days
        }
    )


@router.get("/reports")
async def get_analytics_reports(
    shop: Annotated[Shop, Depends(get_current_shop)],
    db: Annotated[AsyncSession, Depends(get_db)],
    period: str = Query("30"),  # '7', '30', '90', '365'
    grain: str = Query("semaine")  # 'jour', 'semaine', 'mois'
):
    """Rapports analytiques approfondis basés 100% sur les visites réelles et commandes réelles de la période."""
    stmt_orders = (
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.shop_id == shop.id, Order.is_deleted == False)
        .order_by(Order.created_at.desc())
    )
    res = await db.execute(stmt_orders)
    all_orders = res.scalars().all()

    cust_res = await db.execute(select(StoreCustomization).where(StoreCustomization.shop_id == shop.id))
    customization = cust_res.scalar_one_or_none()
    offer_cfg = customization.offer_config if customization else None

    days_map = {"7": 7, "30": 30, "90": 90, "365": 365}
    nb_days = days_map.get(period, 30)
    now = datetime.now(timezone.utc)
    today_date = now.date()
    start_date = today_date - timedelta(days=nb_days - 1)
    cutoff = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc)

    # Filtrage strict par période (sans bascule sur les anciennes commandes si la période est vide)
    filtered_orders = [
        o for o in all_orders
        if (cdt := _to_utc(o.created_at)) and cdt >= cutoff
    ]

    total_orders = len(filtered_orders)
    delivered_orders = [o for o in filtered_orders if o.status == "Livrée"]
    delivered_count = len(delivered_orders)

    # 2. Entonnoir de conversion réel issu des événements suivis (sans multiplicateurs fictifs)
    visites, vues_produit, formulaires = _sum_tracked_metrics(offer_cfg, start_date, today_date)
    cmd_recues = total_orders
    cmd_livrees = delivered_count

    def pct_fmt(a: float, b: float) -> str:
        if b <= 0:
            return "0 %"
        val = (a / b) * 100
        return f"{val:.1f}".replace(".", ",") + " %"

    funnel = [
        {"label": "Visites boutique", "value": f"{int(visites):,}".replace(",", " "), "raw": visites, "step": ""},
        {"label": "Vues fiche produit", "value": f"{int(vues_produit):,}".replace(",", " "), "raw": vues_produit, "step": "→ " + pct_fmt(vues_produit, visites)},
        {"label": "Formulaires ouverts", "value": f"{int(formulaires):,}".replace(",", " "), "raw": formulaires, "step": "→ " + pct_fmt(formulaires, vues_produit)},
        {"label": "Commandes reçues", "value": f"{int(cmd_recues):,}".replace(",", " "), "raw": cmd_recues, "step": "→ " + pct_fmt(cmd_recues, formulaires)},
        {"label": "Commandes livrées", "value": f"{int(cmd_livrees):,}".replace(",", " "), "raw": cmd_livrees, "step": "→ " + pct_fmt(cmd_livrees, cmd_recues)},
    ]

    global_conversion = pct_fmt(cmd_livrees, visites)
    cart_abandonment = pct_fmt(cmd_recues, formulaires) if formulaires > 0 else "0 %"

    # 3. Analyse des statuts de commande 100% réels
    status_counts = {"Livrée": 0, "En cours": 0, "Annulée": 0, "Reportée": 0, "Injoignable": 0, "Contestée": 0}
    for o in filtered_orders:
        s = o.status.strip() if o.status else "En cours"
        if s in status_counts:
            status_counts[s] += 1
        else:
            status_counts["En cours"] += 1

    status_colors = {
        "Livrée": ("Taux de livraison", "#241D5E"),
        "En cours": ("En cours", "#6C4CF1"),
        "Annulée": ("Taux d’annulation", "#B4AFC4"),
        "Reportée": ("Taux de report", "#E0A33A"),
        "Injoignable": ("Taux d’injoignables", "#8B869C"),
        "Contestée": ("Taux de contestation", "#E3807A")
    }

    statuses = []
    base_denom = cmd_recues if cmd_recues > 0 else 1
    for st_name, (rate_label, color) in status_colors.items():
        cnt = status_counts[st_name]
        pct_val = (cnt / base_denom * 100) if cmd_recues > 0 else 0.0
        statuses.append({
            "name": st_name,
            "rateLabel": rate_label,
            "count": f"{int(cnt):,}".replace(",", " "),
            "rawCount": cnt,
            "pct": f"{pct_val:.1f}".replace(".", ",") + " %",
            "pctRaw": pct_val,
            "color": color
        })

    # 4. Ventes par période (Histogramme réel : Jour, Semaine, Mois)
    if grain == "jour":
        labels = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
        counts = [0] * 7
        for o in delivered_orders:
            cdt = _to_utc(o.created_at)
            if cdt:
                counts[cdt.weekday()] += (o.quantity or 1)
    elif grain == "mois":
        months_short = ["Jan.", "Fév.", "Mars", "Avr.", "Mai", "Juin", "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
        month_keys = []
        labels = []
        for i in range(6, -1, -1):
            total_m = (now.year * 12 + (now.month - 1)) - i
            y = total_m // 12
            m = (total_m % 12) + 1
            month_keys.append((y, m))
            labels.append(months_short[m - 1])
        counts = [0] * 7
        for o in delivered_orders:
            cdt = _to_utc(o.created_at)
            if cdt and (cdt.year, cdt.month) in month_keys:
                counts[month_keys.index((cdt.year, cdt.month))] += (o.quantity or 1)
    else:  # semaine -> 8 dernières semaines ISO réelles
        week_keys = []
        labels = []
        for i in range(7, -1, -1):
            wd = today_date - timedelta(weeks=i)
            iso_y, iso_w, _ = wd.isocalendar()
            week_keys.append((iso_y, iso_w))
            labels.append(f"S{iso_w:02d}")
        counts = [0] * 8
        for o in delivered_orders:
            cdt = _to_utc(o.created_at)
            if cdt:
                iso_y, iso_w, _ = cdt.date().isocalendar()
                if (iso_y, iso_w) in week_keys:
                    counts[week_keys.index((iso_y, iso_w))] += (o.quantity or 1)

    max_c = max(counts) if max(counts) > 0 else 1
    time_bars = []
    for lbl, cnt in zip(labels, counts):
        time_bars.append({
            "label": lbl,
            "n": cnt,
            "heightPercent": max(4, round((cnt / max_c) * 100))
        })

    # 5. Ventes par produit
    prod_stats = {}
    for o in filtered_orders:
        p_name = o.items[0].product_name if (o.items and len(o.items) > 0 and o.items[0].product_name) else (o.offer_label or "Produit Kolix")
        if p_name not in prod_stats:
            prod_stats[p_name] = {"units": 0, "ca": 0.0, "delivered": 0}
        prod_stats[p_name]["units"] += (o.quantity or 1)
        prod_stats[p_name]["ca"] += float(o.total_amount)
        if o.status == "Livrée":
            prod_stats[p_name]["delivered"] += (o.quantity or 1)

    total_prod_ca = sum(p["ca"] for p in prod_stats.values()) if sum(p["ca"] for p in prod_stats.values()) > 0 else 1.0

    products_list = []
    for pname, stat in prod_stats.items():
        units = stat["units"]
        ca_val = stat["ca"]
        deliv = stat["delivered"]
        if units == 0 and ca_val == 0:
            continue
        rate_val = (deliv / units) if units > 0 else 0.0
        share_val = (ca_val / total_prod_ca) if total_prod_ca > 0 else 0.0
        products_list.append({
            "name": pname,
            "units": units,
            "ca": f"{int(ca_val):,}".replace(",", " ") + " F",
            "caRaw": ca_val,
            "sharePercent": round(share_val * 100),
            "rate": f"{round(rate_val * 100)} %",
            "rateRaw": rate_val
        })

    products_list.sort(key=lambda x: x["caRaw"], reverse=True)

    # 6. Ventes par zone géographique réelles
    zone_stats = {}
    for o in filtered_orders:
        city = (o.city or "").strip()
        if not city:
            continue
        if "Abidjan" in city or city.lower() in ["cocody", "yopougon", "marcory", "plateau", "treichville", "koumassi", "port-bouët", "adjamé", "attécoubé", "abobo"]:
            city_key = "Abidjan"
        else:
            city_key = city
        if city_key not in zone_stats:
            zone_stats[city_key] = {"orders": 0, "done": 0, "ca": 0.0}
        zone_stats[city_key]["orders"] += 1
        zone_stats[city_key]["ca"] += float(o.total_amount)
        if o.status == "Livrée":
            zone_stats[city_key]["done"] += 1

    zones_list = []
    for cname, zst in zone_stats.items():
        z_orders = zst["orders"]
        z_done = zst["done"]
        z_ca = zst["ca"]
        z_rate = (z_done / z_orders) if z_orders > 0 else 0.0
        zones_list.append({
            "name": cname,
            "orders": z_orders,
            "done": z_done,
            "ca": f"{int(z_ca):,}".replace(",", " ") + " F",
            "rate": f"{round(z_rate * 100)} %",
            "rateRaw": z_rate
        })

    zones_list.sort(key=lambda x: x["orders"], reverse=True)

    # 7. Insights analytiques
    best_zone = zones_list[0]["name"] if len(zones_list) > 0 else "Abidjan"
    insights = {
        "title": "Performances des livraisons",
        "description": f"{best_zone} concentre la majorité de vos commandes sur la période. Votre entonnoir enregistre un taux de conversion global de {global_conversion}.",
        "tip": f"Taux de transformation formulaire → commande : {cart_abandonment}."
    }

    return StandardResponse(
        data={
            "period": period,
            "grain": grain,
            "globalConversion": global_conversion,
            "cartAbandonment": cart_abandonment,
            "funnel": funnel,
            "statuses": statuses,
            "timeBars": time_bars,
            "products": products_list,
            "zones": zones_list,
            "insights": insights
        }
    )

"""Pure Usage presentation preparation, run before updating GTK widgets."""
from .price_formatting import format_gbp
from .uk_time import is_complete_usage_day
from .usage_insights import build_rolling_average


def get_complete_daily_costs(daily_costs, synced_at):
    complete_daily_costs = []
    for day in daily_costs:
        if day.get("energy_cost_gbp") is None or day.get("missing_rate_count", 0) != 0 or not is_complete_usage_day(
            day.get("date"),
            day.get("sample_count", 0),
            synced_at,
        ):
            continue

        complete_daily_costs.append(day)

    return complete_daily_costs


def get_series_trend_pct(values):
    if len(values) < 14:
        return None
    recent = values[-7:]
    previous = values[-14:-7]
    recent_avg = sum(recent) / len(recent)
    previous_avg = sum(previous) / len(previous)
    if previous_avg <= 0:
        return None
    return ((recent_avg - previous_avg) / previous_avg) * 100.0


def add_usage_cost_insights(insight, complete_daily_costs, avg_unit_price, standing_charge_gbp):
    """Use the worker's matched days and round only the final display values."""
    insight = dict(insight)
    energy = [float(day["energy_cost_gbp"]) for day in complete_daily_costs]
    totals = [float(day["total_cost_gbp"]) for day in complete_daily_costs
              if day.get("total_cost_gbp") is not None]
    trend = get_series_trend_pct(totals)
    insight.update(
        complete_cost_count=len(energy),
        complete_total_count=len(totals),
        has_complete_costs=bool(energy),
        daily_cost_text="—",
        daily_total_cost_text="—",
        cost_trend_text="—" if trend is None else f"{trend:+.1f}%",
        monthly_cost_text="—",
    )
    if energy:
        daily_energy = sum(energy) / len(energy)
        daily_total = sum(totals) / len(totals) if totals else None
    elif avg_unit_price is not None and insight["avg_daily_kwh"] is not None:
        daily_energy = insight["avg_daily_kwh"] * avg_unit_price
        daily_total = daily_energy + standing_charge_gbp if standing_charge_gbp is not None else None
    else:
        return insight
    insight["daily_cost_text"] = f"{format_gbp(daily_energy)}/day"
    if daily_total is not None:
        insight["daily_total_cost_text"] = f"{format_gbp(daily_total)}/day"
        insight["monthly_cost_text"] = format_gbp(daily_total * 30, decimals=0)
    return insight


def get_usage_chart_series(insight, daily_costs, period_mode="recent", graph_mode="kwh", *, synced_at=None):
    if period_mode != "recent":
        seasonal = insight.get("seasonal", {})
        month_limit = {
            "12-months": 12,
            "24-months": 24,
            "5-years": 60,
        }.get(period_mode, 12)
        months = seasonal.get("chart_months", [])[-month_limit:]
        points = [month["average_kwh"] for month in months]
        dates = [month.get("month_start") for month in months]
        daily_data = [
            {
                "date": month.get("month_start"),
                "kwh": month.get("average_kwh"),
                "day_count": month.get("day_count"),
                "expected_days": month.get("expected_days"),
                "is_month": True,
            }
            for month in months
        ]
        return (
            points,
            dates,
            "kWh",
            daily_data,
            build_rolling_average(points, window_size=3) if points else [],
        )

    daily_cost_by_date = {
        day.get("date"): day
        for day in daily_costs
        if day.get("date")
    }

    if graph_mode == "kwh":
        daily_data = []
        for date, kwh in zip(insight["chart_dates"], insight["chart_points"], strict=True):
            day = daily_cost_by_date.get(date, {})
            daily_data.append({
                "date": date,
                "kwh": kwh,
                "energy_cost_gbp": day.get("energy_cost_gbp"),
                "total_cost_gbp": day.get("total_cost_gbp"),
                "standing_charge_gbp": day.get("standing_charge_gbp"),
                "missing_rate_count": day.get("missing_rate_count"),
                "sample_count": insight.get("chart_counts", {}).get(date, day.get("sample_count")),
                "last_checked": day.get("last_checked"),
            })
        return (
            list(insight["chart_points"]),
            list(insight["chart_dates"]),
            "kWh",
            daily_data,
            list(insight.get("chart_rolling_average", [])),
        )

    points = []
    dates = []
    daily_data = []
    for date in insight["chart_dates"]:
        day = daily_cost_by_date.get(date)
        if (
            not day
            or day.get("missing_rate_count", 0) != 0
            or day.get(graph_mode) is None
            or not is_complete_usage_day(date, day.get("sample_count", 0), synced_at)
        ):
            points.append(None)
            dates.append(date)
            daily_data.append(day or {"date": date})
            continue
        points.append(float(day[graph_mode]))
        dates.append(date)
        daily_data.append(day)

    return (
        points,
        dates,
        "£",
        daily_data,
        build_rolling_average(points),
    )

import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from app.database import get_db
from app.models.budget import CategoryAverage, SummaryRow, TrendPoint

router = APIRouter(prefix="/summary", tags=["Summary"])


def format_currency(value: float) -> str:
    return f"₹ {value:.2f}"


def _month_window(end_month: int, end_year: int, months: int) -> list[tuple[int, int]]:
    """Return (year, month) pairs for the `months` months ending at end_month/end_year, oldest first."""
    if not 1 <= end_month <= 12:
        raise HTTPException(status_code=422, detail="end_month must be 1-12")
    idx = end_year * 12 + (end_month - 1)
    return [((i // 12), (i % 12) + 1) for i in range(idx - months + 1, idx + 1)]


def _month_year(year: int, month: int) -> str:
    return f"{month:02d}/{year % 100:02d}"


@router.get("/trend", response_model=list[TrendPoint], operation_id="get_spend_trend")
def get_spend_trend(
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    end_month: int,
    end_year: int,
    months: Annotated[int, Query(ge=1, le=60)] = 12,
    category: str | None = None,
):
    """Spend and budget per month for the `months` months ending at end_month/end_year.

    Totals across all categories by default; pass `category` to restrict both to one
    category. Budget is null for months with no budget set. Amounts are plain numbers.
    """
    window = _month_window(end_month, end_year, months)
    (sy, sm), (ey, em) = window[0], window[-1]
    cat_sql = " AND Category = ?" if category else ""
    cat_arg = [category] if category else []

    spent = {
        (r["Year"], r["Month"]): r["Total"]
        for r in db.execute(
            "SELECT Year, Month, SUM(Expenditure) AS Total FROM budget_tracker "
            f"WHERE Year * 100 + Month BETWEEN ? AND ?{cat_sql} GROUP BY Year, Month",
            (sy * 100 + sm, ey * 100 + em, *cat_arg),
        )
    }
    keys = [_month_year(y, m) for y, m in window]
    budget = {
        r["MonthYear"]: r["Total"]
        for r in db.execute(
            f"SELECT MonthYear, SUM(Budget) AS Total FROM budget_set "
            f"WHERE MonthYear IN ({','.join('?' * len(keys))}){cat_sql} GROUP BY MonthYear",
            [*keys, *cat_arg],
        )
    }

    return [
        TrendPoint(
            MonthYear=key,
            Spent=round(spent.get((y, m)) or 0.0, 2),
            Budget=round(budget[key], 2) if key in budget else None,
        )
        for (y, m), key in zip(window, keys)
    ]


@router.get("/averages", response_model=list[CategoryAverage], operation_id="get_category_averages")
def get_category_averages(
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    end_month: int,
    end_year: int,
    months: Annotated[int, Query(ge=1, le=60)] = 3,
):
    """Average monthly spend and budget per category over the `months` months ending at end_month/end_year.

    Sums are divided by the number of months in the window, so months with no spend count
    as zero. Months before tracking began (first transaction or budget) are dropped from the
    window; `Months` is the divisor actually used. The last row is Category "Total".
    AvgBudget is null for categories with no budget in the window.
    """
    window = _month_window(end_month, end_year, months)
    first = db.execute(
        "SELECT MIN(ym) FROM ("
        " SELECT MIN(Year * 100 + Month) AS ym FROM budget_tracker"
        " UNION ALL"
        " SELECT MIN(2000 * 100 + CAST(substr(MonthYear, 4, 2) AS INTEGER) * 100"
        "            + CAST(substr(MonthYear, 1, 2) AS INTEGER)) FROM budget_set)"
    ).fetchone()[0]
    if first is not None:
        window = [(y, m) for y, m in window if y * 100 + m >= first] or window[-1:]
    months = len(window)
    (sy, sm), (ey, em) = window[0], window[-1]

    spent = {
        r["Category"]: r["Total"]
        for r in db.execute(
            "SELECT Category, SUM(Expenditure) AS Total FROM budget_tracker "
            "WHERE Year * 100 + Month BETWEEN ? AND ? GROUP BY Category",
            (sy * 100 + sm, ey * 100 + em),
        )
    }
    keys = [_month_year(y, m) for y, m in window]
    budget = {
        r["Category"]: r["Total"]
        for r in db.execute(
            f"SELECT Category, SUM(Budget) AS Total FROM budget_set "
            f"WHERE MonthYear IN ({','.join('?' * len(keys))}) GROUP BY Category",
            keys,
        )
    }

    rows = [
        CategoryAverage(
            Category=cat,
            AvgSpent=round((spent.get(cat) or 0.0) / months, 2),
            AvgBudget=round(budget[cat] / months, 2) if cat in budget else None,
            Months=months,
        )
        for cat in sorted(set(spent) | set(budget))
    ]
    rows.sort(key=lambda r: r.AvgSpent, reverse=True)
    rows.append(CategoryAverage(
        Category="Total",
        AvgSpent=round(sum(spent.values()) / months, 2),
        AvgBudget=round(sum(budget.values()) / months, 2) if budget else None,
        Months=months,
    ))
    return rows


@router.get("/{month}/{year}", response_model=list[SummaryRow], operation_id="get_summary")
def get_summary(month: int, year: int, db: Annotated[sqlite3.Connection, Depends(get_db)]):
    """Return a budget vs actual spending summary per category for a given month and year.

    Includes a totals row at the end. All amounts are formatted in INR (₹).

    Args:
        month: Month number (1-12)
        year: Full year, e.g. 2025
    """
    month_year = f"{month:02d}/{str(year)[-2:]}"

    budget_cursor = db.execute(
        "SELECT Category, Budget FROM budget_set WHERE MonthYear = ?", (month_year,)
    )
    budget_data = {row["Category"]: row["Budget"] for row in budget_cursor.fetchall()}

    exp_cursor = db.execute(
        "SELECT Category, SUM(Expenditure) as Total FROM budget_tracker WHERE Month = ? AND Year = ? GROUP BY Category",
        (month, year),
    )
    exp_data = {row["Category"]: row["Total"] for row in exp_cursor.fetchall()}

    if not budget_data:
        raise HTTPException(status_code=404, detail="No budget data found for this month")

    summary = []
    total_budget = 0.0
    total_expense = 0.0

    for category in sorted(set(budget_data.keys()).union(exp_data.keys())):
        budget = budget_data.get(category, 0)
        expense = exp_data.get(category, 0)
        diff = budget - expense
        total_budget += budget
        total_expense += expense
        summary.append(SummaryRow(
            MonthYear=month_year,
            Category=category,
            Budget=format_currency(budget),
            Expenditure=format_currency(expense),
            Difference=format_currency(diff),
        ))

    summary.append(SummaryRow(
        MonthYear="Total",
        Category="",
        Budget=format_currency(total_budget),
        Expenditure=format_currency(total_expense),
        Difference=format_currency(total_budget - total_expense),
    ))

    return summary

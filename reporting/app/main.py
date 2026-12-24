"""
Family finances - FastAPI app.

Run locally with:
    uvicorn app.main:app --reload

Then open http://localhost:8000/transactions in your browser.
"""

import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from reporting.categorization import apply_category_rules

APP_DIR = Path(__file__).parent
REPO_ROOT = APP_DIR.parent


def find_env_file(start: Path) -> Path | None:
    for folder in [start, *start.parents]:
        candidate = folder / ".env"
        if candidate.exists():
            return candidate
    return None


env_file = find_env_file(APP_DIR)
if env_file:
    load_dotenv(env_file)

DB_PATH = os.environ.get("FINANCES_DB_PATH", str(REPO_ROOT / "finances.db"))

app = FastAPI(title="Family Finances")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # lets us access columns by name, e.g. row["date"]
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class AccountPayload(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    institution: str | None = Field(default=None, max_length=100)
    account_type: Literal["checking", "savings", "credit_card", "meal_voucher"]

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name cannot be empty")
        return value

    @field_validator("institution")
    @classmethod
    def normalize_institution(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class TransactionCategoryPayload(BaseModel):
    category_id: int | None


class CategoryPayload(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    parent_id: int | None = Field(default=None, gt=0)
    keywords: list[str] = Field(default_factory=list)

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, values: list[str]) -> list[str]:
        keywords: list[str] = []
        seen: set[str] = set()
        for value in values:
            value = value.strip()
            if not value or value.casefold() in seen:
                continue
            if len(value) > 100:
                raise ValueError("Keywords can be at most 100 characters")
            seen.add(value.casefold())
            keywords.append(value)
        return keywords

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name cannot be empty")
        return value


def validate_category(
    conn: sqlite3.Connection,
    payload: CategoryPayload,
    category_id: int | None = None,
) -> None:
    if payload.parent_id is not None:
        parent_exists = conn.execute(
            "SELECT 1 FROM categories WHERE id = ?",
            (payload.parent_id,),
        ).fetchone()
        if parent_exists is None:
            raise HTTPException(status_code=400, detail="Parent category not found")

    if category_id is not None and payload.parent_id is not None:
        creates_cycle = conn.execute(
            """
            WITH RECURSIVE descendants(id) AS (
                SELECT id FROM categories WHERE parent_id = ?
                UNION ALL
                SELECT categories.id
                FROM categories
                JOIN descendants ON categories.parent_id = descendants.id
            )
            SELECT 1
            WHERE ? = ? OR EXISTS(
                SELECT 1 FROM descendants WHERE id = ?
            )
            """,
            (category_id, category_id, payload.parent_id, payload.parent_id),
        ).fetchone()
        if creates_cycle is not None:
            raise HTTPException(
                status_code=400,
                detail="A category cannot be nested under itself or one of its children.",
            )

    duplicate = conn.execute(
        """
        SELECT 1
        FROM categories
        WHERE name = ? COLLATE NOCASE
          AND parent_id IS ?
          AND (? IS NULL OR id <> ?)
        """,
        (payload.name, payload.parent_id, category_id, category_id),
    ).fetchone()
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="A category with this name already exists at that level.",
        )


def save_category_keywords(
    conn: sqlite3.Connection,
    category_id: int,
    keywords: list[str],
) -> None:
    for keyword in keywords:
        owner = conn.execute(
            """
            SELECT categories.name
            FROM category_rules
            JOIN categories ON categories.id = category_rules.category_id
            WHERE category_rules.pattern = ? COLLATE NOCASE
              AND category_rules.category_id <> ?
            """,
            (keyword, category_id),
        ).fetchone()
        if owner is not None:
            raise HTTPException(
                status_code=409,
                detail=f'The keyword "{keyword}" is already used by "{owner["name"]}".',
            )

    conn.execute("DELETE FROM category_rules WHERE category_id = ?", (category_id,))
    conn.executemany(
        "INSERT INTO category_rules (pattern, category_id) VALUES (?, ?)",
        [(keyword, category_id) for keyword in keywords],
    )


def parse_month(month: str | None) -> date:
    if month is None:
        return date.today().replace(day=1)
    try:
        year_text, month_text = month.split("-")
        if len(year_text) != 4 or len(month_text) != 2:
            raise ValueError
        return date(int(year_text), int(month_text), 1)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="Month must use the YYYY-MM format.",
        ) from None


def shift_month(month: date, offset: int) -> date:
    index = month.year * 12 + month.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1)


DASHBOARD_RANGES = (3, 6, 12, 24)
TOP_CATEGORY_COUNT = 6
# Colour-blind friendly categorical palette (Tableau 10).
CATEGORY_COLORS = ["#4e79a7", "#f28e2b", "#59a14f", "#e15759", "#76b7b2", "#edc948"]
OTHER_COLOR = "#bab0ac"
UNCATEGORIZED_COLOR = "#d1d5db"


@app.get("/dashboard")
def dashboard(request: Request, month: str | None = None, months: int = 12):
    if months not in DASHBOARD_RANGES:
        raise HTTPException(
            status_code=400,
            detail=f"Months must be one of {', '.join(map(str, DASHBOARD_RANGES))}.",
        )
    selected_month = parse_month(month)
    month_starts = [shift_month(selected_month, offset) for offset in range(1 - months, 1)]
    month_keys = [start.strftime("%Y-%m") for start in month_starts]
    month_index = {key: index for index, key in enumerate(month_keys)}

    with closing(get_connection()) as conn:
        rows = conn.execute(
            """
            WITH RECURSIVE roots(id, root_id) AS (
                SELECT id, id FROM categories WHERE parent_id IS NULL
                UNION ALL
                SELECT categories.id, roots.root_id
                FROM categories
                JOIN roots ON categories.parent_id = roots.id
            )
            SELECT
                substr(transactions.date, 1, 7) AS month,
                roots.root_id,
                root_categories.name AS category_name,
                SUM(CASE WHEN transactions.amount < 0 THEN -transactions.amount ELSE 0 END)
                    AS spending,
                SUM(CASE WHEN transactions.amount > 0 THEN transactions.amount ELSE 0 END)
                    AS income
            FROM transactions
            LEFT JOIN roots ON roots.id = transactions.category_id
            LEFT JOIN categories AS root_categories ON root_categories.id = roots.root_id
            WHERE transactions.date >= ? AND transactions.date < ?
            GROUP BY month, roots.root_id
            """,
            (month_starts[0].isoformat(), shift_month(selected_month, 1).isoformat()),
        ).fetchall()

    income = [0.0] * months
    spending = [0.0] * months
    has_data = [False] * months
    category_spending: dict[int | None, list[float]] = {}
    category_names: dict[int | None, str] = {None: "Uncategorized"}
    for row in rows:
        index = month_index[row["month"]]
        has_data[index] = True
        income[index] += row["income"]
        spending[index] += row["spending"]
        if row["spending"]:
            series = category_spending.setdefault(row["root_id"], [0.0] * months)
            series[index] += row["spending"]
            if row["root_id"] is not None:
                category_names[row["root_id"]] = row["category_name"]

    # Compare the selected month with the other months in range that have data.
    baseline_months = [index for index in range(months - 1) if has_data[index]]

    def baseline_average(values: list[float]) -> float | None:
        if not baseline_months:
            return None
        return sum(values[index] for index in baseline_months) / len(baseline_months)

    data_months = [index for index in range(months) if has_data[index]]

    def heatmap_cells(values: list[float]) -> list[dict]:
        mean = sum(values[index] for index in data_months) / len(data_months)
        cells = []
        for value in values:
            deviation = (value - mean) / mean if mean else 0
            if not value or not mean:
                color = "transparent"
            elif deviation > 0:
                color = f"rgba(220, 38, 38, {min(deviation, 1) * 0.5:.2f})"
            else:
                color = f"rgba(5, 150, 105, {min(-deviation, 1) * 0.3:.2f})"
            cells.append({"value": value, "color": color})
        return cells

    categories = sorted(
        (
            {
                "name": category_names[category_id],
                "values": values,
                "cells": heatmap_cells(values),
                "total": sum(values),
                "current": values[-1],
                "average": baseline_average(values),
                "uncategorized": category_id is None,
            }
            for category_id, values in category_spending.items()
        ),
        key=lambda category: (category["uncategorized"], -category["total"]),
    )

    named = [category for category in categories if not category["uncategorized"]]
    category_series = [
        {"label": category["name"], "color": color, "data": category["values"]}
        for category, color in zip(named[:TOP_CATEGORY_COUNT], CATEGORY_COLORS)
    ]
    if len(named) > TOP_CATEGORY_COUNT:
        category_series.append({
            "label": "Other",
            "color": OTHER_COLOR,
            "data": [
                sum(category["values"][index] for category in named[TOP_CATEGORY_COUNT:])
                for index in range(months)
            ],
        })
    for category in categories:
        if category["uncategorized"]:
            category_series.append(
                {"label": category["name"], "color": UNCATEGORIZED_COLOR, "data": category["values"]}
            )

    breakdown = sorted(
        (
            category
            for category in categories
            if category["current"] or category["average"]
        ),
        key=lambda category: -category["current"],
    )

    current_spending = spending[-1]
    average_spending = baseline_average(spending)
    spending_change = (
        (current_spending - average_spending) / average_spending
        if average_spending
        else None
    )
    total_income = sum(income)
    total_spending = sum(spending)
    net_saved = total_income - total_spending
    savings_rate = net_saved / total_income if total_income else None
    biggest = max(named, key=lambda category: category["current"], default=None)
    if biggest is not None and not biggest["current"]:
        biggest = None

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "has_data": any(has_data),
            "selected_month": selected_month.strftime("%Y-%m"),
            "month_label": selected_month.strftime("%B %Y"),
            "period_label": (
                f"{month_starts[0].strftime('%b %Y')} – {selected_month.strftime('%b %Y')}"
            ),
            "is_current_month": selected_month == date.today().replace(day=1),
            "previous_month": shift_month(selected_month, -1).strftime("%Y-%m"),
            "next_month": shift_month(selected_month, 1).strftime("%Y-%m"),
            "current_month": date.today().strftime("%Y-%m"),
            "months": months,
            "ranges": DASHBOARD_RANGES,
            "top_category_count": TOP_CATEGORY_COUNT,
            "baseline_count": len(baseline_months),
            "current_spending": current_spending,
            "average_spending": average_spending,
            "spending_change": spending_change,
            "net_saved": net_saved,
            "savings_rate": savings_rate,
            "biggest": biggest,
            "heatmap_months": [start.strftime("%b") for start in month_starts],
            "heatmap_years": [start.strftime("%Y") for start in month_starts],
            "month_keys": month_keys,
            "categories": categories,
            "chart_data": {
                "months": month_keys,
                "labels": [start.strftime("%b %y") for start in month_starts],
                "income": income,
                "spending": spending,
                "averageSpending": average_spending,
                "categorySeries": category_series,
                "breakdown": {
                    "labels": [category["name"] for category in breakdown],
                    "current": [category["current"] for category in breakdown],
                    "average": [category["average"] or 0 for category in breakdown],
                },
            },
        },
    )


@app.get("/transactions")
def list_transactions(request: Request, month: str | None = None):
    selected_month = parse_month(month)

    next_month = (selected_month.replace(day=28) + timedelta(days=4)).replace(day=1)
    previous_month = (selected_month - timedelta(days=1)).replace(day=1)

    with closing(get_connection()) as conn:
        rows = conn.execute(
            """
            SELECT
                transactions.id,
                transactions.date,
                transactions.description,
                transactions.amount,
                transactions.category_id,
                accounts.name AS account_name,
                categories.name AS category_name
            FROM transactions
            LEFT JOIN accounts ON accounts.id = transactions.account_id
            LEFT JOIN categories ON categories.id = transactions.category_id
            WHERE transactions.date >= ? AND transactions.date < ?
            ORDER BY transactions.date DESC, transactions.id DESC
            """,
            (selected_month.isoformat(), next_month.isoformat()),
        ).fetchall()
        categories = conn.execute(
            """
            SELECT
                categories.id,
                categories.name,
                parents.name AS parent_name
            FROM categories
            LEFT JOIN categories AS parents ON parents.id = categories.parent_id
            ORDER BY
                COALESCE(parents.name, categories.name) COLLATE NOCASE,
                parents.name IS NULL DESC,
                categories.name COLLATE NOCASE
            """
        ).fetchall()
    income = sum(row["amount"] for row in rows if row["amount"] > 0)
    spending = -sum(row["amount"] for row in rows if row["amount"] < 0)
    balance = income - spending
    uncategorized_count = sum(row["category_id"] is None for row in rows)

    return templates.TemplateResponse(
        request,
        "transactions.html",
        {
            "transactions": rows,
            "categories": categories,
            "selected_month": selected_month.strftime("%Y-%m"),
            "month_label": selected_month.strftime("%B %Y"),
            "previous_month": previous_month.strftime("%Y-%m"),
            "next_month": next_month.strftime("%Y-%m"),
            "current_month": date.today().strftime("%Y-%m"),
            "income": income,
            "spending": spending,
            "balance": balance,
            "uncategorized_count": uncategorized_count,
        },
    )


@app.patch("/api/transactions/{transaction_id}/category")
def update_transaction_category(transaction_id: int, payload: TransactionCategoryPayload):
    with closing(get_connection()) as conn:
        with conn:
            if payload.category_id is not None:
                category_exists = conn.execute(
                    "SELECT 1 FROM categories WHERE id = ?",
                    (payload.category_id,),
                ).fetchone()
                if category_exists is None:
                    raise HTTPException(status_code=400, detail="Category not found")

            cursor = conn.execute(
                "UPDATE transactions SET category_id = ? WHERE id = ?",
                (payload.category_id, transaction_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Transaction not found")

    return {"id": transaction_id, "category_id": payload.category_id}


@app.get("/categories")
def list_categories(request: Request):
    with closing(get_connection()) as conn:
        categories = conn.execute(
            """
            SELECT
                categories.id,
                categories.name,
                categories.parent_id,
                parents.name AS parent_name,
                COUNT(DISTINCT transactions.id) AS transaction_count,
                COUNT(DISTINCT children.id) AS child_count
            FROM categories
            LEFT JOIN categories AS parents ON parents.id = categories.parent_id
            LEFT JOIN transactions ON transactions.category_id = categories.id
            LEFT JOIN categories AS children ON children.parent_id = categories.id
            GROUP BY categories.id
            ORDER BY
                COALESCE(parents.name, categories.name) COLLATE NOCASE,
                parents.name IS NULL DESC,
                categories.name COLLATE NOCASE
            """
        ).fetchall()
        keywords: dict[int, list[str]] = {}
        for rule in conn.execute(
            "SELECT category_id, pattern FROM category_rules ORDER BY pattern COLLATE NOCASE"
        ):
            keywords.setdefault(rule["category_id"], []).append(rule["pattern"])
        uncategorized_count = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE category_id IS NULL"
        ).fetchone()[0]

    return templates.TemplateResponse(
        request,
        "categories.html",
        {
            "categories": categories,
            "keywords": keywords,
            "uncategorized_count": uncategorized_count,
        },
    )


@app.post("/api/categories", status_code=status.HTTP_201_CREATED)
def create_category(payload: CategoryPayload):
    with closing(get_connection()) as conn:
        with conn:
            validate_category(conn, payload)
            cursor = conn.execute(
                "INSERT INTO categories (name, parent_id) VALUES (?, ?)",
                (payload.name, payload.parent_id),
            )
            category_id = cursor.lastrowid
            save_category_keywords(conn, category_id, payload.keywords)
            categorized = apply_category_rules(conn)

    return {"id": category_id, "categorized": categorized}


@app.put("/api/categories/{category_id}")
def update_category(category_id: int, payload: CategoryPayload):
    with closing(get_connection()) as conn:
        with conn:
            category_exists = conn.execute(
                "SELECT 1 FROM categories WHERE id = ?",
                (category_id,),
            ).fetchone()
            if category_exists is None:
                raise HTTPException(status_code=404, detail="Category not found")

            validate_category(conn, payload, category_id)
            conn.execute(
                "UPDATE categories SET name = ?, parent_id = ? WHERE id = ?",
                (payload.name, payload.parent_id, category_id),
            )
            save_category_keywords(conn, category_id, payload.keywords)
            categorized = apply_category_rules(conn)

    return {"id": category_id, "categorized": categorized}


@app.post("/api/categories/apply-keywords")
def apply_category_keywords():
    with closing(get_connection()) as conn:
        with conn:
            categorized = apply_category_rules(conn)

    return {"categorized": categorized}


@app.delete("/api/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(category_id: int):
    with closing(get_connection()) as conn:
        with conn:
            category = conn.execute(
                """
                SELECT
                    EXISTS(SELECT 1 FROM transactions WHERE category_id = ?) AS has_transactions,
                    EXISTS(SELECT 1 FROM budgets WHERE category_id = ?) AS has_budgets,
                    EXISTS(SELECT 1 FROM categories WHERE parent_id = ?) AS has_children
                FROM categories
                WHERE id = ?
                """,
                (category_id, category_id, category_id, category_id),
            ).fetchone()
            if category is None:
                raise HTTPException(status_code=404, detail="Category not found")
            if any(category):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "This category is in use. Reassign its transactions, budgets, "
                        "and child categories before deleting it."
                    ),
                )
            conn.execute("DELETE FROM category_rules WHERE category_id = ?", (category_id,))
            conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))


@app.get("/accounts")
def list_accounts(request: Request):
    with closing(get_connection()) as conn:
        accounts = conn.execute(
            """
            SELECT
                accounts.id,
                accounts.name,
                accounts.institution,
                accounts.account_type,
                COUNT(transactions.id) AS transaction_count,
                COALESCE(SUM(transactions.amount), 0) AS balance
            FROM accounts
            LEFT JOIN transactions ON transactions.account_id = accounts.id
            GROUP BY accounts.id
            ORDER BY accounts.name COLLATE NOCASE
            """
        ).fetchall()

    return templates.TemplateResponse(
        request,
        "accounts.html",
        {"accounts": accounts},
    )


@app.post("/api/accounts", status_code=status.HTTP_201_CREATED)
def create_account(payload: AccountPayload):
    with closing(get_connection()) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO accounts (name, institution, account_type)
                VALUES (?, ?, ?)
                """,
                (payload.name, payload.institution, payload.account_type),
            )
            account_id = cursor.lastrowid

    return {"id": account_id}


@app.put("/api/accounts/{account_id}")
def update_account(account_id: int, payload: AccountPayload):
    with closing(get_connection()) as conn:
        with conn:
            cursor = conn.execute(
                """
                UPDATE accounts
                SET name = ?, institution = ?, account_type = ?
                WHERE id = ?
                """,
                (payload.name, payload.institution, payload.account_type, account_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Account not found")

    return {"id": account_id}


@app.delete("/api/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(account_id: int):
    with closing(get_connection()) as conn:
        with conn:
            account = conn.execute(
                """
                SELECT
                    EXISTS(SELECT 1 FROM transactions WHERE account_id = ?) AS has_transactions,
                    EXISTS(SELECT 1 FROM import_batches WHERE account_id = ?) AS has_imports
                FROM accounts
                WHERE id = ?
                """,
                (account_id, account_id, account_id),
            ).fetchone()
            if account is None:
                raise HTTPException(status_code=404, detail="Account not found")
            if account["has_transactions"] or account["has_imports"]:
                raise HTTPException(
                    status_code=409,
                    detail="This account has imported history and cannot be deleted.",
                )
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))


@app.get("/")
def root():
    return RedirectResponse(url="/transactions")
"""Keyword-based auto-categorization shared by the web app and the CSV importer."""

import sqlite3
from collections.abc import Iterable


def apply_category_rules(
    conn: sqlite3.Connection,
    transaction_ids: Iterable[int] | None = None,
) -> int:
    """Categorize uncategorized transactions whose description contains a rule keyword.

    Matching is case-insensitive. When several rules match, the highest priority wins,
    then the longest (most specific) keyword. Transactions that already have a category
    are never changed. Returns the number of transactions that were categorized.
    """
    rules = conn.execute(
        """
        SELECT pattern, category_id
        FROM category_rules
        ORDER BY COALESCE(priority, 0) DESC, LENGTH(pattern) DESC, id
        """
    ).fetchall()
    rules = [(pattern.casefold(), category_id) for pattern, category_id in rules if pattern.strip()]
    if not rules:
        return 0

    query = "SELECT id, description FROM transactions WHERE category_id IS NULL"
    params: list[int] = []
    if transaction_ids is not None:
        params = list(transaction_ids)
        if not params:
            return 0
        query += f" AND id IN ({','.join('?' * len(params))})"

    updates = []
    for transaction_id, description in conn.execute(query, params).fetchall():
        text = (description or "").casefold()
        for pattern, category_id in rules:
            if pattern in text:
                updates.append((category_id, transaction_id))
                break

    conn.executemany(
        "UPDATE transactions SET category_id = ? WHERE id = ? AND category_id IS NULL",
        updates,
    )
    return len(updates)

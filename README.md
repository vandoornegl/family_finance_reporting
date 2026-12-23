# Family finance reporting

Create an app for visualising current and budgeted expenses.

Create and activate a virtual environment, then install the dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Start the web app from the repository root:

```powershell
python -m uvicorn reporting.app.main:app --reload
```

Open `http://localhost:8000/dashboard` for an overview of monthly spending:
key figures, income vs. spending, spending per category over time, the
selected month compared with the average, and a category-by-month heatmap that
highlights unusual months. Pick the month and a 3, 6, 12, or 24-month period at
the top; click a month in a chart to open its transactions. The charts use
Chart.js from a CDN, so they need an internet connection.

Open `http://localhost:8000/accounts` to manage bank, credit-card, savings, and
meal-voucher accounts. Accounts with imported history cannot be deleted.

Open `http://localhost:8000/transactions` to review transactions and assign
categories.

Open `http://localhost:8000/categories` to create, edit, organize, and delete
categories.

Each category can have keywords (comma-separated, e.g. `aldi, colruyt`).
Transactions without a category whose description contains one of those
keywords get that category automatically. Matching is not case-sensitive and the
longest matching keyword wins. Keywords are applied when you save a category,
when you click "Apply keywords", and to new rows imported with
`reporting/importers/import_transactions.py`. Categories you set by hand are
never overwritten.

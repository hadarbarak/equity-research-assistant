from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

# Bump when parsing changes, so the next refresh re-reads files already loaded.
PARSER_VERSION = "2"
HOLDINGS_WORKBOOK = "Holdings and trades.xlsx"
ESTIMATES_WORKBOOK = "Consensus estimates.xlsx"


def run_command(*args: str) -> str:
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=120
    ).stdout


def pdf_pages(path: Path):
    pages = run_command("pdftotext", "-layout", str(path), "-").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    with TemporaryDirectory() as temp:
        image = str(Path(temp) / "page")
        for number, text in enumerate(pages, 1):
            scanned = len(text.strip()) < 20
            if scanned:
                page = str(number)
                run_command(
                    "pdftoppm", "-f", page, "-l", page, "-r", "180",
                    "-png", "-singlefile", str(path), image,
                )
                text = run_command("tesseract", image + ".png", "stdout", "-l", "eng")
            if text.strip():
                yield number, text.strip(), scanned


# ------------------------------------------------------------------ statements
# Statements are recognised by their content, not their file name, so a new
# statement for another date is loaded the same way.

def _amount(text: str) -> float:
    text = text.replace("'", "").replace(",", "").replace("$", "").strip()
    if text.startswith("(") and text.endswith(")"):
        return -float(text[1:-1])
    return float(text)


def _check(rows, securities_total):
    for row in rows:
        if abs(row["quantity"] * row["price"] * row.get("fx", 1) - row["market_value"]) > 1:
            raise ValueError(f"Statement row for {row['ticker']} does not add up")
    if abs(sum(r["market_value"] for r in rows) - securities_total) > 1:
        raise ValueError("Statement positions do not add up to the securities total")


def northgate_statement(page: str):
    account = re.search(r"Account:\s*([\d-]+)", page).group(1)
    date = datetime.strptime(re.search(r"Holdings as of (\w+ \d{1,2}, \d{4})", page).group(1), "%B %d, %Y").date()
    rows = []
    for m in re.finditer(
        r"^([A-Z]{1,5})\s{2,}.+?\s{2,}([\d,]+)\s{2,}([\d,.]+)\s{2,}([\d,.]+)\s{2,}([\d,.]+)\s{2,}(\(?[\d,.]+\)?)",
        page, re.MULTILINE,
    ):
        rows.append({
            "ticker": m.group(1), "quantity": _amount(m.group(2)), "price": _amount(m.group(3)),
            "market_value": _amount(m.group(4)), "cost_basis": _amount(m.group(5)),
            "unrealized": _amount(m.group(6)),
        })
    securities = _amount(re.search(r"of which securities\s+\$?([\d,.]+)", page).group(1))
    cash = _amount(re.search(r"of which cash and money market\s+\$?([\d,.]+)", page).group(1))
    total = _amount(re.search(r"Ending account value\s+\$?([\d,.]+)", page).group(1))
    if not rows:
        raise ValueError("No holdings found on the Northgate statement")
    _check(rows, securities)
    summary = {"currency": "USD", "securities": securities, "cash": cash, "total": total, "fx_usd_chf": None}
    return account, date, "USD", rows, summary


def leman_statement(page: str):
    account = re.search(r"Relation no\.:\s*(\S+)", page).group(1)
    date = datetime.strptime(re.search(r"Valuation date:\s*(\d{2}\.\d{2}\.\d{4})", page).group(1), "%d.%m.%Y").date()
    fx = float(re.search(r"Exchange rate USD/CHF at [\d.]+\s+([\d.]+)", page).group(1))
    rows = []
    for m in re.finditer(
        r"^\s*US[A-Z0-9]{10}\s*\n[^\n]*?\s{2,}([\d']+)\s+([\d.]+)\s+([\d.]+)\s+(-?[\d'.]+)\s+(-?[\d'.]+)\s+(-?[\d'.]+)[^\n]*\n\s*([A-Z]{1,5})\b",
        page, re.MULTILINE,
    ):
        rows.append({
            "ticker": m.group(7), "quantity": _amount(m.group(1)), "price": _amount(m.group(2)),
            "fx": float(m.group(3)), "market_value": _amount(m.group(4)),
            "cost_basis": _amount(m.group(5)), "unrealized": _amount(m.group(6)),
        })
    securities = _amount(re.search(r"Securities \(CHF\)\s+([-\d'.]+)", page).group(1))
    total = _amount(re.search(r"Total assets \(CHF\)\s+([-\d'.]+)", page).group(1))
    if not rows:
        raise ValueError("No holdings found on the Banque Léman statement")
    _check(rows, securities)
    summary = {"currency": "CHF", "securities": securities, "cash": round(total - securities, 2),
               "total": total, "fx_usd_chf": fx}
    return account, date, "CHF", rows, summary


def statement(page: str):
    """Return parsed holdings if this page is a supported custodian statement, else None."""
    if "Northgate Securities" in page and "Holdings as of" in page:
        return northgate_statement(page)
    if "Banque L" in page and "Relation no." in page and "Valuation date" in page:
        return leman_statement(page)
    return None


# ------------------------------------------------------------------ books

def book_positions(path: Path):
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        sheet = workbook["Positions"]
        title = str(sheet["A1"].value)
        match = re.search(r"as of (\d{1,2} [A-Za-z]+ \d{4})", title)
        if not match:
            raise ValueError("Missing holdings snapshot date")
        date = datetime.strptime(match.group(1), "%d %B %Y").date()
        return [
            (account, date, ticker, quantity, "books", f"Positions row {row}")
            for row, (_, _, account, ticker, _, quantity, *_) in enumerate(
                sheet.iter_rows(min_row=5, values_only=True), start=5
            )
            if ticker and quantity is not None
        ]
    finally:
        workbook.close()


def _eps(value):
    """EPS is stored as a number for most companies and as text such as "$4.82" for some."""
    if value is None or value == "":
        return None
    return float(str(value).replace("$", "").replace(",", "").strip())


def _date(value):
    return value.date() if hasattr(value, "date") else value


def consensus_rows(path: Path):
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        sheet = workbook["Estimates"]
        rows = []
        for number, row in enumerate(sheet.iter_rows(min_row=5, values_only=True), start=5):
            ticker, period, period_end, revenue, eps, basis, count, report_date, revenue_actual, eps_actual, *_ = row
            if not ticker or not period:
                continue
            rows.append((number, ticker, period, _date(period_end), revenue, _eps(eps), basis, count,
                         _date(report_date), revenue_actual, _eps(eps_actual)))
        if not rows:
            raise ValueError("No rows found in the Estimates sheet")
        return rows
    finally:
        workbook.close()


# ------------------------------------------------------------------ refresh

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS sources (
           path VARCHAR(512) COLLATE utf8mb4_bin PRIMARY KEY,
           digest CHAR(64) NOT NULL
       ) DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS pages (
           source VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
           page INT NOT NULL,
           body MEDIUMTEXT NOT NULL,
           ocr BOOLEAN NOT NULL,
           PRIMARY KEY (source, page)
       ) DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS positions (
           source VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
           account VARCHAR(64) NOT NULL,
           as_of DATE NOT NULL,
           ticker VARCHAR(16) NOT NULL,
           quantity DECIMAL(20, 6) NOT NULL,
           kind VARCHAR(10) NOT NULL,
           location VARCHAR(64) NOT NULL,
           PRIMARY KEY (source, account, as_of, ticker)
       ) DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS valuations (
           source VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
           account VARCHAR(64) NOT NULL,
           as_of DATE NOT NULL,
           ticker VARCHAR(16) NOT NULL,
           quantity DECIMAL(20, 6) NOT NULL,
           price_usd DECIMAL(20, 6) NOT NULL,
           currency CHAR(3) NOT NULL,
           market_value DECIMAL(20, 2) NOT NULL,
           cost_basis DECIMAL(20, 2) NOT NULL,
           unrealized DECIMAL(20, 2) NOT NULL,
           PRIMARY KEY (source, account, as_of, ticker)
       ) DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS account_totals (
           source VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
           account VARCHAR(64) NOT NULL,
           as_of DATE NOT NULL,
           currency CHAR(3) NOT NULL,
           securities DECIMAL(20, 2) NOT NULL,
           cash DECIMAL(20, 2) NOT NULL,
           total DECIMAL(20, 2) NOT NULL,
           fx_usd_chf DECIMAL(12, 6) NULL,
           PRIMARY KEY (source, account, as_of)
       ) DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS estimates (
           source VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
           row_no INT NOT NULL,
           ticker VARCHAR(16) NOT NULL,
           period VARCHAR(32) NOT NULL,
           period_end DATE NULL,
           revenue_consensus_m DECIMAL(20, 2) NULL,
           eps_consensus DECIMAL(12, 4) NULL,
           eps_basis VARCHAR(64) NULL,
           estimates_count INT NULL,
           report_date DATE NULL,
           revenue_actual_m DECIMAL(20, 2) NULL,
           eps_actual DECIMAL(12, 4) NULL,
           PRIMARY KEY (source, row_no)
       ) DEFAULT CHARSET=utf8mb4""",
]


def ensure_schema(cursor):
    for statement_sql in SCHEMA:
        cursor.execute(statement_sql)
    cursor.execute("""
        SELECT COUNT(*) FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = 'pages' AND index_name = 'ft_body'
    """)
    if cursor.fetchone()[0] == 0:
        cursor.execute("ALTER TABLE pages ADD FULLTEXT INDEX ft_body (body)")


def refresh(connection, folder: Path):
    """Load new or changed files. Files are only read, never moved or deleted."""
    loaded = []
    errors = []
    with connection.cursor() as cursor:
        ensure_schema(cursor)
        connection.commit()
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or (path.suffix.lower() != ".pdf"
                                      and path.name not in (HOLDINGS_WORKBOOK, ESTIMATES_WORKBOOK)):
                continue
            source = path.relative_to(folder).as_posix()
            try:
                digest = sha256(path.read_bytes() + PARSER_VERSION.encode()).hexdigest()
                cursor.execute("SELECT digest FROM sources WHERE path = %s", (source,))
                if cursor.fetchone() == (digest,):
                    connection.commit()
                    continue
                pages = list(pdf_pages(path)) if path.suffix.lower() == ".pdf" else []
                if path.suffix.lower() == ".pdf" and not pages:
                    raise ValueError("No text extracted from PDF")
                positions, values, totals = [], [], []
                for number, text, _ in pages:
                    parsed = statement(text)
                    if parsed:
                        account, date, currency, rows, summary = parsed
                        location = f"p. {number}"
                        positions += [(account, date, r["ticker"], r["quantity"], "bank", location) for r in rows]
                        values += [(account, date, r["ticker"], r["quantity"], r["price"], currency,
                                    r["market_value"], r["cost_basis"], r["unrealized"]) for r in rows]
                        totals.append((account, date, summary["currency"], summary["securities"],
                                       summary["cash"], summary["total"], summary["fx_usd_chf"]))
                if path.name == HOLDINGS_WORKBOOK:
                    positions = book_positions(path)
                consensus = consensus_rows(path) if path.name == ESTIMATES_WORKBOOK else []
                for table in ("pages", "positions", "valuations", "account_totals", "estimates"):
                    cursor.execute(f"DELETE FROM {table} WHERE source = %s", (source,))
                if pages:
                    cursor.executemany("INSERT INTO pages VALUES (%s, %s, %s, %s)", [(source, *p) for p in pages])
                if positions:
                    cursor.executemany("INSERT INTO positions VALUES (%s, %s, %s, %s, %s, %s, %s)",
                                       [(source, *row) for row in positions])
                if values:
                    cursor.executemany("INSERT INTO valuations VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                                       [(source, *row) for row in values])
                if totals:
                    cursor.executemany("INSERT INTO account_totals VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                                       [(source, *row) for row in totals])
                if consensus:
                    cursor.executemany("INSERT INTO estimates VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                                       [(source, *row) for row in consensus])
                cursor.execute("REPLACE INTO sources VALUES (%s, %s)", (source, digest))
                connection.commit()
                loaded.append(source)
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as error:
                connection.rollback()
                errors.append((source, str(error)))
    return loaded, errors

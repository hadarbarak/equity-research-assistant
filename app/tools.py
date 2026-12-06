"""The tools the chat agent can call.

Every tool returns a plain dictionary built from MySQL. Every number the
investor sees should come from here or from a cited page, never from the
language model's own arithmetic.
"""
import re

ACCOUNTS = {
    "4471-8820": "Harbor Oak Holdings LLC at Northgate Securities",
    "CH-5521.03": "Harbor Oak 2019 Family Trust at Banque Léman",
}

# Words used to keep document search on the right company.
COMPANIES = {
    "AAPL": ["Apple"], "MSFT": ["Microsoft"], "NVDA": ["NVIDIA"],
    "AMZN": ["Amazon"], "JPM": ["JPMorgan", "JPM"], "XOM": ["Exxon", "ExxonMobil"],
    "UNH": ["UnitedHealth", "UNH", "Optum"], "COST": ["Costco"],
    "TSLA": ["Tesla"], "LLY": ["Lilly", "LLY"],
}

# Full-text search matches words, not meaning. These common equivalents are
# added to the search so "boss" or "profit" still find the right pages.
SYNONYMS = {
    "ceo": "chief executive officer", "chief executive": "ceo",
    "cfo": "chief financial officer", "chief financial": "cfo",
    "boss": "chief executive officer ceo", "eps": "earnings per share diluted",
    "earnings per share": "eps", "profit": "net income earnings", "earnings": "net income",
    "sales": "revenue net sales", "revenue": "sales", "turnover": "revenue sales",
    "guidance": "outlook expect", "outlook": "guidance expect", "forecast": "outlook guidance",
    "dividend": "dividend per share payout", "buyback": "repurchase repurchases",
    "risk": "risks uncertainties", "risks": "risk factors uncertainties",
    "analyst": "rating price target", "broker": "rating price target",
    "brokers": "rating price target", "target": "price target", "rating": "rating price target",
    "margin": "gross margin operating margin", "debt": "borrowings notes",
    "lawsuit": "litigation legal settlement", "layoffs": "restructuring severance",
    "beat": "consensus estimate expectations", "miss": "consensus estimate expectations",
    "missed": "consensus estimate expectations", "expectations": "consensus estimate",
    "consensus": "consensus estimate expectations", "estimate": "consensus",
    "invest": "rating price target", "investing": "rating price target",
    "buy": "rating price target", "sell": "rating price target", "worth buying": "rating price target",
}

MAX_PAGE_CHARS = 3000


def _number(value):
    value = float(value)
    return int(value) if value == int(value) else round(value, 2)


def _latest_rows(cursor, table, as_of, ticker=None, kinds=None):
    """Rows from the latest date on or before as_of, chosen per account (and per kind)."""
    kind_col = "kind" if table == "positions" else "'bank'"
    sql = f"""
        SELECT t.* , {kind_col} AS k FROM {table} t
        JOIN (SELECT account, {kind_col} AS k2, MAX(as_of) AS d FROM {table}
              WHERE (%s IS NULL OR as_of <= %s) GROUP BY account, k2) latest
          ON t.account = latest.account AND {kind_col.replace('kind', 't.kind')} = latest.k2 AND t.as_of = latest.d
    """
    params = [as_of, as_of]
    if ticker:
        sql += " WHERE t.ticker = %s"
        params.append(ticker.upper().strip())
    cursor.execute(sql + " ORDER BY t.account", params)
    return cursor.fetchall()


def get_holdings(connection, ticker=None, as_of=None):
    """Share counts per account, bank statement first, with differences against the books."""
    with connection.cursor(dictionary=True) as cursor:
        rows = _latest_rows(cursor, "positions", as_of, ticker)

    result = {"requested_date": as_of or "latest available", "rule": (
        "Quantities come from each account's latest custodian (bank) statement on or before the requested "
        "date. The family office's own books are compared only when they have the same date.")}
    if not rows:
        result["holdings"] = []
        if not ticker:
            result["note"] = "No holdings have been loaded. Click Refresh portfolio files."
            return result
        # Say which statements were checked, with their dates, so "not held" is dated and sourced.
        with connection.cursor(dictionary=True) as cursor:
            latest = _latest_rows(cursor, "positions", as_of)
        checked = sorted({(r["account"], str(r["as_of"]), r["source"]) for r in latest if r["kind"] == "bank"})
        result["note"] = (f"{ticker.upper()} is not held in any account. Checked: " + "; ".join(
            f"{ACCOUNTS.get(a, a)} statement dated {d} ({src})" for a, d, src in checked) + ".")
        return result

    grouped = {}
    for row in rows:
        grouped.setdefault((row["ticker"], row["account"]), []).append(row)

    holdings, totals = [], {}
    for (symbol, account), records in grouped.items():
        bank = [r for r in records if r["kind"] == "bank"]
        books = [r for r in records if r["kind"] == "books"]
        bank_row, books_row = (bank[0] if bank else None), (books[0] if books else None)
        bank_qty = _number(bank_row["quantity"]) if bank_row else None
        books_qty = _number(books_row["quantity"]) if books_row else None
        same_date = bank_row and books_row and bank_row["as_of"] == books_row["as_of"]
        if bank_row is None:
            status = "only in the family office books; no bank statement for this account and date"
        elif books_row is None:
            status = "on the bank statement but missing from the family office books"
        elif not same_date:
            status = f"books are dated {books_row['as_of']}, bank statement {bank_row['as_of']}; not compared"
        elif bank_qty != books_qty:
            gap = books_qty - bank_qty
            status = (f"books show {books_qty:,} shares; bank statement shows {bank_qty:,}; "
                      f"books are {abs(gap):,} shares {'higher' if gap > 0 else 'lower'}")
        else:
            status = "books and bank statement agree"
        reported = bank_qty if bank_qty is not None else books_qty
        holdings.append({
            "ticker": symbol,
            "account": account,
            "account_name": ACCOUNTS.get(account, account),
            "as_of": str((bank_row or books_row)["as_of"]),
            "shares": reported,
            "shares_per_bank": bank_qty,
            "shares_per_books": books_qty,
            "books_minus_bank": (books_qty - bank_qty) if same_date else None,
            "check": status,
            "sources": [f'{r["source"]} ({r["location"]}, dated {r["as_of"]})' for r in records],
        })
        totals[symbol] = totals.get(symbol, 0) + reported

    dates = sorted({h["as_of"] for h in holdings})
    result["holdings"] = holdings
    result["total_shares_by_ticker"] = totals
    if len(dates) > 1:
        result["warning"] = f"Accounts have different statement dates ({', '.join(dates)}); totals mix dates."
    return result


def get_portfolio_value(connection, as_of=None):
    """Market values as reported on each custodian statement, with a USD view of the Swiss account."""
    with connection.cursor(dictionary=True) as cursor:
        positions = _latest_rows(cursor, "valuations", as_of)
        cursor.execute("""
            SELECT t.* FROM account_totals t
            JOIN (SELECT account, MAX(as_of) AS d FROM account_totals
                  WHERE (%s IS NULL OR as_of <= %s) GROUP BY account) latest
              ON t.account = latest.account AND t.as_of = latest.d
            ORDER BY t.account""", (as_of, as_of))
        accounts = cursor.fetchall()
    if not accounts:
        return {"note": "No custodian statements with values have been loaded."}

    result = {"rule": (
        "Values are as reported on each custodian statement (the bank's own closing prices). The Swiss "
        "account reports in CHF; its USD figures are converted by this tool at the exchange rate printed "
        "on that statement (USD value = CHF value / USD/CHF rate). The separate Prices.xlsx file is not used "
        "because its 30 June prices differ slightly from the statements."), "accounts": []}
    grand_total = grand_securities = 0.0
    for account in accounts:
        fx = float(account["fx_usd_chf"]) if account["fx_usd_chf"] else None
        to_usd = (lambda v: round(float(v) / fx, 2)) if account["currency"] == "CHF" else (lambda v: round(float(v), 2))
        rows = [p for p in positions if p["account"] == account["account"] and p["as_of"] == account["as_of"]]
        entry = {
            "account": account["account"],
            "account_name": ACCOUNTS.get(account["account"], account["account"]),
            "as_of": str(account["as_of"]),
            "source": account["source"],
            "reported_currency": account["currency"],
            "reported_securities_value": _number(account["securities"]),
            "reported_cash": _number(account["cash"]),
            "reported_total_value": _number(account["total"]),
            "positions": [{
                "ticker": p["ticker"], "shares": _number(p["quantity"]),
                "price_usd": _number(p["price_usd"]),
                f"market_value_{p['currency'].lower()}": _number(p["market_value"]),
                f"cost_basis_{p['currency'].lower()}": _number(p["cost_basis"]),
                f"unrealized_gain_{p['currency'].lower()}": _number(p["unrealized"]),
                # Swiss statement also prints the USD price: shares x USD price gives the exact USD value.
                **({"market_value_usd": round(float(p["quantity"]) * float(p["price_usd"]), 2)}
                   if account["currency"] == "CHF" else {}),
            } for p in rows],
        }
        if account["currency"] == "CHF":
            entry["usd_chf_rate_on_statement"] = fx
            entry["rate_meaning"] = f"{fx} Swiss francs per 1 US dollar (USD value = CHF value / {fx})"
            entry["cash_note"] = ("reported_cash is already net: the USD cash account (shown in CHF) plus the "
                                  "CHF current account, which is negative on this statement. Do not subtract it again.")
            entry["securities_value_usd_converted"] = to_usd(account["securities"])
            entry["cash_usd_converted"] = to_usd(account["cash"])
            entry["total_value_usd_converted"] = to_usd(account["total"])
            entry["note"] = ("Cost basis and unrealized gain are reported in CHF at historical exchange rates, "
                             "so they include currency effects and are not converted.")
        grand_total += to_usd(account["total"])
        grand_securities += to_usd(account["securities"])
        result["accounts"].append(entry)
    result["all_accounts_total_usd"] = round(grand_total, 2)
    result["all_accounts_securities_usd"] = round(grand_securities, 2)
    dates = sorted({a["as_of"] for a in result["accounts"]})
    if len(dates) > 1:
        result["warning"] = f"Statements have different dates ({', '.join(dates)}); the total mixes dates."
    return result


# Distinctive terms worth a focused second search. Generic words such as "earnings" or
# "revenue" appear on almost every page and would drown the focused search.
ANCHORS = {"consensus", "beat", "miss", "missed", "expectations", "estimate", "ceo", "cfo",
           "chief executive", "chief financial", "boss", "dividend", "buyback", "guidance",
           "outlook", "forecast", "lawsuit", "layoffs", "risk", "risks", "broker", "brokers",
           "analyst", "rating", "target", "invest", "investing", "buy", "sell"}


def key_terms(query):
    """Distinctive terms in a question plus their equivalents, for a short focused search."""
    lowered = query.lower()
    keys = [key for key in ANCHORS if re.search(rf"\b{re.escape(key)}\b", lowered)]
    words = []
    for key in keys:
        for word in [key] + SYNONYMS.get(key, "").split():
            if word not in words:
                words.append(word)
    return " ".join(words)


def expand_query(query):
    lowered = query.lower()
    extra = [words for key, words in SYNONYMS.items() if re.search(rf"\b{re.escape(key)}\b", lowered)]
    return query + (" " + " ".join(extra) if extra else "")


def search_documents(connection, query, ticker=None, limit=4, expand=True):
    """Full-text search over PDF pages. Returns page text with file and page."""
    query = (query or "").strip()
    if not query:
        return {"error": "Empty search query."}
    limit = max(1, min(int(limit or 4), 6))
    expanded = expand_query(query) if expand else query
    sql = """SELECT source, page, ocr, body,
                    MATCH(body) AGAINST (%s IN NATURAL LANGUAGE MODE) AS score
             FROM pages
             WHERE MATCH(body) AGAINST (%s IN NATURAL LANGUAGE MODE)"""
    params = [expanded, expanded]
    if ticker and ticker.upper() in COMPANIES:
        names = COMPANIES[ticker.upper()]
        pattern = r"\b(" + "|".join(names) + r")\b"
        sql += " AND (REGEXP_LIKE(source, %s, 'c') OR REGEXP_LIKE(body, %s, 'c'))"
        params += [pattern, pattern]
    sql += " ORDER BY score DESC LIMIT %s"
    params.append(limit * 2)
    with connection.cursor(dictionary=True) as cursor:
        cursor.execute(sql, params)
        found = cursor.fetchall()
    # Some files are exact copies under another name: return each page text once.
    rows, seen = [], set()
    for row in found:
        key = re.sub(r"\s+", " ", row["body"])
        if key not in seen:
            seen.add(key)
            rows.append(row)
    rows = rows[:limit]
    if not rows:
        return {"passages": [], "note": "No document pages matched this search."}
    return {"passages": [{
        "file": r["source"],
        "page": r["page"],
        "scanned_page_read_by_ocr": bool(r["ocr"]),
        "text": re.sub(r"[ \t]+", " ", r["body"])[:MAX_PAGE_CHARS],
    } for r in rows]}


def portfolio_allocation(connection, as_of=None):
    """Value per holding across both accounts, in USD, with its share of the total (cash included)."""
    data = get_portfolio_value(connection, as_of)
    if "accounts" not in data:
        return data
    rows = {}
    for account in data["accounts"]:
        swiss = account["reported_currency"] == "CHF"
        for p in account["positions"]:  # every position carries market_value_usd
            value = p["market_value_usd"]
            row = rows.setdefault(p["ticker"], {"holding": p["ticker"], "value_usd": 0.0, "shares": 0, "accounts": []})
            row["value_usd"] += value
            row["shares"] += p["shares"]
            row["accounts"].append(account["account_name"])
        cash = account["cash_usd_converted"] if swiss else account["reported_cash"]
        row = rows.setdefault("Cash", {"holding": "Cash", "value_usd": 0.0, "shares": None, "accounts": []})
        row["value_usd"] += cash
        row["accounts"].append(account["account_name"])
    total = data["all_accounts_total_usd"]
    result = sorted(rows.values(), key=lambda r: -r["value_usd"])
    for row in result:
        row["value_usd"] = round(row["value_usd"], 2)
        row["share_of_total"] = round(row["value_usd"] / total, 4)
        row["accounts"] = ", ".join(dict.fromkeys(row["accounts"]))
    return {"rows": result, "total_usd": total, "accounts": data["accounts"], "rule": data["rule"],
            "warning": data.get("warning")}


NVIDIA_SPLIT = "2025-06-10"


def _compare(actual, consensus):
    if actual is None or consensus is None:
        return None
    actual, consensus = float(actual), float(consensus)
    return "beat" if actual > consensus else "missed" if actual < consensus else "in line with"


def get_estimates(connection, ticker, period=None):
    """Consensus estimates from the client's data-vendor extract, with beat/miss worked out in code."""
    if not ticker:
        return {"error": "A ticker is needed."}
    sql = "SELECT * FROM estimates WHERE ticker = %s"
    params = [ticker.upper().strip()]
    if period:
        sql += " AND REPLACE(period, ' ', '') LIKE %s"
        params.append("%" + period.replace(" ", "") + "%")
    with connection.cursor(dictionary=True) as cursor:
        cursor.execute("SHOW TABLES LIKE 'estimates'")
        if cursor.fetchone() is None:
            return {"note": "The consensus file has not been loaded."}
        cursor.execute(sql + " ORDER BY period_end", params)
        rows = cursor.fetchall()
    if not rows:
        return {"note": f"No consensus estimates for {ticker.upper()}{' ' + period if period else ''} in the file."}
    result = {"rule": ("From the client's consensus extract (as of 30 Jun 2026). A row without an actual is a "
                       "forecast: results reported after the extract are not in it, so compare with the "
                       "company's release, on the same EPS basis. Beat/miss below is worked out in code."),
              "estimates": []}
    for r in rows:
        entry = {
            "ticker": r["ticker"], "period": r["period"], "period_end": str(r["period_end"]),
            "eps_consensus": _number(r["eps_consensus"]) if r["eps_consensus"] is not None else None,
            "eps_basis": r["eps_basis"],
            "revenue_consensus_musd": _number(r["revenue_consensus_m"]) if r["revenue_consensus_m"] is not None else None,
            "analysts": r["estimates_count"],
            "source": f'{r["source"]} (Estimates row {r["row_no"]})',
        }
        if r["eps_actual"] is None and r["revenue_actual_m"] is None:
            entry["status"] = "forecast: no reported result in this file"
        else:
            entry["status"] = "reported"
            entry["report_date"] = str(r["report_date"])
            entry["eps_actual"] = _number(r["eps_actual"]) if r["eps_actual"] is not None else None
            entry["revenue_actual_musd"] = _number(r["revenue_actual_m"]) if r["revenue_actual_m"] is not None else None
            entry["eps_vs_consensus"] = _compare(r["eps_actual"], r["eps_consensus"])
            entry["revenue_vs_consensus"] = _compare(r["revenue_actual_m"], r["revenue_consensus_m"])
        if r["ticker"] == "NVDA" and r["period_end"] and str(r["period_end"]) < NVIDIA_SPLIT:
            entry["warning"] = "Pre-split EPS (before NVIDIA's 10-for-1 split on 10 Jun 2025); not comparable with later quarters."
        result["estimates"].append(entry)
    return result

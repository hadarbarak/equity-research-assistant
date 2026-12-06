import os
from pathlib import Path
import subprocess

from agent import GeminiError, answer, gemini_caller, pick_model
from ingest import refresh
from tools import portfolio_allocation
import altair as alt
import pandas as pd
import mysql.connector
import streamlit as st

PORTFOLIO = Path(os.environ.get("PORTFOLIO_DIR", "/app/portfolio"))
# Fixed colour per holding (a colour follows the stock, not its rank). Slices are drawn largest first;
# this assignment keeps neighbouring slices distinguishable for colour-blind readers on the light theme.
SLICE_COLORS = {"Cash": "#808080", "MSFT": "#257de0", "AAPL": "#f47230", "COST": "#00b894", "AMZN": "#f2a600",
                "NVDA": "#ee7fac", "JPM": "#008a17", "XOM": "#6a4ce2", "UNH": "#ec4647"}
EXAMPLES = [
    "How many Costco shares do I own, and in which accounts?",
    "How many JPMorgan shares do I hold?",
    "Who is Amazon's CEO according to the earnings call transcript?",
    "What do the brokers say about Eli Lilly?",
    "Did UnitedHealth beat expectations in Q2 2026?",
    "What is my Swiss trust account worth in US dollars?",
    "Who is Microsoft's CFO?",
]


def connect():
    return mysql.connector.connect(
        host=os.environ["DB_HOST"],
        database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connection_timeout=5,
    )


def database_ready() -> bool:
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone() == (1,)
    finally:
        connection.close()


st.set_page_config(page_title="Equity Research Assistant", layout="wide")
st.title("Equity Research Assistant")
api_key = os.environ.get("GEMINI_API_KEY", "").strip()

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("System")
    try:
        if database_ready():
            st.success("MySQL connected")
        else:
            st.error("MySQL did not respond correctly")
    except mysql.connector.Error:
        st.error("Could not connect to MySQL")

    ocr = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, check=False)
    if ocr.returncode == 0 and "eng" in ocr.stdout.splitlines():
        st.success("Tesseract OCR ready")
    else:
        st.error("Tesseract or its English data is unavailable")

    file_count = sum(path.is_file() for path in PORTFOLIO.rglob("*")) if PORTFOLIO.exists() else 0
    st.write(f"Files in portfolio folder: {file_count}")

    if not api_key:
        st.warning("Add GEMINI_API_KEY to .env to enable the chat.")
    elif st.button("Test Gemini answer"):
        try:
            st.session_state["models"] = pick_model(api_key)
            caller = gemini_caller(api_key, st.session_state["models"])
            reply = caller([{"role": "user", "parts": [{"text": "Reply with the single word OK."}]}])
            text = "".join(p.get("text", "") for p in reply["candidates"][0]["content"]["parts"])
            st.success(f"{caller.state['model']} answered: {text.strip()[:40]}")
            st.session_state["requests"] = st.session_state.get("requests", 0) + caller.state["requests"]
        except (GeminiError, KeyError, IndexError) as error:
            st.error(f"Gemini test failed: {error}")
        except Exception as error:  # never show a raw traceback to the user
            st.error(f"Gemini test failed unexpectedly: {type(error).__name__}")

    st.caption(f"Gemini requests this session: {st.session_state.get('requests', 0)} "
               "(free tier: about 20 per model per day)")

    st.header("Portfolio files")
    if st.button("Refresh portfolio files", type="primary"):
        try:
            with st.spinner("Reading new or changed files (OCR on scans can take a minute)…"), connect() as connection:
                loaded, errors = refresh(connection, PORTFOLIO)
            st.session_state["last_refresh"] = (loaded, errors)
        except mysql.connector.Error:
            st.error("Database error while refreshing. Check the database and retry.")
    if "last_refresh" in st.session_state:
        loaded, errors = st.session_state["last_refresh"]
        st.success(f"New or changed files loaded: {len(loaded)}")
        if 0 < len(loaded) <= 10:
            for name in loaded:
                st.caption(f"+ {name}")
        for source, _ in errors:
            st.warning(f"Could not process {source}. Any previous version was kept.")

chat_tab, portfolio_tab, data_tab = st.tabs(["Chat", "Portfolio", "Data explorer"])

# ---------------------------------------------------------------- chat
with chat_tab:
    st.caption("Answers come only from the client's files. Numbers come from the database or the cited page.")
    history = st.session_state.setdefault("history", [])

    def show_text(text):
        # Streamlit reads text between two $ signs as a math formula; show dollar amounts as text.
        st.markdown(text.replace("$", "\\$"))

    def show_evidence(result):
        if result.get("direction_warning"):
            st.warning("Check the conclusion: " + result["direction_warning"])
        flagged = result.get("unsupported_numbers") or []
        if flagged:
            st.warning("Check these numbers. They were not found in the retrieved data: " + ", ".join(flagged))
        with st.expander(f"Evidence ({len(result['calls'])} tool calls, model {result.get('model', '?')})"):
            for call in result["calls"]:
                st.markdown(f"**{call['tool']}** `{call['args']}`")
                data = call["result"]
                if call["tool"] == "get_holdings" and data.get("holdings"):
                    st.dataframe(data["holdings"], hide_index=True)
                    st.caption(data.get("warning") or data.get("rule", ""))
                elif call["tool"] == "get_portfolio_value" and data.get("accounts"):
                    for account in data["accounts"]:
                        st.markdown(f"{account['account_name']}: {account['source']}, dated {account['as_of']}")
                        st.dataframe(account["positions"], hide_index=True)
                    st.caption(data.get("rule", ""))
                elif call["tool"] == "search_documents" and data.get("passages"):
                    for passage in data["passages"]:
                        label = f"{passage['file']} · page {passage['page']}"
                        if passage["scanned_page_read_by_ocr"]:
                            label += " · OCR"
                        st.markdown(f"*{label}*")
                        st.text(passage["text"][:1500])
                else:
                    st.json(data)

    for turn in history:
        with st.chat_message(turn["role"]):
            show_text(turn["text"])
            if turn.get("result"):
                show_evidence(turn["result"])

    if not history:
        st.write("Try:")
        for example in EXAMPLES:
            st.caption(f"• {example}")

    question = st.chat_input("Ask about your holdings or the companies…", disabled=not api_key)
    if question:
        with st.chat_message("user"):
            show_text(question)
        with st.chat_message("assistant"):
            try:
                if "models" not in st.session_state:
                    st.session_state["models"] = pick_model(api_key)
                past = [("user" if t["role"] == "user" else "model", t["text"]) for t in history[-6:]]
                with st.spinner("Checking the portfolio folder for new files…"), connect() as connection:
                    new_files, file_errors = refresh(connection, PORTFOLIO)
                if new_files:
                    st.info("New files loaded before answering: " + ", ".join(new_files))
                for source, _ in file_errors:
                    st.warning(f"Could not process {source}. Any previous version was kept.")
                caller = gemini_caller(api_key, st.session_state["models"])
                try:
                    with st.spinner("Looking through your files…"), connect() as connection:
                        result = answer(connection, question, caller, past)
                finally:
                    st.session_state["requests"] = st.session_state.get("requests", 0) + caller.state["requests"]
                result["model"] = caller.state["model"]
                show_text(result["text"])
                show_evidence(result)
                history.append({"role": "user", "text": question})
                history.append({"role": "assistant", "text": result["text"], "result": result})
            except GeminiError as error:
                st.error(str(error))
            except mysql.connector.Error:
                st.error("Database error. Click Refresh portfolio files, then try again.")
            except Exception as error:  # never show a raw traceback to the user
                st.error(f"Something went wrong ({type(error).__name__}). Please try again.")

# ---------------------------------------------------------------- portfolio
with portfolio_tab:
    try:
        with connect() as connection:
            allocation = portfolio_allocation(connection)
    except mysql.connector.Error:
        allocation = {"note": "No data yet. Click Refresh portfolio files."}
    if "rows" not in allocation:
        st.info(allocation.get("note", "No custodian statements loaded yet. Click Refresh portfolio files."))
    else:
        accounts = allocation["accounts"]
        columns = st.columns(1 + len(accounts))
        columns[0].metric("Total portfolio (USD)", f"${allocation['total_usd']:,.0f}")
        short = {"4471-8820": "Northgate · Holdings LLC", "CH-5521.03": "Banque Léman · Family Trust"}
        for column, account in zip(columns[1:], accounts):
            label = short.get(account["account"], account["account_name"])
            if account["reported_currency"] == "CHF":
                column.metric(label, f"${account['total_value_usd_converted']:,.0f}",
                              help=f"Reported CHF {account['reported_total_value']:,.2f}; converted at the "
                                   f"statement's USD/CHF rate {account['usd_chf_rate_on_statement']}")
            else:
                column.metric(label, f"${account['reported_total_value']:,.0f}")
        dates = ", ".join(sorted({a["as_of"] for a in accounts}))
        st.caption(f"Custodian statements dated {dates}. Values as reported by the banks, including cash; "
                   "the Swiss account is converted to USD at the rate printed on its statement.")
        if allocation.get("warning"):
            st.warning(allocation["warning"])

        frame = pd.DataFrame(allocation["rows"])
        frame["rank"] = range(len(frame))
        frame["pct"] = frame["share_of_total"].map(lambda share: f"{share:.1%}")
        frame["color"] = [SLICE_COLORS.get(h, "#808080") for h in frame["holding"]]
        size = 380
        base = alt.Chart(frame).encode(theta=alt.Theta("value_usd:Q", stack=True), order=alt.Order("rank:Q"))
        slices = base.mark_arc(innerRadius=82, outerRadius=140, stroke="#ffffff", strokeWidth=2).encode(
            color=alt.Color("holding:N", scale=alt.Scale(domain=list(frame["holding"]), range=list(frame["color"])),
                            legend=None),
            tooltip=[
                alt.Tooltip("holding:N", title="Holding"),
                alt.Tooltip("value_usd:Q", title="Value (USD)", format="$,.0f"),
                alt.Tooltip("share_of_total:Q", title="Share", format=".1%"),
                alt.Tooltip("accounts:N", title="Accounts"),
            ],
        )
        percentages = base.mark_text(radius=165, fontSize=13, color="#31333f").encode(text="pct:N")
        chart = (slices + percentages).properties(width=size, height=size).configure_view(strokeWidth=0)

        st.subheader("Where the money is")
        left, right = st.columns([3, 2], vertical_alignment="center")
        with left:
            # theme=None: Streamlit's chart theme changes padding and would crop the pie.
            st.altair_chart(chart, use_container_width=False, theme=None)
        with right:
            for row in frame.itertuples():
                st.markdown(
                    f'<span style="color:{row.color};font-size:1.3em">●</span>&nbsp; '
                    f"**{row.holding}** &nbsp;{row.share_of_total:.1%} &nbsp;·&nbsp; "
                    f"\\${row.value_usd / 1e6:,.2f}M",
                    unsafe_allow_html=True,
                )
        st.dataframe(
            frame[["holding", "value_usd", "share_of_total", "shares", "accounts"]],
            hide_index=True, use_container_width=True,
            column_config={
                "holding": "Holding",
                "value_usd": st.column_config.NumberColumn("Value (USD)", format="$%,.0f"),
                "share_of_total": st.column_config.NumberColumn("Share", format="percent"),
                "shares": st.column_config.NumberColumn("Shares", format="%,d"),
                "accounts": "Accounts",
            },
        )

# ---------------------------------------------------------------- data explorer
with data_tab:
    try:
        with connect() as connection, connection.cursor(dictionary=True) as cursor:
            cursor.execute("SHOW TABLES LIKE 'positions'")
            if cursor.fetchone() is None:
                st.info("No data yet. Click Refresh portfolio files.")
            else:
                st.header("Holdings by account")
                cursor.execute("SELECT DISTINCT as_of FROM positions ORDER BY as_of DESC")
                dates = [row["as_of"] for row in cursor.fetchall()]
                if dates:
                    date = st.selectbox("Holdings snapshot date", dates)
                    cursor.execute("SELECT DISTINCT ticker FROM positions WHERE as_of = %s ORDER BY ticker", (date,))
                    ticker = st.selectbox("Stock ticker", [row["ticker"] for row in cursor.fetchall()])
                    cursor.execute(
                        """SELECT account, kind, quantity, source, location
                           FROM positions WHERE as_of = %s AND ticker = %s
                           ORDER BY account, kind, source""",
                        (date, ticker),
                    )
                    st.dataframe(cursor.fetchall(), hide_index=True)

                cursor.execute("SHOW TABLES LIKE 'account_totals'")
                if cursor.fetchone():
                    st.header("Values as reported on custodian statements")
                    cursor.execute("SELECT account, as_of, currency, securities, cash, total, fx_usd_chf, source "
                                   "FROM account_totals ORDER BY account, as_of")
                    st.dataframe(cursor.fetchall(), hide_index=True)
                    cursor.execute("SELECT account, as_of, ticker, quantity, price_usd, currency, market_value, "
                                   "cost_basis, unrealized FROM valuations ORDER BY account, as_of, ticker")
                    st.dataframe(cursor.fetchall(), hide_index=True)

                st.header("Search PDF pages")
                query = st.text_input("Search for an exact phrase")
                if query.strip():
                    cursor.execute(
                        "SELECT source, page, body, ocr FROM pages WHERE LOCATE(%s, body) > 0 LIMIT 15",
                        (query.strip(),),
                    )
                    matches = cursor.fetchall()
                    if not matches:
                        st.info("No indexed pages matched this phrase.")
                    for match in matches:
                        label = f'{match["source"]} · page {match["page"]}'
                        if match["ocr"]:
                            label += " · OCR"
                        with st.expander(label):
                            st.text(match["body"])
    except mysql.connector.Error:
        st.error("Could not read indexed portfolio data.")

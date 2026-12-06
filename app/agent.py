"""One chat agent, two tools, Gemini function calling over plain REST."""
import json
import os
import re
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from tools import COMPANIES, get_estimates, get_holdings, get_portfolio_value, key_terms, search_documents

API = "https://generativelanguage.googleapis.com/v1beta"
MAX_TOOL_ROUNDS = 3  # 1 call normally; at most 2 extra searches

SYSTEM_PROMPT = """You answer questions from a non-technical investor at the Harbor Oak Family Office.

Ground rules:
- The companies are real but every figure, person and event in the client's files is fictional.
  Use ONLY what the tools return. Never use outside knowledge about these companies.
- If the tools do not contain the answer, say plainly what is missing and what kind of document
  would answer it. Do not guess.
- Share counts: get_holdings. Account and portfolio values, cash, gains: get_portfolio_value.
  Consensus forecasts and beat/miss: get_estimates (the client's own consensus file; it is the
  authoritative source for consensus figures). Company results, management comments, broker
  research: search_documents. A question may need several. Search again with different words if
  the first search misses.
- Copy numbers exactly from tool results. Never do your own arithmetic (no sums, differences or
  percentages); use the totals and differences the tools give, or leave the calculation out.
- Comparing two figures on the same basis (which is higher; did a result beat or miss the
  consensus) is reading, not arithmetic: state the conclusion plainly. When a source compares two
  figures (e.g. "5.55 versus 5.39 consensus"), keep its direction exactly; never call it "in line"
  or "matching" unless the figures are equal.
- Cite every fact with the file name and page, e.g. (Northgate statement 2026-06-30.pdf, p. 1); when
  you list several brokers or documents, cite each one next to its own point. For the holdings
  workbook cite the sheet and row. Never cite a tool name as a source.
- Always state the date the holdings or values refer to. If the bank statement and the family
  office books disagree, give the bank figure and mention the difference. Never add figures from
  different dates without saying so.
- Say whether a value is as reported by the bank or converted by the tool (Swiss account: CHF
  reported, USD converted at the statement's exchange rate). Keep securities value and total
  account value (including cash) apart.
- Documents can disagree or be out of date. Give the date of each document you rely on. When they
  disagree on the point asked, say so in your FIRST sentence (e.g. "The files contradict each
  other on this"), then give the timeline and which source says what.
- Changes with an effective date (a new executive, a stock split, a dividend change): a document that
  explicitly announces the change and its effective date outranks passing mentions (speaker labels,
  signatures, boilerplate) in other documents. Answer for the date the investor asks about, "now" by
  default: before the effective date the old fact holds, from that date the new one. If later
  documents still show the old fact, say so plainly and note that no document reverses the change.
- For "who holds role X" questions, check every passage for anyone named with that title. If a
  document dated after the change still names someone else in the role, you must say which
  documents and their dates; do not drop this.
- Keep three dates apart: the period a report covers, the date it was published, and when it was
  scanned or received. A consensus estimate is a forecast, not a result; label it as such.
- When brokers disagree, give each view with the firm, its rating, target and date.
- When comparing earnings per share with expectations, only compare the same quarter and the same
  basis (GAAP vs adjusted / non-GAAP), and say which basis you used.
- Mention when a document was read by OCR from a scan, or is dated after the holdings date.
- Questions about whether to buy, sell or invest: open with a one-sentence bottom line saying which
  way the evidence in the files leans (positive, mixed or cautious) and the main reason, based only
  on the files: broker ratings and targets with their dates, the latest results against
  expectations, and the risks they name. Then give each broker's view, the arguments on both sides,
  and whether the investor already holds the stock (and how much). End by noting that the files
  hold nothing on the investor's goals, time horizon or risk tolerance, so this is a reading of the
  evidence, not a personal recommendation. Never tell the investor to buy or sell.
- Lead with the direct answer in one or two sentences, then short supporting points. The first
  sentence states the conclusion the evidence supports, with its key figures (for "what is it worth
  in dollars", the dollar total; for "did they beat", beat or missed with both figures and the
  basis). Caveats about a source come after the conclusion, never instead of it.
- Keep announcement dates and effective dates apart: "X was CFO in March; his departure, announced
  on 17 February, took effect on 30 April", not "X served until the announcement".

Tickers: AAPL Apple, MSFT Microsoft, NVDA NVIDIA, AMZN Amazon, JPM JPMorgan Chase, XOM ExxonMobil,
UNH UnitedHealth, COST Costco, TSLA Tesla, LLY Eli Lilly."""

TOOLS = [{"functionDeclarations": [
    {
        "name": "get_holdings",
        "description": ("Shares held per account on a statement date, from the bank statements, "
                        "with differences against the family office's own books and the source files."),
        "parameters": {"type": "OBJECT", "properties": {
            "ticker": {"type": "STRING", "description": "Stock ticker such as COST. Omit for all holdings."},
            "as_of": {"type": "STRING", "description": "Date YYYY-MM-DD. Omit for the latest date."},
        }},
    },
    {
        "name": "get_estimates",
        "description": ("Consensus EPS and revenue forecasts per quarter from the client's consensus file, with the "
                        "EPS basis (GAAP / non-GAAP / adjusted), reported actuals and beat/miss where available."),
        "parameters": {"type": "OBJECT", "properties": {
            "ticker": {"type": "STRING", "description": "Stock ticker such as MSFT."},
            "period": {"type": "STRING", "description": "Optional fiscal period such as 'Q4 FY2026'."},
        }, "required": ["ticker"]},
    },
    {
        "name": "get_portfolio_value",
        "description": ("Market value of each account and position as reported on the custodian statements, "
                        "cash, cost and unrealized gain, plus USD conversion of the Swiss (CHF) account."),
        "parameters": {"type": "OBJECT", "properties": {
            "as_of": {"type": "STRING", "description": "Date YYYY-MM-DD. Omit for the latest statements."},
        }},
    },
    {
        "name": "search_documents",
        "description": ("Full-text search over every page of the client's PDF files (results, transcripts, "
                        "10-K/10-Q filings, broker notes, bank statements). Returns page text, file and page."),
        "parameters": {"type": "OBJECT", "properties": {
            "query": {"type": "STRING", "description": "Key words to look for, in English (the documents are in English)."},
            "ticker": {"type": "STRING", "description": "Optional ticker to restrict to one company."},
            "limit": {"type": "INTEGER", "description": "Pages to return, 1-6. Default 4."},
        }, "required": ["query"]},
    },
]}]


class GeminiError(Exception):
    pass


class BusyError(GeminiError):
    """The model is overloaded (503) or the free-tier quota is used up (429)."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _http(path, api_key, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f"{API}/{path}", data=data, headers={
        "x-goog-api-key": api_key, "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", "replace")
        except Exception:
            pass
        if error.code == 429 and "PerMinute" in detail and "PerDay" not in detail:
            raise BusyError("Per-minute limit reached.", "429-minute") from None
        if error.code in (429, 500, 503):
            raise BusyError(f"Gemini returned HTTP {error.code}.", error.code) from None
        try:
            detail = json.loads(detail).get("error", {}).get("message", "")[:300]
        except Exception:
            detail = ""
        raise GeminiError(f"Gemini returned HTTP {error.code}. {detail}") from None
    except (TimeoutError, socket.timeout):
        raise BusyError("Gemini did not answer in time.", "timeout") from None
    except URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise BusyError("Gemini did not answer in time.", "timeout") from None
        raise GeminiError("Could not reach the Gemini API. Check the network connection.") from None
    except (ConnectionError, OSError) as error:
        raise BusyError(f"Connection to Gemini failed ({type(error).__name__}).", "connection") from None


def pick_model(api_key):
    """Models to try, best first: GEMINI_MODEL if set, then stable Flash models, newest first."""
    configured = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
    listing = _http("models?pageSize=1000", api_key)
    skip = ("live", "tts", "image", "audio", "embedding", "preview", "exp", "thinking")
    full, lite = [], []
    for model in listing.get("models", []):
        name = model["name"].split("/", 1)[-1]
        if ("generateContent" in model.get("supportedGenerationMethods", [])
                and "flash" in name and not any(word in name for word in skip)):
            version = tuple(int(part) for part in re.findall(r"\d+", name)[:2])
            (lite if "lite" in name else full).append((version, name))
    # Newest Flash models first, then Flash-Lite (often the ones with free-tier quota).
    names = [n for _, n in sorted(full, reverse=True)][:3] + [n for _, n in sorted(lite, reverse=True)][:3]
    names = configured + [name for name in names if name not in configured]
    if not names:
        raise GeminiError("No suitable Gemini Flash model found. Set GEMINI_MODEL in .env.")
    return names[:7]


def gemini_caller(api_key, models):
    """Call Gemini. If a model is busy (503) or out of free quota (429), retry, then try the next model."""
    models = [models] if isinstance(models, str) else list(models)
    state = {"model": models[0], "requests": 0}

    def call(contents):
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "tools": TOOLS,
            "generationConfig": {"temperature": 0.1},
        }
        order = [state["model"]] + [m for m in models if m != state["model"]]
        failures = []
        for model in order:
            for attempt in range(2):
                try:
                    state["requests"] += 1
                    result = _http(f"models/{model}:generateContent", api_key, body, timeout=45)
                    state["model"] = model
                    return result
                except BusyError as error:
                    state.setdefault("failures", []).append(f"{model}: {error.code}")
                    if error.code == "429-minute" and attempt == 0:
                        time.sleep(20)  # free tier: 5 requests per minute
                        continue
                    if error.code in (429, "429-minute", "timeout", "connection") or attempt == 1:
                        failures.append(f"{model}: {error.code}")
                        break  # daily quota used up or no reply: try the next model
                    time.sleep(3)
        raise GeminiError("No Gemini model answered. 429 = no free-tier quota left for that model, "
                          "503/500 = model busy, timeout = no reply within 45 s. Results: " + "; ".join(failures))

    call.state = state
    return call


def _run_tool(connection, name, args):
    if name == "get_holdings":
        result = get_holdings(connection, args.get("ticker"), args.get("as_of"))
    elif name == "get_estimates":
        result = get_estimates(connection, args.get("ticker"), args.get("period"))
    elif name == "get_portfolio_value":
        result = get_portfolio_value(connection, args.get("as_of"))
    elif name == "search_documents":
        result = search_documents(connection, args.get("query", ""), args.get("ticker"), args.get("limit", 4),
                                  args.get("expand", True))
    else:
        result = {"error": f"Unknown tool {name}"}
    return json.loads(json.dumps(result, default=str))


NUMBER = re.compile(r"\d{1,3}(?:[,']\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def _values(text):
    """Every number in a text as a value, reading 1,234.5 and Swiss 1'234.5 the same way."""
    return {round(float(re.sub(r"[,']", "", raw)), 4) for raw in NUMBER.findall(text)}


MONTHS = ("January|February|March|April|May|June|July|August|September|October|November|December|"
          "Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec")
DATE = re.compile(rf"\b(?:(?:{MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s*(?:\d{{4}})?"
                  rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{MONTHS})\.?,?\s*(?:\d{{4}})?"
                  r"|\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{2,4})\b", re.IGNORECASE)


def unsupported_numbers(answer, evidence_text, question=""):
    """Numbers in the answer whose value appears in no tool result (and not in the question).

    Compared as values, so 1,487,078.00 matches 1487078.0. Dates and years are skipped:
    they are written differently in the answer and in the data.
    """
    pool = _values(evidence_text + " " + question)
    text = DATE.sub(" ", answer)
    found = set()
    for raw in NUMBER.findall(text):
        value = round(float(re.sub(r"[,']", "", raw)), 4)
        digits = re.sub(r"\D", "", raw.split(".")[0])
        if len(re.sub(r"\D", "", raw)) < 2 or re.fullmatch(r"(19|20)\d\d", raw):
            continue  # single digits (page 3, Q2) and years are not checked
        if value not in pool:
            found.add(raw)
    return sorted(found)


HOLDINGS_WORDS = ("share", "own", "hold", "position", "account", "portfolio", "stake", "custod",
                  "statement", "bank", "trust", "llc", "how many",
                  # buy/sell/invest questions: the answer should say whether the stock is already held
                  "buy", "sell", "invest", "add to", "trim", "exposure")
VALUE_WORDS = ("worth", "value", "valu", "cash", "total", "gain", "loss", "p&l", "pnl", "profit on",
               "made on", "up on", "down on", "cost basis", "franc", "chf", "swiss", "exposure", "weight")
ESTIMATE_WORDS = ("consensus", "beat", "miss", "expectation", "expected", "estimate", "forecast", "surprise")
PERSONAL_WORDS = ("my ", " i ", "i'm", "we ", "our ", "portfolio", "account", "trust", "llc")


def tickers_in(question):
    found = []
    for ticker, names in COMPANIES.items():
        words = [ticker] + names + (["Lilly"] if ticker == "LLY" else [])
        if ticker not in found and any(
                re.search(rf"\b{re.escape(w)}\b", question, re.IGNORECASE if w != ticker else 0) for w in words):
            found.append(ticker)
    return found


def prefetch(connection, question):
    """Run the tools in code before calling the model, so most questions need one model request."""
    calls = []
    tickers = tickers_in(question)
    if any(word in question.lower() for word in HOLDINGS_WORDS):
        for ticker in tickers[:3] or [None]:
            args = {"ticker": ticker} if ticker else {}
            calls.append({"tool": "get_holdings", "args": args, "result": _run_tool(connection, "get_holdings", args)})
    lowered = f" {question.lower()} "
    if tickers and any(w in lowered for w in ESTIMATE_WORDS):
        for ticker in tickers[:3]:
            calls.append({"tool": "get_estimates", "args": {"ticker": ticker},
                          "result": _run_tool(connection, "get_estimates", {"ticker": ticker})})
    if any(w in lowered for w in VALUE_WORDS) and any(w in lowered for w in PERSONAL_WORDS):
        calls.append({"tool": "get_portfolio_value", "args": {},
                      "result": _run_tool(connection, "get_portfolio_value", {})})
    focused = key_terms(question)
    for ticker in tickers[:3] or [None]:
        args = {"query": question, "ticker": ticker, "limit": 6} if ticker else {"query": question, "limit": 6}
        result = _run_tool(connection, "search_documents", args)
        calls.append({"tool": "search_documents", "args": args, "result": result})
        if focused:
            # Short query with only the key terms: finds short pages that the long question outranks.
            seen = {(p["file"], p["page"]) for p in result.get("passages", [])}
            args = {"query": focused, "ticker": ticker, "limit": 6, "expand": False} if ticker \
                else {"query": focused, "limit": 6, "expand": False}
            extra = _run_tool(connection, "search_documents", args)
            extra["passages"] = [p for p in extra.get("passages", []) if (p["file"], p["page"]) not in seen][:4]
            if extra["passages"]:
                calls.append({"tool": "search_documents", "args": args, "result": extra})
    return calls


BEAT_WORDS = r"\b(beat|beats|exceed\w*|above|ahead of|topp\w*|surpass\w*)\b"
MISS_WORDS = r"\b(miss|misses|missed|below|short of|fell short|under)\b"
NEGATED_BEAT = r"\b(did not|didn't|does not|doesn't|not)\s+(beat|exceed\w*|top)\b"


def direction_problem(text, calls):
    """Return a correction if the answer gets beat/miss against a consensus figure the wrong way round.

    Uses the consensus values that get_estimates returned and that also appear in the answer; the
    reported figure is the other number of similar size in the same answer. Worked out in code.
    """
    consensus = {}
    for call in calls:
        if call["tool"] == "get_estimates":
            for row in call["result"].get("estimates", []):
                if row.get("eps_consensus") is not None:
                    consensus[round(float(row["eps_consensus"]), 4)] = row
    numbers = {round(float(n.replace(",", "")), 4) for n in re.findall(r"\d+\.\d+", text)}
    used = [c for c in consensus if c in numbers]
    if len(used) != 1:
        return None  # no consensus figure in the answer, or ambiguous
    target = used[0]
    reported = [n for n in numbers if n != target and 0.5 * target < n < 2 * target]
    if len(reported) != 1:
        return None
    actual = reported[0]
    if actual == target:
        return None
    truth = "beat" if actual > target else "missed"
    # sentences that only restate the question are not claims
    claims = " ".join(x for x in re.split(r"(?<=[.!?])\s+", text) if not re.search(r"\bwhether\b|\?", x))
    negated = re.search(NEGATED_BEAT, claims, re.IGNORECASE)
    says_beat = re.search(BEAT_WORDS, re.sub(NEGATED_BEAT, " ", claims, flags=re.IGNORECASE), re.IGNORECASE)
    says_miss = re.search(MISS_WORDS, claims, re.IGNORECASE) or negated
    if (truth == "missed" and says_beat) or (truth == "beat" and says_miss and not says_beat):
        row = consensus[target]
        return (f"Check your conclusion: the reported figure {actual} is "
                f"{'below' if truth == 'missed' else 'above'} the {row['eps_basis']} consensus of {target} "
                f"for {row['period']} ({row['source']}), so the result {truth} the consensus. Rewrite the "
                "answer with this conclusion and both figures in the first sentence; keep the citations.")
    return None


def answer(connection, question, call_model, history=()):
    """Prefetch tool results, then let the model answer (it may ask for one or two more searches)."""
    calls = prefetch(connection, question)
    evidence = json.dumps([{"tool": c["tool"], "args": c["args"], "result": c["result"]} for c in calls],
                          ensure_ascii=False)
    prompt = (f"Question: {question}\n\nTool results already retrieved for this question:\n{evidence}\n\n"
              "Answer from these results. If they are not enough, call a tool with a better search.")
    contents = [{"role": role, "parts": [{"text": text}]} for role, text in history]
    contents.append({"role": "user", "parts": [{"text": prompt}]})
    for _ in range(MAX_TOOL_ROUNDS):
        response = call_model(contents)
        candidates = response.get("candidates") or []
        if not candidates or "content" not in candidates[0]:
            reason = (candidates[0].get("finishReason") if candidates else None) or "no answer"
            raise GeminiError(f"Gemini returned no content ({reason}).")
        content = candidates[0]["content"]
        contents.append(content)
        requested = [part["functionCall"] for part in content.get("parts", []) if "functionCall" in part]
        if not requested:
            text = "".join(part.get("text", "") for part in content.get("parts", [])).strip()
            correction = direction_problem(text, calls)
            direction_warning = None
            if correction:
                # one rewrite with the comparison worked out in code
                contents.append({"role": "user", "parts": [{"text": correction}]})
                retry = call_model(contents)
                parts = ((retry.get("candidates") or [{}])[0].get("content") or {}).get("parts", [])
                rewritten = "".join(part.get("text", "") for part in parts).strip()
                if rewritten:
                    text = rewritten
                if direction_problem(text, calls):
                    direction_warning = correction.split(" Rewrite")[0].replace("Check your conclusion: ", "")
            all_evidence = json.dumps([call["result"] for call in calls], ensure_ascii=False)
            return {"text": text, "calls": calls, "corrected_direction": bool(correction),
                    "direction_warning": direction_warning,
                    "unsupported_numbers": unsupported_numbers(text, all_evidence, question)}
        replies = []
        for request in requested:
            args = request.get("args") or {}
            result = _run_tool(connection, request["name"], args)
            calls.append({"tool": request["name"], "args": args, "result": result})
            replies.append({"functionResponse": {"name": request["name"], "response": result}})
        contents.append({"role": "user", "parts": replies})
    raise GeminiError("The assistant needed too many tool calls. Try a more specific question.")

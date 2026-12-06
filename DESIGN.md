# Design: Equity Research Assistant

## What I built

A chat assistant for a non-technical investor that answers only from the
client's files.

```
portfolio/ (read-only) ──► ingest.py ──► MySQL: pages (full-text), positions,
  PDFs, scans, xlsx         text / OCR         valuations, account_totals
question ──► code runs the tools ──► Gemini, one request ──► answer with file + page
                         number check: every figure must exist in the evidence
```

Python, MySQL 8.4, Streamlit, Tesseract OCR and Gemini over REST, in Docker
Compose. New or changed files load before every question (content hash);
custodian statements are recognised by content, not file name. A **Portfolio**
tab shows each holding's share of the total, computed in code from the
statements, with exact figures beside the chart.

## Tools and why the agent needs them

| Tool | Returns | Why |
|---|---|---|
| `get_holdings` | Shares per account from each account's latest bank statement, compared with the books, with sources | Share counts must be exact and traceable; the books contain errors |
| `get_portfolio_value` | Value, cash, cost and gain as reported by the custodian; Swiss account converted to USD in code | Valuation needs arithmetic and FX, which a language model gets wrong |
| `get_estimates` | Consensus EPS and revenue per quarter from the client's consensus file, with the EPS basis; beat/miss worked out in code; unreported quarters labelled as forecasts | "Did they beat?" needs an authoritative consensus on the same basis |
| `search_documents` | Page text with file, page and OCR flag (MySQL full-text, company filter, finance synonyms) | Results, management comments, broker views |

The model never does arithmetic: totals, differences and conversions come from
the tools. Beat/miss is also checked in code: when an answer cites a consensus
from the client's file, the code compares it with the reported figure and, if
the model got the direction wrong, sends the correct fact back for one rewrite
(or shows a warning). It happened: Lite wrote "beat" for 3.18 against 3.25. "Should I buy X?" gets a bottom line, not a dodge: which way the
evidence leans and why, whether the investor already holds it, then each
broker's view with its source. It stops short of "buy" or "sell": the files hold
no mandate, goals or risk tolerance, so a personal recommendation would be a guess.

The code runs the relevant tools before calling the model, so most questions
take **one** model request instead of 2–4 (the free tier allows ~20 a day).

## What I learned about the data, and the decisions it drove

- **The bank statements win over the family office books.** JPM: 7,520 shares
  in the books, 7,250 at Northgate; the office's own blotter pays JPM dividends
  on 7,250. Costco: 900 shares at Banque Léman (bought 11.03.2026) are missing
  from the books and the trust's blotter, so the answer is 2,300 shares in two
  accounts, with the gap and both sources stated.
- **Values come from the statements, not `Prices.xlsx`** (AAPL 209.07 vs
  210.74 on 30 June). The Swiss account is converted at the statement's rate
  (0.7801 CHF per USD).
- **Each account uses its own latest statement;** different dates trigger a
  warning instead of a silent sum.
- **29 of 307 pages need OCR,** which misreads some figures ("$4.33" became
  "$4: 33"); answers flag OCR pages. **Real companies, fictional facts**
  (Amazon's CEO is "Robert Hale"): outside knowledge is forbidden and tested.
- **Documents conflict.** Microsoft announced on 17.02.2026 that Grace Lindqvist
  becomes CFO on 1 May, yet the July call and the August 10-K still name Thomas
  Keller. A dated announcement outranks passing mentions, the answer follows the
  date asked about, and the conflict is stated in the first sentence.
- **Same quarter, same basis.** UnitedHealth Q2 2026: adjusted EPS 5.55 beat the
  adjusted consensus of 5.39; GAAP EPS was 4.33. The broker note's "on a GAAP
  basis the miss is wider" invites a wrong comparison across bases.
- **A consensus needs an authoritative source.** Microsoft's Q4 consensus (3.25)
  appeared only in a third-party transcript that warns of transcription errors,
  and the model would not commit to "missed". The client's consensus file gives
  3.25 on a GAAP basis, so it is now loaded (EPS stored as text such as "$5.39"
  is converted; NVIDIA's pre-split quarters are flagged).
- **Not loaded:** prices and dividends, where NVIDIA's split matters (pre-split
  dividends booked at 0.01 instead of 0.10); FX stored as text.

## How I know it works

- **12 questions with known answers** run through the real model
  (`app/eval.py`): holdings, the Swiss account, a scan, a company under
  consideration, a question the files cannot answer, a fact only in a newly
  added scan, conflicting documents, results against consensus, and "should I
  invest". Checks test the conclusion, not just the figures: direction of a beat
  or miss, a conflict stated up front, each broker cited with its own file.
  The output records which model answered: in the final run every answer came
  from gemini-3.5-flash-lite (the first-choice model was unavailable), so the
  gains came from the prompt and tools, not a stronger model.
- **The number check caught a real error** (a JPM gap of 275 instead of 270);
  the holdings tool now returns the difference itself.
- **Live before/after:** Optum's Q2 2026 revenue was "not in the files" until
  the UnitedHealth scan was copied in; the next question loaded it and answered
  $42.0 billion from page 1.
- **Clean install** from the ZIP by following the README alone, on Windows.

Known gap: the number check proves a figure is in the evidence, not that the
claim about it is right. In one run the model called UnitedHealth's adjusted EPS
of 5.55 "matching consensus" when the note says "versus 5.39 consensus"; every
number was in the evidence. The prompt now requires keeping a comparison's
direction, the checks fail such answers, and the Evidence panel shows the page.

## What it costs to run

$0: Gemini free tier, local OCR, MySQL full-text search. About 4,000–5,000
input tokens and normally one request per question; a busy model falls back to
the next.

## What I would do next

1. Load the price and FX sheets for performance questions, with split-adjusted
   prices.
2. Load the blotters and dividends and reconcile them against the statements.
3. A "what if I had bought" back-test for names under consideration (TSLA,
   LLY), with dividends.
4. Document metadata (type, period, publication date) to rank by recency, and
   embeddings alongside full-text search.
5. Remove deleted files from the index; support more statement layouts; read
   the list of companies and accounts from the files instead of a list in the
   code (a document on a new company is loaded and searchable, but not filtered
   by company).

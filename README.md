# Equity Research Assistant

A chat assistant for a family office investor. It answers questions about the
companies in the portfolio, companies under consideration, and the holdings and
values in two custodian accounts, using only the client's files. Streamlit UI,
Python backend, MySQL, Tesseract OCR and Gemini (free tier), started with
Docker Compose.

## Before you start

- **Docker Desktop** (free): https://www.docker.com/products/docker-desktop.
  On Windows keep "Use WSL 2" selected during installation.
- **A Gemini API key** (free, no billing needed): sign in at
  https://aistudio.google.com, then **Get API key** → **Create API key**.
- The assignment's `portfolio` files.

## Run on Windows

1. Extract the ZIP, open the `equity-research-starter` folder in File Explorer,
   type `powershell` in the address bar and press Enter.
2. Create the environment file and open it:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   Paste your Google AI Studio key after `GEMINI_API_KEY=`. Optionally set
   `GEMINI_MODEL` to one or more model names separated by commas; they are
   tried first. If empty, the app tries the newest Flash models, then
   Flash-Lite. Save and close. Never commit or zip `.env`.
3. Copy the assignment files (PDFs and spreadsheets) into `portfolio/`.
4. Start Docker Desktop, then in the same PowerShell window:

   ```powershell
   docker compose up --build
   ```

5. Open http://localhost:8501 and click **Refresh portfolio files** in the
   sidebar. The first load reads every PDF and runs OCR on scanned pages
   (about a minute).

On macOS or Linux use `cp .env.example .env` in step 2. Stop with Ctrl+C.
MySQL data persists in a Docker volume; `docker compose down -v` resets it.
The `portfolio/` folder is mounted read-only: the app never changes or deletes
the client's files.

## Using it

Ask in plain English, for example:

- How many Costco shares do I own, and in which accounts?
- What is my Swiss trust account worth in US dollars?
- What do the brokers say about Eli Lilly?
- Who is Microsoft's CFO now?

Each answer cites file and page. **Evidence** under the answer shows the
database rows and pages that were used. A yellow warning lists any number in
the answer that does not appear in that evidence.

The **Portfolio** tab shows the total value per account and each holding's
share of the whole, from the custodian statements. The **Data explorer** tab
shows holdings per source, the values reported on each statement, and an
exact-phrase page search.

## Adding documents while it runs

Copy a new file into `portfolio/`. Before every question the app checks the
folder and loads new or changed files (detected by content hash); they are
listed above the answer. **Refresh portfolio files** does the same on demand.
A new custodian statement from Northgate or Banque Léman is recognised by its
content, so its holdings and values load too, whatever its file name.

## Checks with known answers

With the app running, in a second PowerShell window:

```powershell
docker compose exec app python app/eval.py          # all 12 checks
docker compose exec app python app/eval.py 1 7      # only checks 1 and 7
```

Each check asks one question through the real model and verifies the
conclusion in the answer (for example that the first sentence gives it, and in
the right direction), the sources the tools returned, and the number check. The
output shows which model answered each question. Questions use about one Gemini
request each; the free tier allows about 20 per model per day.

## Scope

Loaded: every PDF page (text or OCR), the Positions sheet, the consensus
estimates sheet, and holdings, values, cash and exchange rate from the
custodian statements. Not loaded: the price and FX spreadsheets and the trade
blotters (see DESIGN.md).

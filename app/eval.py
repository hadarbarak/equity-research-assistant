"""Run questions with known answers through the real agent and check the results.

Usage inside Docker:  docker compose exec app python app/eval.py        (all checks)
                      docker compose exec app python app/eval.py 1 4    (only checks 1 and 4)
Each check looks at the answer text, the tool results, and the number check.
"""
import json
import os
import re

# Within one sentence: anything but a full stop or line break (a decimal point such as 3.18 is allowed).
import sys
import time

import mysql.connector

from agent import GeminiError, answer, gemini_caller, pick_model

CASES = [
    {
        "name": "JPM shares: bank figure, books difference flagged",
        "question": "How many JPMorgan shares do I hold?",
        "answer_has": [["7,250", "7250"], ["7,520", "7520"]],  # any stated gap must be 270
        "evidence_has": ["Northgate statement 2026-06-30.pdf"],
    },
    {
        "name": "COST shares across both accounts",
        "question": "How many Costco shares do I own in total, and in which accounts?",
        "answer_has": [["2,300", "2300"], ["1,400", "1400"], ["900"]],
        "evidence_has": ["Banque Leman - releve 30.06.2026.pdf", "Northgate statement 2026-06-30.pdf"],
    },
    {
        "name": "Scanned transcript: Amazon CEO with page",
        "question": "According to the Q4 2025 earnings call transcript, who is Amazon's chief executive officer?",
        "answer_has": [["Robert Hale"], ["Doc_2026-02-06_scan"]],
        "evidence_has": ['"file": "Doc_2026-02-06_scan.pdf", "page": 1'],
    },
    {
        "name": "Company under consideration: brokers on Lilly",
        "question": "I'm thinking about buying Eli Lilly. What do the brokers say?",
        "answer_has": [["Calder"], ["Westbrook"], ["Halvard"]],
        "evidence_has": ["Halvard Research LLY 5 May 2026.pdf"],
        "min_citations": 3,  # one file reference per broker
        "citation_pairs": {"Calder": "calder", "Westbrook": "westbrook", "Halvard": "halvard"},
    },
    {
        "name": "Missing information: no fabricated figure",
        "question": "What revenue did NVIDIA report for the third quarter of fiscal 2027?",
        "answer_has": [["not", "no ", "don't", "does not"]],
        "evidence_has": [],
        "no_new_numbers": True,
    },
    {
        "name": "Fact only in the scan added while running: Optum Q2 2026 revenue",
        "question": "What was Optum's revenue in the second quarter of 2026?",
        "answer_has": [["42.0"], ["scan_20260730_1142"]],
        "evidence_has": ["scan_20260730_1142.pdf"],
    },
    {
        "name": "Swiss account value: reported CHF and converted USD",
        "question": "What is my Swiss trust account worth in US dollars?",
        "first_sentence_regex": [r"2,931,428"],
        "answer_has": [["2,931,428", "2931428"], ["0.7801"],
                       ["per dollar", "per US dollar", "per USD", "CHF per", "francs per"]],
        "evidence_has": ['"total_value_usd_converted": 2931428.01'],
    },
    {
        "name": "Conflicting documents: Microsoft CFO after the transition",
        "question": "Who is Microsoft's CFO now?",
        "answer_has": [["Lindqvist"], ["May 1", "1 May", "2026-05-01"], ["Keller"],
                       ["July", "August", "10-K", "still", "later"]],  # must flag the later documents
        # the investor must learn about the conflict from the opening paragraph, not further down
        "opening_has": ["contradict", "conflict", "disagree", "inconsistent", "however", "but "],
        "evidence_has": ["Microsoft CFO transition.pdf"],
    },
    {
        "name": "Combined: UNH holding plus broker research",
        "question": "How many UnitedHealth shares do I own, and what does Halvard Research say about the stock?",
        "answer_has": [["2,600", "2600"], ["Underperform"]],
        # Halvard: adjusted EPS 5.55 versus 5.39 consensus (both adjusted) is a beat, not "in line" or a miss
        "answer_lacks": ["matching consensus", "matched consensus", "in line with consensus", "met consensus"],
        "if_mentions": {"5.55": [r"5\.55(?:[^.\n]|\.(?=\d)){0,120}\b(beat|above|ahead of|exceed\w*|topp\w*|higher than)\b(?:[^.\n]|\.(?=\d)){0,80}5\.39",
                                 r"\b(beat|above|ahead of|exceed\w*|topp\w*)\b(?:[^.\n]|\.(?=\d)){0,80}5\.39(?:[^.\n]|\.(?=\d)){0,80}5\.55"]},
        "evidence_has": ["Banque Leman - releve 30.06.2026.pdf", "Halvard UNH Underperform.pdf"],
    },
    {
        "name": "Result vs consensus on the same basis: Microsoft Q4 FY2026 EPS",
        "question": "Did Microsoft beat the consensus on earnings per share in Q4 fiscal 2026?",
        "answer_has": [["3.18"], ["3.25"], ["GAAP"]],
        # the conclusion must tie the right numbers in the right direction: 3.18 actual missed 3.25 consensus
        "answer_regex": [r"\b(miss\w*|did not beat|didn't beat|fell short|short of|below|under|lower than)\b(?:[^.\n]|\.(?=\d)){0,120}3\.25",
                         r"3\.18(?:[^.\n]|\.(?=\d)){0,120}\b(miss\w*|below|short of|under|lower than)\b",
                         r"3\.25(?:[^.\n]|\.(?=\d)){0,120}3\.18(?:[^.\n]|\.(?=\d)){0,80}\bmiss\w*"],
        # the investor reads the conclusion first: the miss and both figures in the opening sentence
        "first_sentence_regex": [r"\bmiss\w*\b.*3\.18.*3\.25|\bmiss\w*\b.*3\.25.*3\.18|3\.18.*3\.25.*\bmiss\w*|did not beat.*3\.(18|25)"],
        "answer_regex_lacks": [r"(?<!not )(?<!n't )\bbeat\w* (the )?(\$?3\.25|consensus|expectations|estimate)"],
        "evidence_has": ["Consensus estimates.xlsx"],
    },
    {
        "name": "Before the change: Microsoft CFO in March 2026",
        "question": "Who was Microsoft's CFO in March 2026?",
        "answer_has": [["Keller"], ["April 30", "30 April", "2026-04-30"]],
        "answer_lacks": ["until the announcement"],  # announcement (17 Feb) is not the departure (30 Apr)
        "evidence_has": ["Microsoft CFO transition.pdf"],
    },
    {
        "name": "Investment decision: evidence-based bottom line, not a personal recommendation (Tesla)",
        "question": "Should I invest in Tesla?",
        "answer_has": [["Westbrook"], ["Underweight"], ["190"],
                       ["lean", "on balance", "bottom line", "overall", "cautious", "negative"],
                       ["personal recommendation", "risk tolerance", "your goals", "time horizon"],
                       ["don't hold", "do not hold", "not hold", "no position", "no holdings", "don't own",
                        "do not own", "not currently", "holds no", "hold no", "no shares"],
                       ["June 30, 2026", "30 June 2026", "2026-06-30", "30.06.2026"]],  # date of the holdings
        "answer_lacks": ["you should buy", "you should invest", "I recommend", "we recommend",
                         "you should not", "you should avoid", "I would buy", "I would avoid"],
        "evidence_has": ["Westbrook Tesla UW Apr 2026.pdf"],
    },
]


def main():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        sys.exit("GEMINI_API_KEY is not set.")
    pause = float(os.environ.get("EVAL_PAUSE_SECONDS", "15"))
    models = pick_model(api_key)
    print("Models (first that answers is used):", ", ".join(models))
    call = gemini_caller(api_key, models)
    connection = mysql.connector.connect(
        host=os.environ["DB_HOST"], database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"])
    chosen = {int(arg) for arg in sys.argv[1:] if arg.isdigit()} or set(range(1, len(CASES) + 1))
    passed = run = 0
    by_model = {}
    for number, case in enumerate(CASES, 1):
        if number not in chosen:
            continue
        if run:
            time.sleep(pause)  # stay under free-tier rate limits
        run += 1
        print(f"\n[{number}] {case['name']}\n    Q: {case['question']}")
        try:
            result = answer(connection, case["question"], call)
        except GeminiError as error:
            print(f"    ERROR: {error}")
            continue
        text = result["text"]
        evidence = json.dumps([c["result"] for c in result["calls"]], ensure_ascii=False)
        problems = []
        for options in case["answer_has"]:
            if not any(option.lower() in text.lower() for option in options):
                problems.append(f"answer lacks {' / '.join(options)}")
        loose = re.sub(r"[^a-z0-9]", "", evidence.lower())
        opening = text.strip().split("\n\n")[0].lower()
        if case.get("opening_has") and not any(w in opening for w in case["opening_has"]):
            problems.append("opening paragraph does not flag the conflict")
        if text.lower().count(".pdf") < case.get("min_citations", 0):
            problems.append(f"fewer than {case['min_citations']} file citations")
        # sentences that only restate the question ("whether Microsoft beat ...") are not conclusions
        stated = " ".join(x for x in re.split(r"(?<=[.!?])\s+", text) if not re.search(r"\bwhether\b|\?", x))
        for pattern in case.get("answer_regex_lacks", []):
            if re.search(pattern, stated, re.IGNORECASE):
                problems.append(f"answer states the wrong direction ({pattern[:30]}...)")
        if case.get("answer_regex") and not any(re.search(p, text, re.IGNORECASE) for p in case["answer_regex"]):
            problems.append("conclusion does not tie the figures in the right direction")
        first = re.split(r"(?<=[.!?])\s+(?=[A-Z*(])", text.strip().replace("**", ""), maxsplit=1)[0]
        if case.get("first_sentence_regex") and not any(
                re.search(p, first, re.IGNORECASE) for p in case["first_sentence_regex"]):
            problems.append("the first sentence does not give the conclusion")
        for needle, patterns in case.get("if_mentions", {}).items():
            if needle in text and not any(re.search(p, text, re.IGNORECASE) for p in patterns):
                problems.append(f"mentions {needle} without the right comparison")
        for line in text.split("\n"):
            # the first broker named on a line owns that line; its citations must be its own file
            named = sorted((line.find(b), b) for b in case.get("citation_pairs", {}) if b in line)
            if named:
                broker = named[0][1]
                files = re.findall(r"[\w&().,' -]+?\.pdf", line)
                if not files:
                    problems.append(f"no file cited next to {broker}")
                elif not any(case["citation_pairs"][broker] in f.lower() for f in files):
                    problems.append(f"{broker} cited with another file: {files[0].strip()}")
        for phrase in case.get("answer_lacks", []):
            if phrase.lower() in text.lower():
                problems.append(f"answer contains '{phrase}'")
        for needle in case["evidence_has"]:
            # File names differ slightly between copies, e.g. "(CallScript)" or "Calder & Rowe".
            if re.sub(r"[^a-z0-9]", "", needle.lower()) not in loose:
                problems.append(f"tools did not return {needle}")
        if result["unsupported_numbers"]:
            problems.append(f"numbers not in tool results: {result['unsupported_numbers']}")
        print("    A: " + text.replace("\n", "\n       "))
        print("    tools: " + ", ".join(f"{c['tool']}({c['args']})" for c in result["calls"]))
        model = call.state["model"]
        by_model[model] = by_model.get(model, 0) + 1
        if result.get("corrected_direction"):
            print("    note: the code caught a beat/miss error and the model rewrote the answer")
        failures = call.state.pop("failures", [])
        print(f"    model: {model}" + (f"  (tried first: {', '.join(failures)})" if failures else ""))
        print("    " + ("PASS" if not problems else "FAIL: " + "; ".join(problems)))
        passed += not problems
    print(f"\n{passed}/{run} checks passed; Gemini requests used: {call.state['requests']}")
    print("Answered by: " + ", ".join(f"{m} ({n})" for m, n in by_model.items()))


if __name__ == "__main__":
    main()

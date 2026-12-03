# Leadline evaluation

Gold set: 6 cases from real vendor quotes and manufacturer manuals (eval/gold/). Every gold quote is checked against the PDF text.

## Corrupted claims (no model needed)

Each correct claim in the gold set was corrupted the way models actually fail, then sent through the verifier.

| Corruption | Cases | Handled correctly |
|---|---:|---:|
| Wrong number, real quote | 22 | 22/22 |
| Invented quote | 25 | 25/25 |
| Real quote that says something else | 23 | 23/23 |
| Wrong category (e.g. PO vs contract start) | 2 | 2/2 |
| Correct claim (must be kept) | 25 | 25/25 |
| Correct quote, wrong page (must be kept) | 25 | 25/25 |

**72/72 corrupted claims stopped; 50/50 correct claims kept.**

## gemini-3.5-flash-lite (recorded)

6 documents. Facts compared with the hand-checked gold set.

| | Without verifier | Leadline (verified) |
|---|---:|---:|
| Correct facts | 24 | 24 |
| Wrong or unstated values in output | 2 | 0 |
| Precision (correct / output) | 92% | 100% |
| Recall (correct / gold) | 96% | 92% |
| Facts sent to a person instead | 1 | 2 |

Model citations: 35/40 exact, 0 on another page, 2 not in the document, 3 without a quote.

Cost: 37,239 input + 3,407 output tokens, 39.6s total (6.6s per document), price not set.

- enersys-opzv-hybrid-guide.rules: refresh.40C: got 1.5-1.5 months, document says 3-3 months (stopped by verifier)
- enersys-opzv-hybrid-guide.rules: missed refresh.40C=3-3 months (handed to a person)
- palo-alto-iem-switchboard.quote: assumed_review=6-6 weeks: the document doesn't state this (stopped by verifier)
- palo-alto-iem-switchboard.quote: missed drawings_after_po=6-6 weeks (handed to a person)

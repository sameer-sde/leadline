# Leadline evaluation

Gold set: 9 cases from real vendor quotes and manufacturer manuals (eval/gold/). Every gold quote is checked against the PDF text.

## Corrupted claims (no model needed)

Each correct claim in the gold set was corrupted the way models actually fail, then sent through the verifier.

| Corruption | Cases | Handled correctly |
|---|---:|---:|
| Wrong number, real quote | 28 | 28/28 |
| Invented quote | 38 | 38/38 |
| Real quote that says something else | 32 | 32/32 |
| Wrong category (e.g. PO vs contract start) | 7 | 7/7 |
| Correct claim (must be kept) | 38 | 38/38 |
| Correct quote, wrong page (must be kept) | 38 | 38/38 |

**105/105 corrupted claims stopped; 76/76 correct claims kept.**

## gemini-3.5-flash-lite (recorded)

9 documents. Facts compared with the hand-checked gold set.

| | Without verifier | Leadline (verified) |
|---|---:|---:|
| Correct facts | 35 | 35 |
| Wrong or unstated values in output | 2 | 0 |
| Precision (correct / output) | 95% | 100% |
| Recall (correct / gold) | 92% | 90% |
| Facts sent to a person instead | 3 | 4 |

Model citations: 54/63 exact, 0 on another page, 4 not in the document, 5 without a quote.

Cost: 62,939 input + 5,049 output tokens, 40.0s total (4.4s per document), price not set.

- blaine-eaton-vfi-switch.quote: missed trigger=purchase_order (handed to a person)
- blaine-eaton-vfi-switch.quote: missed lead_time_ends=ready_to_ship (handed to a person)
- enersys-opzv-hybrid-guide.rules: refresh.40C: got 1.5-1.5 months, document says 3-3 months (stopped by verifier)
- enersys-opzv-hybrid-guide.rules: missed refresh.40C=3-3 months (handed to a person)
- palo-alto-iem-switchboard.quote: assumed_review=6-6 weeks: the document doesn't state this (stopped by verifier)
- palo-alto-iem-switchboard.quote: missed drawings_after_po=6-6 weeks (handed to a person)

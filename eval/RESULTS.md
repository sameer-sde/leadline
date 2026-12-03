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

## gemini-3.5-flash-lite

8 documents. Facts compared with the hand-checked gold set.

| | Without verifier | Leadline (verified) |
|---|---:|---:|
| Correct facts | 29 | 28 |
| Wrong or unstated values in output | 3 | 1 |
| Precision (correct / output) | 91% | 97% |
| Recall (correct / gold) | 91% | 85% |
| Facts sent to a person instead | 3 | 5 |

Model citations: 49/59 exact, 0 on another page, 5 not in the document, 5 without a quote.

Cost: 59,630 input + 4,665 output tokens, 33.4s total (4.2s per document), price not set.

- blaine-eaton-vfi-switch.quote: missed trigger=purchase_order (handed to a person)
- blaine-eaton-vfi-switch.quote: missed lead_time_ends=ready_to_ship (handed to a person)
- blaine-eaton-vfi-switch.quote: missed subject_to_factory_loading=true (handed to a person)
- enersys-opzv-hybrid-guide.rules: refresh.40C: got 1.5-1.5 months, document says 3-3 months (stopped by verifier)
- enersys-opzv-hybrid-guide.rules: missed refresh.40C=3-3 months (handed to a person)
- palo-alto-iem-switchboard.quote: assumed_review=6-6 weeks: the document doesn't state this (stopped by verifier)
- palo-alto-iem-switchboard.quote: missed drawings_after_po=6-6 weeks (handed to a person)
- ventura-rockwell-vfd.quote: lead_time: got 50-52 weeks, document says 52-52 weeks (NOT stopped)

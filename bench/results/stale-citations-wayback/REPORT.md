# Stale citations on real page histories

DocPull 6.11.0 · benchmark 1.0.0 · snapshots 202501 vs 202510

12 of 16 pages compared (0 unchanged, 3 without snapshots, 1 failed); 218 numeric passages cited; 60 labelled.

Labelled by: Claude (LLM), checked against the full newer snapshot; not human-reviewed.

| Approach | Flagged | Flag rate | Precision | Recall |
| --- | --- | --- | --- | --- |
| `page_hash` | 218 | 100% | 35% | 100% |
| `docpull_impact` | 106 | 49% | 68% | 94% |
| `docpull_impact_semantic` | 105 | 48% | 68% | 94% |

Default-tier verdicts:

- `contradicted`: 27
- `reworded`: 23
- `stale`: 79
- `valid`: 89

Rules that fired:

- `overlap.same_facts`: 23
- `overlap.same_numbers`: 1
- `values.changed_same_unit`: 27

Limitations:

- Citations are every numeric paragraph of the older snapshot, not passages a live agent chose.
- Labels are a stratified sample per default-tier verdict, weighted back to the full set; small strata make the estimates rough.
- Archived pages can differ from what the live site served (missing scripts, A/B variants).
- A page set this small says little about the web at large.

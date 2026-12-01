# Stale-citation benchmark

DocPull 6.11.0 · benchmark 1.0.0 · seed 7 · corpus `1999865e0abe`

50 saved citations; the cited fact changed or disappeared for 17 of them.

| Approach | Stale served | Recall | Precision | False alarms |
| --- | --- | --- | --- | --- |
| `no_lock` | 17 (34%) | 0% | n/a | 0 (0%) |
| `page_hash` | 0 (0%) | 100% | 49% | 18 (55%) |
| `docpull_impact` | 0 (0%) | 100% | 100% | 0 (0%) |
| `docpull_impact_semantic` | 0 (0%) | 100% | 100% | 0 (0%) |

Flagged citations by change type:

| Change | Citations | `no_lock` | `page_hash` | `docpull_impact` | `docpull_impact_semantic` |
| --- | --- | --- | --- | --- | --- |
| moved_within_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| page_removed (truth changed) | 5 | 0 | 5 | 5 | 5 |
| removed (truth changed) | 6 | 0 | 6 | 6 | 6 |
| reworded_same_values (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| unchanged_on_edited_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| unchanged_page (truth unchanged) | 15 | 0 | 0 | 0 | 0 |
| value_changed (truth changed) | 6 | 0 | 6 | 6 | 6 |

Limitations:

- Synthetic, controlled corpus of numeric limit statements; real doc changes are messier.
- Citations are saved query passages; the benchmark does not run an LLM agent.
- Reworded passages count as unchanged truth, so flagging them is a false alarm.
- Changed values keep their wording, so recall on messier real edits is not measured here.
- The model-free same-facts threshold was chosen while looking at this corpus; its precision here is optimistic.

# Stale-citation benchmark

DocPull 6.11.0 · benchmark 1.0.0 · seed 11 · corpus `a8c545361edc`

50 saved citations; the cited fact changed or disappeared for 17 of them.

| Approach | Stale served | Recall | Precision | False alarms |
| --- | --- | --- | --- | --- |
| `no_lock` | 17 (34%) | 0% | n/a | 0 (0%) |
| `page_hash` | 0 (0%) | 100% | 49% | 18 (55%) |
| `docpull_impact` | 0 (0%) | 100% | 94% | 1 (3%) |
| `docpull_impact_semantic` | 0 (0%) | 100% | 100% | 0 (0%) |

Flagged citations by change type:

| Change | Citations | `no_lock` | `page_hash` | `docpull_impact` | `docpull_impact_semantic` |
| --- | --- | --- | --- | --- | --- |
| moved_within_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| page_removed (truth changed) | 5 | 0 | 5 | 5 | 5 |
| removed (truth changed) | 6 | 0 | 6 | 6 | 6 |
| reworded_same_values (truth unchanged) | 6 | 0 | 6 | 1 | 0 |
| unchanged_on_edited_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| unchanged_page (truth unchanged) | 15 | 0 | 0 | 0 | 0 |
| value_changed (truth changed) | 6 | 0 | 6 | 6 | 6 |

Limitations:

- Synthetic, controlled corpus of numeric limit statements; real doc changes are messier.
- Citations are saved query passages; the benchmark does not run an LLM agent.
- Reworded passages count as unchanged truth, so flagging them is a false alarm.
- Changed values keep their wording, so recall on messier real edits is not measured here.
- The model-free same-facts threshold was chosen while looking at this corpus; its precision here is optimistic.

# Stale-citation benchmark

DocPull 6.11.0 · benchmark 1.0.0 · seed 13 · corpus `ab9e324d7359`

50 saved citations; the cited fact changed or disappeared for 17 of them.

| Approach | Stale served | Recall | Precision | False alarms |
| --- | --- | --- | --- | --- |
| `no_lock` | 17 (34%) | 0% | n/a | 0 (0%) |
| `page_hash` | 0 (0%) | 100% | 49% | 18 (55%) |
| `docpull_impact` | 0 (0%) | 100% | 94% | 1 (3%) |
| `docpull_impact_semantic` | 0 (0%) | 100% | 100% | 0 (0%) |

Flagged citations by change type:

| Change | Citations | `no_lock` | `page_hash` | `docpull_impact` | `docpull_impact_semantic` |
| --- | --- | --- | --- | --- | --- |
| moved_within_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| page_removed (truth changed) | 5 | 0 | 5 | 5 | 5 |
| removed (truth changed) | 6 | 0 | 6 | 6 | 6 |
| reworded_same_values (truth unchanged) | 6 | 0 | 6 | 1 | 0 |
| unchanged_on_edited_page (truth unchanged) | 6 | 0 | 6 | 0 | 0 |
| unchanged_page (truth unchanged) | 15 | 0 | 0 | 0 | 0 |
| value_changed (truth changed) | 6 | 0 | 6 | 6 | 6 |

Limitations:

- Synthetic, controlled corpus of numeric limit statements; real doc changes are messier.
- Citations are saved query passages; the benchmark does not run an LLM agent.
- Reworded passages count as unchanged truth, so flagging them is a false alarm.
- Changed values keep their wording, so recall on messier real edits is not measured here.
- The model-free same-facts threshold was chosen while looking at this corpus; its precision here is optimistic.

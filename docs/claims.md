# Claims

A lock pins page bytes. Agents depend on facts. DocPull extracts the facts a
locked page states (prices, fees, limits, deprecation and effective dates,
current versions, changelog entries, policy clauses) and ties each one to its
exact evidence span.

Extraction is local and rules only: no model, no network. Each rule carries the
precision it measured on the labeled cases in `tests/fixtures/claims/`, and the
test suite fails if a rule drops below its floor. A value a page states twice
with different numbers (tiers, examples, history) produces no claim.

```bash
docpull sync
docpull claims                       # every claim in the locked run
docpull claims --attribute price     # filter by attribute, --entity, --url
docpull claims --agreement           # where sources agree or disagree
docpull claims --needs               # check the context contract in docpull.yaml
docpull diff --claims                # patch, minor or breaking
```

## The claim

Every sync writes `.docpull/runs/<run>/claims.jsonl`, one claim per line:

```json
{
  "claim_id": "clm_…",
  "entity": {"id": "ent_…", "name": "Pricing / Pro", "key": "pricing pro"},
  "attribute": "price",
  "value": 20,
  "unit": "$ per month",
  "value_key": "…",
  "scope": {"per": "month"},
  "valid": {"from": "2027-01-15"},
  "stated_at": "2026-11-02",
  "observed_at": "2026-11-30T10:00:00Z",
  "source": {"url": "https://example.com/pricing", "domain": "example.com",
             "kind": "pricing", "first_party": true},
  "span": {"content_hash": "…", "char_start": 412, "char_end": 425, "text": "$20 per month"},
  "extractor": {"rule": "price.amount_per", "confidence": 0.9, "version": 5}
}
```

- `claim_id` hashes the entity, attribute and scope, never the value. The same
  fact keeps its id across runs, so a changed value is a change to that claim.
- `entity` comes from the heading path, or for pricing pages from the item
  label above the price. Entity ids are per registrable domain.
- `valid.from` is set when an effective date appears in the same paragraph;
  deprecation claims set `valid.until`.
- `stated_at` is the page's own date; `observed_at` is when DocPull fetched it.

## Rules

| Rule | Extracts | Example |
| --- | --- | --- |
| `fact.limit` | Limits, timeouts, sizes, rates | "rate limit is 100 requests per minute" |
| `price.amount_per` | A price with a period or unit | "$20 per month", "$0.60 per 1,000,000 creations" |
| `price.percent_fee` | Percent plus fixed fee | "2.9% + 30¢" |
| `price.table` | Currency cells in a plan table | `\| Base \| $0 \| $20/month \|` |
| `date.deprecation` | Deprecation, removal, sunset dates | "will be removed on March 1, 2027" |
| `date.effective` | Effective dates | "Effective January 15, 2027, …" |
| `version.current` | The current version | "The latest version is 4.2.1" |
| `changelog.entry` | Dated changelog headings | "## 2027-01-10" on a changelog page |
| `policy.clause` | Numbered clauses on policy pages | "2. Payment" (value is the clause text hash) |
| `product.price` | A product page's one stated price | a line holding only `$49.99` |
| `article.byline` | Author and published or updated date at the top of an article | "By Jane Doe", "Published March 3, 2026" |
| `forum.accepted_answer` | The accepted answer on a thread (value is its text hash) | "## Accepted answer" |
| `paper.metadata` | Identifier, DOI and publication date from a paper record | "- DOI: 10.1/x" |
| `dataset.shape` | Row and column counts and column types from a dataset summary | "- Rows: 1200" |

The last five fire only on their page kind (`metadata.record.kind`), so a
byline-shaped line on a docs page claims nothing. Transcript records run the
general rules, and their claims keep the segment start time in `span.at`.

History and ranges are skipped on purpose: "was $15", "from $9", "starting at
$0.40" are not current prices.

## Diff

`docpull diff --claims` classifies a lock update by meaning:

- `breaking`: a claim's value or validity changed, or a claim disappeared
- `minor`: new claims only
- `patch`: pages changed but no claim did
- `none`: nothing changed

## Impact

`docpull impact` uses claims when a cited passage changed. If every fact the
passage states still holds with the same value, a rewording is `reworded`
(rule `claims.unchanged`) instead of `stale`. If one of them now has a
different value, the citation is `contradicted` (rule `claims.value_changed`).
Passages with no claims but at least one number are `reworded` (rule
`overlap.same_facts`) when the closest new passage states the same numbers and
units, negates the same way, bounds them the same way ("up to" versus "at
least"), and shares most content words. Other passages keep the lexical
verdict. `--no-values` turns both checks off. No model is needed for either.

## Reliance

`docpull reliance` reads the files in `ci.citations` (plus any paths you pass),
maps every citation to the claims inside its span, and writes
`.docpull/reliance.json`. With it in place, `docpull diff --claims` lists the
outputs that rely on each changed or removed claim (`relied_on_by`) and counts
them in `summary.affected_outputs`.

```bash
docpull reliance answers/*.json
docpull reliance --claim clm_…       # which outputs rely on this fact
```

## Agreement

`docpull claims --agreement` groups claims about the same entity, attribute and
scope across pages and sources: `agree`, `disagree` or `single_source`.
Disagreement is reported, never resolved. Values list first-party sources
first, and `preferred` is set only when exactly one value has first-party
support.

First-party is inferred per page (`metadata.record.first_party`): a page on the
same site as its source is first-party; known community hosts and feed, wiki,
paper, dataset and transcript sources are not. Override it per source:

```yaml
sources:
  - name: stripe-pricing
    url: https://stripe.com/pricing
    first_party: true
```

## Context contracts

Declare the facts your agent must know. A need is `covered` when a locked claim
matches, `disputed` when matching claims disagree, and `uncovered` when no
source states it.

```yaml
needs:
  - id: pro-price
    entity: Pro
    attribute: price
    scope: {per: month}
  - id: api-rate-limit
    attribute: rate limit
ci:
  max_disputed_claims: 0
```

`docpull ci` adds two gates, both skipped unless configured: `context_needs`
fails on any uncovered or disputed need, and `disputed_claims` fails when more
claim groups disagree than `max_disputed_claims` allows.

# Spend basis: what a budget decision is actually made of

> Applies when `ENABLE_BUDGET_ENFORCEMENT=true` (default). Disable the reservation layer
> entirely with `SPEND_AUTHORITY=false` to get the historical committed-spend-only check.

## The problem this answers

A monthly budget is a statement about money that **has not been spent yet**. The naive
check — `SELECT SUM(cost_usd) … < budget` — answers a question about the past, and a busy
gateway is entirely in the future:

```
budget: $10      committed: $9.90      40 parallel requests, each estimated at $0.02
```

Every one of the 40 requests reads `$9.90`, every one computes "I fit", and all 40 are
provably correct against the database. The upstream bills $10.70. No single request did
anything wrong; the *check* is what's broken, because the DB cannot see requests that
have not finished yet.

## The gateway's answer

Before any upstream call, `authorize_request()` makes one atomic decision per budget
bucket (owner and API key, independently):

```
committed (this month, from spend_records) + in-flight holds + this request's estimate
    <= monthly budget
```

- **committed** — the same SUM `check_budget` always used, cached ~1s per bucket and
  evicted the moment a `SpendRecord` is written.
- **in-flight holds** — reservations placed by requests that are mid-flight right now.
  Redis when `REDIS_URL` is set (shared across replicas, `HINCRBYFLOAT` so the ceiling
  test and the write are one serialized command); an in-process lock-guarded store
  otherwise. Holds expire after `SPEND_HOLD_TTL_SECONDS` (default 600s) so a crashed
  worker can't lock a live budget with a phantom reservation.
- **estimate** — prompt characters ÷ 4 plus the client's `max_tokens`
  (or `SPEND_RESERVE_OUTPUT_TOKENS`, default 1024) priced at the live pricing table. An
  upper-bound guess, never a meter.

When a request finishes, its real cost is committed through `record_spend()` as always and
the hold is released. The hold layer changes *admission*, never the invoice: the
`SpendRecord` row remains the single source of billing truth.

## The header

Every response the authority admits carries:

```
X-Gateway-Spend-Basis: estimated_usd=0.012500; headroom_usd=9.000000; basis=estimate+inflight
```

| Field | Meaning |
| --- | --- |
| `estimated_usd` | what this request reserved (upper bound, not what it cost) |
| `headroom_usd` | tightest bucket's budget minus committed spend at decision time |
| `basis` | `estimate+inflight` when a budget applied; `none` when no budget is configured |

Denials keep the historical OpenAI-shaped 429 (`budget_exceeded`) with `X-Budget-Spent`,
`X-Budget-Limit`, `X-Budget-Status: exceeded`, and log a `spend_denied` audit event that
says explicitly the request was refused because of *in-flight* spend, so an operator can
tell "you're out of money" from "you asked for 40 requests at once".

## Failure behaviour (be honest about it)

`SPEND_FAIL_OPEN=true` (default) lets a request through if the authority itself is broken
(store unreachable and even the local fallback threw). That is exactly the pre-reservation
behaviour, deliberately kept as the default so an observability-layer outage never becomes
an outage of inference. Set `SPEND_FAIL_OPEN=false` to get a hard 503
(`spend_authority_unavailable`) instead — a true ceiling, at the cost of availability.

Without `REDIS_URL`, holds are per-process. A gateway running N workers enforces a ceiling
per worker, not a global one; budgets are still enforced exactly as before in the long run,
and Redis turns it into a single shared ceiling across replicas. The estimate is
intentionally generous (output capped at what the client requested), so false denials
cluster around "many big requests at once", which is precisely when a budget *should*
deny.

## Conformance

`tests/test_spend_authority.py` is the executable spec: 20 parallel reserves against a
$10 ceiling admit exactly 10; a hold denied by the key bucket leaves no trace on the
owner bucket; the full `authorize_request` path grants exactly `budget // estimate`
requests under 30-way concurrency; abandoned holds expire; settled buckets re-read from
the ledger; the header is stamped on streamed responses before the first body chunk.

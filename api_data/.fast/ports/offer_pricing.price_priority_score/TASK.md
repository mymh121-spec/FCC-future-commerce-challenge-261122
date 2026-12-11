# Port `offer_pricing.price_priority_score` to Rust

You're in a Rust crate fast-anything generated for this: `C:\Users\admin\.gemini\antigravity\scratch\FCC-future-commerce-challenge-261122\api_data\.fast\ports\offer_pricing.price_priority_score`.
Write `price_priority_score` in `src/lib.rs` so it behaves **exactly** like the Python below, and runs fast.
Only edit files in this folder. Don't touch the Python project.

## The original (offer_pricing.py:32)

```python
def price_priority_score(relevance: float, total_krw: str, cheapest_krw: str) -> float:
    """관련도 점수에 최저가 대비 가격 페널티를 반영한다. 가격을 모르면 완만한 페널티를 준다."""
    if not total_krw.isdigit() or not cheapest_krw.isdigit():
        return relevance - _MISSING_PRICE_PENALTY
    total = int(total_krw)
    cheapest = int(cheapest_krw)
    if cheapest == 0:
        return relevance - _MISSING_PRICE_PENALTY
    ratio = total / cheapest
    penalty = min(_MAX_PRICE_PENALTY, _PENALTY_PER_RATIO * (ratio - 1.0))
    return relevance - max(0.0, penalty)
```

## Real calls

fast-anything recorded 500 real calls (out of 300,004 while the app ran). A few:

```
price_priority_score(-34.6987805285284, "10395", "9")  ->  -64.6987805285284
price_priority_score(40.587200832263775, "30400", "9")  ->  10.587200832263775
price_priority_score(70.55425359121253, "910000", "9")  ->  40.55425359121253
price_priority_score(-7.345050095520534, "9", "9")  ->  -7.345050095520534
price_priority_score(74.43320193891118, "22250", "9")  ->  44.43320193891118
price_priority_score(2.4131934685558036, "21007500", "9")  ->  -27.586806531444196
price_priority_score(-10.87746135912294, "124497600", "9")  ->  -40.87746135912294
price_priority_score(47.77307777900576, "50505", "9")  ->  17.77307777900576
```

## Rules

- Same result for every input, edge cases included: empty input, zero, negatives, NaN and infinity, non-ASCII text, very long input. verify tests these too.
- Python `str` indexes by Unicode code point: use `.chars()` (or bytes only after checking `is_ascii()`).
- Python ints don't overflow. `i64` is fine unless the recorded values are bigger.
- Float results are compared with a relative tolerance of 1e-9. Keep the same order of operations.
- Where Python raises, raise too (`PyValueError::new_err(...)`, `PyKeyError`, ...).
- Make it fast: no needless allocation or cloning, borrow inputs, `with_capacity`, fast paths for common cases.
- std only, unless a crate clearly pays off. Keep the function and module names as they are.

## Check

Run `cargo check` here. Then fast-anything builds the crate in release mode and replays all 500 recorded calls against it
(`fast-anything verify offer_pricing.price_priority_score`).

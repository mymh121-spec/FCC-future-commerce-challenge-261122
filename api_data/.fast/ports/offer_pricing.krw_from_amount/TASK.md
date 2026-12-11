# Port `offer_pricing.krw_from_amount` to Rust

You're in a Rust crate fast-anything generated for this: `C:\Users\admin\.gemini\antigravity\scratch\FCC-future-commerce-challenge-261122\api_data\.fast\ports\offer_pricing.krw_from_amount`.
Write `krw_from_amount` in `src/lib.rs` so it behaves **exactly** like the Python below, and runs fast.
Only edit files in this folder. Don't touch the Python project.

## The original (offer_pricing.py:14)

```python
def krw_from_amount(amount: str, krw_per_unit: str) -> str:
    """amount × krw_per_unit 을 원 단위(반올림: 짝수 우선)로 환산한다. 입력이 올바르지 않으면 ''."""
    if not _PLAIN_NUMBER.fullmatch(amount) or not _PLAIN_NUMBER.fullmatch(krw_per_unit):
        return ""
    a_int, _, a_frac = amount.partition(".")
    r_int, _, r_frac = krw_per_unit.partition(".")
    scale = len(a_frac) + len(r_frac)
    product = int(a_int + a_frac) * int(r_int + r_frac)
    if scale == 0:
        return str(product)
    divisor = 10 ** scale
    quotient, remainder = divmod(product, divisor)
    twice = remainder * 2
    if twice > divisor or (twice == divisor and quotient % 2 == 1):
        quotient += 1
    return str(quotient)
```

## Real calls

fast-anything recorded 500 real calls (out of 30,004 while the app ran). A few:

```
krw_from_amount("259.00", "1402")  ->  "363118"
krw_from_amount("3200", "9.5")  ->  "30400"
krw_from_amount("0.99", "195")  ->  "193"
krw_from_amount("88800", "910")  ->  "80808000"
krw_from_amount("7.45", "910")  ->  "6780"
krw_from_amount("0.99", "1400.50")  ->  "1386"
krw_from_amount("1000", "1402")  ->  "1402000"
krw_from_amount("7.45", "910")  ->  "6780"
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
(`fast-anything verify offer_pricing.krw_from_amount`).

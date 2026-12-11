# Port `direct_shipping.title_matches` to Rust

You're in a Rust crate fast-anything generated for this: `C:\Users\admin\.gemini\antigravity\scratch\FCC-future-commerce-challenge-261122\api_data\.fast\ports\direct_shipping.title_matches`.
Write `title_matches` in `src/lib.rs` so it behaves **exactly** like the Python below, and runs fast.
Only edit files in this folder. Don't touch the Python project.

## The original (direct_shipping.py:153)

```python
def title_matches(title: str, keyword: str) -> bool:
    title = unicodedata.normalize("NFKC", title).casefold()
    terms = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", keyword).casefold())
    return bool(terms) and all(term in title for term in terms)
```

## Real calls

fast-anything recorded 500 real calls (out of 72,000 while the app ran). A few:

```
title_matches("Keychron K8 무선 기계식 키보드 호환 실리콘 케이스 커버 #21", "기계식 키보드 케이스")  ->  True
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #7", "기계식 키보드 케이스")  ->  False
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #23", "스테인리스 텀블러 500ml")  ->  False
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #18", "WH-1000XM5 헤드폰")  ->  True
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #2", "무선 기계식 키보드 K8")  ->  False
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #5", "기계식 키보드 케이스")  ->  False
title_matches("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #18", "노이즈 캔슬링 헤드폰")  ->  True
title_matches("Keychron K8 무선 기계식 키보드 호환 실리콘 케이스 커버 #11", "노이즈 캔슬링 헤드폰")  ->  False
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
(`fast-anything verify direct_shipping.title_matches`).

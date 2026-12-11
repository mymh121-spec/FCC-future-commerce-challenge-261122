# Port `offer_ranking.score_title_relevance` to Rust

You're in a Rust crate fast-anything generated for this: `C:\Users\admin\.gemini\antigravity\scratch\FCC-future-commerce-challenge-261122\api_data\.fast\ports\offer_ranking.score_title_relevance`.
Write `score_title_relevance` in `src/lib.rs` so it behaves **exactly** like the Python below, and runs fast.
Only edit files in this folder. Don't touch the Python project.

## The original (offer_ranking.py:21)

```python
def score_title_relevance(title: str, keyword: str, has_price: bool) -> float:
    """Compute a universal relevance score for a product title against a search keyword."""
    norm_title = " ".join(unicodedata.normalize("NFKC", title).casefold().split())
    norm_kw = " ".join(unicodedata.normalize("NFKC", keyword).casefold().split())
    if not norm_title or not norm_kw:
        return 0.0

    score = 0.0
    if norm_kw in norm_title:
        score += 10.0

    compact_title = re.sub(r"[\s\-_/·.,()+]+", "", norm_title)
    compact_kw = re.sub(r"[\s\-_/·.,()+]+", "", norm_kw)
    if compact_kw and compact_kw in compact_title:
        score += 10.0

    tokens = re.findall(r"[^\W_]+", norm_kw)
    if tokens:
        matched = sum(1 for tok in tokens if tok in norm_title or tok in compact_title)
        score += 40.0 * (matched / len(tokens))

        # Model-code / alphanumeric token bonus (e.g. wh1000xm5, k8, s26, 500ml)
        model_tokens = [tok for tok in tokens if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok)]
        if model_tokens:
            if all(tok in compact_title for tok in model_tokens):
                score += 15.0
            else:
                score -= 20.0

    # Penalize accessory/compatible noise when the user didn't ask for an accessory
    noise_hits = 0
    for noise in ACCESSORY_NOISE_TERMS:
        if noise not in norm_kw and noise not in compact_kw and noise in norm_title:
            noise_hits += 1
    if noise_hits:
        score -= 35.0 + 10.0 * (noise_hits - 1)

    if has_price:
        score += 5.0

    return score
```

## Real calls

fast-anything recorded 500 real calls (out of 24,000 while the app ran). A few:

```
score_title_relevance("Keychron K8 무선 기계식 키보드 호환 실리콘 케이스 커버 #21", "스테인리스 텀블러 500ml", True)  ->  -70.0
score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #7", "기계식 키보드 케이스", True)  ->  5.0
score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #5", "무선 기계식 키보드 K8", True)  ->  -5.0
score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #6", "노이즈 캔슬링 헤드폰", True)  ->  65.0
score_title_relevance("Keychron K8 무선 기계식 키보드 호환 실리콘 케이스 커버 #14", "WH-1000XM5 헤드폰", True)  ->  -70.0
score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #5", "기계식 키보드 케이스", True)  ->  5.0
score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰 블랙 #23", "무선 기계식 키보드 K8", True)  ->  -5.0
score_title_relevance("Keychron K8 무선 기계식 키보드 호환 실리콘 케이스 커버 #22", "WH-1000XM5 헤드폰", True)  ->  -70.0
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
(`fast-anything verify offer_ranking.score_title_relevance`).

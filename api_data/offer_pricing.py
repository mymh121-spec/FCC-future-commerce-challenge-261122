"""원화(KRW) 환산과 '가격 우선' 점수의 순수 연산 코어.

두 함수는 문자열·숫자만 주고받는 순수 함수라 fast-anything으로 Rust에 포팅한다.
"""

import re

_PLAIN_NUMBER = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")
_MAX_DIGITS = 30
_MISSING_PRICE_PENALTY = 15.0
_MAX_PRICE_PENALTY = 30.0
_PENALTY_PER_RATIO = 30.0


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


def _is_plain_digits(text: str) -> bool:
    return 0 < len(text) <= _MAX_DIGITS and text.isascii() and text.isdigit()


def price_priority_score(relevance: float, total_krw: str, cheapest_krw: str) -> float:
    """관련도 점수에 최저가 대비 가격 페널티를 반영한다. 가격을 모르면 완만한 페널티를 준다."""
    if not _is_plain_digits(total_krw) or not _is_plain_digits(cheapest_krw):
        return relevance - _MISSING_PRICE_PENALTY
    total = int(total_krw)
    cheapest = int(cheapest_krw)
    if cheapest == 0:
        return relevance - _MISSING_PRICE_PENALTY
    ratio = total / cheapest
    penalty = min(_MAX_PRICE_PENALTY, _PENALTY_PER_RATIO * (ratio - 1.0))
    return relevance - max(0.0, penalty)

# >>> fast-anything: offer_pricing.krw_from_amount >>>
# Uses the verified Rust port. FAST_ANYTHING_DISABLE=1 runs the Python above instead.
# Undo with:  fast-anything disable offer_pricing.krw_from_amount
def _fast_anything_load():
    import os
    import sys
    if os.environ.get("FAST_ANYTHING_DISABLE"):
        return None
    lib = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".fast/lib"))
    if lib not in sys.path:
        sys.path.append(lib)
    try:
        from fa_offer_pricing_krw_from_amount import krw_from_amount
    except ImportError:
        return None
    return krw_from_amount
krw_from_amount = _fast_anything_load() or krw_from_amount
del _fast_anything_load
# <<< fast-anything: offer_pricing.krw_from_amount <<<

# >>> fast-anything: offer_pricing.price_priority_score >>>
# Uses the verified Rust port. FAST_ANYTHING_DISABLE=1 runs the Python above instead.
# Undo with:  fast-anything disable offer_pricing.price_priority_score
def _fast_anything_load():
    import os
    import sys
    if os.environ.get("FAST_ANYTHING_DISABLE"):
        return None
    lib = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".fast/lib"))
    if lib not in sys.path:
        sys.path.append(lib)
    try:
        from fa_offer_pricing_price_priority_score import price_priority_score
    except ImportError:
        return None
    return price_priority_score
price_priority_score = _fast_anything_load() or price_priority_score
del _fast_anything_load
# <<< fast-anything: offer_pricing.price_priority_score <<<

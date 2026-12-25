"""상품명에 적힌 본체 모델과 그 모델용 액세서리를 구분하는 공통 규칙."""

import re
import unicodedata

# 구체적인 품목을 '호환', '교체용' 같은 수식어보다 먼저 찾는다.
_KINDS = (
    ("protector", r"필름|강화유리|\b(?:protectors?|tempered glass)\b"),
    ("case", r"케이스|커버|\b(?:cases?|covers?|skins?|shells?)\b"),
    ("strap", r"스트랩|시계줄|\b(?:straps?|bands?)\b"),
    ("pouch", r"파우치|\bpouch(?:es)?\b"),
    ("keycap", r"키캡|\bkeycaps?\b"),
    ("earpad", r"이어패드|이어쿠션|\bear[ -]?(?:pads?|cushions?)\b"),
    ("ear_tip", r"이어팁|\bear[ -]?tips?\b"),
    ("cable", r"케이블|\bcables?\b"),
    ("stand", r"거치대"),
    ("charger", r"충전기단품"),
    ("adapter", r"어댑터단품"),
    ("refill", r"리필|\brefills?\b"),
    ("accessory", r"[액악]세[서사]리|교체용|부품|호환|\b(?:compatible|replacement|accessor(?:y|ies))\b"),
)
_INCLUDED = re.compile(
    r"(?:케이스|커버|파우치|필름|스트랩)\s*(?:포함|증정)|\b(?:case|cover|pouch|strap) included\b"
    r"|\bwith (?:a )?(?:carrying )?(?:case|cover|pouch|strap)\b"
)


def accessory_kind(text: str) -> str | None:
    """본체와 함께 제공되는 구성품 표기는 무시하고, 액세서리 단품의 종류를 추정한다."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = _INCLUDED.sub(" ", normalized)
    normalized = re.sub(r"(?<=[가-힣])\s+(?=[가-힣])", "", normalized)
    return next((kind for kind, pattern in _KINDS if re.search(pattern, normalized)), None)


class PricePriority:
    """검색어의 품목·모델이 일치하는 그룹 안에서 원화 금액을 직접 비교한다."""

    def __init__(self, keyword: str):
        query = unicodedata.normalize("NFKC", keyword).casefold().strip()
        self.kind = accessory_kind(query)
        self.tokens = re.findall(r"[^\W_]+", query)
        self.korean = bool(re.search("[가-힣]", query))
        # WH-1000XM5와 WH1000XM5는 허용하되 S26과 S260은 구분한다.
        self.identifiers = [
            re.compile(token.replace("-", "") + r"(?!\d)")
            for token in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", query)
            if any(c.isdigit() for c in token)
        ]

    def group(self, title: str, model_code: str = "") -> tuple[bool, bool]:
        kind = accessory_kind(title)
        wrong_kind = kind != self.kind and not (self.kind == "accessory" and kind is not None)
        attrs = unicodedata.normalize("NFKC", f"{title} {model_code}").casefold()
        codes = re.sub(r"(?<=[a-z])\s+(?=\d)", "", re.sub(r"[-_]", "", attrs))
        wrong_model = any(pattern.search(codes) is None for pattern in self.identifiers)
        if not self.identifiers and not self.kind and self.tokens:
            compact = re.sub(r"[\W_]+", "", attrs)
            # 해외 판매처의 번역 상품명은 한글 원문이 없다는 이유로 후순위로 보내지 않는다.
            translated = self.korean and not re.search("[가-힣]", compact)
            wrong_model = not translated and not any(t in compact for t in self.tokens)
        return wrong_kind, wrong_model

    def key(self, title: str, total_krw: int | None, model_code: str = "") -> tuple[tuple[bool, bool], bool, int]:
        return self.group(title, model_code), total_krw is None, total_krw or 0

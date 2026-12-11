"""다국어 오프라인 커머스 상품 용어 사전 (MyMemory 일일 5,000자 익명 한도 절약 및 0ms 즉시 번역)."""

from __future__ import annotations

import re
import unicodedata

COMMERCE_GLOSSARY: dict[str, dict[str, str]] = {
    "만년필": {
        "en": "fountain pen",
        "ja": "万年筆",
        "zh-cn": "钢笔",
        "zh-tw": "鋼筆",
        "de": "Füller",
        "fr": "stylo plume",
        "it": "stilografica",
        "es": "pluma estilográfica",
    },
    "볼펜": {
        "en": "ballpoint pen",
        "ja": "ボールペン",
        "zh-cn": "圆珠笔",
        "zh-tw": "原子筆",
        "de": "Kugelschreiber",
        "fr": "stylo bille",
        "it": "penna a sfera",
        "es": "bolígrafo",
    },
    "노트": {
        "en": "notebook",
        "ja": "ノート",
        "zh-cn": "笔记本",
        "zh-tw": "筆記本",
        "de": "Notizbuch",
        "fr": "carnet",
        "it": "taccuino",
        "es": "cuaderno",
    },
    "잉크": {
        "en": "ink",
        "ja": "インク",
        "zh-cn": "墨水",
        "zh-tw": "墨水",
        "de": "Tinte",
        "fr": "encre",
        "it": "inchiostro",
        "es": "tinta",
    },
    "생수": {
        "en": "bottled water",
        "ja": "ミネラルウォーター",
        "zh-cn": "矿泉水",
        "zh-tw": "礦泉水",
        "de": "Mineralwasser",
        "fr": "eau minérale",
        "it": "acqua minerale",
        "es": "agua mineral",
    },
    "말차": {
        "en": "matcha",
        "ja": "抹茶",
        "zh-cn": "抹茶",
        "zh-tw": "抹茶",
        "de": "Matcha",
        "fr": "matcha",
        "it": "matcha",
        "es": "matcha",
    },
    "홍차": {
        "en": "black tea",
        "ja": "紅茶",
        "zh-cn": "红茶",
        "zh-tw": "紅茶",
        "de": "schwarzer Tee",
        "fr": "thé noir",
        "it": "tè nero",
        "es": "té negro",
    },
    "커피": {
        "en": "coffee",
        "ja": "コーヒー",
        "zh-cn": "咖啡",
        "zh-tw": "咖啡",
        "de": "Kaffee",
        "fr": "café",
        "it": "caffè",
        "es": "café",
    },
    "양말": {
        "en": "socks",
        "ja": "靴下",
        "zh-cn": "袜子",
        "zh-tw": "襪子",
        "de": "Socken",
        "fr": "chaussettes",
        "it": "calze",
        "es": "calcetines",
    },
    "꿀": {
        "en": "honey",
        "ja": "はちみつ",
        "zh-cn": "蜂蜜",
        "zh-tw": "蜂蜜",
        "de": "Honig",
        "fr": "miel",
        "it": "miele",
        "es": "miel",
    },
    "텀블러": {
        "en": "tumbler",
        "ja": "タンブラー",
        "zh-cn": "保温杯",
        "zh-tw": "保溫杯",
        "de": "Thermobecher",
        "fr": "gobelet isotherme",
        "it": "borraccia termica",
        "es": "termo",
    },
    "무선 이어폰": {
        "en": "wireless earbuds",
        "ja": "ワイヤレスイヤホン",
        "zh-cn": "无线耳机",
        "zh-tw": "無線耳機",
        "de": "kabellose Kopfhörer",
        "fr": "écouteurs sans fil",
        "it": "auricolari wireless",
        "es": "auriculares inalámbricos",
    },
    "기계식 키보드": {
        "en": "mechanical keyboard",
        "ja": "メカニカルキーボード",
        "zh-cn": "机械键盘",
        "zh-tw": "機械鍵盤",
        "de": "mechanische Tastatur",
        "fr": "clavier mécanique",
        "it": "tastiera meccanica",
        "es": "teclado mecánico",
    },
    "러닝화": {
        "en": "running shoes",
        "ja": "ランニングシューズ",
        "zh-cn": "跑步鞋",
        "zh-tw": "慢跑鞋",
        "de": "Laufschuhe",
        "fr": "chaussures de course",
        "it": "scarpe da corsa",
        "es": "zapatillas de running",
    },
}


def lookup_glossary_translation(keyword: str, language: str) -> str | None:
    """정확히 일치하는 핵심 한국어 품목어를 오프라인 사전에서 0ms로 번역한다."""
    norm = " ".join(unicodedata.normalize("NFKC", keyword).strip().split())
    target = language.replace("_", "-").lower()
    entry = COMMERCE_GLOSSARY.get(norm)
    if entry is None:
        return None
    return entry.get(target)


def preserve_identifiers(original: str, translated: str) -> str:
    """번역 과정에서 영숫자 모델명/규격이 누락되면 끝에 보존한다."""
    out = translated.strip()
    for token in re.findall(r"[A-Za-z0-9]+(?:[-./+][A-Za-z0-9]+)*", original):
        if token.casefold() not in out.casefold():
            out += " " + token
    return out

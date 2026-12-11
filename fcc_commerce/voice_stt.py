"""한국어+영문 모델명 혼용 음성 인식(Faster-Whisper / Vosk 어댑터) 및 커머스 발화 정규화 엔진.

- faster-whisper(CTranslate2)가 설치된 경우 소형 Vosk 모델보다 높은 한국어+영어 모델명 인식률을 제공한다.
- 음성 인식 결과에서 흔히 한글 음차로 깨지는 모델 코드·규격(“더블유에이치 천 엑스엠 오”, “갤럭시 에스 이십육 울트라”,
  “이 리터 여섯 병”, “이백오십육 기가”)을 표준 상품명·규격으로 자동 복원한다.
"""

from __future__ import annotations

import io
import json
import re
import tempfile
import wave
from pathlib import Path

from pydantic import BaseModel, Field

from fcc_commerce.nl_parser import parse_purchase_request

try:
    from faster_whisper import WhisperModel as _WhisperModel  # type: ignore[import-not-found]
except ImportError:
    _WhisperModel = None

try:
    from vosk import KaldiRecognizer as _KaldiRecognizer  # type: ignore[import-not-found]
    from vosk import Model as _VoskModel
except ImportError:
    _KaldiRecognizer = None
    _VoskModel = None


class VoiceNormalizationResult(BaseModel):
    raw_text: str
    normalized_text: str
    applied_fixes: list[str] = Field(default_factory=list)
    parsed_keyword: str = ""
    stt_backends_available: list[str] = Field(default_factory=list)


_MODEL_CODE_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "WH-1000XM5",
        re.compile(
            r"(?:더블유\s*에이치|wh)\s*(?:천|1000)\s*(?:엑스\s*엠|xm)\s*(?:오|파이브|5)",
            re.I,
        ),
        "WH-1000XM5",
    ),
    (
        "WH-1000XM4",
        re.compile(
            r"(?:더블유\s*에이치|wh)\s*(?:천|1000)\s*(?:엑스\s*엠|xm)\s*(?:사|포|4)",
            re.I,
        ),
        "WH-1000XM4",
    ),
    (
        "WF-1000XM5",
        re.compile(
            r"(?:더블유\s*에프|wf)\s*(?:천|1000)\s*(?:엑스\s*엠|xm)\s*(?:오|파이브|5)",
            re.I,
        ),
        "WF-1000XM5",
    ),
    (
        "갤럭시 S26",
        re.compile(r"갤럭시\s*(?:에스|s)\s*(?:이십육|26)", re.I),
        "갤럭시 S26",
    ),
    (
        "갤럭시 S25",
        re.compile(r"갤럭시\s*(?:에스|s)\s*(?:이십오|25)", re.I),
        "갤럭시 S25",
    ),
    (
        "아이폰 16",
        re.compile(r"아이폰\s*(?:십육|16)", re.I),
        "아이폰 16",
    ),
    (
        "에어팟 프로 2",
        re.compile(r"에어팟\s*프로\s*(?:투|이|2)", re.I),
        "에어팟 프로 2",
    ),
    (
        "RTX 5090",
        re.compile(r"(?:알\s*티\s*엑스|rtx)\s*(?:오공구공|5090)", re.I),
        "RTX 5090",
    ),
)

_UNIT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("256GB", re.compile(r"(?:이백오십육|256)\s*(?:기가|gb)", re.I), "256GB"),
    ("512GB", re.compile(r"(?:오백십이|512)\s*(?:기가|gb)", re.I), "512GB"),
    ("1TB", re.compile(r"(?:일|1)\s*(?:테라|tb)", re.I), "1TB"),
    ("2L", re.compile(r"(?:이|2)\s*리터"), "2L"),
    ("500ml", re.compile(r"(?:오백|500)\s*(?:밀리리터|미리|ml)", re.I), "500ml"),
    ("6병", re.compile(r"(?:여섯|육)\s*병"), "6병"),
    ("12병", re.compile(r"(?:열두|십이)\s*병"), "12병"),
    ("24병", re.compile(r"(?:스물네|이십사)\s*병"), "24병"),
)


def available_stt_backends() -> list[str]:
    backends: list[str] = []
    if _WhisperModel is not None:
        backends.append("faster-whisper")
    if _VoskModel is not None:
        backends.append("vosk")
    return backends


def normalize_korean_voice_transcript(raw_text: str) -> VoiceNormalizationResult:
    """음성 인식 문장의 한글 음차 모델명·용량·묶음 단위를 표준 표기로 보정한다."""
    text = re.sub(r"\s+", " ", raw_text).strip()
    fixes: list[str] = []

    for label, pattern, replacement in (*_MODEL_CODE_RULES, *_UNIT_RULES):
        if pattern.search(text):
            text = pattern.sub(replacement, text)
            fixes.append(label)

    text = re.sub(r"\s+", " ", text).strip()
    parsed = parse_purchase_request(text) if text else None
    return VoiceNormalizationResult(
        raw_text=raw_text,
        normalized_text=text,
        applied_fixes=fixes,
        parsed_keyword=parsed.keyword if parsed else "",
        stt_backends_available=available_stt_backends(),
    )


def transcribe_wav_bytes(
    wav_bytes: bytes,
    *,
    prefer_faster_whisper: bool = True,
    whisper_model_size: str = "small",
    vosk_model_path: Path | None = None,
) -> VoiceNormalizationResult:
    """WAV 오디오 바이트를 faster-whisper 우선(미설치 시 Vosk 폴백)으로 인식하고 모델명을 보정한다."""
    if prefer_faster_whisper and _WhisperModel is not None:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
            tmp.write(wav_bytes)
            tmp.flush()
            model = _WhisperModel(whisper_model_size, device="cpu", compute_type="int8")
            segments, _ = model.transcribe(tmp.name, language="ko", vad_filter=True)
            raw = " ".join(seg.text.strip() for seg in segments if seg.text.strip())
        return normalize_korean_voice_transcript(raw)

    if _VoskModel is not None and _KaldiRecognizer is not None and vosk_model_path and vosk_model_path.is_dir():
        with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getcomptype() != "NONE":
                raise ValueError("녹음 형식을 읽을 수 없습니다.")
            rec = _KaldiRecognizer(_VoskModel(str(vosk_model_path)), wav.getframerate())
            parts: list[str] = []
            while chunk := wav.readframes(4000):
                if rec.AcceptWaveform(chunk):
                    parts.append(json.loads(rec.Result()).get("text", ""))
            parts.append(json.loads(rec.FinalResult()).get("text", ""))
            raw = " ".join(p.strip() for p in parts if p.strip())
        return normalize_korean_voice_transcript(raw)

    raise RuntimeError(
        "사용 가능한 로컬 STT 엔진(faster-whisper 또는 vosk 모델)이 없습니다. "
        "`pip install '.[voice]'`로 faster-whisper를 설치하거나 Vosk 한국어 모델을 배치하세요."
    )

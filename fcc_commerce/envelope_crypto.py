"""주문 개인정보용 AEAD 봉투 암호화(Envelope Encryption).

buyer data/README.md 원칙:
- 데이터 키(DEK)를 마스터 키(KEK/KMS)로 감싸고(envelope),
- 구매자 ID · 주문 ID · 필드 용도를 AAD(추가 인증 데이터)로 바인딩해
  암호문 변조나 다른 주문/구매자로의 복사를 즉시 탐지한다.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel


class KeyWrapper(Protocol):
    """KMS 또는 로컬 KEK로 DEK를 래핑/언래핑하는 인터페이스."""

    key_id: str

    def wrap(self, dek: bytes, context: bytes) -> bytes: ...

    def unwrap(self, wrapped: bytes, context: bytes) -> bytes: ...


class LocalAesGcmKeyWrapper:
    """개발/테스트 및 로컬 서버용 AES-256-GCM KEK 래퍼 (운영 시 KMS 래퍼로 교체)."""

    def __init__(self, master_key: bytes | None = None, *, key_id: str = "local-kek-v1"):
        self.key_id = key_id
        self._kek = master_key or AESGCM.generate_key(bit_length=256)
        if len(self._kek) != 32:
            raise ValueError("마스터 키는 256비트(32바이트)여야 합니다.")

    def wrap(self, dek: bytes, context: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._kek).encrypt(nonce, dek, context)

    def unwrap(self, wrapped: bytes, context: bytes) -> bytes:
        return AESGCM(self._kek).decrypt(wrapped[:12], wrapped[12:], context)


class EncryptedEnvelope(BaseModel):
    key_id: str
    wrapped_dek_b64: str
    nonce_b64: str
    ciphertext_b64: str


def _build_aad(buyer_id: str, order_id: str, field_purpose: str) -> bytes:
    payload = json.dumps(
        {"v": 1, "buyer_id": buyer_id, "order_id": order_id, "purpose": field_purpose},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return payload.encode("utf-8")


def seal_order_pii(
    plaintext: str,
    *,
    buyer_id: str,
    order_id: str,
    field_purpose: str,
    wrapper: KeyWrapper,
) -> EncryptedEnvelope:
    """주문 개인정보 필드를 일회성 DEK로 인증 암호화하고 DEK를 KEK로 감싼다."""
    aad = _build_aad(buyer_id, order_id, field_purpose)
    dek = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad)
    wrapped_dek = wrapper.wrap(dek, aad)
    return EncryptedEnvelope(
        key_id=wrapper.key_id,
        wrapped_dek_b64=base64.b64encode(wrapped_dek).decode("ascii"),
        nonce_b64=base64.b64encode(nonce).decode("ascii"),
        ciphertext_b64=base64.b64encode(ciphertext).decode("ascii"),
    )


def open_order_pii(
    envelope: EncryptedEnvelope,
    *,
    buyer_id: str,
    order_id: str,
    field_purpose: str,
    wrapper: KeyWrapper,
) -> str:
    """AAD가 정확히 일치할 때만 복호화한다. 변조 또는 타 주문 복사 시 InvalidTag 발생."""
    aad = _build_aad(buyer_id, order_id, field_purpose)
    wrapped_dek = base64.b64decode(envelope.wrapped_dek_b64)
    nonce = base64.b64decode(envelope.nonce_b64)
    ciphertext = base64.b64decode(envelope.ciphertext_b64)
    dek = wrapper.unwrap(wrapped_dek, aad)
    plaintext = AESGCM(dek).decrypt(nonce, ciphertext, aad)
    return plaintext.decode("utf-8")


__all__ = [
    "EncryptedEnvelope",
    "InvalidTag",
    "KeyWrapper",
    "LocalAesGcmKeyWrapper",
    "open_order_pii",
    "seal_order_pii",
]

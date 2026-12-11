"""프로덕션 KMS(키 회전·무중단 복호화·HashiCorp Vault Transit 어댑터) 기반 봉투 암호화 매니저.

buyer data/README.md 원칙:
- 로컬/개발 환경에서는 다중 버전 KEK 키링(`LocalMultiKeyKmsProvider`)으로 키 회전을 시뮬레이션하고,
- 운영 환경에서는 HashiCorp Vault Transit(`/v1/transit/encrypt|decrypt|rewrap`) 또는 클라우드 KMS로 교체한다.
- 키 회전 시 본문 암호문을 평문으로 풀지 않고 DEK 래핑만 최신 KEK로 재래핑(`rewrap`)한다.
"""

from __future__ import annotations

import base64
import os
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from fcc_commerce.envelope_crypto import EncryptedEnvelope, _build_aad


class KmsRotationSummary(BaseModel):
    previous_key_id: str
    active_key_id: str
    total_versions: int
    rewrapped_key_id: str
    plaintext_preserved: bool
    cross_order_blocked: bool


class LocalMultiKeyKmsProvider:
    """다중 버전 마스터 키(KEK)를 보관하고 키 회전 및 무중단 과거 버전 복호화를 지원한다."""

    def __init__(self, initial_key: bytes | None = None, *, initial_key_id: str = "kms-kek-v1"):
        key = initial_key or AESGCM.generate_key(bit_length=256)
        if len(key) != 32:
            raise ValueError("KMS 마스터 키는 256비트(32바이트)여야 합니다.")
        self._keys: dict[str, bytes] = {initial_key_id: key}
        self._version_seq = 1
        self.active_key_id = initial_key_id

    @property
    def key_ids(self) -> list[str]:
        return list(self._keys.keys())

    def rotate_key(self, new_key_id: str | None = None, *, new_key: bytes | None = None) -> str:
        """새 마스터 키 버전을 생성해 활성 키로 승격하되 이전 버전 키는 복호화용으로 보존한다."""
        self._version_seq += 1
        kid = new_key_id or f"kms-kek-v{self._version_seq}"
        if kid in self._keys:
            raise ValueError(f"이미 존재하는 KMS 키 ID입니다: {kid}")
        key = new_key or AESGCM.generate_key(bit_length=256)
        if len(key) != 32:
            raise ValueError("KMS 마스터 키는 256비트(32바이트)여야 합니다.")
        self._keys[kid] = key
        self.active_key_id = kid
        return kid

    def wrap_dek(self, dek: bytes, context: bytes, *, key_id: str | None = None) -> tuple[str, bytes]:
        kid = key_id or self.active_key_id
        kek = self._keys.get(kid)
        if kek is None:
            raise KeyError(f"알 수 없는 KMS 키 ID: {kid}")
        nonce = os.urandom(12)
        return kid, nonce + AESGCM(kek).encrypt(nonce, dek, context)

    def unwrap_dek(self, wrapped: bytes, context: bytes, *, key_id: str) -> bytes:
        kek = self._keys.get(key_id)
        if kek is None:
            raise KeyError(f"복호화할 KMS 키 버전을 찾을 수 없습니다: {key_id}")
        return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], context)

    def rewrap_dek(self, wrapped: bytes, context: bytes, *, source_key_id: str) -> tuple[str, bytes]:
        """구버전 KEK로 감싼 DEK만 풀어 최신 KEK로 재래핑한다 (본문 평문 미노출)."""
        dek = self.unwrap_dek(wrapped, context, key_id=source_key_id)
        return self.wrap_dek(dek, context, key_id=self.active_key_id)


class VaultTransitKmsAdapter:
    """HashiCorp Vault Transit Engine (`/v1/transit/...`) 연동 어댑터."""

    def __init__(
        self,
        *,
        vault_addr: str,
        token: str,
        key_name: str = "fcc-order-pii",
        mount_point: str = "transit",
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self._base = f"{vault_addr.rstrip('/')}/v1/{mount_point.strip('/')}"
        self._key_name = key_name
        self._headers = {"X-Vault-Token": token, "Accept": "application/json"}
        self._timeout = timeout
        self._transport = transport

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.05, max=0.5),
        retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
        reraise=True,
    )
    def _post(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(timeout=self._timeout, headers=self._headers, transport=self._transport) as client:
            resp = client.post(f"{self._base}/{action}/{self._key_name}", json=payload)
            if resp.status_code >= 500 or resp.status_code == 429:
                resp.raise_for_status()
            if resp.status_code >= 400:
                raise RuntimeError(f"Vault Transit 오류 ({resp.status_code}): {resp.text[:200]}")
            return resp.json().get("data", {})

    def encrypt_bytes(self, plaintext: bytes, *, context: bytes) -> str:
        data = self._post(
            "encrypt",
            {
                "plaintext": base64.b64encode(plaintext).decode("ascii"),
                "context": base64.b64encode(context).decode("ascii"),
            },
        )
        return str(data["ciphertext"])

    def decrypt_bytes(self, ciphertext: str, *, context: bytes) -> bytes:
        data = self._post(
            "decrypt",
            {
                "ciphertext": ciphertext,
                "context": base64.b64encode(context).decode("ascii"),
            },
        )
        return base64.b64decode(data["plaintext"])

    def rewrap_ciphertext(self, ciphertext: str, *, context: bytes) -> str:
        data = self._post(
            "rewrap",
            {
                "ciphertext": ciphertext,
                "context": base64.b64encode(context).decode("ascii"),
            },
        )
        return str(data["ciphertext"])


class RotatingEnvelopeCipher:
    """키 회전을 지원하는 주문 PII 봉투 암호화 매니저."""

    def __init__(self, kms: LocalMultiKeyKmsProvider | None = None):
        self.kms = kms or LocalMultiKeyKmsProvider()

    def seal(
        self,
        plaintext: str,
        *,
        buyer_id: str,
        order_id: str,
        field_purpose: str,
    ) -> EncryptedEnvelope:
        aad = _build_aad(buyer_id, order_id, field_purpose)
        dek = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad)
        key_id, wrapped_dek = self.kms.wrap_dek(dek, aad)
        return EncryptedEnvelope(
            key_id=key_id,
            wrapped_dek_b64=base64.b64encode(wrapped_dek).decode("ascii"),
            nonce_b64=base64.b64encode(nonce).decode("ascii"),
            ciphertext_b64=base64.b64encode(ciphertext).decode("ascii"),
        )

    def open(
        self,
        envelope: EncryptedEnvelope,
        *,
        buyer_id: str,
        order_id: str,
        field_purpose: str,
    ) -> str:
        aad = _build_aad(buyer_id, order_id, field_purpose)
        wrapped_dek = base64.b64decode(envelope.wrapped_dek_b64)
        nonce = base64.b64decode(envelope.nonce_b64)
        ciphertext = base64.b64decode(envelope.ciphertext_b64)
        dek = self.kms.unwrap_dek(wrapped_dek, aad, key_id=envelope.key_id)
        return AESGCM(dek).decrypt(nonce, ciphertext, aad).decode("utf-8")

    def rewrap(
        self,
        envelope: EncryptedEnvelope,
        *,
        buyer_id: str,
        order_id: str,
        field_purpose: str,
    ) -> EncryptedEnvelope:
        """본문 암호문은 건드리지 않고 DEK 래핑만 최신 활성 KEK 버전으로 승격한다."""
        aad = _build_aad(buyer_id, order_id, field_purpose)
        wrapped_dek = base64.b64decode(envelope.wrapped_dek_b64)
        new_key_id, new_wrapped = self.kms.rewrap_dek(wrapped_dek, aad, source_key_id=envelope.key_id)
        return envelope.model_copy(
            update={
                "key_id": new_key_id,
                "wrapped_dek_b64": base64.b64encode(new_wrapped).decode("ascii"),
            }
        )


def run_kms_rotation_demo() -> KmsRotationSummary:
    """v1 봉투 암호화 → v2 키 회전 → DEK 재래핑 → 타 주문 복사 차단을 일괄 검증한다."""
    from cryptography.exceptions import InvalidTag

    cipher = RotatingEnvelopeCipher()
    prev_kid = cipher.kms.active_key_id
    sample_pccc = "P260123456789"
    env_v1 = cipher.seal(sample_pccc, buyer_id="buyer-1", order_id="ord-100", field_purpose="customs_pccc")
    new_kid = cipher.kms.rotate_key()
    # 회전 후에도 v1 암호문은 무중단 복호화 가능해야 한다.
    assert cipher.open(env_v1, buyer_id="buyer-1", order_id="ord-100", field_purpose="customs_pccc") == sample_pccc
    env_v2 = cipher.rewrap(env_v1, buyer_id="buyer-1", order_id="ord-100", field_purpose="customs_pccc")
    plain_v2 = cipher.open(env_v2, buyer_id="buyer-1", order_id="ord-100", field_purpose="customs_pccc")

    cross_blocked = False
    try:
        cipher.open(env_v2, buyer_id="buyer-1", order_id="ord-999", field_purpose="customs_pccc")
    except InvalidTag:
        cross_blocked = True

    return KmsRotationSummary(
        previous_key_id=prev_kid,
        active_key_id=new_kid,
        total_versions=len(cipher.kms.key_ids),
        rewrapped_key_id=env_v2.key_id,
        plaintext_preserved=(plain_v2 == sample_pccc and env_v2.ciphertext_b64 == env_v1.ciphertext_b64),
        cross_order_blocked=cross_blocked,
    )

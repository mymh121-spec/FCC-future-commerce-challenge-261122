"""결제대행사(PG) 및 온체인 스테이블코인 영수증 검증 어댑터.

- MockPaymentGateway: 정상 승인, 응답 지연(타임아웃 후 실제 승인), 추가 인증(3DS/OTP), 거절, 부분 환불 재현
- TossPaymentsAdapter: 토스페이먼츠 v2 테스트/운영 REST API 인터페이스 (Idempotency-Key 지원)
- verify_erc20_transfer_receipt: Base Sepolia / EVM JSON-RPC eth_getTransactionReceipt 검증
"""

from __future__ import annotations

import base64
import os
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, Field

ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
BASE_SEPOLIA_USDC = "0x036cbd53842c5426634e7929541ec2318f3dcf7e"


class PgOutcome(str, Enum):
    APPROVED = "approved"
    DECLINED = "declined"
    TIMEOUT = "timeout"
    ADDITIONAL_AUTH_REQUIRED = "additional_auth_required"
    NOT_FOUND = "not_found"


class PgChargeResult(BaseModel):
    provider: str
    outcome: PgOutcome
    tx_id: str | None = None
    idempotency_key: str
    amount_minor: int
    currency: str
    auth_redirect_url: str | None = None
    message: str = ""


class PgRefundResult(BaseModel):
    provider: str
    tx_id: str
    refund_tx_id: str
    refunded_minor: int
    currency: str
    succeeded: bool
    message: str = ""


class PgDebugEvent(BaseModel):
    """가상 PG 요청·응답 디버깅 추적 이벤트."""

    seq: int
    timestamp: str
    action: str  # charge | query_transaction | complete_auth | refund
    order_id: str | None = None
    attempt_id: str | None = None
    idempotency_key: str | None = None
    tx_id: str | None = None
    amount_minor: int = 0
    currency: str = "KRW"
    behavior: str = "approve"
    outcome: str = ""
    succeeded: bool = True
    message: str = ""


class PaymentGateway(Protocol):
    provider_name: str

    def charge(
        self,
        *,
        attempt_id: str,
        idempotency_key: str,
        amount_minor: int,
        currency: str,
        payment_method: str,
        order_id: str,
    ) -> PgChargeResult: ...

    def query_transaction(self, *, idempotency_key: str, tx_id: str | None = None) -> PgChargeResult: ...

    def refund(self, *, tx_id: str, amount_minor: int, currency: str, reason: str) -> PgRefundResult: ...


class MockPaymentGateway:
    """네트워크나 가맹점 키 없이 모든 장애·멱등성 시나리오를 결정적으로 검증하는 로컬 모의 PG."""

    def __init__(self, provider_name: str = "mock_toss_pg"):
        self.provider_name = provider_name
        # approve | timeout_after_charge | timeout_before_charge | decline | require_auth
        self.next_behavior: str = "approve"
        # succeed | fail
        self.next_refund_behavior: str = "succeed"
        self._records_by_idem: dict[str, PgChargeResult] = {}
        self._records_by_tx: dict[str, PgChargeResult] = {}
        self.charge_call_count: int = 0
        self.refunds: list[PgRefundResult] = []
        self.debug_trace: list[PgDebugEvent] = []

    def _log_debug(
        self,
        *,
        action: str,
        order_id: str | None = None,
        attempt_id: str | None = None,
        idempotency_key: str | None = None,
        tx_id: str | None = None,
        amount_minor: int = 0,
        currency: str = "KRW",
        behavior: str = "",
        outcome: str = "",
        succeeded: bool = True,
        message: str = "",
    ) -> None:
        self.debug_trace.append(
            PgDebugEvent(
                seq=len(self.debug_trace) + 1,
                timestamp=datetime.now(timezone.utc).isoformat(),
                action=action,
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=tx_id,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=outcome,
                succeeded=succeeded,
                message=message,
            )
        )

    def get_debug_trace(self, *, order_id: str | None = None) -> list[dict[str, Any]]:
        events = self.debug_trace
        if order_id is not None:
            events = [e for e in events if e.order_id == order_id]
        return [e.model_dump(mode="json") for e in events]

    def clear_debug_trace(self) -> None:
        self.debug_trace.clear()

    def charge(
        self,
        *,
        attempt_id: str,
        idempotency_key: str,
        amount_minor: int,
        currency: str,
        payment_method: str,
        order_id: str,
    ) -> PgChargeResult:
        self.charge_call_count += 1
        # 같은 멱등성 키 재요청은 새 과금 없이 기존 거래 결과를 반환한다.
        if idempotency_key in self._records_by_idem:
            cached = self._records_by_idem[idempotency_key]
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=cached.tx_id,
                amount_minor=amount_minor,
                currency=currency,
                behavior="idempotent_replay",
                outcome=cached.outcome.value,
                succeeded=cached.outcome == PgOutcome.APPROVED,
                message="동일 멱등성 키 캐시 응답 반환(중복 과금 차단)",
            )
            return cached

        behavior = self.next_behavior
        if behavior == "decline":
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.DECLINED,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                message="카드 한도 초과 또는 결제 거절",
            )
            self._records_by_idem[idempotency_key] = res
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        if behavior == "require_auth":
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.ADDITIONAL_AUTH_REQUIRED,
                tx_id=f"auth_{uuid4().hex[:10]}",
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                auth_redirect_url=f"https://pg.example.test/3ds/{attempt_id}",
                message="추가 본인 인증(OTP/3DS)이 필요합니다.",
            )
            self._records_by_idem[idempotency_key] = res
            self._records_by_tx[res.tx_id or ""] = res
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=res.tx_id,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        if behavior == "timeout_after_charge":
            # PG 내부에서는 실제 승인되었으나 클라이언트 응답만 유실된 장애 시뮬레이션
            settled = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.APPROVED,
                tx_id=f"tx_{uuid4().hex[:12]}",
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                message="PG 승인 완료(응답 유실 후 조회로 확인)",
            )
            self._records_by_idem[idempotency_key] = settled
            self._records_by_tx[settled.tx_id or ""] = settled
            timeout_res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.TIMEOUT,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                message="결제 응답 시간 초과 — 거래 상태 조회 필요",
            )
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=settled.tx_id,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=timeout_res.outcome.value,
                succeeded=False,
                message="PG 내부 승인 완료 후 응답 유실 시뮬레이션",
            )
            return timeout_res

        if behavior == "timeout_before_charge":
            timeout_res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.TIMEOUT,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                message="PG 도달 전 네트워크 시간 초과",
            )
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=timeout_res.outcome.value,
                succeeded=False,
                message=timeout_res.message,
            )
            return timeout_res

        res = PgChargeResult(
            provider=self.provider_name,
            outcome=PgOutcome.APPROVED,
            tx_id=f"tx_{uuid4().hex[:12]}",
            idempotency_key=idempotency_key,
            amount_minor=amount_minor,
            currency=currency,
            message="결제 승인 완료",
        )
        self._records_by_idem[idempotency_key] = res
        self._records_by_tx[res.tx_id or ""] = res
        self._log_debug(
            action="charge",
            order_id=order_id,
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            tx_id=res.tx_id,
            amount_minor=amount_minor,
            currency=currency,
            behavior=behavior,
            outcome=res.outcome.value,
            succeeded=True,
            message=res.message,
        )
        return res

    def complete_auth(self, *, tx_id: str, approve: bool = True) -> PgChargeResult:
        """3DS/OTP 추가 인증 완료(승인 또는 거절)를 모의 PG 내부 상태에 반영한다."""
        existing = self._records_by_tx.get(tx_id)
        if existing is None:
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.NOT_FOUND,
                idempotency_key="",
                amount_minor=0,
                currency="KRW",
                message=f"추가 인증 대기 거래({tx_id})를 찾을 수 없습니다.",
            )
            self._log_debug(
                action="complete_auth",
                tx_id=tx_id,
                behavior="approve" if approve else "decline",
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        if approve:
            settled_tx = f"tx_{uuid4().hex[:12]}"
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.APPROVED,
                tx_id=settled_tx,
                idempotency_key=existing.idempotency_key,
                amount_minor=existing.amount_minor,
                currency=existing.currency,
                message="추가 본인 인증(3DS/OTP) 완료 및 결제 승인",
            )
            self._records_by_idem[existing.idempotency_key] = res
            self._records_by_tx[tx_id] = res
            self._records_by_tx[settled_tx] = res
        else:
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.DECLINED,
                tx_id=tx_id,
                idempotency_key=existing.idempotency_key,
                amount_minor=existing.amount_minor,
                currency=existing.currency,
                message="추가 본인 인증(3DS/OTP) 실패 또는 사용자 취소",
            )
            self._records_by_idem[existing.idempotency_key] = res
            self._records_by_tx[tx_id] = res

        self._log_debug(
            action="complete_auth",
            idempotency_key=res.idempotency_key,
            tx_id=res.tx_id,
            amount_minor=res.amount_minor,
            currency=res.currency,
            behavior="approve" if approve else "decline",
            outcome=res.outcome.value,
            succeeded=approve,
            message=res.message,
        )
        return res

    def query_transaction(self, *, idempotency_key: str, tx_id: str | None = None) -> PgChargeResult:
        if idempotency_key in self._records_by_idem:
            res = self._records_by_idem[idempotency_key]
        elif tx_id and tx_id in self._records_by_tx:
            res = self._records_by_tx[tx_id]
        else:
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.NOT_FOUND,
                idempotency_key=idempotency_key,
                amount_minor=0,
                currency="KRW",
                message="해당 멱등성 키의 결제 기록이 PG에 없습니다.",
            )
        self._log_debug(
            action="query_transaction",
            idempotency_key=idempotency_key,
            tx_id=res.tx_id or tx_id,
            amount_minor=res.amount_minor,
            currency=res.currency,
            behavior="query",
            outcome=res.outcome.value,
            succeeded=res.outcome == PgOutcome.APPROVED,
            message=res.message,
        )
        return res

    def refund(self, *, tx_id: str, amount_minor: int, currency: str, reason: str) -> PgRefundResult:
        fail_now = self.next_refund_behavior == "fail"
        res = PgRefundResult(
            provider=self.provider_name,
            tx_id=tx_id,
            refund_tx_id="" if fail_now else f"rf_{uuid4().hex[:10]}",
            refunded_minor=0 if fail_now else amount_minor,
            currency=currency,
            succeeded=not fail_now,
            message=f"모의 PG 환불 실패 시뮬레이션 ({reason})" if fail_now else f"환불 완료 ({reason})",
        )
        self.refunds.append(res)
        self._log_debug(
            action="refund",
            tx_id=tx_id,
            amount_minor=amount_minor,
            currency=currency,
            behavior=self.next_refund_behavior,
            outcome="failed" if fail_now else "refunded",
            succeeded=res.succeeded,
            message=res.message,
        )
        return res


class MockOnchainTxRecord(BaseModel):
    """가상 온체인 스테이블코인 거래·환불 영수증 및 검증 스냅샷."""

    tx_hash: str
    kind: str  # payment | refund
    order_id: str | None = None
    attempt_id: str | None = None
    idempotency_key: str | None = None
    chain: str
    token_symbol: str
    contract_address: str
    sender: str
    recipient: str
    amount_minor: int
    expected_amount_raw: int
    block_number: int
    latest_block_number: int
    receipt: dict[str, Any]
    verification: dict[str, Any]


class MockStablecoinGateway:
    """USDC·USDT·EURC·JPYC 멀티체인 가상 온체인 결제·검증·역송금 환불 시뮬레이터.

    실제 블록체인 RPC나 지갑 개인키 없이 표준 ERC-20 Transfer 영수증을 생성하고,
    `fcc_commerce.onchain_verifier.verify_onchain_receipt`로 동일하게 검증한다.
    """

    DEFAULT_BUYER_WALLET = "0x111111111111111111111111111111111111aaaa"
    DEFAULT_MERCHANT_WALLET = "0x222222222222222222222222222222222222bbbb"
    WRONG_CONTRACT = "0xdeaddeaddeaddeaddeaddeaddeaddeaddeaddead"
    WRONG_RECIPIENT = "0x000000000000000000000000000000000000beef"

    def __init__(self, provider_name: str = "mock_evm_stablecoin"):
        self.provider_name = provider_name
        # approve | confirmed | pending_confirmations | timeout_after_charge | timeout_before_charge
        # | reverted | decline | underpaid | wrong_contract | wrong_recipient | require_auth
        self.next_behavior: str = "approve"
        # succeed | fail
        self.next_refund_behavior: str = "succeed"
        self.next_chain: str | None = None
        self.buyer_wallet: str = self.DEFAULT_BUYER_WALLET
        self.merchant_wallet: str = self.DEFAULT_MERCHANT_WALLET
        self.block_numbers: dict[str, int] = {
            "base_sepolia": 20_000_000,
            "base": 25_000_000,
            "polygon": 65_000_000,
            "ethereum": 21_500_000,
        }
        self._records_by_idem: dict[str, PgChargeResult] = {}
        self._records_by_tx: dict[str, PgChargeResult] = {}
        self._pending_auth: dict[str, dict[str, Any]] = {}
        self._onchain_by_tx: dict[str, MockOnchainTxRecord] = {}
        self._onchain_by_idem: dict[str, MockOnchainTxRecord] = {}
        self.charge_call_count: int = 0
        self.refunds: list[PgRefundResult] = []
        self.debug_trace: list[PgDebugEvent] = []

    def _log_debug(
        self,
        *,
        action: str,
        order_id: str | None = None,
        attempt_id: str | None = None,
        idempotency_key: str | None = None,
        tx_id: str | None = None,
        amount_minor: int = 0,
        currency: str = "USDC",
        behavior: str = "",
        outcome: str = "",
        succeeded: bool = True,
        message: str = "",
    ) -> None:
        self.debug_trace.append(
            PgDebugEvent(
                seq=len(self.debug_trace) + 1,
                timestamp=datetime.now(timezone.utc).isoformat(),
                action=action,
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=tx_id,
                amount_minor=amount_minor,
                currency=currency,
                behavior=behavior,
                outcome=outcome,
                succeeded=succeeded,
                message=message,
            )
        )

    def get_debug_trace(self, *, order_id: str | None = None) -> list[dict[str, Any]]:
        events = self.debug_trace
        if order_id is not None:
            events = [e for e in events if e.order_id == order_id]
        return [e.model_dump(mode="json") for e in events]

    def clear_debug_trace(self) -> None:
        self.debug_trace.clear()

    def resolve_chain(self, currency: str, payment_method: str = "") -> str:
        from fcc_commerce.onchain_verifier import STABLECOIN_CONTRACTS, default_chain_for_token

        sym = currency.strip().upper()
        if self.next_chain:
            cand = self.next_chain.strip().lower().replace("-", "_")
            if (cand, sym) in STABLECOIN_CONTRACTS:
                return cand
        pm = (payment_method or "").strip().lower().replace("-", "_")
        for chain in ("base_sepolia", "polygon", "ethereum", "base"):
            if chain in pm and (chain, sym) in STABLECOIN_CONTRACTS:
                return chain
        return default_chain_for_token(sym)

    def advance_blocks(self, chain: str, blocks: int = 5) -> int:
        """가상 EVM 체인의 최신 블록 번호를 전진시켜 컨펌 대기를 해소한다."""
        chain_key = chain.strip().lower().replace("-", "_")
        step = max(1, int(blocks))
        self.block_numbers[chain_key] = self.block_numbers.get(chain_key, 10_000_000) + step
        new_height = self.block_numbers[chain_key]
        self._log_debug(
            action="advance_blocks",
            currency=chain_key.upper(),
            behavior=f"+{step}_blocks",
            outcome="mined",
            succeeded=True,
            message=f"{chain_key} 가상 블록 전진 (+{step} → #{new_height})",
        )
        return new_height

    def get_onchain_records(
        self,
        *,
        order_id: str | None = None,
        tx_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        items = list(self._onchain_by_tx.values())
        if order_id is not None:
            items = [r for r in items if r.order_id == order_id]
        if tx_hash is not None:
            items = [r for r in items if r.tx_hash == tx_hash]
        return [r.model_dump(mode="json") for r in items]

    def _broadcast_and_verify(
        self,
        *,
        kind: str,
        order_id: str | None,
        attempt_id: str | None,
        idempotency_key: str | None,
        chain: str,
        token_symbol: str,
        sender: str,
        recipient: str,
        amount_minor: int,
        behavior: str,
    ) -> tuple[MockOnchainTxRecord, Any]:
        from fcc_commerce.onchain_verifier import (
            STABLECOIN_CONTRACTS,
            build_mock_erc20_receipt,
            order_minor_to_onchain_raw,
            verify_onchain_receipt,
        )

        spec = STABLECOIN_CONTRACTS[(chain, token_symbol)]
        expected_raw = order_minor_to_onchain_raw(amount_minor, token_symbol, chain)
        tx_hash = "0x" + uuid4().hex + uuid4().hex

        self.block_numbers[chain] = self.block_numbers.get(chain, 10_000_000) + 1
        tx_block = self.block_numbers[chain]

        receipt_contract = self.WRONG_CONTRACT if behavior == "wrong_contract" else spec.contract_address
        receipt_recipient = self.WRONG_RECIPIENT if behavior == "wrong_recipient" else recipient
        receipt_amount = max(0, expected_raw - 1) if behavior == "underpaid" else expected_raw
        receipt_succeeded = behavior not in ("reverted", "decline", "fail")

        if behavior in ("approve", "confirmed", "succeed"):
            self.block_numbers[chain] = tx_block + max(0, spec.default_min_confirmations - 1)
        latest_block = self.block_numbers[chain]

        receipt = build_mock_erc20_receipt(
            tx_hash=tx_hash,
            contract_address=receipt_contract,
            sender=sender,
            recipient=receipt_recipient,
            amount_raw=receipt_amount,
            block_number=tx_block,
            succeeded=receipt_succeeded,
        )
        verification = verify_onchain_receipt(
            receipt,
            chain=chain,
            token_symbol=token_symbol,
            expected_recipient=recipient,
            expected_amount_raw=expected_raw,
            latest_block_number=latest_block,
            expected_sender=sender,
        )
        rec = MockOnchainTxRecord(
            tx_hash=tx_hash,
            kind=kind,
            order_id=order_id,
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            chain=chain,
            token_symbol=token_symbol,
            contract_address=spec.contract_address,
            sender=sender,
            recipient=recipient,
            amount_minor=amount_minor,
            expected_amount_raw=expected_raw,
            block_number=tx_block,
            latest_block_number=latest_block,
            receipt=receipt,
            verification=verification.model_dump(mode="json"),
        )
        self._onchain_by_tx[tx_hash] = rec
        if idempotency_key:
            self._onchain_by_idem[idempotency_key] = rec
        return rec, verification

    def charge(
        self,
        *,
        attempt_id: str,
        idempotency_key: str,
        amount_minor: int,
        currency: str,
        payment_method: str,
        order_id: str,
    ) -> PgChargeResult:
        self.charge_call_count += 1
        sym = currency.strip().upper()
        if idempotency_key in self._records_by_idem:
            cached = self._records_by_idem[idempotency_key]
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=cached.tx_id,
                amount_minor=amount_minor,
                currency=sym,
                behavior="idempotent_replay",
                outcome=cached.outcome.value,
                succeeded=cached.outcome == PgOutcome.APPROVED,
                message="동일 멱등성 키 온체인 캐시 응답 반환(중복 송금 차단)",
            )
            return cached

        chain = self.resolve_chain(sym, payment_method)
        behavior = self.next_behavior

        if behavior == "timeout_before_charge":
            timeout_res = PgChargeResult(
                provider=f"{self.provider_name}:{chain}",
                outcome=PgOutcome.TIMEOUT,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                message=f"{chain} RPC 브로드캐스트 전 시간 초과 — 멤풀 미전파",
            )
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                behavior=behavior,
                outcome=timeout_res.outcome.value,
                succeeded=False,
                message=timeout_res.message,
            )
            return timeout_res

        if behavior == "require_auth":
            auth_id = f"wsig_{uuid4().hex[:10]}"
            res = PgChargeResult(
                provider=f"{self.provider_name}:{chain}",
                outcome=PgOutcome.ADDITIONAL_AUTH_REQUIRED,
                tx_id=auth_id,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                auth_redirect_url=f"wallet://sign/{chain}/{sym}/{attempt_id}",
                message=f"{chain} 지갑 서명(ERC-20 {sym} 전송 승인)이 필요합니다.",
            )
            self._records_by_idem[idempotency_key] = res
            self._records_by_tx[auth_id] = res
            self._pending_auth[auth_id] = {
                "order_id": order_id,
                "attempt_id": attempt_id,
                "idempotency_key": idempotency_key,
                "chain": chain,
                "token_symbol": sym,
                "amount_minor": amount_minor,
            }
            self._log_debug(
                action="charge",
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                tx_id=auth_id,
                amount_minor=amount_minor,
                currency=sym,
                behavior=behavior,
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        rec, verification = self._broadcast_and_verify(
            kind="payment",
            order_id=order_id,
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            chain=chain,
            token_symbol=sym,
            sender=self.buyer_wallet,
            recipient=self.merchant_wallet,
            amount_minor=amount_minor,
            behavior=behavior,
        )

        if verification.status == "CONFIRMED":
            res = PgChargeResult(
                provider=f"{self.provider_name}:{chain}",
                outcome=PgOutcome.APPROVED,
                tx_id=rec.tx_hash,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                message=verification.reasons[0] if verification.reasons else "온체인 스테이블코인 결제 확정",
            )
            self._records_by_idem[idempotency_key] = res
            self._records_by_tx[rec.tx_hash] = res
        elif verification.status == "PENDING_CONFIRMATIONS":
            res = PgChargeResult(
                provider=f"{self.provider_name}:{chain}",
                outcome=PgOutcome.TIMEOUT,
                tx_id=rec.tx_hash,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                message=(
                    f"{chain} {sym} 송금 접수({rec.tx_hash[:14]}...) — "
                    f"컨펌 대기 중 ({verification.confirmations}/{verification.required_confirmations})"
                ),
            )
            # 멱등성 캐시에는 넣지 않고 _onchain_by_idem에 보관해 query_transaction이 최신 블록으로 재검증하게 한다.
        else:
            reason_txt = "; ".join(verification.reasons) or "온체인 영수증 검증 실패"
            res = PgChargeResult(
                provider=f"{self.provider_name}:{chain}",
                outcome=PgOutcome.DECLINED,
                tx_id=rec.tx_hash,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=sym,
                message=f"[{behavior}] {reason_txt}",
            )
            self._records_by_idem[idempotency_key] = res
            self._records_by_tx[rec.tx_hash] = res

        self._log_debug(
            action="charge",
            order_id=order_id,
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            tx_id=rec.tx_hash,
            amount_minor=amount_minor,
            currency=sym,
            behavior=f"{chain}:{behavior}",
            outcome=verification.status.lower(),
            succeeded=res.outcome == PgOutcome.APPROVED,
            message=res.message,
        )
        return res

    def complete_auth(self, *, tx_id: str, approve: bool = True) -> PgChargeResult:
        """지갑 서명 승인(또는 거절)을 반영해 가상 온체인 ERC-20 전송을 실행·검증한다."""
        ctx = self._pending_auth.pop(tx_id, None)
        existing = self._records_by_tx.get(tx_id)
        if ctx is None or existing is None:
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.NOT_FOUND,
                idempotency_key="",
                amount_minor=0,
                currency="USDC",
                message=f"지갑 서명 대기 거래({tx_id})를 찾을 수 없습니다.",
            )
            self._log_debug(
                action="complete_auth",
                tx_id=tx_id,
                behavior="approve" if approve else "decline",
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        if not approve:
            res = PgChargeResult(
                provider=existing.provider,
                outcome=PgOutcome.DECLINED,
                tx_id=tx_id,
                idempotency_key=ctx["idempotency_key"],
                amount_minor=ctx["amount_minor"],
                currency=ctx["token_symbol"],
                message="사용자가 지갑 서명을 거절했습니다.",
            )
            self._records_by_idem[ctx["idempotency_key"]] = res
            self._records_by_tx[tx_id] = res
            self._log_debug(
                action="complete_auth",
                order_id=ctx["order_id"],
                attempt_id=ctx["attempt_id"],
                idempotency_key=ctx["idempotency_key"],
                tx_id=tx_id,
                amount_minor=ctx["amount_minor"],
                currency=ctx["token_symbol"],
                behavior="wallet_reject",
                outcome=res.outcome.value,
                succeeded=False,
                message=res.message,
            )
            return res

        rec, verification = self._broadcast_and_verify(
            kind="payment",
            order_id=ctx["order_id"],
            attempt_id=ctx["attempt_id"],
            idempotency_key=ctx["idempotency_key"],
            chain=ctx["chain"],
            token_symbol=ctx["token_symbol"],
            sender=self.buyer_wallet,
            recipient=self.merchant_wallet,
            amount_minor=ctx["amount_minor"],
            behavior="confirmed",
        )
        res = PgChargeResult(
            provider=f"{self.provider_name}:{ctx['chain']}",
            outcome=PgOutcome.APPROVED,
            tx_id=rec.tx_hash,
            idempotency_key=ctx["idempotency_key"],
            amount_minor=ctx["amount_minor"],
            currency=ctx["token_symbol"],
            message=f"지갑 서명 완료 · {verification.reasons[0]}",
        )
        self._records_by_idem[ctx["idempotency_key"]] = res
        self._records_by_tx[tx_id] = res
        self._records_by_tx[rec.tx_hash] = res
        self._log_debug(
            action="complete_auth",
            order_id=ctx["order_id"],
            attempt_id=ctx["attempt_id"],
            idempotency_key=ctx["idempotency_key"],
            tx_id=rec.tx_hash,
            amount_minor=ctx["amount_minor"],
            currency=ctx["token_symbol"],
            behavior=f"{ctx['chain']}:wallet_signed",
            outcome="confirmed",
            succeeded=True,
            message=res.message,
        )
        return res

    def query_transaction(self, *, idempotency_key: str, tx_id: str | None = None) -> PgChargeResult:
        """최신 가상 블록 높이를 기준으로 ERC-20 영수증 컨펌 깊이를 재검증한다."""
        from fcc_commerce.onchain_verifier import verify_onchain_receipt

        rec = self._onchain_by_idem.get(idempotency_key)
        if rec is None and tx_id:
            rec = self._onchain_by_tx.get(tx_id)

        if rec is not None:
            latest_block = self.block_numbers.get(rec.chain, rec.block_number)
            verification = verify_onchain_receipt(
                rec.receipt,
                chain=rec.chain,
                token_symbol=rec.token_symbol,
                expected_recipient=rec.recipient,
                expected_amount_raw=rec.expected_amount_raw,
                latest_block_number=latest_block,
                expected_sender=rec.sender,
            )
            rec.latest_block_number = latest_block
            rec.verification = verification.model_dump(mode="json")

            if verification.status == "CONFIRMED":
                res = PgChargeResult(
                    provider=f"{self.provider_name}:{rec.chain}",
                    outcome=PgOutcome.APPROVED,
                    tx_id=rec.tx_hash,
                    idempotency_key=idempotency_key,
                    amount_minor=rec.amount_minor,
                    currency=rec.token_symbol,
                    message=verification.reasons[0] if verification.reasons else "온체인 컨펌 확정",
                )
                self._records_by_idem[idempotency_key] = res
                self._records_by_tx[rec.tx_hash] = res
            elif verification.status == "PENDING_CONFIRMATIONS":
                res = PgChargeResult(
                    provider=f"{self.provider_name}:{rec.chain}",
                    outcome=PgOutcome.TIMEOUT,
                    tx_id=rec.tx_hash,
                    idempotency_key=idempotency_key,
                    amount_minor=rec.amount_minor,
                    currency=rec.token_symbol,
                    message=(
                        f"{rec.chain} 컨펌 수 아직 부족 "
                        f"({verification.confirmations}/{verification.required_confirmations})"
                    ),
                )
            else:
                res = PgChargeResult(
                    provider=f"{self.provider_name}:{rec.chain}",
                    outcome=PgOutcome.DECLINED,
                    tx_id=rec.tx_hash,
                    idempotency_key=idempotency_key,
                    amount_minor=rec.amount_minor,
                    currency=rec.token_symbol,
                    message="; ".join(verification.reasons) or "온체인 검증 실패",
                )
                self._records_by_idem[idempotency_key] = res
                self._records_by_tx[rec.tx_hash] = res
        elif idempotency_key in self._records_by_idem:
            res = self._records_by_idem[idempotency_key]
        else:
            res = PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.NOT_FOUND,
                idempotency_key=idempotency_key,
                amount_minor=0,
                currency="USDC",
                message="온체인 영수증 기록을 찾을 수 없습니다(미전파).",
            )

        self._log_debug(
            action="query_transaction",
            order_id=rec.order_id if rec else None,
            attempt_id=rec.attempt_id if rec else None,
            idempotency_key=idempotency_key,
            tx_id=res.tx_id or tx_id,
            amount_minor=res.amount_minor,
            currency=res.currency,
            behavior=f"{rec.chain}:reverify" if rec else "query",
            outcome=res.outcome.value,
            succeeded=res.outcome == PgOutcome.APPROVED,
            message=res.message,
        )
        return res

    def refund(self, *, tx_id: str, amount_minor: int, currency: str, reason: str) -> PgRefundResult:
        """가상 온체인 역송금(가맹점 지갑 → 구매자 지갑) 영수증을 생성하고 검증한다."""
        sym = currency.strip().upper()
        orig = self._onchain_by_tx.get(tx_id)
        chain = orig.chain if orig else self.resolve_chain(sym)
        merchant = orig.recipient if orig else self.merchant_wallet
        buyer = orig.sender if orig else self.buyer_wallet
        order_id = orig.order_id if orig else None

        fail_now = self.next_refund_behavior == "fail"
        rec, verification = self._broadcast_and_verify(
            kind="refund",
            order_id=order_id,
            attempt_id=None,
            idempotency_key=None,
            chain=chain,
            token_symbol=sym,
            sender=merchant,
            recipient=buyer,
            amount_minor=amount_minor,
            behavior="reverted" if fail_now else "confirmed",
        )
        ok = verification.verified
        res = PgRefundResult(
            provider=f"{self.provider_name}:{chain}",
            tx_id=tx_id,
            refund_tx_id=rec.tx_hash if ok else "",
            refunded_minor=amount_minor if ok else 0,
            currency=sym,
            succeeded=ok,
            message=(
                f"{chain} {sym} 역송금 환불 실패(revert) 시뮬레이션 ({reason})"
                if not ok
                else f"{chain} {sym} 역송금 환불 완료 ({rec.tx_hash[:14]}..., {reason})"
            ),
        )
        self.refunds.append(res)
        self._log_debug(
            action="refund",
            order_id=order_id,
            tx_id=rec.tx_hash,
            amount_minor=amount_minor,
            currency=sym,
            behavior=f"{chain}:{self.next_refund_behavior}",
            outcome="failed" if not ok else "refunded",
            succeeded=ok,
            message=res.message,
        )
        return res


class MultiRailMockGateway:
    """법정통화(MockPaymentGateway)와 스테이블코인(MockStablecoinGateway)을 자동 분기하는 통합 모의 PG."""

    def __init__(
        self,
        fiat_gateway: MockPaymentGateway | None = None,
        stablecoin_gateway: MockStablecoinGateway | None = None,
    ):
        self.fiat = fiat_gateway or MockPaymentGateway()
        self.stablecoin = stablecoin_gateway or MockStablecoinGateway()
        self.provider_name = "mock_multirail_pg"
        self._route_by_idem: dict[str, str] = {}
        self._route_by_tx: dict[str, str] = {}

    @property
    def next_behavior(self) -> str:
        return self.fiat.next_behavior

    @next_behavior.setter
    def next_behavior(self, value: str) -> None:
        self.fiat.next_behavior = value
        self.stablecoin.next_behavior = value

    @property
    def next_refund_behavior(self) -> str:
        return self.fiat.next_refund_behavior

    @next_refund_behavior.setter
    def next_refund_behavior(self, value: str) -> None:
        self.fiat.next_refund_behavior = value
        self.stablecoin.next_refund_behavior = value

    @property
    def next_chain(self) -> str | None:
        return self.stablecoin.next_chain

    @next_chain.setter
    def next_chain(self, value: str | None) -> None:
        self.stablecoin.next_chain = value

    @property
    def charge_call_count(self) -> int:
        return self.fiat.charge_call_count + self.stablecoin.charge_call_count

    @property
    def refunds(self) -> list[PgRefundResult]:
        return [*self.fiat.refunds, *self.stablecoin.refunds]

    @property
    def block_numbers(self) -> dict[str, int]:
        return self.stablecoin.block_numbers

    def _is_stablecoin(self, currency: str, payment_method: str = "") -> bool:
        from fcc_commerce.onchain_verifier import STABLECOIN_SYMBOLS

        if currency.strip().upper() in STABLECOIN_SYMBOLS:
            return True
        pm = (payment_method or "").strip().lower()
        return pm.startswith(("stablecoin", "usdc", "usdt", "eurc", "jpyc"))

    def charge(
        self,
        *,
        attempt_id: str,
        idempotency_key: str,
        amount_minor: int,
        currency: str,
        payment_method: str,
        order_id: str,
    ) -> PgChargeResult:
        use_sc = self._is_stablecoin(currency, payment_method)
        rail = "stablecoin" if use_sc else "fiat"
        self._route_by_idem[idempotency_key] = rail
        gw = self.stablecoin if use_sc else self.fiat
        res = gw.charge(
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            amount_minor=amount_minor,
            currency=currency,
            payment_method=payment_method,
            order_id=order_id,
        )
        if res.tx_id:
            self._route_by_tx[res.tx_id] = rail
        return res

    def complete_auth(self, *, tx_id: str, approve: bool = True) -> PgChargeResult:
        rail = self._route_by_tx.get(tx_id)
        if rail == "stablecoin" or tx_id.startswith("wsig_"):
            res = self.stablecoin.complete_auth(tx_id=tx_id, approve=approve)
            if res.tx_id:
                self._route_by_tx[res.tx_id] = "stablecoin"
            return res
        res = self.fiat.complete_auth(tx_id=tx_id, approve=approve)
        if res.tx_id:
            self._route_by_tx[res.tx_id] = "fiat"
        return res

    def query_transaction(self, *, idempotency_key: str, tx_id: str | None = None) -> PgChargeResult:
        rail = self._route_by_idem.get(idempotency_key) or (self._route_by_tx.get(tx_id) if tx_id else None)
        if rail == "stablecoin" or (tx_id and tx_id.startswith("0x")):
            return self.stablecoin.query_transaction(idempotency_key=idempotency_key, tx_id=tx_id)
        return self.fiat.query_transaction(idempotency_key=idempotency_key, tx_id=tx_id)

    def refund(self, *, tx_id: str, amount_minor: int, currency: str, reason: str) -> PgRefundResult:
        if self._route_by_tx.get(tx_id) == "stablecoin" or self._is_stablecoin(currency) or tx_id.startswith("0x"):
            return self.stablecoin.refund(tx_id=tx_id, amount_minor=amount_minor, currency=currency, reason=reason)
        return self.fiat.refund(tx_id=tx_id, amount_minor=amount_minor, currency=currency, reason=reason)

    def advance_blocks(self, chain: str, blocks: int = 5) -> int:
        return self.stablecoin.advance_blocks(chain, blocks=blocks)

    def get_onchain_records(
        self,
        *,
        order_id: str | None = None,
        tx_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.stablecoin.get_onchain_records(order_id=order_id, tx_hash=tx_hash)

    def get_debug_trace(self, *, order_id: str | None = None) -> list[dict[str, Any]]:
        merged = self.fiat.get_debug_trace(order_id=order_id) + self.stablecoin.get_debug_trace(order_id=order_id)
        merged.sort(key=lambda e: e.get("timestamp", ""))
        for idx, item in enumerate(merged, start=1):
            item["seq"] = idx
        return merged

    def clear_debug_trace(self) -> None:
        self.fiat.clear_debug_trace()
        self.stablecoin.clear_debug_trace()


class TossPaymentsAdapter:
    """토스페이먼츠 v2 테스트/운영 API 클라이언트 (TOSS_SECRET_KEY 환경변수 사용)."""

    provider_name = "tosspayments_v2"

    def __init__(self, secret_key: str | None = None, base_url: str = "https://api.tosspayments.com"):
        self._secret_key = secret_key or os.getenv("TOSS_SECRET_KEY", "")
        self._base_url = base_url.rstrip("/")

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        if not self._secret_key:
            raise ValueError("TOSS_SECRET_KEY 환경변수가 설정되지 않았습니다.")
        token = base64.b64encode(f"{self._secret_key}:".encode()).decode("ascii")
        headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def confirm_payment(
        self,
        *,
        payment_key: str,
        order_id: str,
        amount_krw: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        import httpx

        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                f"{self._base_url}/v1/payments/confirm",
                headers=self._headers(idempotency_key),
                json={"paymentKey": payment_key, "orderId": order_id, "amount": amount_krw},
            )
            resp.raise_for_status()
            return resp.json()

    def cancel_payment(
        self,
        *,
        payment_key: str,
        cancel_reason: str,
        cancel_amount: int | None = None,
    ) -> dict[str, Any]:
        import httpx

        body: dict[str, Any] = {"cancelReason": cancel_reason}
        if cancel_amount is not None:
            body["cancelAmount"] = cancel_amount
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                f"{self._base_url}/v1/payments/{payment_key}/cancel",
                headers=self._headers(),
                json=body,
            )
            resp.raise_for_status()
            return resp.json()


class StripePaymentIntentAdapter:
    """Stripe PaymentIntents v1 REST 어댑터 (`Idempotency-Key` 및 부분/전체 환불 지원)."""

    provider_name = "stripe_v1"

    def __init__(
        self,
        secret_key: str | None = None,
        *,
        base_url: str = "https://api.stripe.com",
        timeout: float = 15.0,
        transport: Any = None,
    ):
        self._secret_key = secret_key or os.getenv("STRIPE_SECRET_KEY", "")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        if not self._secret_key:
            raise ValueError("STRIPE_SECRET_KEY가 설정되어 있지 않습니다.")
        headers = {"Authorization": f"Bearer {self._secret_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def charge(
        self,
        *,
        attempt_id: str,
        idempotency_key: str,
        amount_minor: int,
        currency: str,
        payment_method: str,
        order_id: str,
    ) -> PgChargeResult:
        import httpx

        form = {
            "amount": str(amount_minor),
            "currency": currency.lower(),
            "confirm": "true",
            "payment_method": payment_method,
            "metadata[order_id]": order_id,
            "metadata[attempt_id]": attempt_id,
        }
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            resp = client.post(
                f"{self._base_url}/v1/payment_intents",
                headers=self._headers(idempotency_key),
                data=form,
            )
            if resp.status_code >= 500:
                return PgChargeResult(
                    provider=self.provider_name,
                    outcome=PgOutcome.TIMEOUT,
                    idempotency_key=idempotency_key,
                    amount_minor=amount_minor,
                    currency=currency.upper(),
                    message=f"Stripe 서버 지연 ({resp.status_code}) — 결과 확인 중",
                )
            data = resp.json()
            if resp.status_code >= 400:
                return PgChargeResult(
                    provider=self.provider_name,
                    outcome=PgOutcome.DECLINED,
                    idempotency_key=idempotency_key,
                    amount_minor=amount_minor,
                    currency=currency.upper(),
                    message=str(data.get("error", {}).get("message") or "Stripe 결제 거절"),
                )
            st = str(data.get("status", ""))
            if st == "succeeded":
                return PgChargeResult(
                    provider=self.provider_name,
                    outcome=PgOutcome.APPROVED,
                    tx_id=str(data["id"]),
                    idempotency_key=idempotency_key,
                    amount_minor=amount_minor,
                    currency=currency.upper(),
                    message="Stripe PaymentIntent 승인 완료",
                )
            if st == "requires_action":
                next_act = data.get("next_action", {}).get("redirect_to_url", {})
                return PgChargeResult(
                    provider=self.provider_name,
                    outcome=PgOutcome.ADDITIONAL_AUTH_REQUIRED,
                    tx_id=str(data["id"]),
                    idempotency_key=idempotency_key,
                    amount_minor=amount_minor,
                    currency=currency.upper(),
                    auth_redirect_url=next_act.get("url"),
                    message="Stripe 3DS 추가 인증 필요",
                )
            return PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.TIMEOUT,
                tx_id=str(data.get("id") or "") or None,
                idempotency_key=idempotency_key,
                amount_minor=amount_minor,
                currency=currency.upper(),
                message=f"Stripe 처리 대기 상태({st})",
            )

    def query_transaction(self, *, idempotency_key: str, tx_id: str | None = None) -> PgChargeResult:
        import httpx

        if not tx_id:
            return PgChargeResult(
                provider=self.provider_name,
                outcome=PgOutcome.NOT_FOUND,
                idempotency_key=idempotency_key,
                amount_minor=0,
                currency="USD",
                message="Stripe 조회용 PaymentIntent ID가 없습니다.",
            )
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            resp = client.get(f"{self._base_url}/v1/payment_intents/{tx_id}", headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            st = str(data.get("status", ""))
            outcome = PgOutcome.APPROVED if st == "succeeded" else PgOutcome.TIMEOUT
            return PgChargeResult(
                provider=self.provider_name,
                outcome=outcome,
                tx_id=str(data["id"]),
                idempotency_key=idempotency_key,
                amount_minor=int(data.get("amount", 0)),
                currency=str(data.get("currency", "usd")).upper(),
                message=f"Stripe 상태 조회({st})",
            )

    def refund(self, *, tx_id: str, amount_minor: int, currency: str, reason: str) -> PgRefundResult:
        import httpx

        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            resp = client.post(
                f"{self._base_url}/v1/refunds",
                headers=self._headers(f"rf:{tx_id}:{amount_minor}"),
                data={"payment_intent": tx_id, "amount": str(amount_minor), "metadata[reason]": reason},
            )
            data = resp.json()
            ok = resp.status_code < 400 and data.get("status") in ("succeeded", "pending")
            return PgRefundResult(
                provider=self.provider_name,
                tx_id=tx_id,
                refund_tx_id=str(data.get("id") or ""),
                refunded_minor=amount_minor if ok else 0,
                currency=currency.upper(),
                succeeded=ok,
                message="Stripe 환불 접수 완료" if ok else str(data.get("error", {}).get("message") or "환불 실패"),
            )


class OnChainPaymentVerification(BaseModel):
    verified: bool
    chain: str
    tx_hash: str
    token_contract: str
    expected_recipient: str
    expected_amount_minor: int
    observed_amount_minor: int = 0
    confirmations: int = 0
    reasons: list[str] = Field(default_factory=list)


def verify_erc20_transfer_receipt(
    receipt: dict[str, Any],
    *,
    expected_token_contract: str = BASE_SEPOLIA_USDC,
    expected_recipient: str,
    expected_amount_minor: int,
    latest_block_number: int | None = None,
    min_confirmations: int = 2,
    chain: str = "base-sepolia",
) -> OnChainPaymentVerification:
    """EVM JSON-RPC eth_getTransactionReceipt 응답에서 네트워크·토큰·수취인·수량·확정 여부를 대조한다."""
    tx_hash = str(receipt.get("transactionHash") or "")
    reasons: list[str] = []

    if str(receipt.get("status", "")).lower() != "0x1":
        reasons.append("온체인 트랜잭션 실패 또는 미확정 (status != 0x1)")

    confirmations = 0
    block_hex = receipt.get("blockNumber")
    if isinstance(block_hex, str) and block_hex.startswith("0x") and latest_block_number is not None:
        tx_block = int(block_hex, 16)
        confirmations = max(0, latest_block_number - tx_block + 1)
        if confirmations < min_confirmations:
            reasons.append(f"블록 확정 수 부족 ({confirmations} < {min_confirmations})")

    norm_contract = expected_token_contract.strip().lower()
    norm_recipient = expected_recipient.strip().lower().removeprefix("0x").zfill(64)
    matched_amount = 0

    for log in receipt.get("logs") or []:
        if str(log.get("address") or "").strip().lower() != norm_contract:
            continue
        topics = [str(t).strip().lower() for t in (log.get("topics") or [])]
        if len(topics) < 3 or topics[0] != ERC20_TRANSFER_TOPIC:
            continue
        log_to = topics[2].removeprefix("0x").zfill(64)
        if log_to != norm_recipient:
            continue
        data_hex = str(log.get("data") or "0x0")
        matched_amount += int(data_hex, 16)

    if matched_amount == 0:
        reasons.append("지정된 토큰 계약 및 수취인 주소로의 Transfer 로그가 없습니다.")
    elif matched_amount < expected_amount_minor:
        reasons.append(f"입금 수량 부족 (관측 {matched_amount} < 주문 {expected_amount_minor})")

    return OnChainPaymentVerification(
        verified=len(reasons) == 0,
        chain=chain,
        tx_hash=tx_hash,
        token_contract=norm_contract,
        expected_recipient=expected_recipient,
        expected_amount_minor=expected_amount_minor,
        observed_amount_minor=matched_amount,
        confirmations=confirmations,
        reasons=reasons,
    )

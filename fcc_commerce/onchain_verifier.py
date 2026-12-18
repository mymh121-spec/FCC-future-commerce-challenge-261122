"""멀티체인 ERC-20 스테이블코인(USDC·USDT·EURC·JPYC) 온체인 영수증·ABI 로그·컨펌 깊이 검증기.

- eth_abi가 설치된 경우 표준 ABI 디코더를 사용하고, 미설치 환경에서는 32바이트 EVM 워드 폴백 디코더로 동일하게 검증한다.
- Base / Base Sepolia / Polygon / Ethereum 주요 스테이블코인 공식 컨트랙트와 최소 컨펌 기준을 내장한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

try:
    from eth_abi import decode as _eth_abi_decode  # type: ignore[import-not-found]
except ImportError:
    _eth_abi_decode = None

ERC20_TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


@dataclass(frozen=True)
class TokenContractSpec:
    chain: str
    chain_id: int
    symbol: str
    contract_address: str
    decimals: int
    default_min_confirmations: int


STABLECOIN_SYMBOLS: frozenset[str] = frozenset({"USDC", "USDT", "EURC", "JPYC"})

DEFAULT_CHAIN_BY_TOKEN: dict[str, str] = {
    "USDC": "base_sepolia",
    "USDT": "polygon",
    "EURC": "base",
    "JPYC": "polygon",
}

STABLECOIN_CONTRACTS: dict[tuple[str, str], TokenContractSpec] = {
    ("base_sepolia", "USDC"): TokenContractSpec(
        chain="base_sepolia",
        chain_id=84532,
        symbol="USDC",
        contract_address="0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        decimals=6,
        default_min_confirmations=2,
    ),
    ("base_sepolia", "USDT"): TokenContractSpec(
        chain="base_sepolia",
        chain_id=84532,
        symbol="USDT",
        contract_address="0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb",
        decimals=6,
        default_min_confirmations=2,
    ),
    ("base_sepolia", "EURC"): TokenContractSpec(
        chain="base_sepolia",
        chain_id=84532,
        symbol="EURC",
        contract_address="0x808456652fdb597867f38412077A9182bf77359F",
        decimals=6,
        default_min_confirmations=2,
    ),
    ("base_sepolia", "JPYC"): TokenContractSpec(
        chain="base_sepolia",
        chain_id=84532,
        symbol="JPYC",
        contract_address="0x431D5dfDf1159E57c338646159C6825d94F155F9",
        decimals=18,
        default_min_confirmations=2,
    ),
    ("base", "USDC"): TokenContractSpec(
        chain="base",
        chain_id=8453,
        symbol="USDC",
        contract_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        decimals=6,
        default_min_confirmations=5,
    ),
    ("base", "EURC"): TokenContractSpec(
        chain="base",
        chain_id=8453,
        symbol="EURC",
        contract_address="0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42",
        decimals=6,
        default_min_confirmations=5,
    ),
    ("polygon", "USDC"): TokenContractSpec(
        chain="polygon",
        chain_id=137,
        symbol="USDC",
        contract_address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        decimals=6,
        default_min_confirmations=12,
    ),
    ("polygon", "USDT"): TokenContractSpec(
        chain="polygon",
        chain_id=137,
        symbol="USDT",
        contract_address="0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        decimals=6,
        default_min_confirmations=12,
    ),
    ("polygon", "JPYC"): TokenContractSpec(
        chain="polygon",
        chain_id=137,
        symbol="JPYC",
        contract_address="0xE7C3D8C9a439feDe00D2600032D5dB0Be71C3c29",
        decimals=18,
        default_min_confirmations=12,
    ),
    ("ethereum", "USDC"): TokenContractSpec(
        chain="ethereum",
        chain_id=1,
        symbol="USDC",
        contract_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        decimals=6,
        default_min_confirmations=3,
    ),
    ("ethereum", "USDT"): TokenContractSpec(
        chain="ethereum",
        chain_id=1,
        symbol="USDT",
        contract_address="0xdAC17F958D2ee523a2206206994597C13D831ec7",
        decimals=6,
        default_min_confirmations=3,
    ),
    ("ethereum", "EURC"): TokenContractSpec(
        chain="ethereum",
        chain_id=1,
        symbol="EURC",
        contract_address="0x1aBaEA1f7C830bD89Acc67eC4af516284b1bC33c",
        decimals=6,
        default_min_confirmations=3,
    ),
}


def default_chain_for_token(token_symbol: str) -> str:
    return DEFAULT_CHAIN_BY_TOKEN.get(token_symbol.strip().upper(), "base_sepolia")


def supported_chains_for_token(token_symbol: str) -> list[str]:
    sym = token_symbol.strip().upper()
    return [chain for (chain, token) in STABLECOIN_CONTRACTS if token == sym]


def order_minor_to_onchain_raw(amount_minor: int, token_symbol: str, chain: str) -> int:
    """주문 최소 단위(예: JPYC 0자리, USDC/USDT/EURC 6자리)를 온체인 ERC-20 raw 정수로 변환한다."""
    from fcc_commerce.models import minor_decimals

    sym = token_symbol.strip().upper()
    chain_key = chain.strip().lower()
    spec = STABLECOIN_CONTRACTS.get((chain_key, sym))
    onchain_decimals = spec.decimals if spec is not None else minor_decimals(sym)
    order_decimals = minor_decimals(sym)
    diff = onchain_decimals - order_decimals
    if diff >= 0:
        return int(amount_minor) * (10**diff)
    return int(Decimal(amount_minor) / (Decimal(10) ** (-diff)))


def build_mock_erc20_receipt(
    *,
    tx_hash: str,
    contract_address: str,
    sender: str,
    recipient: str,
    amount_raw: int,
    block_number: int,
    succeeded: bool = True,
) -> dict[str, Any]:
    """로컬 가상 온체인 디버깅용 표준 EVM JSON-RPC eth_getTransactionReceipt 객체를 생성한다."""
    topic_from = "0x" + _norm_addr(sender)[2:].zfill(64)
    topic_to = "0x" + _norm_addr(recipient)[2:].zfill(64)
    data_hex = "0x" + max(0, int(amount_raw)).to_bytes(32, "big").hex()
    logs = (
        [
            {
                "address": _norm_addr(contract_address),
                "topics": [ERC20_TRANSFER_TOPIC0, topic_from, topic_to],
                "data": data_hex,
            }
        ]
        if succeeded
        else []
    )
    return {
        "transactionHash": tx_hash,
        "status": "0x1" if succeeded else "0x0",
        "blockNumber": hex(int(block_number)),
        "logs": logs,
    }


class DecodedErc20Transfer(BaseModel):
    contract_address: str
    sender: str
    recipient: str
    amount_raw: int
    decoder_backend: str


class OnchainVerificationResult(BaseModel):
    verified: bool
    status: str  # CONFIRMED | PENDING_CONFIRMATIONS | FAILED | NOT_FOUND
    chain: str
    token_symbol: str
    tx_hash: str | None = None
    block_number: int | None = None
    confirmations: int = 0
    required_confirmations: int = 1
    matched_transfer: DecodedErc20Transfer | None = None
    human_amount: str | None = None
    reasons: list[str] = Field(default_factory=list)


def _norm_hex_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.startswith(("0x", "0X")):
        return int(s, 16)
    return int(s)


def _norm_addr(addr: str) -> str:
    clean = addr.strip().lower()
    if not clean.startswith("0x"):
        clean = "0x" + clean
    return "0x" + clean[2:].zfill(40)[-40:]


def decode_erc20_transfer_log(log: dict[str, Any]) -> DecodedErc20Transfer | None:
    """EVM 트랜잭션 로그에서 표준 ERC-20 Transfer(address,address,uint256) 이벤트를 디코딩한다."""
    topics = log.get("topics") or []
    if len(topics) < 3:
        return None
    if str(topics[0]).lower() != ERC20_TRANSFER_TOPIC0:
        return None
    data_hex = str(log.get("data") or "0x0").strip()
    raw_bytes = bytes.fromhex(data_hex[2:] if data_hex.startswith(("0x", "0X")) else data_hex)
    if len(raw_bytes) < 32:
        raw_bytes = raw_bytes.rjust(32, b"\x00")

    if _eth_abi_decode is not None:
        (amount_raw,) = _eth_abi_decode(["uint256"], raw_bytes[:32])
        backend = "eth_abi"
    else:
        amount_raw = int.from_bytes(raw_bytes[:32], "big")
        backend = "evm_word_pure_python"

    sender = _norm_addr(str(topics[1])[-40:])
    recipient = _norm_addr(str(topics[2])[-40:])
    contract = _norm_addr(str(log.get("address") or ""))
    return DecodedErc20Transfer(
        contract_address=contract,
        sender=sender,
        recipient=recipient,
        amount_raw=int(amount_raw),
        decoder_backend=backend,
    )


def verify_onchain_receipt(
    receipt: dict[str, Any] | None,
    *,
    chain: str,
    token_symbol: str,
    expected_recipient: str,
    expected_amount_raw: int,
    latest_block_number: int | None = None,
    expected_sender: str | None = None,
    min_confirmations: int | None = None,
    contract_override: str | None = None,
) -> OnchainVerificationResult:
    """트랜잭션 영수증의 성공 여부·컨트랙트·Transfer 금액·수신자·컨펌 깊이를 종합 검증한다."""
    chain_key = chain.strip().lower()
    sym_key = token_symbol.strip().upper()
    spec = STABLECOIN_CONTRACTS.get((chain_key, sym_key))
    if spec is None and not contract_override:
        raise ValueError(f"등록되지 않은 체인/토큰 조합입니다: {chain}/{token_symbol}")

    contract_addr = _norm_addr(contract_override or spec.contract_address)  # type: ignore[union-attr]
    decimals = spec.decimals if spec else 6
    req_confs = min_confirmations if min_confirmations is not None else (spec.default_min_confirmations if spec else 2)

    if not receipt:
        return OnchainVerificationResult(
            verified=False,
            status="NOT_FOUND",
            chain=chain_key,
            token_symbol=sym_key,
            required_confirmations=req_confs,
            reasons=["트랜잭션 영수증이 아직 블록에 포함되지 않았습니다."],
        )

    tx_hash = str(receipt.get("transactionHash") or "") or None
    tx_status = _norm_hex_int(receipt.get("status"))
    block_num = _norm_hex_int(receipt.get("blockNumber"))
    if tx_status != 1:
        return OnchainVerificationResult(
            verified=False,
            status="FAILED",
            chain=chain_key,
            token_symbol=sym_key,
            tx_hash=tx_hash,
            block_number=block_num,
            required_confirmations=req_confs,
            reasons=["온체인 트랜잭션 실행이 실패(revert)했습니다."],
        )

    target_recipient = _norm_addr(expected_recipient)
    target_sender = _norm_addr(expected_sender) if expected_sender else None
    matched: DecodedErc20Transfer | None = None
    for log in receipt.get("logs") or []:
        decoded = decode_erc20_transfer_log(log)
        if decoded is None:
            continue
        if decoded.contract_address != contract_addr:
            continue
        if decoded.recipient != target_recipient:
            continue
        if target_sender and decoded.sender != target_sender:
            continue
        if decoded.amount_raw >= expected_amount_raw:
            matched = decoded
            break

    if matched is None:
        return OnchainVerificationResult(
            verified=False,
            status="FAILED",
            chain=chain_key,
            token_symbol=sym_key,
            tx_hash=tx_hash,
            block_number=block_num,
            required_confirmations=req_confs,
            reasons=["지정 컨트랙트·수신자·결제 금액 조건을 만족하는 ERC-20 Transfer 로그가 없습니다."],
        )

    confirmations = 0
    if block_num is not None and latest_block_number is not None and latest_block_number >= block_num:
        confirmations = latest_block_number - block_num + 1
    elif latest_block_number is None and block_num is not None:
        confirmations = req_confs

    human_amt = format(Decimal(matched.amount_raw).scaleb(-decimals), "f")
    if confirmations < req_confs:
        return OnchainVerificationResult(
            verified=False,
            status="PENDING_CONFIRMATIONS",
            chain=chain_key,
            token_symbol=sym_key,
            tx_hash=tx_hash,
            block_number=block_num,
            confirmations=confirmations,
            required_confirmations=req_confs,
            matched_transfer=matched,
            human_amount=human_amt,
            reasons=[f"최소 컨펌 수 부족 ({confirmations}/{req_confs}) — 최종 확정 대기 중"],
        )

    return OnchainVerificationResult(
        verified=True,
        status="CONFIRMED",
        chain=chain_key,
        token_symbol=sym_key,
        tx_hash=tx_hash,
        block_number=block_num,
        confirmations=confirmations,
        required_confirmations=req_confs,
        matched_transfer=matched,
        human_amount=human_amt,
        reasons=[f"{chain_key} {sym_key} {human_amt} 전송 및 {confirmations}컨펌 검증 완료"],
    )


class JsonRpcOnchainClient:
    """JSON-RPC(`eth_chainId`, `eth_blockNumber`, `eth_getTransactionReceipt`) 기반 온체인 검증 클라이언트."""

    def __init__(
        self,
        rpc_url: str,
        *,
        timeout: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self._rpc_url = rpc_url
        self._timeout = timeout
        self._transport = transport

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.05, max=0.5),
        retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
        reraise=True,
    )
    def _rpc(self, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            resp = client.post(self._rpc_url, json=payload)
            if resp.status_code >= 500 or resp.status_code == 429:
                resp.raise_for_status()
            body = resp.json()
            if "error" in body and body["error"]:
                raise RuntimeError(f"JSON-RPC 오류({method}): {body['error']}")
            return body.get("result")

    def verify_tx(
        self,
        *,
        tx_hash: str,
        chain: str,
        token_symbol: str,
        expected_recipient: str,
        expected_amount_raw: int,
        expected_sender: str | None = None,
        min_confirmations: int | None = None,
    ) -> OnchainVerificationResult:
        chain_key = chain.strip().lower()
        sym_key = token_symbol.strip().upper()
        spec = STABLECOIN_CONTRACTS.get((chain_key, sym_key))
        rpc_chain_id = _norm_hex_int(self._rpc("eth_chainId", []))
        if spec is not None and rpc_chain_id is not None and rpc_chain_id != spec.chain_id:
            return OnchainVerificationResult(
                verified=False,
                status="FAILED",
                chain=chain_key,
                token_symbol=sym_key,
                tx_hash=tx_hash,
                reasons=[f"체인 ID 불일치: 기대 {spec.chain_id}, 실제 RPC {rpc_chain_id}"],
            )
        latest_block = _norm_hex_int(self._rpc("eth_blockNumber", []))
        receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
        return verify_onchain_receipt(
            receipt,
            chain=chain_key,
            token_symbol=sym_key,
            expected_recipient=expected_recipient,
            expected_amount_raw=expected_amount_raw,
            latest_block_number=latest_block,
            expected_sender=expected_sender,
            min_confirmations=min_confirmations,
        )

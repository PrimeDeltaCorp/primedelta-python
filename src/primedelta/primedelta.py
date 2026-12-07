import json
import os
import threading
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import fields
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from importlib import resources
from typing import Any, Callable, Iterator, Optional, cast

import requests
from eth_abi import decode as abi_decode
from eth_typing import ChecksumAddress

with warnings.catch_warnings():
    # `siwe` builds an ABNF grammar that redefines RFC-5234 core rules
    # (ALPHA/DIGIT/LF/HEXDIG), which `abnf` emits as a GrammarWarning while the
    # grammar is compiled at import — harmless noise that spams every caller's
    # first `import primedelta`. Suppress just those during this one import.
    warnings.filterwarnings("ignore", message=r"rule '.*' redefines")
    from siwe import SiweMessage

from web3 import Web3
from web3.contract.contract import ContractFunction
from web3.exceptions import (
    ContractLogicError,
    TimeExhausted,
    TransactionNotFound,
    Web3RPCError,
)
from web3.middleware import ExtraDataToPOAMiddleware
from web3.types import RPCEndpoint, TxParams

from primedelta.browser import BrowserSigner
from primedelta.contracts import ContractRef, Contracts
from primedelta.dex.handlers import (
    _AMMPoolHandler,
    _DclexPoolHandler,
    _QuoteHandler,
    _RouterSwapHandler,
)
from primedelta.dex.params import (
    AddLiquidityParams,
    AMMAddLiquidity,
    AMMRemoveLiquidity,
    OracleQuote,
    PoolType,
    PriceFeedAddLiquidity,
    PriceFeedRemoveLiquidity,
    RemoveLiquidityParams,
    SwapSide,
    SwapSimulation,
)
from primedelta.primedelta_client import (
    APIError,
    BackendUnavailable,
    NotLoggedIn,
    PrimeDeltaClient,
    _decimal_arg,
    _stablecoin_deposit_amount,
)
from primedelta.settings import (
    DEFAULT_NETWORK,
    SIWE_LOOPBACK_DOMAIN,
    SIWE_MESSAGE,
    resolve_endpoints,
)
from primedelta.signer import (
    _TRANSFER_GAS,
    LocalAccountSigner,
    Signer,
    _gas_limit_from_estimate,
    _plus_a_quarter,
)
from primedelta.types import (
    AccountStatus,
    AIAgent,
    AIAgentApproval,
    AIAgentPolicy,
    ApplicationSettings,
    BankDetails,
    ClaimableWithdrawal,
    Distribution,
    FaucetDrip,
    FaucetDripStatus,
    FiatWithdrawalBankAccount,
    InternalTransfer,
    LPPosition,
    Message,
    Order,
    OrderCost,
    OrderSide,
    OrderStatus,
    PendingAIAgent,
    Portfolio,
    PortfolioHistory,
    Price,
    PriceFeedAddQuote,
    PriceFeedLPPosition,
    Stock,
    Transfer,
    TxStatus,
)

# Placeholder "tx hash" returned by the send path while crafting (see `craft`).
# It is never a real hash — the tx is captured, not broadcast — and callers of
# `craft` ignore it in favour of the captured unsigned-tx list.
_CRAFT_SENTINEL = "0x" + "0" * 64

# JSON-RPC request timeout (seconds). web3 v7's HTTPProvider already defaults to
# 30s; pin it explicitly so a future web3 default change can't silently let a
# hung node stall a caller/task.
_RPC_TIMEOUT = 30

# Read-after-write: after a send, reads are pinned to the block that included
# our write so an eventually-consistent RPC replica can't serve pre-write state.
# A replica that hasn't caught up to that block yet is retried, then we fall back
# to "latest" rather than fail the read.
_READ_RETRIES = 3
_READ_BACKOFF = 0.3

_LOCAL_STACK = ("dev", 31337)

_RECEIPT_TIMEOUT = 60.0
_RECEIPT_POLL_LATENCY = 0.5

# Before raising StuckTransaction, re-read the nonces after each of these waits
# (seconds; more than one block interval in all): a gateway replica that lags
# behind another, or a transaction another client with this key just sent, can
# show a pending nonce above the latest one until the next block.
_STUCK_RECHECK_DELAYS = (1.0, 2.0, 4.0, 8.0)

# A node or gateway that answers a broadcast with one of these may still hold the
# transaction: it already has it, or the request timed out after reaching it.
_MAYBE_IN_POOL = ("already known", "known transaction", "timeout", "timed out")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _install_chain_id_cache(web3: Any) -> None:
    """Cache `eth_chainId` at the provider. web3 re-requests the (immutable)
    chain id before ~every call; on a remote RPC that ~doubles round-trips. Only
    a successful response is cached, so a transient error still re-requests."""
    provider = web3.provider
    original = provider.make_request
    store: dict[str, Any] = {}

    def make_request(method: str, params: Any) -> Any:
        if method == "eth_chainId":
            resp = store.get("resp")
            if resp is None:
                resp = original(method, params)
                if isinstance(resp, dict) and resp.get("result") is not None:
                    store["resp"] = resp
            return resp
        return original(method, params)

    provider.make_request = make_request


class NotEnoughFunds(Exception):
    pass


_INVALID_ORDER_INPUT_MESSAGES = {
    "INVALID_QUANTITY": "quantity must be greater than zero",
    "INVALID_QUANTITY_PRECISION": (
        "quantity has more decimal places than the stock's quantity_decimals"
    ),
    "INVALID_PRICE": "price must be greater than zero",
    "INVALID_PRICE_PRECISION": (
        "price has more decimal places than the stock's price_decimals"
    ),
}


class InvalidOrderInput(APIError):
    def __init__(
        self, error_code: str, message: Optional[str] = None, detail: Any = None
    ):
        if message is None:
            message = _INVALID_ORDER_INPUT_MESSAGES.get(error_code)
        super().__init__(error_code, message, detail)


_AI_AGENT_ERROR_MESSAGES = {
    "SELF_LINK_NOT_ALLOWED": "a wallet cannot be its own AI agent",
    "AGENT_NAME_REQUIRED": (
        "agent_name is required unless the wallet is awaiting this main "
        "account's confirmation"
    ),
    "SUBACCOUNT_NOT_FOUND": "the wallet is not an AI agent of this main account",
    "MAIN_ACCOUNT_NOT_VERIFIED": "the main account is not verified",
    "SUBACCOUNT_NOT_AWAITING_CONFIRMATION": (
        "the AI agent is not awaiting confirmation"
    ),
    "SUBACCOUNT_NOT_EMPTY": "the agent account already holds assets",
    "SUBACCOUNT_NOT_ELIGIBLE": (
        "the wallet cannot become an AI agent: it must be unblocked and not "
        "verified on its own"
    ),
    "ALREADY_SUBACCOUNT": "the wallet is already an AI agent",
    "MAIN_ACCOUNT_NOT_FOUND": "the main account was not found",
    "MAIN_IS_SUBACCOUNT": "an AI agent cannot have AI agents of its own",
    "SUBACCOUNT_LIMIT_REACHED": "the main account has reached its AI agent limit",
    "APPROVAL_SIGNATURE_REQUIRED": "the platform requires a signed approval",
    "INVALID_APPROVAL": (
        "the approval is unknown, already used, or issued for another main "
        "account or agent"
    ),
    "APPROVAL_EXPIRED": "the approval expired; request a new one",
    "INVALID_APPROVAL_SIGNATURE": (
        "a signature does not match its approval message and wallet"
    ),
    "NOT_A_MAIN_ACCOUNT": "only a main account can do this for its AI agents",
    "AGENT_NOT_FOUND": "the wallet is not an AI agent of this account",
    "AGENT_ADDRESS_REQUIRED": "a main account must pass sub_wallet_address",
    "ACCOUNT_NOT_ACTIVE": "the main account or the AI agent is not active",
    "INVALID_AMOUNT": "amount must be greater than zero",
    "REQUEST_ID_CONFLICT": "request_id was already used for a different transfer",
    "AGENT_NOT_CLOSABLE": "only a confirmed AI agent that is not blocked can be closed",
    "AGENT_NOT_CLOSED": "the AI agent is not closed",
    "SYMBOL_NOT_LISTED": "an allowed symbol is not a listed stock",
}


class AIAgentError(APIError):
    def __init__(
        self,
        error_code: str,
        message: Optional[str] = None,
        detail: Any = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        if message is None:
            message = _AI_AGENT_ERROR_MESSAGES.get(error_code)
        super().__init__(error_code, message, detail, payload)


class AIAgentApprovalError(AIAgentError):
    pass


class AIAgentTransferError(AIAgentError):
    pass


def _usd_text(value: Optional[Decimal]) -> str:
    return "unknown" if value is None else format(value.normalize(), "f")


class AIAgentPolicyError(AIAgentError):
    def __init__(
        self,
        error_code: str,
        message: Optional[str] = None,
        detail: Any = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        body = payload if payload is not None else {}
        self.allowed_symbols: Optional[list[str]] = body.get("allowedSymbols")
        self.limit_usd = PrimeDeltaClient._decimal_or_none(body.get("limitUsd"))
        self.remaining_usd = PrimeDeltaClient._decimal_or_none(body.get("remainingUsd"))
        self.order_value_usd = PrimeDeltaClient._decimal_or_none(
            body.get("orderValueUsd")
        )
        if message is None:
            message = self._reason(error_code)
        super().__init__(error_code, message, detail, payload)

    def _reason(self, error_code: str) -> str:
        order_value = _usd_text(self.order_value_usd)
        limit = _usd_text(self.limit_usd)
        if error_code == "AGENT_PAUSED":
            return "this AI agent is paused by its main account and cannot place orders"
        if error_code == "AGENT_SYMBOL_NOT_ALLOWED":
            allowed = ", ".join(self.allowed_symbols or []) or "none"
            return f"this AI agent may only buy these symbols: {allowed}"
        if error_code == "AGENT_ORDER_LIMIT_EXCEEDED":
            return (
                f"order value {order_value} USD exceeds this AI agent's per-order "
                f"limit of {limit} USD"
            )
        return (
            f"order value {order_value} USD exceeds the {_usd_text(self.remaining_usd)}"
            f" USD left of this AI agent's daily limit of {limit} USD"
        )


_AI_AGENT_APPROVAL_CODES = frozenset(
    {
        "APPROVAL_SIGNATURE_REQUIRED",
        "INVALID_APPROVAL",
        "APPROVAL_EXPIRED",
        "INVALID_APPROVAL_SIGNATURE",
    }
)
_AI_AGENT_POLICY_CODES = frozenset(
    {
        "AGENT_PAUSED",
        "AGENT_SYMBOL_NOT_ALLOWED",
        "AGENT_ORDER_LIMIT_EXCEEDED",
        "AGENT_DAILY_LIMIT_EXCEEDED",
    }
)


@contextmanager
def _ai_agent_errors(
    error_type: type[AIAgentError] = AIAgentError,
) -> Iterator[None]:
    try:
        yield
    except APIError as exc:
        if exc.error_code == "INSUFFICIENT_FUNDS":
            raise NotEnoughFunds() from exc
        if exc.error_code not in _AI_AGENT_ERROR_MESSAGES:
            raise
        if exc.error_code in _AI_AGENT_APPROVAL_CODES:
            error_type = AIAgentApprovalError
        raise error_type(exc.error_code, exc.message, exc.detail, exc.payload) from exc


def _raise_agent_policy_refusal(exc: APIError) -> None:
    if exc.error_code in _AI_AGENT_POLICY_CODES:
        raise AIAgentPolicyError(
            exc.error_code, exc.message, exc.detail, exc.payload
        ) from exc


_FAUCET_ERROR_MESSAGES = {
    "INVALID_API_KEY": "the API key is unknown or revoked",
    "CAPTCHA_FAILED": (
        "the faucet needs a captcha for this request; sign in with a wallet "
        "that holds a valid DID and request its own address, or pass an RPC "
        "API key"
    ),
    "DID_REQUIRED": "the owner of this API key has no valid DID",
    "CONTRACT_ADDRESS": "the faucet only funds wallets, not contracts",
    "ALREADY_FUNDED": "the address already holds the faucet top-up",
    "FAUCET_EMPTY": "the faucet is out of DEL for now",
    "ADDRESS_COOLDOWN": "this address already got DEL from the faucet today",
    "ACCOUNT_COOLDOWN": "this API key's account already got DEL today",
    "IP_LIMIT": "too many faucet requests from this IP today",
    "DAILY_CAP": "the faucet hit its daily limit",
}
_FAUCET_COOLDOWN_CODES = frozenset(
    {"ADDRESS_COOLDOWN", "ACCOUNT_COOLDOWN", "IP_LIMIT", "DAILY_CAP", "FAUCET_EMPTY"}
)
_FAUCET_SETTLED = frozenset(
    {
        FaucetDripStatus.CONFIRMED,
        FaucetDripStatus.REVERTED,
        FaucetDripStatus.FAILED,
        FaucetDripStatus.SKIPPED,
        FaucetDripStatus.EXPIRED,
    }
)
_FAUCET_POLL_INTERVAL = 2.0
_FAUCET_POLL_REQUEST_TIMEOUT = 10.0
_FAUCET_TIMEOUT = 120.0


class FaucetError(APIError):
    def __init__(
        self,
        error_code: str,
        message: Optional[str] = None,
        detail: Any = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        if message is None:
            message = _FAUCET_ERROR_MESSAGES.get(error_code)
        super().__init__(error_code, message, detail, payload)


class FaucetCooldown(FaucetError):
    def __init__(
        self,
        error_code: str,
        message: Optional[str] = None,
        detail: Any = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        body = payload if payload is not None else {}
        retry_after = body.get("retryAfterSeconds")
        self.retry_after: Optional[int] = (
            int(retry_after) if isinstance(retry_after, (int, float)) else None
        )
        if message is None and self.retry_after is not None:
            message = (
                f"{_FAUCET_ERROR_MESSAGES[error_code]}; retry in "
                f"{_wait_text(self.retry_after)}"
            )
        super().__init__(error_code, message, detail, payload)


class FaucetNotAvailable(Exception):
    pass


def _wait_text(seconds: int) -> str:
    hours, minutes = divmod(max(-(-max(seconds, 0) // 60), 1), 60)
    if hours == 0:
        return f"{minutes} min"
    return f"{hours} h" if minutes == 0 else f"{hours} h {minutes} min"


@contextmanager
def _faucet_errors() -> Iterator[None]:
    try:
        yield
    except APIError as exc:
        if exc.error_code == "FAUCET_NOT_AVAILABLE":
            raise FaucetNotAvailable(
                "the faucet is disabled on this network (or the drip does not " "exist)"
            ) from exc
        if exc.error_code in _FAUCET_COOLDOWN_CODES:
            raise FaucetCooldown(
                exc.error_code, exc.message, exc.detail, exc.payload
            ) from exc
        if exc.error_code in _FAUCET_ERROR_MESSAGES:
            raise FaucetError(
                exc.error_code, exc.message, exc.detail, exc.payload
            ) from exc
        raise


class AccountNotVerified(Exception):
    pass


class DigitalIdentityAlreadyClaimed(Exception):
    pass


class WithdrawalNotFound(Exception):
    pass


class NetworkMismatch(Exception):
    pass


class WdelNotConfigured(Exception):
    """Raised when a DEL/WDEL helper is called on a network whose config has no
    `wdel` address. Add it to `networks/<name>.json` to enable."""

    pass


class CannotCraft(Exception):
    """Raised when a backend REST action (limit/market order, withdrawal
    request, order cancel, AI-agent fund/return) is invoked inside `craft`.
    Those actions do not produce an on-chain transaction the SDK can capture, so
    crafting cannot intercept them — calling one would execute it for real."""

    pass


class TransactionFailed(Exception):
    """A transaction submitted by the SDK reverted or failed to mine.

    Attributes:
        function_name: Solidity function the SDK tried to call.
        reason: Decoded revert reason if available (Error(string) or
            Panic(uint256)), otherwise the raw return data or original message.
        tx_hash: Hex-encoded tx hash if the transaction was submitted. None
            when the failure happened during pre-submit gas estimation.
        to: Target contract address (when known) — useful for replay via
            `cast call <to> <data> --from <sender> --rpc-url ...`.
        data: ABI-encoded calldata (when known) — pair with `to` to replay
            the failing call in a debugger / block explorer.
        trace: Best-effort `debug_traceCall` output if the node supports it.
    """

    def __init__(
        self,
        function_name: str,
        reason: str,
        tx_hash: Optional[str] = None,
        to: Optional[str] = None,
        data: Optional[str] = None,
        trace: Optional[Any] = None,
        *,
        message: Optional[str] = None,
    ) -> None:
        self.function_name = function_name
        self.reason = reason
        self.tx_hash = tx_hash
        self.to = to
        self.data = data
        self.trace = trace
        if message is not None:
            super().__init__(message)
            return
        parts = [f"{function_name}() reverted"]
        if tx_hash is not None:
            parts.append(f"tx_hash={tx_hash}")
        if to is not None:
            parts.append(f"to={to}")
        if data is not None:
            # Show the 4-byte selector + a short prefix so the line stays readable;
            # the full calldata is on `.data` for programmatic access.
            parts.append(f"selector={data[:10]} calldata_len={(len(data) - 2) // 2}B")
        parts.append(f"reason={reason}")
        super().__init__("; ".join(parts))


class MarketClosed(TransactionFailed):
    """An oracle-priced swap reverted because the signed equity price was stale
    or absent — the US market is closed (or the price was withheld). Adding and
    removing liquidity in an oracle-priced pool use no price, so they never raise
    it. A subclass of TransactionFailed, so existing handlers still catch it, but
    agents can catch it specifically to distinguish 'market closed' from a bug.
    """


def _units_text(amount: int, decimals: int) -> str:
    return format((Decimal(amount) / Decimal(10**decimals)).normalize(), "f")


def _del_text(wei: int) -> str:
    return _units_text(wei, 18)


class NotEnoughGas(TransactionFailed):
    """The sender holds too little native DEL for the transaction's gas (gas
    limit times gas price) plus the DEL it sends. Raised before signing, so
    nothing was signed or sent.

    Attributes (DEL amounts are ``Decimal``):
        address: The sender.
        balance: DEL the sender holds.
        required: DEL the transaction needs up front (gas plus value).
        shortfall: ``required - balance``: send at least this much DEL to
            ``address``, then retry.
        gas_limit: Gas limit the transaction would carry.
        gas_price: Gas price in wei.
        value: DEL the transaction sends.
    """

    def __init__(
        self,
        function_name: str,
        address: str,
        balance_wei: int,
        gas_limit: int,
        gas_price: int,
        value_wei: int = 0,
        to: Optional[str] = None,
        data: Optional[str] = None,
    ) -> None:
        required_wei = gas_limit * gas_price + value_wei
        self.address = address
        self.balance = Decimal(balance_wei) / Decimal(10**18)
        self.required = Decimal(required_wei) / Decimal(10**18)
        self.shortfall = Decimal(required_wei - balance_wei) / Decimal(10**18)
        self.gas_limit = gas_limit
        self.gas_price = gas_price
        self.value = Decimal(value_wei) / Decimal(10**18)
        sends = f" plus the {_del_text(value_wei)} DEL it sends" if value_wei else ""
        message = (
            f"not enough DEL for gas: {address} holds {_del_text(balance_wei)} DEL "
            f"but {function_name}() needs {_del_text(required_wei)} DEL (gas limit "
            f"{gas_limit} at {_units_text(gas_price, 9)} gwei{sends}). Send at "
            f"least {_del_text(required_wei - balance_wei)} DEL to {address}, then "
            "retry. Nothing was signed or sent."
        )
        super().__init__(function_name, message, to=to, data=data, message=message)


class StuckTransaction(TransactionFailed):
    """An earlier transaction from this account never mined, so every new one
    would queue behind it. Raised before signing, so nothing was sent.

    Attributes:
        address: The account.
        latest_nonce: Nonce of the next transaction the chain will mine.
        pending_nonce: Nonce after the transactions the node holds unmined.
    """

    def __init__(
        self, function_name: str, address: str, latest_nonce: int, pending_nonce: int
    ) -> None:
        self.address = address
        self.latest_nonce = latest_nonce
        self.pending_nonce = pending_nonce
        message = (
            f"{address} has {pending_nonce - latest_nonce} earlier transaction(s) "
            f"that never mined (latest nonce {latest_nonce}, pending nonce "
            f"{pending_nonce}), so {function_name}() would queue behind them and "
            "never mine either. Such a transaction was most likely sent with too "
            "little DEL for its gas, and adding DEL does not clear it. Call "
            "clear_stuck_transactions(): it replaces each one with a 0-value "
            "transfer to the account itself at a higher gas price (needs DEL for "
            "21000 gas each), or cancel nonce "
            f"{latest_nonce} in the wallet that holds this key. If another app "
            "using this key has a transaction in flight, wait for it to mine "
            "instead. Nothing was signed or sent."
        )
        super().__init__(function_name, message, message=message)


class StuckTransactionMined(TransactionFailed):
    """`clear_stuck_transactions()` found a nonce already taken by another
    transaction before its replacement mined, most likely the stuck transaction
    itself: that one ran instead of being cancelled. Every nonce that was stuck
    has mined.

    Attributes:
        address: The account.
        mined_nonces: Nonces another transaction took, ascending.
        cleared: Hashes of the replacements that mined, in nonce order.
    """

    def __init__(
        self,
        function_name: str,
        address: str,
        mined_nonces: list[int],
        cleared: list[tuple[int, str]],
    ) -> None:
        self.address = address
        self.mined_nonces = mined_nonces
        self.cleared = [tx_hash for _, tx_hash in cleared]
        nonces = ", ".join(str(nonce) for nonce in mined_nonces)
        mined = (
            f"another transaction mined at nonce {nonces} before its replacement "
            "could, most likely the stuck transaction itself, so it ran"
            if len(mined_nonces) == 1
            else f"other transactions mined at nonces {nonces} before their "
            "replacements could, most likely the stuck transactions themselves, so "
            "they ran"
        )
        replaced = (
            "Replacements that mined: "
            + ", ".join(f"nonce {nonce} {tx_hash}" for nonce, tx_hash in cleared)
            + "."
            if cleared
            else "No replacement mined."
        )
        message = (
            f"{address}: {mined} instead of being cancelled: check the account's "
            f"balances before acting on it. {replaced} Nothing is stuck at these "
            "nonces any more."
        )
        super().__init__(function_name, message, to=address, message=message)


class TransactionPending(TransactionFailed):
    """The transaction was broadcast but did not mine within the client's
    ``receipt_timeout``. It may still mine. ``tx_hash`` is set; ``timeout`` is
    the wait in seconds."""

    def __init__(
        self,
        function_name: str,
        tx_hash: str,
        timeout: float,
        to: Optional[str] = None,
        data: Optional[str] = None,
    ) -> None:
        self.timeout = timeout
        message = (
            f"{function_name}() transaction {tx_hash} was sent but did not mine "
            f"within {timeout:g} s. It may still mine: check tx_status(tx_hash) "
            "and your balances before retrying, or the action could run twice. If "
            "it never mines, call clear_stuck_transactions() (a key or KMS signer, "
            "whose next send raises StuckTransaction until then) or cancel it in "
            "the wallet."
        )
        super().__init__(
            function_name, message, tx_hash=tx_hash, to=to, data=data, message=message
        )


class OraclePriceUnavailable(Exception):
    """No signed price for an oracle-priced token right now: the US market is
    closed, or the symbol is halted or unknown to the oracle."""


def _checked_address(address: str, label: str) -> str:
    if not isinstance(address, str) or not Web3.is_address(address):
        raise ValueError(f"{label} {address!r} is not an address")
    body = address[2:]
    if body not in (body.lower(), body.upper()) and not Web3.is_checksum_address(
        address
    ):
        raise ValueError(
            f"{label} {address!r} has a wrong checksum (letter case): check it for "
            "a typo"
        )
    return Web3.to_checksum_address(address)


def _token_units(amount: Any, decimals: int) -> int:
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"amount {amount!r} is not a number") from None
    if not value.is_finite():
        raise ValueError(f"amount {amount!r} is not a finite number")
    with localcontext() as context:
        context.prec = 100
        units = value.scaleb(decimals)
        whole = units == units.to_integral_value()
    if not whole or units <= 0 or units >= 2**256:
        raise ValueError(
            f"amount must be positive with at most {decimals} decimal places, "
            f"got {amount}"
        )
    return int(units)


class TradingHalted(Exception):
    """Raised when a transaction is attempted while the client's kill switch is
    engaged (`halt()`); call `resume()` to re-enable."""


_ERROR_STRING_SELECTOR = "0x08c379a0"
_PANIC_SELECTOR = "0x4e487b71"
# FIOracle.StalePrice() — oracle price stale/absent (market likely closed).
_STALE_PRICE_SELECTOR = "0x19abf40e"

_CUSTOM_ERROR_SELECTORS: Optional[dict[str, tuple[str, list[str]]]] = None


def _canonical_abi_type(component: dict[str, Any]) -> str:
    type_ = component["type"]
    if type_.startswith("tuple"):
        inner = ",".join(
            _canonical_abi_type(c) for c in component.get("components", [])
        )
        return f"({inner}){type_[len('tuple'):]}"
    return type_


def _custom_error_selectors() -> dict[str, tuple[str, list[str]]]:
    global _CUSTOM_ERROR_SELECTORS
    if _CUSTOM_ERROR_SELECTORS is None:
        registry: dict[str, tuple[str, list[str]]] = {}
        for entry in resources.files("primedelta.networks.abis").iterdir():
            if not entry.name.endswith(".json"):
                continue
            try:
                data = json.loads(entry.read_text())
            except (OSError, ValueError):
                continue
            abi = data.get("abi") if isinstance(data, dict) else data
            if not isinstance(abi, list):
                continue
            for item in abi:
                if not (isinstance(item, dict) and item.get("type") == "error"):
                    continue
                types = [_canonical_abi_type(c) for c in item.get("inputs", [])]
                signature = f"{item['name']}({','.join(types)})"
                selector = Web3.to_hex(Web3.keccak(text=signature)[:4])
                registry.setdefault(selector, (item["name"], types))
        _CUSTOM_ERROR_SELECTORS = registry
    return _CUSTOM_ERROR_SELECTORS


def _decode_revert(err: Exception) -> str:
    """Best-effort extraction of a human-readable revert reason."""
    data = getattr(err, "data", None)
    if isinstance(data, str) and data not in ("", "0x"):
        if data.startswith(_ERROR_STRING_SELECTOR):
            try:
                decoded = abi_decode(["string"], bytes.fromhex(data[10:]))[0]
                return f"Error({decoded!r})"
            except Exception:
                pass
        if data.startswith(_PANIC_SELECTOR):
            try:
                code = abi_decode(["uint256"], bytes.fromhex(data[10:]))[0]
                return f"Panic(0x{code:x})"
            except Exception:
                pass
        if data.startswith(_STALE_PRICE_SELECTOR):
            return "StalePrice() (oracle price stale or absent — market likely closed)"
        entry = _custom_error_selectors().get(data[:10].lower())
        if entry is not None:
            name, types = entry
            if not types:
                return f"{name}()"
            try:
                values = abi_decode(types, bytes.fromhex(data[10:]))
                return f"{name}({', '.join(repr(v) for v in values)})"
            except Exception:
                return f"{name}(...)"
        return f"raw_data={data}"
    message = getattr(err, "message", None)
    return message or str(err) or "no reason given"


class _BlockNotServed(Exception):
    pass


def _served(value: Any) -> Any:
    # A gateway replica that has not reached the requested block answers null.
    if value is None:
        raise _BlockNotServed("the RPC node has not reached the requested block")
    return value


def _is_revert(error: BaseException) -> bool:
    if not isinstance(error, ContractLogicError):
        return False
    # web3 turns any error whose `data` is a JSON object into ContractLogicError,
    # and an RPC gateway (eRPC) wraps "Block not found" or an upstream failure
    # so. A node that reports a revert as an object carries its return data.
    data = error.data
    return not isinstance(data, dict) or isinstance(data.get("data"), str)


def _refused_by_node(error: BaseException) -> bool:
    if not isinstance(error, Web3RPCError):
        return False
    message = str(error).lower()
    return not any(phrase in message for phrase in _MAYBE_IN_POOL)


def _replacement_refused_advice(
    error: BaseException, nonce: int, gas_price: int
) -> str:
    if "underpriced" in str(error).lower():
        return (
            f" The transaction stuck at nonce {nonce} may pay more than this "
            f"replacement's {_units_text(gas_price, 9)} gwei (25% above the current "
            "gas price), and a node only replaces a transaction with one that pays "
            "at least 10% more. Calling clear_stuck_transactions() again signs the "
            "same replacement: cancel or speed up the stuck transaction at a higher "
            "gas price from the wallet or app that sent it."
        )
    if _refused_by_node(error):
        return ""
    return (
        " This replacement, or an earlier one, may already be pending: wait for it "
        "to mine, then call clear_stuck_transactions() again."
    )


def _out_of_gas(transaction: dict[str, Any], receipt: Any) -> Optional[str]:
    gas = transaction.get("gas")
    if gas is None or receipt["gasUsed"] < gas:
        return None
    return (
        f"ran out of gas: it used all {gas} gas of its estimated limit, most likely "
        "because the state changed between the estimate and its block. Nothing it "
        "did took effect, but the gas was paid; a retry estimates the gas again"
    )


def _deepest_trace_error(trace: Any) -> Optional[str]:
    """Walk a `debug_traceCall` (callTracer) tree and return the innermost error.

    Top-level callers report a generic "execution reverted"; the actual cause
    (e.g. "insufficient balance for transfer") often lives in a nested sub-call.
    """
    if not trace:
        return None
    deepest = None
    stack = [trace]
    while stack:
        node = stack.pop()
        err = None
        if hasattr(node, "get"):
            err = node.get("error")
            calls = node.get("calls") or []
        else:
            err = getattr(node, "error", None)
            calls = getattr(node, "calls", None) or []
        if err:
            deepest = err
        stack.extend(calls)
    return deepest


def _tx_hash_0x(tx_hash: Any) -> str:
    """Normalize a tx hash to a 0x-prefixed hex string. web3 v7's HexBytes.hex()
    returns bare hex; explorers, cast and the wider ecosystem expect the 0x."""
    return "0x" + tx_hash.hex().removeprefix("0x")


def _encode_calldata(contract_function: ContractFunction) -> str:
    """ABI-encode a call's calldata, tolerating a struct passed as a dict.

    The low-level `ContractFunction._encode_transaction_data()` rejects a struct
    given as a dict (its TupleEncoder needs a tuple), which is exactly the shape
    `craft()` has to encode offline. Try it first (it covers positional args and
    is what the broadcast path uses); on failure, fall back to `encode_abi`,
    which aligns a dict to its ABI tuple by component name — so call sites keep
    readable dict structs and crafting still works.
    """
    try:
        return contract_function._encode_transaction_data()
    except Exception:
        contract = contract_function.w3.eth.contract(
            address=contract_function.address, abi=contract_function.contract_abi
        )
        return contract.encode_abi(
            abi_element_identifier=contract_function.fn_name,
            args=contract_function.args,
        )


class PrimeDelta:
    def __init__(
        self,
        private_key: Optional[str] = None,
        web3_provider_url: Optional[str] = None,
        network: str = DEFAULT_NETWORK,
        signer: Optional[Signer] = None,
        auto_relogin: bool = True,
        on_login: Optional[Callable[["PrimeDelta"], None]] = None,
        preflight: bool = True,
        receipt_timeout: float = _RECEIPT_TIMEOUT,
    ) -> None:
        if web3_provider_url is None:
            raise ValueError("web3_provider_url is required")
        if signer is not None and private_key is not None:
            raise ValueError("Provide either private_key or signer, not both")
        if signer is None:
            if private_key is None:
                raise ValueError("Provide either private_key or signer")
            signer = LocalAccountSigner.from_key(private_key)
        self._signer: Signer = signer
        self._web3 = Web3(
            Web3.HTTPProvider(
                web3_provider_url, request_kwargs={"timeout": _RPC_TIMEOUT}
            )
        )
        # Besu IBFT / Clique chains pack signer info into a 241-byte extraData
        # field; web3.py's default response formatter rejects anything > 32B.
        # Injecting the PoA middleware is a no-op on non-PoA chains.
        self._web3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        # `eth_chainId` is immutable, but web3 re-requests it before ~every call,
        # roughly doubling round-trips on a remote RPC. Cache it at the provider
        # so a read costs one round-trip, not three.
        _install_chain_id_cache(self._web3)
        self._network = network
        self._chain_verified = False
        # Backend + SIWE endpoints follow the network (env vars override).
        self._endpoints = resolve_endpoints(network)
        self._primedelta_client = PrimeDeltaClient(base_url=self._endpoints.base_url)
        # Keep-alive: after a first successful login, transparently re-run it on a
        # backend 401 (session expiry) and retry the call once. Armed in login().
        self._auto_relogin = auto_relogin
        # Observer fired after EVERY successful login — the initial one and each
        # auto-relogin (which also goes through login()). Lets a caller persist the
        # refreshed session without having to intercept the internal relogin.
        self._on_login = on_login
        # Contracts come from the SDK's bundled `networks/<name>.json` — not
        # from the backend. Pin addresses by editing that file.
        from primedelta import networks

        self._contracts: Contracts = networks.load(network)
        # Some Besu/PoA RPC nodes lag in updating the nonce counter even after
        # the previous tx's receipt is back. Track locally to avoid collisions
        # in chained submissions (e.g. approve → swap, mint → remove).
        self._next_nonce: Optional[int] = None
        # Nonces this client broadcast that the chain may not show as mined yet:
        # they explain a pending nonce above the latest one (see
        # `_pending_nonce_unless_stuck`).
        self._sent_nonces: set[int] = set()
        self._receipt_timeout = receipt_timeout
        # When non-None, the send path captures unsigned transactions into this
        # list instead of broadcasting them (see `craft`). Non-custodial flow:
        # this client builds the calldata; an external wallet signs and sends.
        self._crafting: Optional[list[dict[str, Any]]] = None
        # Kill switch + a lock that serializes on-chain sends from this instance
        # (one signer, one in-flight tx — the nonce manager is not concurrent).
        self._halted = False
        self._preflight = preflight and _env_flag("PRIMEDELTA_PREFLIGHT", True)
        self._tx_lock = threading.Lock()
        # Highest block that included a send from this client — reads pin to it so
        # a lagging RPC replica can't serve pre-write state (see `_fresh_block`).
        self._last_write_block = 0
        self._dclex_handler = _DclexPoolHandler(
            web3=self._web3,
            account=self._signer,
            contracts_provider=self._get_contracts,
            send_tx=self._build_and_send_transaction,
            read_fresh=self._read_at_fresh_block,
        )
        self._amm_handler = _AMMPoolHandler(
            web3=self._web3,
            account=self._signer,
            contracts_provider=self._get_contracts,
            send_tx=self._build_and_send_transaction,
            read_fresh=self._read_at_fresh_block,
        )
        self._router_swapper = _RouterSwapHandler(
            web3=self._web3,
            account=self._signer,
            contracts_provider=self._get_contracts,
            signed_prices_fetcher=self._primedelta_client.get_signed_price_updates,
            send_tx=self._build_and_send_transaction,
            read_fresh=self._read_at_fresh_block,
        )
        self._quote_handler = _QuoteHandler(
            web3=self._web3,
            contracts_provider=self._get_contracts,
        )

    def _get_contracts(self) -> Contracts:
        return self._contracts

    def _verify_chain(self) -> None:
        if self._chain_verified:
            return
        expected = self._get_contracts().chain_id
        try:
            actual = self._web3.eth.chain_id
        except Exception:
            return
        if not isinstance(actual, int):
            return
        if actual != expected and (self._network, actual) != _LOCAL_STACK:
            raise NetworkMismatch(
                f"the RPC is chain {actual}, but network={self._network!r} "
                f"expects chain {expected} — pass the network that matches "
                "your RPC, or fix web3_provider_url."
            )
        self._chain_verified = True

    @contextmanager
    def _crafting_scope(self) -> Iterator[list[dict[str, Any]]]:
        if self._crafting is not None:
            raise RuntimeError("craft() cannot be nested")
        captured: list[dict[str, Any]] = []
        self._crafting = captured
        try:
            yield captured
        finally:
            self._crafting = None

    @staticmethod
    def _as_unsigned(tx: dict[str, Any]) -> dict[str, Any]:
        return {
            "from": tx["from"],
            "to": tx["to"],
            "value": int(tx.get("value") or 0),
            "data": tx.get("data") or "0x",
            "chainId": tx["chainId"],
        }

    def _reject_backend_action_while_crafting(self, op: str) -> None:
        # These actions submit through the REST backend, not the on-chain send
        # path, so craft() cannot capture them — calling one under craft() would
        # execute it for real. Fail loudly instead of silently acting.
        if self._crafting is not None:
            raise CannotCraft(
                f"{op} is a backend action, not an on-chain transaction, so "
                "craft() cannot capture it (it would execute for real). Call it "
                "directly, outside craft(). craft() covers on-chain actions: "
                "swap, LP, transfer, approve, deposit, claim."
            )

    def craft(self, action: Callable[[], Any]) -> list[dict[str, Any]]:
        """Run a trading ``action`` WITHOUT broadcasting and return the unsigned
        transaction(s) it would have sent, for an external wallet to sign.

        Non-custodial flow (per Web3/MCP security guidance): this SDK builds the
        calldata but never signs a fund-moving transaction here — the returned
        dicts go to the user's own wallet (MetaMask / hardware) to review and
        sign. ``action`` is any zero-arg callable that would normally send a
        transaction::

            txs = pd.craft(
                lambda: pd.swap_exact_input(
                    "WDEL", SwapSide.STOCK_TO_STABLECOIN, Decimal("1"), Decimal("0")
                )
            )

        Each returned dict is ``{from, to, value, data, chainId}``. Gas and
        nonce are intentionally omitted for the signing wallet to fill. A
        multi-step action (e.g. approve -> swap) returns one dict per
        transaction, in send order.

        The action still reads the chain and backend to build calldata (pool
        addresses, allowances, signed prices, deadlines). For oracle-priced
        tokens the signed price and deadline baked into the calldata expire
        — sign and broadcast promptly.

        Scope: ``craft`` captures ON-CHAIN transactions — swap, LP, native
        transfer, token approve, and custodial deposit/claim (all go through the
        signed send path). Backend REST actions (limit/market orders, withdrawal
        requests, order cancels) produce no on-chain tx here and raise
        ``CannotCraft`` under ``craft`` rather than silently executing for real.

        Not thread-safe: crafting toggles an instance-level flag, so do not share
        one client across threads while a ``craft`` is in flight — a concurrent
        fund-moving call on the same client would be captured instead of
        broadcast. Use a separate client per thread, or don't overlap them.
        """
        self._verify_chain()
        with self._crafting_scope() as captured:
            action()
        return [self._as_unsigned(tx) for tx in captured]

    def login(self) -> None:
        with self._primedelta_client.login_attempt():
            self._verify_chain()
            domain, uri = self._endpoints.siwe_domain, self._endpoints.siwe_uri
            if self._endpoints.siwe_loopback and isinstance(
                self._signer, BrowserSigner
            ):
                domain, uri = SIWE_LOOPBACK_DOMAIN, self._signer.loopback_origin
            nonce = self._primedelta_client.get_nonce()
            issued_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            message = SiweMessage(
                domain=domain,
                address=self._signer.address,
                statement=SIWE_MESSAGE,
                uri=uri,
                version="1",
                chain_id=self._get_contracts().chain_id,
                nonce=nonce,
                issued_at=issued_at,
            ).prepare_message()
            signature = self._signer.sign_message(message)
            self._primedelta_client.login(
                message=message, signature=signature, nonce=nonce
            )
            if self._auto_relogin:
                self._primedelta_client.set_relogin(self.login)
            if self._on_login is not None:
                self._on_login(self)

    def logged_in(self) -> bool:
        try:
            self.get_account_status()
        except NotLoggedIn:
            return False
        return True

    def logout(self) -> None:
        # Disarm keep-alive first, else the logout call's own auth or the next
        # authed call would silently re-login and undo the logout.
        self._primedelta_client.set_relogin(None)
        self._primedelta_client.logout()

    def export_session(self) -> list[dict[str, Any]]:
        """Serialize the authenticated session cookies so a caller can persist the
        login (e.g. across process restarts) instead of re-running SIWE. Pair with
        `import_session`. Returns an empty list when not logged in."""
        return self._primedelta_client.export_session()

    def import_session(self, cookies: list[dict[str, Any]]) -> None:
        """Restore a session previously captured with `export_session`. The session
        is not re-validated; a stale one raises `NotLoggedIn` on the next authed
        call, which auto-relogin (when enabled) then retries. Arm auto-relogin so a
        stale restore recovers cleanly."""
        self._primedelta_client.import_session(cookies)
        if self._auto_relogin:
            self._primedelta_client.set_relogin(self.login)

    def claim_digital_identity(self) -> str:
        account_status = self._primedelta_client.get_account_status()
        if account_status == AccountStatus.DID_MINTED:
            raise DigitalIdentityAlreadyClaimed()
        if account_status != AccountStatus.VERIFIED:
            raise AccountNotVerified()

        signature = self._primedelta_client.create_digital_identity_signature()

        digital_identity = self._get_contracts().core.digital_identity
        digital_identity_contract_address = self._web3.to_checksum_address(
            digital_identity.address
        )
        digital_identity_contract = self._web3.eth.contract(
            address=digital_identity_contract_address, abi=digital_identity.abi
        )
        return self._build_and_send_transaction(
            digital_identity_contract.functions.mint(
                {
                    "account": self._signer.address,
                    "nonce": int.from_bytes(bytes.fromhex(signature.nonce), "big"),
                    "isPro": signature.is_pro,
                    "data": bytes.fromhex(signature.data),
                },
                bytes.fromhex(signature.signature),
            )
        )

    def get_account_status(self) -> AccountStatus:
        return self._primedelta_client.get_account_status()

    def register_ai_account(self, agent_name: str, main_wallet_address: str) -> None:
        """Register the logged-in wallet as an AI subaccount of ``main_wallet_address``.

        Call this from the SUBACCOUNT's session (a fresh wallet); the main
        account must then confirm it before the subaccount becomes active.
        """
        with _ai_agent_errors():
            self._primedelta_client.register_ai_account(agent_name, main_wallet_address)

    def get_pending_ai_agents(self) -> list[PendingAIAgent]:
        """List AI subaccounts awaiting this (main) account's confirmation."""
        return self._primedelta_client.get_pending_ai_agents()

    def get_my_ai_agents(self) -> list[AIAgent]:
        return self._primedelta_client.get_my_ai_agents()

    def request_ai_agent_approval(
        self, sub_wallet_address: str, agent_name: Optional[str] = None
    ) -> AIAgentApproval:
        with _ai_agent_errors():
            return self._primedelta_client.request_ai_agent_approval(
                sub_wallet_address, agent_name
            )

    def confirm_ai_agent(self, sub_wallet_address: str) -> None:
        """Confirm a pending AI subaccount registered under this main account,
        signing the platform's approval message with this client's signer."""
        with _ai_agent_errors():
            approval = self._primedelta_client.request_ai_agent_approval(
                sub_wallet_address
            )
            self._primedelta_client.confirm_ai_agent(
                sub_wallet_address,
                nonce=approval.nonce,
                signature=self._signer.sign_message(approval.main_message),
            )

    def link_ai_agent(
        self,
        sub_wallet_address: str,
        approval: AIAgentApproval,
        agent_signature: str,
    ) -> None:
        with _ai_agent_errors():
            self._primedelta_client.link_ai_agent(
                sub_wallet_address,
                nonce=approval.nonce,
                main_signature=self._signer.sign_message(approval.main_message),
                agent_signature=agent_signature,
            )

    def reject_ai_agent(self, sub_wallet_address: str) -> None:
        """Reject a pending AI subaccount registered under this main account."""
        with _ai_agent_errors():
            self._primedelta_client.reject_ai_agent(sub_wallet_address)

    def fund_ai_agent(
        self,
        sub_wallet_address: str,
        amount: Decimal | int,
        request_id: Optional[str] = None,
    ) -> InternalTransfer:
        self._reject_backend_action_while_crafting("fund_ai_agent")
        with _ai_agent_errors(AIAgentTransferError):
            return self._primedelta_client.fund_ai_agent(
                sub_wallet_address,
                amount,
                request_id if request_id is not None else str(uuid.uuid4()),
            )

    def return_to_main(
        self,
        amount: Decimal | int,
        sub_wallet_address: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> InternalTransfer:
        self._reject_backend_action_while_crafting("return_to_main")
        with _ai_agent_errors(AIAgentTransferError):
            return self._primedelta_client.return_to_main(
                amount,
                request_id if request_id is not None else str(uuid.uuid4()),
                sub_wallet_address,
            )

    def get_ai_agent_portfolio(self, sub_wallet_address: str) -> Portfolio:
        with _ai_agent_errors():
            return self._primedelta_client.get_ai_agent_portfolio(sub_wallet_address)

    def get_ai_agent_open_orders(
        self, sub_wallet_address: str, page_number: int = 1, page_size: int = 1000
    ) -> list[Order]:
        with _ai_agent_errors():
            return self._primedelta_client.get_ai_agent_open_orders(
                sub_wallet_address, page_number, page_size
            )

    def get_ai_agent_closed_orders(
        self, sub_wallet_address: str, page_number: int = 1, page_size: int = 1000
    ) -> list[Order]:
        with _ai_agent_errors():
            return self._primedelta_client.get_ai_agent_closed_orders(
                sub_wallet_address, page_number, page_size
            )

    def close_ai_agent(self, sub_wallet_address: str) -> None:
        self._reject_backend_action_while_crafting("close_ai_agent")
        with _ai_agent_errors():
            self._primedelta_client.close_ai_agent(sub_wallet_address)

    def reopen_ai_agent(self, sub_wallet_address: str) -> None:
        with _ai_agent_errors():
            self._primedelta_client.reopen_ai_agent(sub_wallet_address)

    def get_ai_agent_policy(
        self, sub_wallet_address: Optional[str] = None
    ) -> AIAgentPolicy:
        with _ai_agent_errors():
            return self._primedelta_client.get_ai_agent_policy(sub_wallet_address)

    def set_ai_agent_policy(
        self,
        sub_wallet_address: str,
        *,
        paused: bool,
        allowed_symbols: Optional[list[str]],
        max_order_usd: Optional[Decimal | int],
        max_daily_usd: Optional[Decimal | int],
    ) -> AIAgentPolicy:
        if isinstance(allowed_symbols, str):
            raise TypeError("allowed_symbols must be a list of symbols or None")
        with _ai_agent_errors():
            return self._primedelta_client.set_ai_agent_policy(
                sub_wallet_address,
                paused,
                None if allowed_symbols is None else list(allowed_symbols),
                max_order_usd,
                max_daily_usd,
            )

    def verification_url(self) -> str:
        """Return the URL of the web page where the user completes KYC.

        Verification (uploading ID, taking a selfie, etc.) is performed in the
        web app, not via the SDK. After verification completes there, the
        backend marks the account as VERIFIED and the SDK can call
        `claim_digital_identity()` to mint the on-chain DID NFT.
        """
        return self._endpoints.app_url

    def open_verification_page(self) -> str:
        """Open the verification web page in the user's default browser.

        Returns the URL that was opened, so callers can fall back to printing
        it if `webbrowser.open` returned False (headless environments).
        """
        import webbrowser

        url = self.verification_url()
        webbrowser.open(url)
        return url

    def deposit_stablecoin(self, amount: Decimal | int) -> str:
        _stablecoin_deposit_amount(amount)
        account_status = self._primedelta_client.get_account_status()
        if account_status != AccountStatus.DID_MINTED:
            raise AccountNotVerified()

        signature = self._primedelta_client.get_deposit_stablecoin_signature(
            amount=amount, symbol="dUSD"
        )

        factory = self._get_contracts().core.factory
        factory_contract = self._web3.eth.contract(
            address=self._web3.to_checksum_address(factory.address), abi=factory.abi
        )
        return self._build_and_send_transaction(
            factory_contract.functions.burnStablecoin(
                {
                    "symbol": "dUSD",
                    "amount": int(signature.amount),
                    "account": self._signer.address,
                    "nonce": int(signature.nonce, 16),
                },
                bytes.fromhex(signature.signature.removeprefix("0x")),
            )
        )

    def request_stablecoin_withdrawal(self, amount: Decimal) -> int:
        self._reject_backend_action_while_crafting("request_stablecoin_withdrawal")
        account_status = self._primedelta_client.get_account_status()
        if account_status not in [AccountStatus.VERIFIED, AccountStatus.DID_MINTED]:
            raise AccountNotVerified()

        try:
            return self._primedelta_client.request_stablecoin_withdrawal(amount=amount)
        except APIError as exc:
            if exc.error_code == "INSUFFICIENT_FUNDS":
                raise NotEnoughFunds()
            raise

    def claim_stablecoin_withdrawal(self, withdrawal_id: int) -> str:
        withdrawal = self._get_claimable_withdrawal(withdrawal_id)
        signature = self._primedelta_client.get_withdraw_signature(
            withdrawal_id=withdrawal_id,
        )

        factory = self._get_contracts().core.factory
        factory_contract_address = self._web3.to_checksum_address(factory.address)
        factory_contract = self._web3.eth.contract(
            address=factory_contract_address, abi=factory.abi
        )
        return self._build_and_send_transaction(
            factory_contract.functions.mintStablecoin(
                {
                    "symbol": withdrawal.asset_type,
                    "amount": int(signature.amount),
                    "account": self._signer.address,
                    "nonce": int(signature.nonce, 16),
                },
                bytes.fromhex(signature.signature.removeprefix("0x")),
            )
        )

    def deposit_stock_token(self, stock_symbol: str, amount: Decimal | int) -> str:
        _decimal_arg(amount, "amount")
        account_status = self._primedelta_client.get_account_status()
        if account_status != AccountStatus.DID_MINTED:
            raise AccountNotVerified()

        signature = self._primedelta_client.get_deposit_stocks_signature(
            amount=amount,
            symbol=stock_symbol,
        )

        factory = self._get_contracts().core.factory
        factory_contract_address = self._web3.to_checksum_address(factory.address)
        factory_contract = self._web3.eth.contract(
            address=factory_contract_address, abi=factory.abi
        )
        return self._build_and_send_transaction(
            factory_contract.functions.burnStocks(
                {
                    "symbol": stock_symbol,
                    "amount": int(signature.amount),
                    "account": self._signer.address,
                    "nonce": int(signature.nonce, 16),
                },
                bytes.fromhex(signature.signature),
            )
        )

    def request_stock_withdrawal(self, stock_symbol: str, amount: Decimal | int) -> int:
        self._reject_backend_action_while_crafting("request_stock_withdrawal")
        _decimal_arg(amount, "amount")
        account_status = self._primedelta_client.get_account_status()
        if account_status != AccountStatus.DID_MINTED:
            raise AccountNotVerified()

        try:
            return self._primedelta_client.request_stock_withdrawal(
                amount=amount,
                asset_type=stock_symbol,
            )
        except APIError as exc:
            if exc.error_code == "INSUFFICIENT_FUNDS":
                raise NotEnoughFunds()
            raise

    def claim_stock_withdrawal(self, withdrawal_id: int) -> str:
        withdrawal = self._get_claimable_withdrawal(withdrawal_id)
        signature = self._primedelta_client.get_withdraw_signature(
            withdrawal_id=withdrawal_id,
        )

        factory = self._get_contracts().core.factory
        factory_contract_address = self._web3.to_checksum_address(factory.address)
        factory_contract = self._web3.eth.contract(
            address=factory_contract_address, abi=factory.abi
        )
        return self._build_and_send_transaction(
            factory_contract.functions.mintStocks(
                {
                    "symbol": withdrawal.asset_type,
                    "amount": int(signature.amount),
                    "account": self._signer.address,
                    "nonce": int(signature.nonce, 16),
                },
                bytes.fromhex(signature.signature.removeprefix("0x")),
            )
        )

    def _get_claimable_withdrawal(self, withdrawal_id: int) -> ClaimableWithdrawal:
        claimable_withdrawals = self._primedelta_client.claimable_withdrawals()
        matching_withdrawals = [
            withdrawal
            for withdrawal in claimable_withdrawals
            if withdrawal.withdrawal_id == withdrawal_id
        ]
        if len(matching_withdrawals) == 0:
            raise WithdrawalNotFound()
        if len(matching_withdrawals) > 1:
            raise RuntimeError(
                "Received multiple claimable withdrawals with the same id"
            )
        return matching_withdrawals[0]

    def pending_transfers(
        self, page_number: int = 1, page_size: int = 1000
    ) -> list[Transfer]:
        return self._primedelta_client.get_pending_transfers(page_number, page_size)

    def closed_transfers(
        self, page_number: int = 1, page_size: int = 1000
    ) -> list[Transfer]:
        return self._primedelta_client.get_closed_transfers(page_number, page_size)

    def distributions(
        self, page_number: int = 1, page_size: int = 1000
    ) -> list[Distribution]:
        return self._primedelta_client.get_distributions(page_number, page_size)

    def get_stablecoin_available_balance(self) -> Decimal:
        return self._primedelta_client.portfolio().buying_power

    def get_stablecoin_total_balance(self) -> Decimal:
        return self._primedelta_client.portfolio().total_funds

    def get_stock_available_balance(self, symbol: str) -> Decimal:
        for stock_item in self._primedelta_client.portfolio().positions:
            if stock_item.symbol == symbol:
                return stock_item.available_to_sell
        return Decimal(0)

    def get_stock_total_balance(self, symbol: str) -> Decimal:
        for stock_item in self._primedelta_client.portfolio().positions:
            if stock_item.symbol == symbol:
                return stock_item.total_owned
        return Decimal(0)

    def _note_write(self, receipt: Any) -> None:
        block = receipt.get("blockNumber")
        if block is not None:
            self._last_write_block = max(self._last_write_block, block)

    def _fresh_block(self) -> Any:
        """Block identifier for reads that must reflect this client's own writes.

        Pins to the latest block at or after our last send, so an eventually-
        consistent RPC replica can't answer a read with pre-write state.
        ``"latest"`` until this client has sent anything (nothing of ours to be
        stale about yet)."""
        if self._last_write_block == 0:
            return "latest"
        try:
            latest = int(self._web3.eth.block_number)
        except Exception:
            latest = 0
        return max(self._last_write_block, latest)

    def _read_at_fresh_block(
        self,
        read_fn: Callable[[Any], Any],
        final: Callable[[BaseException], bool] = lambda error: False,
    ) -> Any:
        return self._read_at_block(self._fresh_block(), read_fn, final)

    def _read_at_block(
        self,
        block: Any,
        read_fn: Callable[[Any], Any],
        final: Callable[[BaseException], bool] = lambda error: False,
    ) -> Any:
        """``read_fn(block)``, retried while the replica may not have the block
        yet, then at ``"latest"``. An error ``final`` accepts is raised at once."""
        import time

        if block == "latest":
            return read_fn("latest")
        for attempt in range(_READ_RETRIES - 1):
            try:
                return read_fn(block)
            except Exception as error:
                if final(error):
                    raise
                time.sleep(_READ_BACKOFF * (attempt + 1))
        try:
            return read_fn(block)
        except Exception as error:
            if final(error):
                raise
            # Replica never caught up to our block; a stale read beats no read.
            return read_fn("latest")

    def get_onchain_stablecoin_balance(self) -> Decimal:
        """Read stablecoin balance from chain (bypasses backend indexer lag)."""
        stablecoin = self._get_contracts().core.stablecoin
        token = self._web3.eth.contract(
            address=self._web3.to_checksum_address(stablecoin.address),
            abi=stablecoin.abi,
        )
        raw = self._read_at_fresh_block(
            lambda block: token.functions.balanceOf(self._signer.address).call(
                block_identifier=block
            )
        )
        return Decimal(raw) / Decimal(10**6)

    def get_onchain_stock_balance(self, symbol: str) -> Decimal:
        """Read a stock token balance from chain (bypasses backend indexer lag).

        Useful immediately after a swap when the backend hasn't synced yet.
        """
        from primedelta.dex.handlers import _require_pool_abi, _resolve_stock_token

        contracts = self._get_contracts()
        stock_addr = _resolve_stock_token(self._web3, contracts, symbol)
        token = self._web3.eth.contract(
            address=self._web3.to_checksum_address(stock_addr),
            abi=_require_pool_abi(contracts, "erc20"),
        )
        raw = self._read_at_fresh_block(
            lambda block: token.functions.balanceOf(self._signer.address).call(
                block_identifier=block
            )
        )
        return Decimal(raw) / Decimal(10**18)

    def get_onchain_balances(self) -> dict[str, Decimal]:
        """All on-chain token balances for this wallet in a SINGLE Multicall3
        call: dUSD (6 decimals) plus every token the DEX router lists (18
        decimals). Returns the held balances (> 0) plus dUSD. Falls back to one
        read per token when the network has no Multicall3 configured."""
        from primedelta.dex.handlers import _require_pool_abi

        contracts = self._get_contracts()
        web3 = self._web3
        wallet = web3.to_checksum_address(self._signer.address)
        stablecoin = contracts.core.stablecoin
        erc20_abi = _require_pool_abi(contracts, "erc20")

        token_addresses: list[str] = []
        router = contracts.core.dex_router
        if router is not None:
            router_contract = web3.eth.contract(
                address=web3.to_checksum_address(router.address), abi=router.abi
            )
            token_addresses = [
                web3.to_checksum_address(addr)
                for addr in self._read_at_fresh_block(
                    lambda block: router_contract.functions.allStockTokens().call(
                        block_identifier=block
                    )
                )
            ]

        multicall = contracts.core.multicall3
        if multicall is None:
            return self._onchain_balances_per_token(erc20_abi, token_addresses)

        erc20 = web3.eth.contract(abi=erc20_abi)
        stable = web3.eth.contract(
            address=web3.to_checksum_address(stablecoin.address), abi=stablecoin.abi
        )
        calls: list[tuple[str, bool, Any]] = [
            (
                web3.to_checksum_address(stablecoin.address),
                False,
                stable.encode_abi(abi_element_identifier="balanceOf", args=[wallet]),
            )
        ]
        for addr in token_addresses:
            calls.append(
                (
                    addr,
                    True,
                    erc20.encode_abi(abi_element_identifier="balanceOf", args=[wallet]),
                )
            )
            calls.append(
                (addr, True, erc20.encode_abi(abi_element_identifier="symbol"))
            )

        mc = web3.eth.contract(
            address=web3.to_checksum_address(multicall.address), abi=multicall.abi
        )
        results = self._read_at_fresh_block(
            lambda block: mc.functions.aggregate3(calls).call(block_identifier=block)
        )

        balances: dict[str, Decimal] = {}
        dusd_ok, dusd_data = results[0]
        balances["dUSD"] = (
            Decimal(int.from_bytes(bytes(dusd_data), "big")) / Decimal(10**6)
            if dusd_ok and dusd_data
            else Decimal(0)
        )
        for index, addr in enumerate(token_addresses):
            bal_ok, bal_data = results[1 + 2 * index]
            sym_ok, sym_data = results[2 + 2 * index]
            if not bal_ok or not bal_data:
                continue
            raw = int.from_bytes(bytes(bal_data), "big")
            if raw == 0:
                continue
            symbol = addr
            if sym_ok and sym_data:
                try:
                    symbol = web3.codec.decode(["string"], bytes(sym_data))[0]
                except Exception:
                    symbol = addr
            balances[symbol] = Decimal(raw) / Decimal(10**18)
        return balances

    def _onchain_balances_per_token(
        self, erc20_abi: Any, token_addresses: list[str]
    ) -> dict[str, Decimal]:
        web3 = self._web3
        wallet = web3.to_checksum_address(self._signer.address)
        balances: dict[str, Decimal] = {"dUSD": self.get_onchain_stablecoin_balance()}
        for addr in token_addresses:
            token = web3.eth.contract(
                address=web3.to_checksum_address(addr), abi=erc20_abi
            )
            raw = self._read_at_fresh_block(
                lambda block: token.functions.balanceOf(wallet).call(
                    block_identifier=block
                )
            )
            if raw:
                try:
                    symbol = token.functions.symbol().call()
                except Exception:
                    symbol = addr
                balances[symbol] = Decimal(raw) / Decimal(10**18)
        return balances

    def get_native_del_balance(self) -> Decimal:
        """Read native DEL balance from chain."""
        raw = self._read_at_fresh_block(
            lambda block: _served(
                self._web3.eth.get_balance(
                    self._web3.to_checksum_address(self._signer.address),
                    block_identifier=block,
                )
            )
        )
        return Decimal(raw) / Decimal(10**18)

    def tx_status(self, tx_hash: str) -> Optional[TxStatus]:
        """Look up the mined receipt for a transaction hash.

        Returns None if the tx is not yet mined / unknown to the node.
        ``succeeded`` is False for a reverted (status 0) transaction. The send
        methods already block on the receipt and raise on failure, so this is
        for polling a hash you hold (e.g. one broadcast externally after
        ``craft``, or a hash returned by a prior send)."""
        from eth_typing import HexStr
        from web3.exceptions import TransactionNotFound

        try:
            receipt = self._web3.eth.get_transaction_receipt(cast(HexStr, tx_hash))
        except TransactionNotFound:
            return None
        return TxStatus(
            tx_hash=tx_hash,
            succeeded=receipt["status"] == 1,
            block_number=receipt["blockNumber"],
            gas_used=receipt["gasUsed"],
        )

    def clear_stuck_transactions(self) -> list[str]:
        """Unblock an account whose earlier transactions never mined.

        Replaces each transaction the node holds unmined for this account (every
        nonce from the latest nonce up to the pending nonce) with a 0-value
        transfer to the account itself, at 21000 gas and 25% above the current
        gas price. It sends every replacement before waiting for any, so no later
        stuck transaction can mine right behind an earlier replacement, then waits
        for each to mine. A transaction this client sent that is still pending is
        cancelled the same way. Returns the replacement tx hashes in nonce order,
        or ``[]`` when nothing is stuck.

        Raises `NotEnoughGas`, before sending anything, if the account cannot pay
        for every replacement, and `StuckTransactionMined` when another
        transaction, most likely the stuck one, took a nonce before its
        replacement did: it ran instead of being cancelled, and ``.cleared``
        holds the hashes of the replacements that mined. Needs a key or KMS
        signer: a browser wallet picks its own nonces (use its own speed up /
        cancel), so it raises `RuntimeError` there and `CannotCraft` inside
        `craft`.
        """
        if self._crafting is not None:
            raise CannotCraft(
                "clear_stuck_transactions() replaces transactions by nonce, and a "
                "crafted transaction leaves the nonce to the wallet: cancel or "
                "speed up the pending transaction in the wallet instead."
            )
        if self._signer.fills_gas_and_nonce:
            raise RuntimeError(
                "clear_stuck_transactions() needs a key or KMS signer: this wallet "
                "picks its own nonces, so cancel or speed up the pending "
                "transaction in the wallet instead."
            )
        fn_name = "clear_stuck_transactions"
        with self._sending():
            address = self._web3.to_checksum_address(self._signer.address)
            block = self._fresh_block()
            latest = self._latest_nonce(address, block)
            pending: int = self._web3.eth.get_transaction_count(address, "pending")
            if pending <= latest:
                return []
            gas_price = _plus_a_quarter(self._web3.eth.gas_price)
            gas = _TRANSFER_GAS * (pending - latest)
            balance: int = self._read_at_block(
                block,
                lambda at: _served(self._web3.eth.get_balance(address, at)),
            )
            if balance < gas * gas_price:
                raise NotEnoughGas(fn_name, address, balance, gas, gas_price)
            chain_id = self._web3.eth.chain_id
            sent: list[tuple[int, Any, dict[str, Any]]] = []
            taken: list[int] = []
            for nonce in range(latest, pending):
                replacement = {
                    "from": address,
                    "to": address,
                    "value": 0,
                    "gas": _TRANSFER_GAS,
                    "gasPrice": gas_price,
                    "nonce": nonce,
                    "chainId": chain_id,
                }
                try:
                    sent.append((nonce, self._submit(replacement), replacement))
                except Exception as error:
                    if "nonce too low" in str(error).lower():
                        taken.append(nonce)
                        continue
                    reason = (
                        f"the node refused the replacement for nonce {nonce}: {error}"
                    )
                    advice = _replacement_refused_advice(error, nonce, gas_price)
                    raise TransactionFailed(
                        fn_name,
                        reason,
                        to=address,
                        message=f"{fn_name}(): {reason}.{advice}",
                    ) from error
            cleared: list[tuple[int, str]] = []
            for nonce, tx_hash, replacement in sent:
                try:
                    receipt = self._wait_for_receipt(tx_hash, fn_name, replacement)
                except TransactionPending:
                    if self._latest_nonce(address, self._fresh_block()) <= nonce:
                        raise
                    try:
                        receipt = self._web3.eth.get_transaction_receipt(tx_hash)
                    except TransactionNotFound:
                        taken.append(nonce)
                        continue
                self._note_write(receipt)
                cleared.append((nonce, _tx_hash_0x(tx_hash)))
            self._next_nonce = None
            if taken:
                raise StuckTransactionMined(fn_name, address, sorted(taken), cleared)
            return [tx_hash for _, tx_hash in cleared]

    def wrap_del(self, amount: Decimal) -> str:
        """Wrap native DEL → WDEL by sending msg.value to `WDEL.deposit()`.

        The resulting WDEL is an oracle-free ERC20 — feed it into the regular swap
        methods using the symbol "WDEL".
        """
        wdel = self._require_wdel()
        wdel_contract = self._web3.eth.contract(
            address=self._web3.to_checksum_address(wdel.address), abi=wdel.abi
        )
        return self._build_and_send_transaction(
            wdel_contract.functions.deposit(),
            value=int(amount * Decimal(10**18)),
        )

    def unwrap_del(self, amount: Decimal) -> str:
        """Unwrap WDEL → native DEL via `WDEL.withdraw(amount)`."""
        wdel = self._require_wdel()
        wdel_contract = self._web3.eth.contract(
            address=self._web3.to_checksum_address(wdel.address), abi=wdel.abi
        )
        return self._build_and_send_transaction(
            wdel_contract.functions.withdraw(int(amount * Decimal(10**18))),
        )

    def _require_wdel(self) -> ContractRef:
        wdel = self._get_contracts().core.wdel
        if wdel is None:
            raise WdelNotConfigured()
        return wdel

    def portfolio(self) -> Portfolio:
        try:
            return self._primedelta_client.portfolio()
        except APIError as exc:
            if exc.error_code == "ACCOUNT_NOT_FOUND":
                raise AccountNotVerified()
            raise

    def claimable_withdrawals(self) -> list[ClaimableWithdrawal]:
        return self._primedelta_client.claimable_withdrawals()

    def send_limit_order(
        self,
        side: OrderSide,
        stock_symbol: str,
        amount: Decimal | int,
        price_limit: Decimal,
        date_of_cancellation: Optional[date] = None,
    ) -> int:
        self._reject_backend_action_while_crafting("send_limit_order")
        try:
            return self._primedelta_client.send_limit_order(
                amount=amount,
                asset_type=stock_symbol,
                order_side=side,
                price_limit=price_limit,
                date_of_cancellation=date_of_cancellation,
            )
        except APIError as exc:
            if exc.error_code == "INSUFFICIENT_FUNDS":
                raise NotEnoughFunds()
            if exc.error_code in _INVALID_ORDER_INPUT_MESSAGES:
                raise InvalidOrderInput(exc.error_code, exc.message, exc.detail)
            _raise_agent_policy_refusal(exc)
            raise

    def send_sell_market_order(self, stock_symbol: str, amount: Decimal | int) -> int:
        self._reject_backend_action_while_crafting("send_sell_market_order")
        try:
            return self._primedelta_client.send_sell_market_order(
                amount=amount,
                asset_type=stock_symbol,
            )
        except APIError as exc:
            if exc.error_code == "INSUFFICIENT_FUNDS":
                raise NotEnoughFunds()
            if exc.error_code in _INVALID_ORDER_INPUT_MESSAGES:
                raise InvalidOrderInput(exc.error_code, exc.message, exc.detail)
            _raise_agent_policy_refusal(exc)
            raise

    def cancel_order(self, order_id: int) -> None:
        self._reject_backend_action_while_crafting("cancel_order")
        return self._primedelta_client.cancel_order(order_id)

    def get_order_status(self, order_id: int) -> OrderStatus:
        return self._primedelta_client.get_order_status(order_id)

    def open_orders(self, page_number: int = 1, page_size: int = 1000) -> list[Order]:
        return self._primedelta_client.open_orders(page_number, page_size)

    def closed_orders(self, page_number: int = 1, page_size: int = 1000) -> list[Order]:
        return self._primedelta_client.closed_orders(page_number, page_size)

    def stocks(self) -> dict[str, Stock]:
        return self._primedelta_client.stocks()

    def prices_stream(self, symbols: Optional[list[str]] = None) -> Iterator[Price]:
        """Stream real-time price updates.

        When logged in, uses the broker's authenticated price stream.
        When not logged in, uses Pyth Hermes API for public price feeds.

        Args:
            symbols: List of stock symbols to stream prices for.
                     Only used when not logged in (Pyth stream).
                     If None, streams all available stocks.

        Raises:
            AccountNotVerified: If logged in but account is not verified.
                                Use pyth_prices_stream() or verify at https://app.primedelta.io
        """
        if self.logged_in():
            account_status = self._primedelta_client.get_account_status()
            if account_status not in [AccountStatus.VERIFIED, AccountStatus.DID_MINTED]:
                raise AccountNotVerified(
                    "Account not verified. Use pyth_prices_stream() for public prices "
                    "or verify your account at https://app.primedelta.io"
                )
            prices_stream_access_token = (
                self._primedelta_client.prices_stream_access_token()
            )
            return self._primedelta_client.prices_stream(prices_stream_access_token)
        else:
            if symbols is None:
                symbols = list(self.stocks().keys())
            return self._primedelta_client.pyth_prices_stream(symbols)

    def pyth_prices_stream(
        self, symbols: Optional[list[str]] = None
    ) -> Iterator[Price]:
        """Stream prices from Pyth Hermes API.

        This method does not require authentication and can be used when not logged in.

        Args:
            symbols: List of stock symbols to stream prices for.
                     If None, streams all available stocks.
        """
        if symbols is None:
            symbols = list(self.stocks().keys())
        return self._primedelta_client.pyth_prices_stream(symbols)

    def swap_exact_input(
        self,
        symbol: str,
        side: SwapSide,
        amount_in: Decimal,
        min_amount_out: Decimal,
        deadline_seconds: int = 600,
        update_fee: int = 0,
    ) -> str:
        self._require_logged_in_and_did_minted()
        return self._router_swapper.swap_exact_input(
            symbol, side, amount_in, min_amount_out, deadline_seconds, update_fee
        )

    def swap_exact_output(
        self,
        symbol: str,
        side: SwapSide,
        amount_out: Decimal,
        max_amount_in: Decimal,
        deadline_seconds: int = 600,
        update_fee: int = 0,
    ) -> str:
        self._require_logged_in_and_did_minted()
        return self._router_swapper.swap_exact_output(
            symbol, side, amount_out, max_amount_in, deadline_seconds, update_fee
        )

    def swap_token_to_token_exact_input(
        self,
        input_symbol: str,
        output_symbol: str,
        amount_in: Decimal,
        min_amount_out: Decimal,
        deadline_seconds: int = 600,
        update_fee: int = 0,
    ) -> str:
        """Trade one non-dUSD token for another (routed through dUSD on chain).

        Use for oracle-free↔oracle-free, oracle-free↔stock, and stock↔stock
        swaps. For dUSD↔token swaps, use `swap_exact_input` with `SwapSide`.
        """
        self._require_logged_in_and_did_minted()
        return self._router_swapper.swap_token_to_token_exact_input(
            input_symbol,
            output_symbol,
            amount_in,
            min_amount_out,
            deadline_seconds,
            update_fee,
        )

    def swap_token_to_token_exact_output(
        self,
        input_symbol: str,
        output_symbol: str,
        amount_out: Decimal,
        max_amount_in: Decimal,
        deadline_seconds: int = 600,
        update_fee: int = 0,
    ) -> str:
        """Exact-output cross-dex swap. See `swap_token_to_token_exact_input`."""
        self._require_logged_in_and_did_minted()
        return self._router_swapper.swap_token_to_token_exact_output(
            input_symbol,
            output_symbol,
            amount_out,
            max_amount_in,
            deadline_seconds,
            update_fee,
        )

    def add_liquidity(self, params: AddLiquidityParams) -> str:
        self._require_logged_in_and_did_minted()
        return self._handler_for(params.pool_type).add_liquidity(params)

    def remove_liquidity(self, params: RemoveLiquidityParams) -> str:
        return self._handler_for(params.pool_type).remove_liquidity(params)

    def collect_fees(self, position_id: int) -> str:
        self._require_logged_in_and_did_minted()
        return self._amm_handler.collect_fees(position_id)

    def increase_liquidity(
        self,
        position_id: int,
        amount_stock: Decimal,
        amount_stablecoin: Decimal,
        amount_stock_min: Decimal = Decimal(0),
        amount_stablecoin_min: Decimal = Decimal(0),
    ) -> str:
        self._require_logged_in_and_did_minted()
        return self._amm_handler.increase_liquidity(
            position_id,
            amount_stock,
            amount_stablecoin,
            amount_stock_min,
            amount_stablecoin_min,
        )

    def burn_position(self, position_id: int) -> str:
        self._require_logged_in_and_did_minted()
        return self._amm_handler.burn_position(position_id)

    def preview_fees(self, position_id: int) -> tuple[Decimal, Decimal]:
        """Preview an oracle-free (V3) position's currently collectable amounts as
        (stock, stablecoin) in human units, via a static `collect` simulation.
        Read-only (no login) but only for positions owned by this wallet — the
        NPM gates collect on ownership, so a third party's position_id reverts."""
        return self._amm_handler.preview_fees(position_id)

    def lp_positions(self) -> list[int]:
        """Return all oracle-free (V3) position NFT token IDs owned by the wallet."""
        npm = self._npm_contract()
        count = npm.functions.balanceOf(self._signer.address).call()
        return [
            npm.functions.tokenOfOwnerByIndex(self._signer.address, i).call()
            for i in range(count)
        ]

    def lp_position(self, position_id: int) -> LPPosition:
        """Read oracle-free (V3) position info for a given NFT token ID."""
        npm = self._npm_contract()
        p = npm.functions.positions(position_id).call()
        return LPPosition(
            token_id=position_id,
            token0=p[2],
            token1=p[3],
            fee=p[4],
            tick_lower=p[5],
            tick_upper=p[6],
            liquidity=p[7],
            tokens_owed_0=p[10],
            tokens_owed_1=p[11],
        )

    def price_feed_lp_position(self, symbol: str) -> PriceFeedLPPosition:
        """This wallet's LP tokens in the oracle-priced ``symbol`` pool and what
        removing all of them pays out now; zero amounts when it holds none."""
        return self._dclex_handler.lp_position(symbol)

    def price_feed_add_quote(
        self,
        symbol: str,
        liquidity_amount: Optional[Decimal] = None,
        stablecoin_amount: Optional[Decimal] = None,
    ) -> PriceFeedAddQuote:
        """What adding liquidity to the oracle-priced ``symbol`` pool takes now,
        rounded up like the pool: give ``liquidity_amount`` (raw LP units) or
        ``stablecoin_amount`` (the dUSD side; the stock side follows the pool's
        ratio). Pass the amounts, plus your slippage, as ``max_stock_amount`` /
        ``max_stablecoin_amount`` of ``PriceFeedAddLiquidity``."""
        return self._dclex_handler.add_quote(
            symbol, liquidity_amount, stablecoin_amount
        )

    def price_feed_lp_positions(self) -> list[PriceFeedLPPosition]:
        """Every oracle-priced pool registered with the router that this wallet
        holds LP tokens in. LP left in a pool the router no longer lists (after a
        pool redeploy) is not found here."""
        return self._dclex_handler.lp_positions()

    def _npm_contract(self) -> Any:
        from primedelta.dex.handlers import PositionManagerNotConfigured

        npm_ref = self._get_contracts().core.position_manager
        if npm_ref is None:
            raise PositionManagerNotConfigured()
        return self._web3.eth.contract(
            address=self._web3.to_checksum_address(npm_ref.address),
            abi=npm_ref.abi,
        )

    def _handler_for(self, pool_type: PoolType) -> Any:
        if pool_type == PoolType.PRICE_FEED:
            return self._dclex_handler
        if pool_type == PoolType.AMM:
            return self._amm_handler
        raise ValueError(f"Unknown pool type: {pool_type}")

    def _require_logged_in_and_did_minted(self) -> None:
        account_status = self._primedelta_client.get_account_status()
        if account_status != AccountStatus.DID_MINTED:
            raise AccountNotVerified()

    @contextmanager
    def _sending(self) -> Iterator[None]:
        if self._halted:
            raise TradingHalted("trading is halted; call resume() to re-enable")
        self._verify_chain()
        # Serialize sends per instance so concurrent callers can't collide on
        # the (non-thread-safe) local nonce counter.
        with self._tx_lock:
            yield

    def _send_with_nonce_retry(self, send_once: Callable[[], str]) -> str:
        # Besu's "pending" nonce occasionally lags behind the actual account
        # state after a fresh receipt. When the chain rejects "nonce too low"
        # it tells us the expected nonce in the error — parse it and retry.
        import re
        import time

        with self._sending():
            last_error: Optional[TransactionFailed] = None
            for attempt in range(5):
                try:
                    return send_once()
                except TransactionFailed as e:
                    if "nonce too low" not in (e.reason or "").lower():
                        raise
                    last_error = e
                    # The error tells us exactly what the chain expects next;
                    # pin our local counter to that and let the chain settle
                    # briefly before retrying so failed-status mined txs land.
                    match = re.search(r"account nonce (\d+)", e.reason)
                    if match:
                        self._next_nonce = int(match.group(1)) - 1  # reserve bumps +1
                    else:
                        self._next_nonce = None
                    time.sleep(1.0 + attempt)  # back off: 1s, 2s, 3s, 4s, 5s
            if last_error is None:
                raise RuntimeError("nonce retry loop ended without an error to raise")
            raise last_error

    def _build_and_send_transaction(
        self, contract_function: ContractFunction, value: int = 0
    ) -> str:
        return self._send_with_nonce_retry(
            lambda: self._build_and_send_transaction_once(contract_function, value)
        )

    def _build_and_send_transaction_once(
        self, contract_function: ContractFunction, value: int = 0
    ) -> str:
        fn_name = getattr(contract_function, "fn_name", None) or "<unknown>"
        to_address = getattr(contract_function, "address", None)
        try:
            calldata = _encode_calldata(contract_function)
        except Exception:
            calldata = None
        if self._signer.fills_gas_and_nonce or self._crafting is not None:
            transaction = {
                "from": self._signer.address,
                "to": to_address,
                "value": value,
                "data": calldata,
                "chainId": self._get_contracts().chain_id,
            }
            if self._crafting is not None:
                # Crafting: never broadcast. Capture the unsigned tx for an
                # external wallet to sign, and skip submit + receipt wait.
                if calldata is None:
                    raise TransactionFailed(
                        fn_name,
                        "could not encode calldata to craft an unsigned tx",
                        to=to_address,
                        data=calldata,
                    )
                self._crafting.append(transaction)
                return _CRAFT_SENTINEL
            self._preflight_call(transaction, fn_name, to_address, calldata, value)
        else:
            if calldata is None:
                raise TransactionFailed(
                    fn_name, "could not encode calldata", to=to_address
                )
            transaction = {
                "from": self._signer.address,
                "to": to_address,
                "value": value,
                "data": calldata,
                "chainId": self._web3.eth.chain_id,
            }
            self._fill_gas_and_nonce(transaction, fn_name)

        tx_hash = self._submit(transaction)
        # Wait for the receipt so chained calls (e.g. approve → swap) see the
        # state change. Without this the next tx's gas estimation runs against
        # pre-approve state on chains with real block time (dev/prod), reverting.
        receipt = self._wait_for_receipt(tx_hash, fn_name, transaction)
        if receipt["status"] == 0:
            out_of_gas = _out_of_gas(transaction, receipt)
            if out_of_gas is not None:
                raise TransactionFailed(
                    fn_name,
                    out_of_gas,
                    tx_hash=_tx_hash_0x(tx_hash),
                    to=to_address,
                    data=calldata,
                )
            # Re-run as eth_call at the block BEFORE our tx mined to extract
            # the revert reason. Using the mined block itself would replay
            # against post-tx state — the account's nonce is already past
            # ours, and Besu would mis-report "Nonce too low" instead of the
            # actual revert.
            reason = "reverted with no reason"
            try:
                self._web3.eth.call(
                    cast(TxParams, transaction), receipt["blockNumber"] - 1
                )
            except ContractLogicError as e:
                reason = _decode_revert(e)
            except Exception as e:
                reason = str(e)
            trace = self._try_debug_trace_call(transaction)
            deepest = _deepest_trace_error(trace)
            if deepest and deepest != reason and "revert" in reason.lower():
                reason = f"{deepest} (top-level: {reason})"
            exc_class = MarketClosed if "StalePrice" in reason else TransactionFailed
            raise exc_class(
                fn_name,
                reason,
                tx_hash=_tx_hash_0x(tx_hash),
                to=to_address,
                data=calldata,
                trace=trace,
            )
        self._note_write(receipt)
        return _tx_hash_0x(tx_hash)

    def _fill_gas_and_nonce(self, transaction: dict[str, Any], fn_name: str) -> None:
        pending, block = self._pending_nonce_unless_stuck(fn_name, self._fresh_block())
        gas_price: int = self._web3.eth.gas_price
        transaction["gas"] = self._gas_limit(transaction, gas_price, fn_name, block)
        transaction["gasPrice"] = gas_price
        transaction["nonce"] = self._reserve_nonce(pending)

    def _gas_limit(
        self, transaction: dict[str, Any], gas_price: int, fn_name: str, block: Any
    ) -> int:
        """Estimate the transaction's gas at ``block`` and check the sender can
        pay for it. The estimate is the pre-sign simulation: a revert raises
        here, decoded, before anything is signed."""
        sender = transaction["from"]
        value = int(transaction.get("value") or 0)
        to_address = transaction.get("to")
        calldata = transaction.get("data")
        call = cast(
            TxParams,
            {
                "from": sender,
                "to": to_address,
                "value": value,
                "data": calldata or "0x",
            },
        )

        seen: dict[str, int] = {}

        def read(at: Any) -> tuple[int, int]:
            balance: int = _served(self._web3.eth.get_balance(sender, at))
            seen["balance"] = balance
            if balance >= value:
                return balance, self._web3.eth.estimate_gas(call, at)
            # A node refuses to simulate sending more DEL than the balance, so
            # simulate as if the value were there to size the gas to fund.
            override = cast(Any, {sender: {"balance": value}})
            return balance, self._web3.eth.estimate_gas(call, at, override)

        try:
            balance, estimate = self._read_at_block(block, read, final=_is_revert)
        except Exception as error:
            if isinstance(error, ContractLogicError) and _is_revert(error):
                raise self._pre_submit_revert(
                    error, fn_name, to_address, calldata, value
                ) from error
            if seen.get("balance", value) >= value:
                reason = f"could not estimate gas: {error}"
                raise TransactionFailed(
                    fn_name,
                    reason,
                    to=to_address,
                    data=calldata,
                    message=f"{fn_name}(): {reason}. Nothing was signed or sent.",
                ) from error
            # The node cannot size it without the value; the shortfall is at least
            # the value plus a plain transfer's gas.
            balance, estimate = seen["balance"], _TRANSFER_GAS
        gas = _gas_limit_from_estimate(estimate)
        if balance < gas * gas_price + value:
            raise NotEnoughGas(
                fn_name,
                sender,
                balance,
                gas,
                gas_price,
                value,
                to=to_address,
                data=calldata,
            )
        return gas

    def _pending_nonce_unless_stuck(self, fn_name: str, block: Any) -> tuple[int, Any]:
        """The pending nonce and the block it was confirmed at, unless an earlier
        transaction this client did not send sits unmined below it (a pending
        nonce above the latest one that `_sent_nonces` does not explain): then
        `StuckTransaction`. The gas estimate and balance check must read that
        block: a gap that closed while re-reading may have spent the DEL."""
        import time

        address = self._web3.to_checksum_address(self._signer.address)
        for delay in (0.0, *_STUCK_RECHECK_DELAYS):
            if delay:
                time.sleep(delay)
                block = self._fresh_block()
            latest = self._latest_nonce(address, block)
            pending: int = self._web3.eth.get_transaction_count(address, "pending")
            self._sent_nonces = {n for n in self._sent_nonces if n >= latest}
            if self._sent_nonces.issuperset(range(latest, pending)):
                return pending, block
        raise StuckTransaction(fn_name, address, latest, pending)

    def _latest_nonce(self, address: ChecksumAddress, block: Any) -> int:
        nonce: int = self._read_at_block(
            block,
            lambda at: _served(self._web3.eth.get_transaction_count(address, at)),
        )
        return nonce

    def _submit(self, transaction: dict[str, Any]) -> Any:
        nonce = transaction.get("nonce")
        already_ours = nonce in self._sent_nonces
        if nonce is not None:
            # Recorded before sending: a broadcast that reached the node but
            # failed on the way back is still ours.
            self._sent_nonces.add(nonce)
        try:
            return self._signer.submit_transaction(self._web3, transaction)
        except Exception as error:
            if nonce is not None:
                # Re-read the chain's nonce next time instead of skipping this
                # one: a skipped nonce strands every later transaction.
                self._next_nonce = None
                # Refused, so whatever holds this nonce is not ours, unless an
                # earlier transaction of ours does.
                if not already_ours and _refused_by_node(error):
                    self._sent_nonces.discard(nonce)
            raise

    def _wait_for_receipt(
        self, tx_hash: Any, fn_name: str, transaction: dict[str, Any]
    ) -> Any:
        try:
            return self._web3.eth.wait_for_transaction_receipt(
                tx_hash,
                timeout=self._receipt_timeout,
                poll_latency=_RECEIPT_POLL_LATENCY,
            )
        except TimeExhausted as error:
            nonce = transaction.get("nonce")
            if nonce is not None:
                # No longer in flight: until it mines, the next send raises
                # StuckTransaction instead of queueing behind it.
                self._sent_nonces.discard(nonce)
                self._next_nonce = None
            raise TransactionPending(
                fn_name,
                _tx_hash_0x(tx_hash),
                self._receipt_timeout,
                to=transaction.get("to"),
                data=transaction.get("data"),
            ) from error

    def _pre_submit_revert(
        self,
        error: ContractLogicError,
        fn_name: str,
        to_address: Optional[str],
        calldata: Optional[str],
        value: int,
    ) -> TransactionFailed:
        self._next_nonce = None
        trace = self._try_debug_trace_call(
            {
                "from": self._signer.address,
                "to": to_address,
                "data": calldata,
                "value": hex(value) if value else "0x0",
            }
        )
        reason = _decode_revert(error)
        deepest = _deepest_trace_error(trace)
        if deepest and deepest != reason and "revert" in reason.lower():
            reason = f"{deepest} (top-level: {reason})"
        exc_class = MarketClosed if "StalePrice" in reason else TransactionFailed
        return exc_class(fn_name, reason, to=to_address, data=calldata, trace=trace)

    def _preflight_call(
        self,
        transaction: dict[str, Any],
        fn_name: str,
        to_address: Optional[str],
        calldata: Optional[str],
        value: int,
    ) -> None:
        data = transaction.get("data") or calldata
        if not self._preflight or not data or not transaction.get("to"):
            return
        call = {
            "from": transaction.get("from") or self._signer.address,
            "to": transaction["to"],
            "value": transaction.get("value") or 0,
            "data": data,
        }
        try:
            self._read_at_fresh_block(
                lambda block: self._web3.eth.call(cast(TxParams, call), block),
                final=_is_revert,
            )
        except ContractLogicError as e:
            if _is_revert(e):
                raise self._pre_submit_revert(
                    e, fn_name, to_address, calldata, value
                ) from e
        except Exception:
            return

    def _build_and_send_value_transaction(self, to: str, value: int) -> str:
        return self._send_with_nonce_retry(
            lambda: self._build_and_send_value_transaction_once(to, value)
        )

    def _build_and_send_value_transaction_once(self, to: str, value: int) -> str:
        to = self._web3.to_checksum_address(to)
        transaction: dict[str, Any] = {
            "from": self._signer.address,
            "to": to,
            "value": value,
            "chainId": self._get_contracts().chain_id,
        }
        if self._crafting is not None:
            # Crafting: capture the unsigned value transfer, do not broadcast.
            transaction["data"] = "0x"
            self._crafting.append(transaction)
            return _CRAFT_SENTINEL
        if self._signer.fills_gas_and_nonce:
            self._preflight_call(
                {**transaction, "data": "0x"}, "transfer", to, None, value
            )
        else:
            self._fill_gas_and_nonce(transaction, "transfer")
        tx_hash = self._submit(transaction)
        receipt = self._wait_for_receipt(tx_hash, "transfer", transaction)
        if receipt["status"] == 0:
            raise TransactionFailed(
                "transfer",
                _out_of_gas(transaction, receipt) or "reverted",
                tx_hash=_tx_hash_0x(tx_hash),
                to=to,
            )
        self._note_write(receipt)
        return _tx_hash_0x(tx_hash)

    def _reserve_nonce(self, pending: int) -> int:
        """Return the next nonce to use: the chain's pending nonce, or one past
        our last-used value if the chain's view hasn't caught up since our last
        submission (some Besu/PoA nodes lag). Never goes backwards."""
        nonce = pending
        if self._next_nonce is not None and nonce <= self._next_nonce:
            nonce = self._next_nonce + 1
        self._next_nonce = nonce
        return nonce

    def _try_debug_trace_call(self, tx: dict[str, Any]) -> Optional[Any]:
        """Attempt `debug_traceCall` for a richer call trace.

        Many public RPCs disable this. We swallow any failure so error
        reporting never raises a second exception.
        """
        try:
            return self._web3.manager.request_blocking(
                RPCEndpoint("debug_traceCall"),
                [tx, "latest", {"tracer": "callTracer"}],
            )
        except Exception:
            return None

    def is_market_open(self) -> bool:
        return self._primedelta_client.is_market_open()

    def instrument_kind(self, symbol: str) -> str:
        """Classify a tradable symbol as ``"amm"`` (a 24/7 Uniswap-V3 oracle-free pool)
        or ``"oracle"`` (an oracle-priced pool, tradable only in US market hours).
        Agents should gate oracle-priced-token swaps on ``is_market_open()``.
        """
        from primedelta.dex.handlers import (
            PoolNotFound,
            _lookup_amm_pool_address,
            _resolve_stock_token,
        )

        contracts = self._get_contracts()
        stock = _resolve_stock_token(self._web3, contracts, symbol)
        try:
            _lookup_amm_pool_address(self._web3, contracts, stock)
            return "amm"
        except PoolNotFound:
            return "oracle"

    @staticmethod
    def min_out_from_quote(quote: Decimal, slippage_bps: int = 100) -> Decimal:
        """Compute a safe ``min_amount_out`` from a ``quote_swap`` result and a
        slippage budget in basis points (default 100 = 1%). Never pass a raw
        ``Decimal("0")`` to a swap in production — derive the bound from a quote.
        """
        if not 0 <= slippage_bps <= 10_000:
            raise ValueError("slippage_bps must be between 0 and 10000")
        return quote * (Decimal(10_000 - slippage_bps) / Decimal(10_000))

    def halt(self) -> None:
        """Engage the kill switch: every subsequent on-chain send raises
        ``TradingHalted`` until ``resume()``. Reads are unaffected."""
        self._halted = True

    def resume(self) -> None:
        """Release the kill switch engaged by ``halt()``."""
        self._halted = False

    @property
    def is_halted(self) -> bool:
        return self._halted

    def messages(self) -> list[Message]:
        return self._primedelta_client.messages()

    def mark_message_read(self, message_id: int) -> None:
        self._primedelta_client.mark_message_read(message_id)

    def bank_details(self) -> BankDetails:
        return self._primedelta_client.bank_details()

    def request_fiat_withdrawal(
        self, amount: Decimal, bank_account: FiatWithdrawalBankAccount
    ) -> int:
        self._reject_backend_action_while_crafting("request_fiat_withdrawal")
        if amount <= 0:
            raise ValueError("amount must be positive")
        blank = [
            field.name
            for field in fields(bank_account)
            if not getattr(bank_account, field.name).strip()
        ]
        if blank:
            raise ValueError(f"bank_account is missing: {', '.join(blank)}")
        try:
            return self._primedelta_client.request_fiat_withdrawal(amount, bank_account)
        except APIError as exc:
            if exc.error_code == "INSUFFICIENT_FUNDS":
                raise NotEnoughFunds()
            raise

    def limit_buy_cost(
        self, stock_symbol: str, amount: Decimal | int, price_limit: Decimal
    ) -> OrderCost:
        try:
            return self._primedelta_client.limit_order_cost(
                OrderSide.BUY, stock_symbol, amount, price_limit
            )
        except APIError as exc:
            if exc.error_code in _INVALID_ORDER_INPUT_MESSAGES:
                raise InvalidOrderInput(exc.error_code, exc.message, exc.detail)
            raise

    def limit_sell_cost(
        self, stock_symbol: str, amount: Decimal | int, price_limit: Decimal
    ) -> OrderCost:
        try:
            return self._primedelta_client.limit_order_cost(
                OrderSide.SELL, stock_symbol, amount, price_limit
            )
        except APIError as exc:
            if exc.error_code in _INVALID_ORDER_INPUT_MESSAGES:
                raise InvalidOrderInput(exc.error_code, exc.message, exc.detail)
            raise

    def market_sell_cost(self, stock_symbol: str, amount: Decimal | int) -> OrderCost:
        try:
            return self._primedelta_client.market_sell_cost(stock_symbol, amount)
        except APIError as exc:
            if exc.error_code in _INVALID_ORDER_INPUT_MESSAGES:
                raise InvalidOrderInput(exc.error_code, exc.message, exc.detail)
            raise

    def swappable_symbols(self) -> list[str]:
        return self._primedelta_client.swappable_symbols()

    def application_settings(self) -> ApplicationSettings:
        return self._primedelta_client.application_settings()

    def portfolio_history(self, history_range: str) -> PortfolioHistory:
        return self._primedelta_client.portfolio_history(history_range)

    def digital_identity_id(self) -> Optional[int]:
        return self._primedelta_client.digital_identity_id()

    def quote_swap(
        self, symbol: str, side: SwapSide, amount: Decimal, exact: str = "input"
    ) -> Decimal:
        return self._quote_handler.quote_swap(symbol, side, amount, exact)

    def spot_price(self, symbol: str) -> Decimal:
        return self._quote_handler.spot_price(symbol)

    def oracle_price(self, symbol: str) -> Optional[Decimal]:
        """Current signed oracle USD price of one SHARE of an oracle-priced
        token, decoded from the same signed update the swap would submit
        (feedId, price:int64, expo:int32, ... — FIOracle layout). Returns None
        when none is available (e.g. the market is closed).

        The pool prices one TOKEN at this times the token's ``multiplier()``
        (``oracle_token_price``) and charges a dynamic fee on top, so never
        derive a swap's min_amount_out from it: use
        ``oracle_quote(...).expected_amount_out``. Needs a logged-in session.
        """
        updates = self._primedelta_client.get_signed_price_updates([symbol])
        if not updates:
            return None
        blob = updates[0]
        if len(blob) < 44:  # feedId(32) + price:int64(8) + expo:int32(4)
            return None
        price = int.from_bytes(blob[32:40], "big", signed=True)
        expo = int.from_bytes(blob[40:44], "big", signed=True)
        return Decimal(price) * (Decimal(10) ** expo)

    def oracle_quote(
        self, symbol: str, side: SwapSide, amount_in: Decimal
    ) -> OracleQuote:
        """Estimate an exact-input swap on an oracle-priced pool before sending
        it. Prices one token at the signed oracle share price times the token's
        multiplier (shares per token, so it stays right after a split), then
        applies the pool's dynamic fee from its fee curve and reserves, taken
        at the trade's full size. Every deployed pool version charges that fee
        or less, so ``expected_amount_out`` is a floor of what the swap pays;
        derive ``min_amount_out`` from it with ``min_out_from_quote`` and a
        slippage budget for price moves. Needs a logged-in session. Raises
        ``OraclePriceUnavailable`` when there is no signed price (market closed)
        and ``NotEnoughPoolLiquidity`` when the pool can't fill the amount."""
        updates = self._primedelta_client.get_signed_price_updates([symbol])
        if not updates or len(updates[0]) < 44:
            raise OraclePriceUnavailable(
                f"no signed price for {symbol}: the market is closed or the "
                "symbol is halted"
            )
        return self._quote_handler.oracle_quote(symbol, side, amount_in, updates[0])

    def oracle_token_price(self, symbol: str) -> Optional[Decimal]:
        """USD price of one token of an oracle-priced symbol: the signed share
        price times the token's ``multiplier()`` (shares per token), which is
        what the oracle-priced pool values a token at. Differs from
        ``oracle_price`` (one share) once a split has changed the multiplier.
        ``None`` when there is no signed price (market closed). Needs a
        logged-in session."""
        share_price = self.oracle_price(symbol)
        if share_price is None:
            return None
        numerator, denominator = self._quote_handler.token_multiplier(symbol)
        return share_price * numerator / denominator

    def last_token_price(self, symbol: str) -> Optional[Decimal]:
        """USD value of one token of an oracle-priced symbol from the mint
        brokerage's last price of a share, times the token's ``multiplier()``.
        Unlike ``oracle_token_price`` it is there while the market is closed
        (the last close), so it suits valuing a holding or a spend cap, never
        pricing a trade. ``None`` when the brokerage has no price. Needs a
        logged-in session."""
        try:
            share_price = self.market_sell_cost(symbol, Decimal(1)).last_price
        except APIError as exc:
            if exc.error_code == "STOCK_WITHOUT_PRICE":
                return None
            raise
        if share_price is None or share_price <= 0:
            return None
        numerator, denominator = self._quote_handler.token_multiplier(symbol)
        return share_price * numerator / denominator

    def keep_alive(self) -> bool:
        """Touch the backend session without signing anything: True while it is
        alive (and extends its idle timeout), False once it has expired. Never
        re-logs-in, so a background heartbeat can't open a wallet prompt."""
        return self._primedelta_client.touch_session()

    def simulate_swap(
        self,
        symbol: str,
        side: SwapSide,
        amount_in: Decimal,
        slippage_bps: int = 100,
    ) -> SwapSimulation:
        """Paper-trade an exact-input swap without touching account state.

        Runs entirely on static reads (the on-chain Quoter) — no allowance,
        balance, or signature — so it returns a result before you have approved
        or funded anything, and on thin pools where a live trade might revert.
        Gives the expected output, a slippage-bounded ``min_amount_out`` ready to
        pass straight to ``swap_exact_input``, the current spot price, and the
        pool fee tier. Oracle-free pools only, like ``quote_swap``.
        """
        expected_out = self._quote_handler.quote_swap(symbol, side, amount_in, "input")
        return SwapSimulation(
            symbol=symbol,
            side=side,
            amount_in=amount_in,
            expected_amount_out=expected_out,
            min_amount_out=self.min_out_from_quote(expected_out, slippage_bps),
            slippage_bps=slippage_bps,
            spot_price=self._quote_handler.spot_price(symbol),
            fee_tier=self._quote_handler.pool_fee(symbol),
        )

    def allowance(self, token_symbol: str, spender: str) -> Decimal:
        address, decimals = self._token_ref(token_symbol)
        raw = (
            self._erc20(address)
            .functions.allowance(
                self._signer.address, self._web3.to_checksum_address(spender)
            )
            .call()
        )
        return Decimal(raw) / Decimal(10**decimals)

    def approve(self, token_symbol: str, spender: str, amount: Decimal) -> str:
        spender = _checked_address(spender, "spender")
        address, decimals = self._token_ref(token_symbol)
        return self._build_and_send_transaction(
            self._erc20(address).functions.approve(
                spender, int(amount * Decimal(10**decimals))
            )
        )

    def revoke_approval(self, token_symbol: str, spender: str) -> str:
        spender = _checked_address(spender, "spender")
        address, _ = self._token_ref(token_symbol)
        return self._build_and_send_transaction(
            self._erc20(address).functions.approve(spender, 0)
        )

    def send_del(self, to: str, amount: Decimal) -> str:
        to = _checked_address(to, "recipient")
        return self._build_and_send_value_transaction(to, int(amount * Decimal(10**18)))

    def request_testnet_funds(
        self,
        address: Optional[str] = None,
        api_key: Optional[str] = None,
        wait: bool = True,
        timeout: float = _FAUCET_TIMEOUT,
        cancel: Optional[threading.Event] = None,
    ) -> FaucetDrip:
        """Top ``address`` (default: this wallet) up with native DEL from the
        faucet of the dev or testnet network and return the drip. The faucet
        only sends the difference up to the tier's amount, once per 24 hours
        per address.

        Tiers: a logged-in wallet with a valid DID asking for its own address
        gets up to 5 DEL; an RPC API key (``api_key``, else the
        ``PRIMEDELTA_API_KEY`` env var; ``""`` sends none) from the network's
        RPC portal (rpc.testnet.primedelta.io, rpc.dev.primedelta.io) whose
        owner has a valid DID gets up to 10 DEL and may fund any address.
        Anything else is the anonymous tier (up to 0.5 DEL); when the faucet
        asks for a browser captcha it raises ``FaucetError``
        (``CAPTCHA_FAILED``).

        With ``wait`` it polls until the transfer settles (``CONFIRMED`` once
        the DEL arrived), ``timeout`` seconds pass or ``cancel`` is set, and
        returns the latest state either way: a poll that fails transiently is
        skipped, so a queued drip is never lost (``get_faucet_drip`` reads it
        again later). Raises ``FaucetCooldown`` (with ``retry_after`` seconds)
        for the per-address, per-account, per-IP and daily limits and an empty
        faucet, ``FaucetError`` for other refusals, and ``FaucetNotAvailable``
        on a network whose faucet is disabled."""
        import time

        self._reject_backend_action_while_crafting("request_testnet_funds")
        target = (
            self._signer.address
            if address is None
            else _checked_address(address, "address")
        )
        key = (os.getenv("PRIMEDELTA_API_KEY") if api_key is None else api_key) or None
        with _faucet_errors():
            if key is None:
                try:
                    self._primedelta_client.get_account_status()
                except NotLoggedIn:
                    pass
            drip = self._primedelta_client.request_faucet_drip(target, key)
        if not wait:
            return drip
        deadline = time.monotonic() + timeout
        while drip.status not in _FAUCET_SETTLED:
            if cancel is not None and cancel.is_set():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if cancel is not None:
                cancel.wait(min(_FAUCET_POLL_INTERVAL, remaining))
            else:
                time.sleep(min(_FAUCET_POLL_INTERVAL, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel is not None and cancel.is_set()):
                break
            try:
                drip = self._primedelta_client.get_faucet_drip(
                    drip.id, timeout=min(_FAUCET_POLL_REQUEST_TIMEOUT, remaining)
                )
            except (APIError, BackendUnavailable, requests.RequestException):
                continue
        return drip

    def get_faucet_drip(self, drip_id: int) -> FaucetDrip:
        """Read a faucet drip by the id ``request_testnet_funds``
        returned."""
        with _faucet_errors():
            return self._primedelta_client.get_faucet_drip(drip_id)

    def transfer_token(self, token_symbol: str, to: str, amount: Decimal) -> str:
        """Send ``amount`` of ``token_symbol`` from this wallet to ``to``: dUSD, a
        stock token, an oracle-priced pool's LP token (``"<SYMBOL>-LP"`` with the
        stock's current symbol, e.g. ``"GOOG-LP"``) or an oracle-free token. A
        mixed-case ``to`` must carry a valid checksum. The transfer is simulated
        before it is signed, so one the token refuses (a recipient without a valid
        DID, a short balance) fails before anything is signed or sent. A key or KMS
        signer's gas estimate is the simulation, so it runs even with preflight
        off. Only a crafted transfer, or a browser wallet with preflight off, skips
        it."""
        to = _checked_address(to, "recipient")
        address, decimals = self._transfer_token_ref(token_symbol)
        units = _token_units(amount, decimals)
        return self._build_and_send_transaction(
            self._erc20(address).functions.transfer(to, units)
        )

    def _transfer_token_ref(self, token_symbol: str) -> tuple[str, int]:
        if token_symbol.endswith("-LP"):
            return self._dclex_handler.pool_address(token_symbol[: -len("-LP")]), 18
        return self._token_ref(token_symbol)

    def _token_ref(self, token_symbol: str) -> tuple[str, int]:
        from primedelta.dex.handlers import _resolve_stock_token

        contracts = self._get_contracts()
        if token_symbol == "dUSD":
            return contracts.core.stablecoin.address, 6
        return _resolve_stock_token(self._web3, contracts, token_symbol), 18

    def _erc20(self, address: str) -> Any:
        from primedelta.dex.handlers import _require_pool_abi

        return self._web3.eth.contract(
            address=self._web3.to_checksum_address(address),
            abi=_require_pool_abi(self._get_contracts(), "erc20"),
        )

    def did_token_id(self) -> Optional[int]:
        token_id = self._did_contract().functions.getId(self._signer.address).call()
        return token_id if token_id != 0 else None

    def is_pro(self) -> bool:
        token_id = self.did_token_id()
        if token_id is None:
            return False
        return self._did_contract().functions.isPro(token_id).call()

    def is_valid(self) -> bool:
        token_id = self.did_token_id()
        if token_id is None:
            return False
        return self._did_contract().functions.isValid(token_id).call()

    def _did_contract(self) -> Any:
        did = self._get_contracts().core.digital_identity
        return self._web3.eth.contract(
            address=self._web3.to_checksum_address(did.address), abi=did.abi
        )

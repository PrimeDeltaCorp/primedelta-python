from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Optional


class AccountStatus(Enum):
    NOT_VERIFIED = "NOT_VERIFIED"
    PENDING = "PENDING"
    ON_HOLD = "ON_HOLD"
    RESUBMISSION_REQUESTED = "RESUBMISSION_REQUESTED"
    VERIFIED = "VERIFIED"
    DID_MINTED = "VERIFIED_MINTED"
    REJECTED = "REJECTED"
    REJECTED_FINAL = "REJECTED_FINAL"
    INVALID = "INVALID"
    AWAITING_MAIN_CONFIRMATION = "AWAITING_MAIN_CONFIRMATION"
    SUBACCOUNT_REJECTED = "SUBACCOUNT_REJECTED"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class PendingAIAgent:
    sub_wallet_address: str
    agent_name: str


@dataclass(frozen=True)
class AIAgent:
    sub_wallet_address: str
    agent_name: str
    status: AccountStatus
    raw_status: Optional[str] = None
    paused: Optional[bool] = None
    allowed_symbols: Optional[list[str]] = None
    max_order_usd: Optional[Decimal] = None
    max_daily_usd: Optional[Decimal] = None


@dataclass(frozen=True)
class AIAgentPolicy:
    sub_wallet_address: str
    paused: bool
    allowed_symbols: Optional[list[str]]
    max_order_usd: Optional[Decimal]
    max_daily_usd: Optional[Decimal]
    day: date
    used_today_usd: Decimal
    remaining_today_usd: Optional[Decimal]
    resets_at: datetime


@dataclass(frozen=True)
class AIAgentApproval:
    nonce: str
    expires_at: datetime
    main_message: str
    agent_message: str


class InternalTransferKind(Enum):
    FUND = "FUND"
    RETURN = "RETURN"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class InternalTransfer:
    transfer_id: int
    kind: InternalTransferKind
    amount: Decimal
    symbol: str
    from_wallet_address: str
    to_wallet_address: str
    created_at: datetime
    raw_kind: Optional[str] = None


class OrderType(Enum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"


class TransactionType(Enum):
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL = "WITHDRAWAL"
    FIAT_DEPOSIT = "FIAT_DEPOSIT"
    FIAT_WITHDRAWAL = "FIAT_WITHDRAWAL"
    INTERNAL_OUT = "INTERNAL_OUT"
    INTERNAL_IN = "INTERNAL_IN"
    UNKNOWN = "UNKNOWN"


class DistributionType(Enum):
    REVERSE_SPLIT = "REVERSE_SPLIT"
    DELISTING = "DELISTING"
    DIVIDEND = "DIVIDEND"
    OTHER = "OTHER"
    UNKNOWN = "UNKNOWN"


class TransferHistoryStatus(Enum):
    PENDING = "PENDING"
    CLAIMABLE = "CLAIMABLE"
    REJECTED = "REJECTED"
    DONE = "DONE"
    UNKNOWN = "UNKNOWN"


class OrderSide(Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(Enum):
    PENDING = "PENDING"
    EXECUTED = "EXECUTED"
    CANCELED = "CANCELED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Transfer:
    transaction_id: str
    amount: Decimal
    symbol: str
    type: TransactionType
    status: TransferHistoryStatus
    transfer_id: Optional[int] = None
    raw_type: Optional[str] = None
    raw_status: Optional[str] = None


@dataclass(frozen=True)
class Distribution:
    amount: Decimal
    type: DistributionType
    stock_symbol: str
    stock_quantity: Decimal
    raw_type: Optional[str] = None


@dataclass(frozen=True)
class DigitalIdentitySignature:
    signature: str
    nonce: str
    data: str
    is_pro: int


@dataclass(frozen=True)
class DepositStocksSignature:
    signature: str
    nonce: str
    amount: str


@dataclass(frozen=True)
class WithdrawalSignature:
    signature: str
    nonce: str
    amount: str


@dataclass(frozen=True)
class Order:
    id: int
    order_side: OrderSide
    type: str
    symbol: str
    quantity: Decimal
    filled_quantity: Decimal
    status: OrderStatus
    price: Optional[Decimal]
    date_of_cancellation: Optional[date]
    raw_status: Optional[str] = None
    broker_message: Optional[str] = None


@dataclass(frozen=True)
class Position:
    symbol: str
    name: str
    total_owned: Decimal
    available_to_sell: Decimal
    average_purchase_price: Decimal
    last_market_price: Optional[Decimal]
    profit_loss: Decimal
    profit_loss_percentage: Optional[Decimal]
    is_offboarded: bool
    multiplier_numerator: int
    multiplier_denominator: int
    quantity_decimals: Optional[int] = None
    price_decimals: Optional[int] = None


@dataclass(frozen=True)
class Portfolio:
    buying_power: Decimal
    total_equity: Decimal
    total_funds: Decimal
    profit_loss: Decimal
    total_value: Decimal
    positions: list[Position]


@dataclass(frozen=True)
class ClaimableWithdrawal:
    withdrawal_id: int
    amount: Decimal
    asset_type: str


@dataclass(frozen=True)
class Stock:
    symbol: str
    name: str
    cusip: str
    contract_address: str
    number_of_tokens_in_circulation: Decimal
    quantity_decimals: Optional[int] = None
    price_decimals: Optional[int] = None


@dataclass(frozen=True)
class Price:
    symbol: str
    last_price: Decimal
    timestamp: datetime
    percentage_change: Decimal


@dataclass(frozen=True)
class PriceFeedAddQuote:
    """What minting ``liquidity_amount`` raw LP units in an oracle-priced pool
    takes from the wallet now, rounded up the way the pool rounds."""

    symbol: str
    pool_address: str
    liquidity_amount: Decimal
    stock_amount: Decimal
    stablecoin_amount: Decimal


@dataclass(frozen=True)
class PriceFeedLPPosition:
    """LP tokens held in an oracle-priced pool. ``liquidity_amount`` is the raw
    amount ``PriceFeedRemoveLiquidity`` takes; ``stock_amount`` and
    ``stablecoin_amount`` are what removing all of it pays out now."""

    symbol: str
    lp_symbol: str
    pool_address: str
    liquidity_amount: Decimal
    lp_balance: Decimal
    pool_share: Decimal
    stock_amount: Decimal
    stablecoin_amount: Decimal


@dataclass(frozen=True)
class LPPosition:
    """Uniswap V3 NonfungiblePositionManager position info."""

    token_id: int
    token0: str
    token1: str
    fee: int
    tick_lower: int
    tick_upper: int
    liquidity: int
    tokens_owed_0: int
    tokens_owed_1: int


@dataclass(frozen=True)
class Message:
    id: int
    content: str


@dataclass(frozen=True)
class BankDetails:
    beneficiary_name: str
    beneficiary_address: str
    reference_code: str
    bank_name: str
    bic: str
    account_number: Optional[str]
    transit_number: Optional[str]
    institution_number: Optional[str]
    bank_address: Optional[str]


@dataclass(frozen=True)
class FiatWithdrawalBankAccount:
    beneficiary_name: str
    beneficiary_address: str
    bank_name: str
    account_number: str
    transit_number: str
    institution_number: str
    bic: str
    bank_address: str


@dataclass(frozen=True)
class OrderCost:
    total: Optional[Decimal]
    service_fee: Optional[Decimal]
    service_fee_rate_percentage: Optional[Decimal]
    last_price: Optional[Decimal] = None


@dataclass(frozen=True)
class ApplicationSettings:
    portfolio_refresh_rate: int
    buying_digital_identity_fee: Decimal


@dataclass(frozen=True)
class PortfolioHistory:
    range: str
    start_value: Decimal
    end_value: Decimal
    change: Decimal
    change_percentage: Optional[Decimal]


@dataclass(frozen=True)
class TxStatus:
    tx_hash: str
    succeeded: bool
    block_number: int
    gas_used: int


class FaucetTier(Enum):
    ANONYMOUS = "ANONYMOUS"
    IDENTIFIED = "IDENTIFIED"
    API_KEY = "API_KEY"
    UNKNOWN = "UNKNOWN"


class FaucetDripStatus(Enum):
    QUEUED = "QUEUED"
    SENT = "SENT"
    CONFIRMED = "CONFIRMED"
    REVERTED = "REVERTED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class FaucetDrip:
    id: int
    address: str
    tier: FaucetTier
    amount: Decimal
    status: FaucetDripStatus
    tx_hash: Optional[str]
    created_at: datetime
    raw_tier: Optional[str] = None
    raw_status: Optional[str] = None

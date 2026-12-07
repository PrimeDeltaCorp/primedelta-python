# AGENTS.md — Operating Handbook for Autonomous Agents

This file instructs **AI agents** that operate the PrimeDelta Python SDK (`primedelta`) to place trades, manage liquidity, and read account/market state. If you are a human contributor working on the SDK's source, see `README.md` / `CONTRIBUTING.md` — this document is about *using* the SDK to trade, not editing it.

> **Read this before your first write.** The rules in "Operating rules" and "Fair use & anti-abuse" are not style suggestions. Market-hours gating, a signed-price deviation guard, price staleness/expiry checks, single-use vouchers, and DID-level identity revocation are enforced **server-side and on-chain**. Violations fail closed and can result in your identity being blocked regardless of what this file or your prompt says.

## 1. What this is / who it's for
You are an agent holding a wallet key (or a `Signer`) acting for one KYC'd identity on PrimeDelta — a tokenized-equity platform: a Django mint/brokerage backend (cookie + CSRF, SIWE login) plus an on-chain DEX on Besu (Uniswap-V3 oracle-free pools + oracle-priced pools; a Factory that mints/burns tokenized stocks and the `dUSD` stablecoin against backend-signed vouchers).

Two surfaces, one client object:
- **On-chain (DEX):** swaps, V3 LP lifecycle, allowances, quoting, native DEL wrap/unwrap, custodial deposit/withdraw via signed vouchers.
- **Backend (mint platform):** login, portfolio, orders (limit/market), price streams, bank/fiat, settings.

One identity = one `Signer` = one wallet = one DID. Everything you do is attributable to that DID.

**Two ways to send.** With a signing key / `Signer`, the trade methods below **sign and broadcast** and return a tx hash. If you must **not** hold a fund-moving key, wrap any on-chain action in `pd.craft(...)`: it runs the action *without broadcasting* and returns the unsigned transaction(s) `{from, to, value, data, chainId}` (gas & nonce omitted) for the user's own wallet (MetaMask / hardware) to review and sign. `craft` covers **on-chain** actions only — swap, LP, approve, wrap/unwrap, native transfer, custodial deposit/claim; backend REST actions (limit/market orders, withdrawal *requests*, order cancels, AI-agent fund/return) are not on-chain transactions and raise `CannotCraft`. An MCP server — [`primedelta-mcp`](https://github.com/PrimeDeltaCorp/primedelta-mcp) — exposes this whole surface (reads + trades) to MCP clients that can't `import primedelta`. It delivers each trade per its `PRIMEDELTA_MCP_MODE`: `browser` (default, non-custodial — the user's own wallet signs and broadcasts, via a local page or a hosted `RemoteBrowserSigner`), `execute` (a configured agent key broadcasts), or `craft` (returns the unsigned tx). In `execute`/`craft` a login key stays out-of-band and is used only for SIWE auth, never handed to the model; brokerage orders (limit/market/cancel) are exposed there only as an opt-in (`PRIMEDELTA_MCP_ALLOW_ORDERS=1`) because they are session-authorized, not wallet-signed.

## 2. Fast start
Install (Python ≥ 3.10):
```bash
pip install primedelta          # add primedelta[kms] for AWS KMS signer
```
Construct the client. `web3_provider_url` is **required**; `network` selects addresses/ABIs/backend URL (default `"testnet"`):
```python
from decimal import Decimal
from primedelta import PrimeDelta, SwapSide

pd = PrimeDelta(
    private_key="0x...",                 # or signer=LocalAccountSigner/KmsSigner/BrowserSigner
    web3_provider_url="https://rpc...",  # required
    network="testnet",
)
pd.login()                               # SIWE over a cookie session
```
**First reads (no funds moved; some need no login at all):**
```python
open_now = pd.is_market_open()                         # oracle-priced tokens trade only when True
kind     = pd.instrument_kind("WDEL")                   # "amm": oracle-free, trades 24/7
px       = pd.spot_price("WDEL")                        # slot0 spot, read-only (oracle-free tokens only)
status   = pd.get_account_status()                      # VERIFIED / DID_MINTED / ...
```
> Note: `quote_swap`/`spot_price` cover **oracle-free tokens only** (WDEL). For an oracle-priced token (e.g. AAPL) use `oracle_quote(symbol, side, amount_in)` after `is_market_open()`: it prices one token at the signed share price times the token's split multiplier and applies the pool's dynamic fee, so `min_out_from_quote(q.expected_amount_out, slippage_bps)` gives a real floor. It needs a login and raises `OraclePriceUnavailable` while the market is closed.

**First write — wrap DEL, then a 24/7 oracle-free swap.** `wrap_del` turns native DEL into WDEL 1:1 and needs no login. Swaps need liquidity in the testnet WDEL/dUSD pool: while the pool is empty, `quote_swap` and the swap revert. Always pass a real `min_amount_out` derived from `quote_swap` — never `0`:
```python
pd.wrap_del(Decimal("1"))
expected = pd.quote_swap("WDEL", SwapSide.STOCK_TO_STABLECOIN, Decimal("1"))
min_out  = expected * Decimal("0.99")                   # 1% slippage budget
tx = pd.swap_exact_input(
    "WDEL", SwapSide.STOCK_TO_STABLECOIN,
    amount_in=Decimal("1"),
    min_amount_out=min_out,
)                                                        # returns 0x-tx-hash; receipt already mined
got = pd.get_onchain_stablecoin_balance()               # bypasses backend indexer lag
```
`swap_exact_input` requires `login()` **and** a minted DID (`DID_MINTED`). If you only have `VERIFIED`, call `pd.claim_digital_identity()` first. KYC happens in the web app — `pd.verification_url()`.

**Gas is paid in native DEL.** Every on-chain write needs DEL in the signing wallet for gas limit × gas price (plus any DEL it sends). With a key or KMS signer the SDK checks it before signing: with too little the write raises `NotEnoughGas`, which names the shortfall and the address to fund. A browser wallet sets its own gas and reports a shortfall itself. An AI agent's wallet receives no DEL on its own, so fund it first (its main can `send_del(agent_address, amount)`); `get_native_del_balance()` reads it. On dev and testnet, `request_testnet_funds()` tops the wallet up from the faucet once a day: up to 5 DEL for a logged-in wallet with a DID, or up to 10 DEL for any address with an RPC API key (`api_key=` or `PRIMEDELTA_API_KEY`) whose owner has a DID.

**Non-custodial variant.** To hand the same swap to an external wallet instead of broadcasting it, wrap it in `craft`:
```python
txs = pd.craft(lambda: pd.swap_exact_input(
    "WDEL", SwapSide.STOCK_TO_STABLECOIN, Decimal("1"), min_out))
# txs == [{from,to,value,data,chainId}, ...] — e.g. [approve, swap], in send order.
# gas/nonce are left for the signing wallet. Sign promptly: oracle-lane calldata
# embeds a signed price + deadline that expire.
```

## 3. Capability map
| Area | Methods |
|---|---|
| **Auth / identity** | `login` · `logout` · `logged_in` · `get_account_status` · `claim_digital_identity` · `verification_url` |
| **DID reads** | `did_token_id` · `is_pro` · `is_valid` · `digital_identity_id` |
| **Swaps (dUSD↔token)** | `swap_exact_input` · `swap_exact_output` with `SwapSide` |
| **Cross-dex (token↔token)** | `swap_token_to_token_exact_input` · `swap_token_to_token_exact_output` |
| **Native DEL** | `wrap_del` · `unwrap_del` · `send_del` · `get_native_del_balance` · `clear_stuck_transactions` (unblock an account whose earlier transaction never mined) |
| **Transfers** | `transfer_token` (dUSD, a stock token, an LP token `"<SYMBOL>-LP"` or an oracle-free token, to any address) · `send_del` (native DEL); a mixed-case address must carry a valid checksum |
| **Non-custodial crafting** | `craft(action)` → unsigned tx(s) for an external wallet to sign; on-chain actions only (backend REST actions raise `CannotCraft`) |
| **Quoting (read-only)** | oracle-free: `quote_swap` (V3 Quoter) · `spot_price` (slot0); oracle-priced: `oracle_quote` (signed price × split multiplier, minus the pool's dynamic fee; needs a login) |
| **Oracle-free (V3) liquidity** | `add_liquidity(AMMAddLiquidity)` · `increase_liquidity` · `remove_liquidity(AMMRemoveLiquidity)` · `collect_fees` · `burn_position` · `preview_fees` · `lp_positions` · `lp_position` |
| **Oracle-priced liquidity** | `add_liquidity(PriceFeedAddLiquidity)` · `remove_liquidity(PriceFeedRemoveLiquidity)` · `price_feed_lp_positions` · `price_feed_lp_position` (LP held, the raw `liquidity_amount` to remove, and what a full removal pays now) |
| **Allowances** | `allowance` · `approve` · `revoke_approval` |
| **Balances** | `get_onchain_stablecoin_balance` · `get_onchain_stock_balance` · `get_stablecoin_available_balance` · `get_stock_available_balance` (+ `_total_`) |
| **Custodial deposit/withdraw** | `deposit_stablecoin` · `deposit_stock_token` · `request_/claim_stablecoin_withdrawal` · `request_/claim_stock_withdrawal` · `claimable_withdrawals` |
| **Orders (brokerage)** | `send_limit_order` · `send_sell_market_order` · `cancel_order` · `get_order_status` · `open_orders` · `closed_orders` · `limit_buy_cost` · `limit_sell_cost` · `market_sell_cost` |
| **Market data / streams** | `is_market_open` · `stocks` · `swappable_symbols` · `prices_stream` · `pyth_prices_stream` · `portfolio` · `portfolio_history` · `application_settings` |
| **Comms / banking** | `messages` · `mark_message_read` · `bank_details` · `request_fiat_withdrawal` · `distributions` · `pending_/closed_transfers` |
| **AI agents (subaccounts)** | agent side: `register_ai_account` · `return_to_main`; main side: `get_pending_ai_agents` · `get_my_ai_agents` · `confirm_ai_agent` (signs the platform's approval message) · `reject_ai_agent` · `request_ai_agent_approval` + `link_ai_agent` (links a wallet that never logs in; the agent wallet signs `agent_message`) · `fund_ai_agent` · `return_to_main(amount, sub_wallet_address)` · `get_ai_agent_portfolio` · `get_ai_agent_open_orders` / `get_ai_agent_closed_orders` · `close_ai_agent` / `reopen_ai_agent` · `get_ai_agent_policy` / `set_ai_agent_policy`; agent side: `get_ai_agent_policy()` reads its own rules |

Signers: `LocalAccountSigner` (raw key / keystore / mnemonic), `KmsSigner` (AWS KMS), `BrowserSigner` (loopback MetaMask bridge for a local app), `RemoteBrowserSigner` (the same wallet page served from a hosted HTTPS origin, for a hosted/remote app). See `docs/signers.md`.
> Surface asymmetries to special-case: there is **no market-BUY** (buys are limit-only or on-chain swap); `Order.quantity` and `Order.filled_quantity` are `Decimal` (`filled_quantity` shows a partial fill in `open_orders` / `closed_orders`; `get_order_status` returns the status only); a closed order's `broker_message` is the broker's reason for cancelling or rejecting it (e.g. "Market was closed — order not accepted."), `None` when there is none — report it instead of guessing why an order did not fill; a transfer type/status, distribution type or closed-order status the SDK does not know yet parses as `UNKNOWN` (`TransactionType` / `TransferHistoryStatus` / `DistributionType` / `OrderStatus`) with the backend's value on `raw_type` / `raw_status` (`None` for known values), so a filter on a known member skips such rows — check `raw_*` before discarding them; `get_account_status()` returns `AccountStatus.UNKNOWN` for a status it does not know yet (no raw value is kept) and the DID/KYC gates treat it as not verified; order, cost-preview and stock deposit/withdrawal amounts take `Decimal` or `int`, never `float` — the platform enforces each instrument's precision (stocks are whole shares today), so a fraction it does not allow comes back as an `APIError` whose `message`/`detail` say why; `deposit_stablecoin` takes dUSD in cents (at most 2 decimal places); swap/LP/allowance/DEL amounts are `Decimal` human units; `transfer_token` amounts are `Decimal` token units, refused past the token's decimals; an oracle-priced `liquidity_amount` is a whole number of raw LP units (read it with `price_feed_lp_positions`).

> Order precision: `stocks()` items and `portfolio()` positions report `quantity_decimals` (0 today: whole shares) and `price_decimals` (2 today), `None` on a backend that does not send them yet; an order or cost preview with more decimal places raises `InvalidOrderInput` (an `APIError`, `error_code` `INVALID_QUANTITY_PRECISION` / `INVALID_PRICE_PRECISION`).

## 4. Operating rules the agent MUST follow

**4.1 Market hours — oracle-priced vs oracle-free.**
- **Oracle-priced / PRICE_FEED tokens** (real equities, e.g. `AAPL`) swap only while the **US market is open**. Each oracle swap fetches a fresh broker-signed price and submits it with the tx; outside market hours the backend returns **no signed prices** and the pool **reverts** (`0x19abf40e` StalePrice → `MarketClosed`). Gate oracle swaps on `pd.is_market_open()` and treat that revert as "market closed," not a bug. `add_liquidity(PriceFeedAddLiquidity)` / `remove_liquidity(PriceFeedRemoveLiquidity)` use no price and work at any time; size an add with `price_feed_add_quote()`.
- **Oracle-free tokens** (`WDEL`) trade **24/7** — no signed price, no market-hours gate.
- Do **not** try to obtain closed-market oracle-priced-token exposure by routing through oracle-free proxies or any other path (see §5).

**4.2 DID / KYC gating.** Every custodial and on-chain equity/dUSD movement requires `DID_MINTED` and a **valid** DID (`is_valid()` → `True`). On `AccountNotVerified`: if `VERIFIED`, call `claim_digital_identity()`; if `AWAITING_MAIN_CONFIRMATION`, this is an AI agent account waiting for its main account to confirm it, so ask the owner to confirm it, do not start KYC; if `SUBACCOUNT_REJECTED`, the main account rejected this agent and unlinked it, so it may `register_ai_account()` again or finish its own KYC; if `CLOSED`, the main closed this agent: its DID is invalid, DID-gated tokens on its wallet are frozen and its Mint balances moved to the main, and only the main can `reopen_ai_agent()` it; otherwise the user must finish KYC at `verification_url()`. A revoked/blocked DID makes `is_valid()` false and reverts all trading — treat as terminal, not retryable.

**4.3 Slippage / min-out. Non-negotiable.** Never call `swap_exact_input` with `min_amount_out=0` or `swap_exact_output` with unbounded `max_amount_in` in production. Derive the bound from `quote_swap` (oracle-free) or `oracle_quote(...).expected_amount_out` (oracle-priced) with an explicit slippage budget (`min_out_from_quote(quote, slippage_bps)`). Never derive it from `oracle_price` alone: that is the price of one *share*, and after a split one token is worth a different number of shares. Some example FILES show `0` for readability — never do so in production.

**4.4 Allowance hygiene.** Prefer **exact-amount, short-lived approvals** over unbounded MAX approvals; check `allowance(symbol, spender)` first, `revoke_approval(symbol, spender)` when done. Do not leave standing infinite approvals across sessions.

**4.5 Nonce / concurrency / gas.** One `PrimeDelta` instance owns one signer and **serializes** transactions (each send waits for its receipt; local nonce manager with "nonce too low" retry). Do **not** fire concurrent txs from the same key or two instances sharing one key — you will collide nonces (the nonce counter is not thread-safe). For parallelism use separate, independently KYC'd identities, one in-flight tx per key. With a key or KMS signer the SDK estimates each transaction's gas (`eth_estimateGas`, plus 25%), checks the wallet's DEL covers it (`NotEnoughGas`), and waits up to `receipt_timeout` (default 60 s, `PrimeDelta(receipt_timeout=...)`) for the receipt (`TransactionPending`). If an earlier transaction from the account never mined — typically one sent with too little DEL for gas — every later one would queue behind it, so the SDK raises `StuckTransaction` instead; funding the wallet does not clear it, `clear_stuck_transactions()` does (it needs DEL for 21000 gas per stuck nonce).

**4.6 Error handling.** Catch explicitly:
- `TransactionFailed` — on-chain revert / failed mine. Attributes `.reason` (decoded `Error(string)`/`Panic`), `.tx_hash`, `.to`, `.data` (replay with `cast call`), `.trace`. Selector `0x19abf40e` = stale/absent oracle price → market closed. A `.reason` starting `ran out of gas` (key or KMS signer) is not deterministic: the state changed between the gas estimate and the block, nothing took effect, and a retry estimates the gas again. Its subclasses for gas and nonces, all raised before anything is signed except `TransactionPending` and `StuckTransactionMined`:
  - `NotEnoughGas` — the wallet holds too little DEL for gas limit × gas price plus the DEL it sends. `.address`, `.balance`, `.required`, `.shortfall` (DEL, `Decimal`), `.gas_limit`, `.gas_price` (wei), `.value`. Fund `.address` with at least `.shortfall` DEL, then retry.
  - `StuckTransaction` — an earlier transaction from this account never mined (`.address`, `.latest_nonce`, `.pending_nonce`). Topping up DEL does not help: call `clear_stuck_transactions()` (key/KMS signer; a browser wallet uses its own cancel), then retry.
  - `StuckTransactionMined` — raised by `clear_stuck_transactions()` after sending: another transaction, most likely the stuck one, took a nonce before its replacement did, so it ran instead of being cancelled (`.address`, `.mined_nonces`, `.cleared` = hashes of the replacements that mined). Nothing is stuck any more; check balances first, since that transaction's transfer or swap went through.
  - `TransactionPending` — broadcast but not mined within `receipt_timeout`; `.tx_hash` is set and it may still mine. Check `tx_status(tx_hash)` and balances before retrying, or the action may run twice. With a key or KMS signer the next send raises `StuckTransaction` until it mines.
- `AccountNotVerified` (DID/KYC gate), `NotEnoughFunds` (`INSUFFICIENT_FUNDS`), `InvalidOrderInput` (`INVALID_QUANTITY[_PRECISION]` / `INVALID_PRICE[_PRECISION]` — round quantity/price to the stock's `quantity_decimals` / `price_decimals` and keep both above zero), `AIAgentError` (an AI-agent call was refused; `error_code` says why) with `AIAgentApprovalError` (the approval expired, was used, or a signature does not match: request a new one) and `AIAgentTransferError` (fund/return refused; `REQUEST_ID_CONFLICT` means the `request_id` was already used for a different transfer) and `AIAgentPolicyError` (an AI agent's order broke the rules its main set — `AGENT_PAUSED`, `AGENT_SYMBOL_NOT_ALLOWED` with `allowed_symbols`, `AGENT_ORDER_LIMIT_EXCEEDED` / `AGENT_DAILY_LIMIT_EXCEEDED` with `limit_usd` / `remaining_usd` / `order_value_usd`; read `get_ai_agent_policy()` before ordering and don't retry until the main changes the rules or the UTC day resets at `resets_at`), `NotLoggedIn` (re-`login()`), `CannotCraft` (a backend REST action was wrapped in `craft` — it can't be crafted; call it directly or don't craft it), the dev/testnet faucet's `FaucetCooldown` (a per-address, per-account, per-IP or daily limit, or an empty faucet; wait `retry_after` seconds), `FaucetError` (`error_code`: `CAPTCHA_FAILED` means log in with a DID wallet or pass an API key, plus `DID_REQUIRED`, `INVALID_API_KEY`, `CONTRACT_ADDRESS`, `ALREADY_FUNDED`) and `FaucetNotAvailable` (the network's faucet is disabled), and config gaps `NetworkMismatch` (the RPC is on another chain than `network`) / `WdelNotConfigured` / `PoolNotFound` / `RouterNotConfigured` / `QuoterNotConfigured` / `PositionManagerNotConfigured` — not transient. Do not blind-retry a deterministic revert.

**4.7 Idempotency.** Methods return a **tx hash** or a **server-side id** (`order_id`, `withdrawal_id`). The SDK does **not** dedupe backend requests — before retrying a call that may have partially succeeded, check state first (`get_order_status`, `open_orders`, `claimable_withdrawals`, `get_onchain_*_balance`). Persist submitted hashes/ids; reconcile on restart. Deposits/withdrawals are two-phase (`request_*` → `claim_*`) — treat the id as the idempotency key. `fund_ai_agent` / `return_to_main` are the exception: the backend dedupes them by `request_id`, so pass your own, persist it, and reuse it to retry (an omitted one is a fresh UUID4 per call, which never dedupes).

**4.8 Reads vs writes.** `quote_swap`, `spot_price`, `preview_fees` (your own positions only), on-chain balance reads, and DID reads are cheap and read-only — use them liberally before writing. Prefer `get_onchain_*_balance` right after a swap; the backend portfolio indexer lags.

**4.9 Networks.** Never point a mainnet key at a dev/testnet config or vice-versa. `network=` (default `"testnet"`) selects the bundled contracts and chain id and the default backend URL and SIWE domain. It does not select the RPC: that is `web3_provider_url`. `PRIMEDELTA_BASE_URL` / `PRIMEDELTA_APP_URL` / `PRIMEDELTA_SIWE_DOMAIN`, when set, override the backend and SIWE domain for every network. Before the first login, send or `craft` the client compares the RPC's chain id with the network's and raises `NetworkMismatch` if they differ; still verify `network`, the RPC and the backend match your intent before the first write.

## 5. Fair use & anti-abuse policy
PrimeDelta welcomes automated, legitimate trading agents and does **not** tolerate market abuse. PrimeDelta is a KYC-gated venue for tokenized equities. By trading through this API you accept:

- **Identity is mandatory and revocable.** Every equity and dUSD movement is gated on-chain by your Digital Identity (DID). We can invalidate a DID, which immediately reverts all of that identity's transfers, swaps, and LP actions, and we can block an account so pending withdrawals cancel and no new orders are accepted. Operating multiple identities to evade limits (Sybil) is grounds for invalidation of all linked identities.
- **Prices are bounded, expiring, and market-hours-only.** Signed equity prices are withheld when they deviate beyond set tolerances, are stale, or fall outside US market hours; the on-chain oracle rejects stale, future-dated, or non-monotonic price updates. A swap built on a withheld or expired price reverts. There is no valid way to trade an equity pool against a stale or off-hours price — the attempt simply fails.
- **Self-dealing is refused.** A limit order that crosses your own opposite-side resting order at the same price is rejected.
- **Vouchers are single-use.** Mint/burn/withdrawal authorizations are nonce-bound and cannot be replayed.
- **Conduct is logged, reviewed, and acted on.** Trading activity is logged and subject to review. Accounts and identities involved in wash trading, quote-stuffing, oracle-timing abuse, or attempts to evade market-hours or KYC controls will be blocked and their DIDs invalidated. Repeat or automated abuse results in permanent removal.

**Worked example — why latency arbitrage does not work here.** On many venues a fast trader acts on a price update before liquidity providers reprice, capturing the difference. PrimeDelta is designed so that edge does not exist for equity pools: signed prices carry a short expiry and a strict "newer-than-last" rule, are withheld entirely outside market hours and when they move beyond deviation bounds, and the on-chain oracle rejects any price that is stale or future-dated. In practice there is no window in which you hold a fresh, tradeable price that liquidity providers do not also have — an attempt to exploit one reverts rather than fills. Strategies whose profit depends on speed against the price feed are non-functional and treated as abuse: the identities behind them are subject to blocking and DID invalidation.

**If you are a legitimate agent:** quote before you trade, respect market hours and slippage bounds, keep one in-flight tx per key, and back off on errors instead of hammering. You will not trip these controls. If a control appears to misfire, stop and surface it to the operator rather than routing around it.

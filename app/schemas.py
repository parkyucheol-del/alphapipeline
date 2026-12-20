"""
FastAPI 응답 스키마 (Pydantic).

이 모델들은 두 가지 역할을 한다.
1. /docs, /openapi.json에 정확한 응답 구조를 노출해서 사람이 보기에도, OpenAPI 스펙을
   그대로 읽는 AI 에이전트 디렉토리(Agentic.Market 등 - 등록 방식이 확정되지 않아
   범용적으로 대비해두는 차원)에도 도움이 되게 한다.
2. x402 Bazaar용 `extensions.bazaar.info.output.example`에 넣는 예시 값과 반드시
   같은 모양을 유지하기 위한 "단일 진실 공급원" 역할 (app/payment.py가 이 예시들을
   그대로 가져다 씀 - BAZAAR_EXAMPLES 참고).

실제 값(get_kimchi_alert, url_to_markdown, get_dump_risk의 반환값)과 필드명이
어긋나지 않도록, 새 필드를 추가/변경하면 여기도 같이 고쳐야 한다.
"""
from typing import Optional
from pydantic import BaseModel, Field


class TimestampPair(BaseModel):
    utc: str
    kst: str


class KimchiAlerts(BaseModel):
    reverse_premium: bool
    premium_surge_1h: bool


class KimchiThresholds(BaseModel):
    reverse_premium_pct: float
    surge_1h_pct: float


class KimchiAlertResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    upbit_price_krw: float
    binance_price_usdt: float = Field(
        description=(
            "Legacy field name kept for backward compatibility - despite the name, this "
            "is NOT a live Binance price. See notice / cex_price_source."
        )
    )
    cex_reference_price_usdt: float = Field(
        description="Same value as binance_price_usdt, under an honestly-named field. Prefer this for new integrations."
    )
    cex_price_source: str = Field(
        description="Actual source of the CEX-side reference price, e.g. 'coinbase_spot_or_coingecko_fallback'."
    )
    usdkrw_rate_estimate: float
    kimchi_premium_pct: float
    premium_change_1h_pct: float
    alerts: KimchiAlerts
    thresholds: KimchiThresholds
    notice: str | None = None


KIMCHI_ALERT_EXAMPLE = {
    "generated_at": {"utc": "2026-09-02T12:00:00Z", "kst": "2026-09-02 21:00:00 KST"},
    "symbol": "BTC",
    "upbit_price_krw": 145000000.0,
    "binance_price_usdt": 108000.5,
    "cex_reference_price_usdt": 108000.5,
    "cex_price_source": "coinbase_spot_or_coingecko_fallback",
    "usdkrw_rate_estimate": 1345.2,
    "kimchi_premium_pct": 0.15,
    "premium_change_1h_pct": 0.42,
    "alerts": {"reverse_premium": False, "premium_surge_1h": False},
    "thresholds": {"reverse_premium_pct": -1.5, "surge_1h_pct": 3.0},
    "notice": (
        "binance_price_usdt is a legacy field name kept for backward compatibility - it "
        "is NOT a live Binance orderbook price. The actual source is Coinbase spot "
        "(CoinGecko fallback). New integrations should read cex_reference_price_usdt / "
        "cex_price_source instead."
    ),
}


class MarkdownResponse(BaseModel):
    url: str
    title: str
    markdown: str
    char_count: int


MARKDOWN_EXAMPLE = {
    "url": "https://example.com",
    "title": "Example Domain",
    "markdown": "# Example Domain\n\nThis domain is for use in illustrative examples in documents.",
    "char_count": 87,
}


class DumpRiskUnlockItem(BaseModel):
    """
    Represents both data paths (DropsTab / on-chain Sablier) with a single model - that's
    why the DropsTab-only fields (unlock_date_utc, is_insider_vc_team, etc.) and the
    on-chain-only fields (onchain_contract, timing_precision, data_source) are all
    Optional. The only fields always populated regardless of path are
    token/unlock_supply_pct/category/risk_level.
    (see _process_event / _refresh_unlock_cache_onchain in app/logic.py)
    """
    token: str
    onchain_contract: Optional[str] = None
    unlock_date_utc: Optional[str] = None
    days_until_unlock: Optional[float] = None
    timing_precision: Optional[str] = None
    unlock_supply_pct: float
    unlock_amount: Optional[float] = None
    vesting_deposit_amount: Optional[float] = Field(
        default=None,
        description="On-chain-only field (Sablier's depositAmount, aggregated across streams). Total amount originally scheduled to vest. Null on the DropsTab path and when unavailable.",
    )
    vesting_withdrawn_amount: Optional[float] = Field(
        default=None,
        description="On-chain-only field (Sablier's withdrawnAmount, aggregated across streams). Amount already claimed/withdrawn so far. Null on the DropsTab path and when unavailable.",
    )
    vesting_progress_pct: Optional[float] = Field(
        default=None,
        description="On-chain-only field: vesting_withdrawn_amount / vesting_deposit_amount * 100. Shows how far along the vesting schedule already is. Null on the DropsTab path and when deposit data wasn't available.",
    )
    is_insider_vc_team: Optional[bool] = None
    category: str
    risk_level: str
    volume_impact_pct: Optional[float] = None
    data_source: Optional[str] = None


class DumpRiskResponse(BaseModel):
    generated_at: TimestampPair
    window_days: Optional[int] = None
    supply_pct_threshold: float
    protocols_scanned: int
    count: int
    unlocks: list[DumpRiskUnlockItem] = Field(default_factory=list)
    notice: Optional[str] = None
    data_source: Optional[str] = None
    coverage_notice: Optional[str] = None


# DROPSTAB_API_KEY가 없는 게 기본 배포 상태라, 실제로 서빙될 가능성이 더 높은
# 온체인(Sablier) 경로의 모양을 예시로 쓴다 - Bazaar/OpenAPI에 노출되는 예시가
# 실제 응답과 어긋나지 않도록(app/payment.py가 이 값을 그대로 가져다 씀).
DUMP_RISK_EXAMPLE = {
    "generated_at": {"utc": "2026-09-03T12:00:00Z", "kst": "2026-09-03 21:00:00 KST"},
    "window_days": None,
    "supply_pct_threshold": 3.0,
    "protocols_scanned": 87,
    "count": 1,
    "unlocks": [
        {
            "token": "UNI",
            "onchain_contract": "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984",
            "unlock_date_utc": None,
            "days_until_unlock": None,
            "timing_precision": "pending_schema_verification",
            "unlock_supply_pct": 4.8,
            "unlock_amount": 28500000.0,
            "vesting_deposit_amount": 60000000.0,
            "vesting_withdrawn_amount": 31500000.0,
            "vesting_progress_pct": 52.5,
            "is_insider_vc_team": None,
            "category": "onchain_vesting_stream (unclassified)",
            "risk_level": "MEDIUM",
            "volume_impact_pct": None,
            "data_source": "onchain_sablier",
        }
    ],
    "data_source": "onchain_sablier",
    "coverage_notice": (
        "Scanned via on-chain Sablier vesting streams only. Absence from this list "
        "does not mean a token has no lockup - other vesting mechanisms are not covered. "
        "vesting_progress_pct (withdrawn/deposit * 100) shows how far along the vesting "
        "schedule already is."
    ),
}


class ComingSoonResponse(BaseModel):
    status: str
    message: str


class ErrorResponse(BaseModel):
    error: str
    message: str



class TokenRiskResponse(BaseModel):
    generated_at: TimestampPair
    chain_id: int
    contract_address: str
    token_name: str | None = None
    token_symbol: str | None = None
    is_honeypot: bool | None = None
    buy_tax_pct: float | None = None
    sell_tax_pct: float | None = None
    is_mintable: bool | None = None
    is_open_source: bool | None = None
    owner_renounced: bool | None = None
    owner_address: str | None = None
    holder_count: int | None = None
    is_in_dex: bool | None = None
    cannot_buy: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    cannot_sell_all: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    hidden_owner: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    transfer_pausable: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    selfdestruct: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    is_proxy: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Informational only - does NOT contribute to risk_flags (upgradeable proxies are common in legitimate contracts).")
    is_blacklisted: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    slippage_modifiable: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Contributes to risk_flags when true.")
    trading_cooldown: bool | None = Field(default=None, description="GoPlus-only field, null on Honeypot.is fallback. Informational only - does NOT contribute to risk_flags (also used as a legitimate anti-bot measure).")
    owner_percent: float | None = Field(default=None, description="Percentage of total supply held by the owner address, GoPlus-only (null on Honeypot.is fallback). Contributes 'high_owner_concentration' to risk_flags at >=50%.")
    risk_level: str
    risk_flags: list[str] = []
    data_source: str
    notice: str | None = None


TOKEN_RISK_EXAMPLE = {
    "generated_at": {"utc": "2026-09-04T12:00:00Z", "kst": "2026-09-04 21:00:00 KST"},
    "chain_id": 8453,
    "contract_address": "0x4200000000000000000000000000000000000006",
    "token_name": "Wrapped Ether",
    "token_symbol": "WETH",
    "is_honeypot": False,
    "buy_tax_pct": 0.0,
    "sell_tax_pct": 0.0,
    "is_mintable": False,
    "is_open_source": True,
    "owner_renounced": True,
    "owner_address": None,
    "holder_count": 125000,
    "is_in_dex": True,
    "cannot_buy": False,
    "cannot_sell_all": False,
    "hidden_owner": False,
    "transfer_pausable": False,
    "selfdestruct": False,
    "is_proxy": False,
    "is_blacklisted": False,
    "slippage_modifiable": False,
    "trading_cooldown": False,
    "owner_percent": 0.0,
    "risk_level": "LOW",
    "risk_flags": [],
    "data_source": "goplus",
    "notice": None,
}


class ContractHealthAuditResponse(BaseModel):
    generated_at: TimestampPair
    chain_id: int
    contract_address: str
    token_name: str | None = None
    token_symbol: str | None = None
    lp_total_supply: float | None = None
    lp_holder_count: int | None = None
    lp_locked_pct: float | None = None
    lp_burned_pct: float | None = None
    top_unlocked_holder_pct: float | None = None
    top5_unlocked_holder_pct: float | None = Field(
        default=None,
        description=(
            "Sum of the top 5 non-locked/non-burned LP holders' percentages (same "
            "lp_holders data, no extra upstream call) - catches concentration spread "
            "across several wallets that top_unlocked_holder_pct (single largest "
            "holder only) would miss."
        ),
    )
    liquidity_health: str
    risk_flags: list[str] = []
    data_source: str
    notice: str | None = None


CONTRACT_HEALTH_EXAMPLE = {
    "generated_at": {"utc": "2026-09-07T12:00:00Z", "kst": "2026-09-07 21:00:00 KST"},
    "chain_id": 8453,
    "contract_address": "0x532f27101965dd16442e59d40670faf5ebb142e",
    "token_name": "Example Token",
    "token_symbol": "EXTKN",
    "lp_total_supply": 128500.42,
    "lp_holder_count": 3,
    "lp_locked_pct": 0.0,
    "lp_burned_pct": 98.7,
    "top_unlocked_holder_pct": 1.1,
    "top5_unlocked_holder_pct": 1.1,
    "liquidity_health": "LOCKED",
    "risk_flags": [],
    "data_source": "goplus",
    "notice": (
        "LP lock/burn detection comes from GoPlus Security's lp_holders field, which "
        "flags an address as is_locked only when GoPlus recognizes it as a known "
        "third-party locker contract (e.g. Unicrypt, Team.Finance) - coverage varies by "
        "chain and is generally weaker outside Ethereum/BSC, so a low lp_locked_pct can "
        "mean 'actually unlocked' or just 'GoPlus doesn't recognize this locker'. Burn "
        "addresses are matched against a small known list and are always counted as "
        "permanently secured. top_unlocked_holder_pct is only the single largest "
        "non-locked/non-burned holder - top5_unlocked_holder_pct sums the top 5 such "
        "holders instead, since several wallets each under 50% individually can still "
        "collectively hold most of the LP. This tool checks LP lock/burn status only - "
        "it does not re-run the honeypot/tax checks from security.token_risk, and it "
        "does not evaluate transaction history for suspicious activity. Always "
        "cross-verify on a block explorer before trusting liquidity as safe."
    ),
}


# 2026-10-11 추가: 저가 1차 스크리닝 티어. GoPlus LP락(contract_health_audit과
# 동일 호출) + GeckoTerminal 최대유동성 풀(dex_liquidity_slippage와 동일 소스)만
# 묶은 최소 응답 - token_name/symbol, lp_holder_count, top5_unlocked_holder_pct 등
# 세부 필드는 의도적으로 빼서 contract_health_audit보다 더 가볍게 유지한다.
class TokenPrescreenResponse(BaseModel):
    generated_at: TimestampPair
    chain_id: int
    contract_address: str
    liquidity_usd: float | None = Field(
        default=None,
        description=(
            "Top pool's aggregate USD liquidity from GeckoTerminal (same source as "
            "dex.liquidity_slippage) - null when chain_id isn't mapped to a "
            "GeckoTerminal network, or no pool was found for this token."
        ),
    )
    liquidity_health: str = Field(
        description=(
            "Same categories/thresholds as security.contract_health_audit's own "
            "liquidity_health: LOCKED / PARTIALLY_LOCKED / UNLOCKED / NO_LP_DATA / "
            "UNKNOWN (GoPlus lookup itself failed)."
        )
    )
    risk_flags: list[str] = []
    data_source: str
    notice: str | None = None


TOKEN_PRESCREEN_EXAMPLE = {
    "generated_at": {"utc": "2026-10-11T12:00:00Z", "kst": "2026-10-11 21:00:00 KST"},
    "chain_id": 8453,
    "contract_address": "0x532f27101965dd16442e59d40670faf5ebb142e",
    "liquidity_usd": 128500.42,
    "liquidity_health": "LOCKED",
    "risk_flags": [],
    "data_source": "goplus+geckoterminal",
    "notice": (
        "Cheap first-pass filter only - combines GoPlus's LP lock/burn check (same "
        "signal as security.contract_health_audit, same underlying GoPlus call, no "
        "extra upstream cost) with GeckoTerminal's top-pool USD liquidity (same source "
        "as dex.liquidity_slippage). Does NOT check honeypot/tax/mint risk (use "
        "security.token_risk) or give the full LP-holder breakdown - use "
        "security.contract_health_audit for that. Intended use: call this first on a "
        "batch of candidates to cheaply drop the ones with no real liquidity or "
        "unlocked LP, then only spend the pricier token_risk/token_diagnostic calls on "
        "survivors."
    ),
}


# 2026-10-11 추가: GoPlus token_security 응답에 이미 들어있던(그동안 안 쓰던)
# fake_token/trust_list/honeypot_with_same_creator 필드만 뽑아 "이 컨트랙트가
# 유명 자산을 사칭하는가"를 알려준다. token_risk/contract_health_audit/
# token_prescreen과 동일한 GoPlus 호출 재사용 - 추가 업스트림 비용 없음.
# 2026-10-11 세션에서 실제 사칭 토큰(가짜 USDC)으로 실측 검증 완료 - 아래
# TOKEN_AUTHENTICITY_EXAMPLE이 그 실제 응답 기반.
class TokenAuthenticityResponse(BaseModel):
    generated_at: TimestampPair
    chain_id: int
    contract_address: str
    token_name: str | None = None
    token_symbol: str | None = None
    flagged_as_counterfeit: bool | None = Field(
        default=None,
        description=(
            "True when GoPlus's fake_token.value == 1 (this contract impersonates a "
            "known mainstream asset). False means GoPlus found no such flag on this "
            "contract at query time - NOT a positive guarantee of authenticity, just "
            "the absence of this one signal. Null only when the GoPlus lookup itself "
            "failed (see data_source/notice)."
        ),
    )
    true_token_address: str | None = Field(
        default=None,
        description=(
            "Only non-null when flagged_as_counterfeit is true - GoPlus's claimed "
            "address of the genuine asset being impersonated, on the same chain."
        ),
    )
    trust_list: bool | None = Field(
        default=None,
        description=(
            "True when GoPlus's trust_list flags this contract as a known, "
            "trustworthy token. False/absent does NOT imply risk (GoPlus's own "
            "wording) - sparsely populated even for well-known tokens. Null only "
            "when the GoPlus lookup itself failed."
        ),
    )
    honeypot_with_same_creator: int | None = Field(
        default=None,
        description=(
            "Count of other honeypot-flagged tokens deployed by the same creator "
            "address, per GoPlus. Not specific to impersonation, but a useful "
            "secondary signal from the same call at no extra cost."
        ),
    )
    risk_flags: list[str] = []
    data_source: str
    notice: str | None = None


TOKEN_AUTHENTICITY_EXAMPLE = {
    "generated_at": {"utc": "2026-10-11T13:00:00Z", "kst": "2026-10-11 22:00:00 KST"},
    "chain_id": 8453,
    "contract_address": "0x4fbeb3fe0f3131efc089bb4094618e5cfaf906f4",
    "token_name": "USD Coin",
    "token_symbol": "USDC",
    "flagged_as_counterfeit": True,
    "true_token_address": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    "trust_list": False,
    "honeypot_with_same_creator": 4,
    "risk_flags": ["flagged_as_counterfeit", "creator_has_other_honeypots"],
    "data_source": "goplus",
    "notice": (
        "Checks whether this contract impersonates a known mainstream asset, using "
        "GoPlus's fake_token/trust_list/honeypot_with_same_creator fields (same "
        "token_security call as security.token_risk/contract_health_audit/"
        "token_prescreen, no extra upstream cost). flagged_as_counterfeit=false is "
        "NOT proof of authenticity - only that GoPlus found no such flag at query "
        "time. No honeypot/tax/LP checks here - use token_risk/contract_health_audit "
        "for those. No Honeypot.is fallback exists for these fields."
    ),
}


class WhalePosition(BaseModel):
    coin: str
    side: str = Field(description="LONG or SHORT, derived from the sign of Hyperliquid's szi (signed size).")
    size: float
    entry_price: float
    mark_price: float | None = Field(
        default=None,
        description=(
            "Derived as position_value_usd / size, since clearinghouseState does not "
            "return a live mark price directly. Not a separately-fetched live quote."
        ),
    )
    position_value_usd: float
    leverage: float
    leverage_type: str = Field(description="cross or isolated, as reported by Hyperliquid.")
    max_leverage: float | None = Field(
        default=None,
        description=(
            "Hyperliquid's own reported leverage ceiling for this asset/account setting - "
            "not the leverage actually in use (see 'leverage' for that)."
        ),
    )
    unrealized_pnl_usd: float
    return_on_equity_pct: float | None = Field(
        default=None,
        description=(
            "Hyperliquid's own reported return-on-equity for this position, as a "
            "percentage. This is Hyperliquid's own ROE definition, which can differ from "
            "a naive unrealized_pnl_usd / margin_used calculation."
        ),
    )
    liquidation_price: float | None = None
    distance_to_liquidation_pct: float | None = Field(
        default=None,
        description="abs(mark_price - liquidation_price) / mark_price * 100. Null when Hyperliquid reports no liquidation price for this position.",
    )


class WhalePositionAuditResponse(BaseModel):
    generated_at: TimestampPair
    wallet_address: str
    account_value_usd: float | None = None
    total_margin_used_usd: float | None = None
    total_notional_position_usd: float | None = None
    withdrawable_usd: float | None = None
    margin_usage_pct: float | None = None
    open_position_count: int
    positions: list[WhalePosition] = []
    risk_flags: list[str] = []
    data_source: str
    notice: str | None = None


WHALE_AUDIT_EXAMPLE = {
    "generated_at": {"utc": "2026-09-07T12:00:00Z", "kst": "2026-09-07 21:00:00 KST"},
    "wallet_address": "0x31ca8395cf837de08b24da3f660e77761dfb974",
    "account_value_usd": 13104.51,
    "total_margin_used_usd": 4.97,
    "total_notional_position_usd": 100.03,
    "withdrawable_usd": 13099.55,
    "margin_usage_pct": 0.04,
    "open_position_count": 1,
    "positions": [
        {
            "coin": "ETH",
            "side": "LONG",
            "size": 0.0335,
            "entry_price": 2986.3,
            "mark_price": 2986.5,
            "position_value_usd": 100.03,
            "leverage": 20.0,
            "leverage_type": "isolated",
            "max_leverage": 50.0,
            "unrealized_pnl_usd": -0.0134,
            "return_on_equity_pct": -2.68,
            "liquidation_price": 2866.27,
            "distance_to_liquidation_pct": 4.02,
        }
    ],
    "risk_flags": [],
    "data_source": "Hyperliquid clearinghouseState (official public API)",
    "notice": (
        "This tool audits a wallet address you already know - it does not discover or "
        "rank 'smart money' wallets, because Hyperliquid's public API has no leaderboard "
        "or large-trader disclosure endpoint. mark_price is derived from "
        "position_value_usd / size (Hyperliquid does not return a separate live quote in "
        "this response), so it can lag the true mark price briefly during fast moves. "
        "risk_flags are computed from fixed numeric thresholds only (leverage >= 20x -> "
        "HIGH_LEVERAGE, distance_to_liquidation_pct < 15 -> NEAR_LIQUIDATION), not a "
        "judgment call about the trader. max_leverage and return_on_equity_pct are "
        "Hyperliquid's own reported fields (not derived by this tool)."
    ),
}


class TokenDiagnosticResponse(BaseModel):
    generated_at: TimestampPair
    chain_id: int
    contract_address: str
    token_name: str | None = None
    token_symbol: str | None = None
    is_honeypot: bool | None = None
    buy_tax_pct: float | None = None
    sell_tax_pct: float | None = None
    is_mintable: bool | None = None
    is_open_source: bool | None = None
    owner_renounced: bool | None = None
    holder_count: int | None = None
    liquidity_health: str
    lp_locked_pct: float | None = None
    lp_burned_pct: float | None = None
    top_unlocked_holder_pct: float | None = None
    top5_unlocked_holder_pct: float | None = Field(
        default=None,
        description="Sum of the top 5 non-locked/non-burned LP holders - see security.contract_health_audit's own field for detail.",
    )
    risk_flags: list[str] = Field(
        default=[],
        description="Deduped union of security.token_risk's and security.contract_health_audit's risk_flags - no new flags are computed here.",
    )
    risk_flags_count: int = Field(description="len(risk_flags) - a plain count, not a weighted score.")
    checks_completed: int = Field(description="How many of the 2 underlying checks (token_risk, contract_health_audit) returned real data (data_source != 'none').")
    checks_total: int = 2
    data_sources: list[str] = Field(description="Distinct data_source values from the 2 underlying checks, e.g. ['goplus'] or ['goplus', 'honeypot_is'].")
    notice: str | None = None


TOKEN_DIAGNOSTIC_EXAMPLE = {
    "generated_at": {"utc": "2026-09-07T12:00:00Z", "kst": "2026-09-07 21:00:00 KST"},
    "chain_id": 8453,
    "contract_address": "0x4200000000000000000000000000000000000006",
    "token_name": "Wrapped Ether",
    "token_symbol": "WETH",
    "is_honeypot": False,
    "buy_tax_pct": 0.0,
    "sell_tax_pct": 0.0,
    "is_mintable": False,
    "is_open_source": True,
    "owner_renounced": True,
    "holder_count": 125000,
    "liquidity_health": "LOCKED",
    "lp_locked_pct": 0.0,
    "lp_burned_pct": 98.7,
    "top_unlocked_holder_pct": 1.1,
    "top5_unlocked_holder_pct": 1.1,
    "risk_flags": [],
    "risk_flags_count": 0,
    "checks_completed": 2,
    "checks_total": 2,
    "data_sources": ["goplus"],
    "notice": (
        "This bundles security.token_risk and security.contract_health_audit into one "
        "call (same underlying GoPlus data, no new upstream calls, no new judgment "
        "logic) - it does not compute a composite score or letter grade. risk_flags is "
        "a plain deduped union of both tools' own flags; risk_flags_count is a count, "
        "not a weighted risk score. Does not cover token unlock/vesting risk - use "
        "unlocks.dump_risk separately for that (different input: symbol, not "
        "contract_address)."
    ),
}


class FundingRateResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    funding_rate: float | None = None
    funding_rate_percentage: float | None = None
    predicted_rate: float | None = None
    next_funding_time: TimestampPair | None = None
    funding_interval_hours: int | None = None
    mark_price: float | None = Field(
        default=None,
        description=(
            "Perpetual futures mark price at lookup time. Populated on both the Bybit "
            "and Binance paths."
        ),
    )
    index_price: float | None = Field(
        default=None,
        description=(
            "Underlying spot index price feeding the perpetual's funding calculation. "
            "Populated on both the Bybit and Binance paths."
        ),
    )
    open_interest_usd: float | None = Field(
        default=None,
        description=(
            "Total open interest in USD notional. Only available via the Bybit path "
            "(Bybit's openInterestValue field) - always null on the Binance fallback, "
            "since Binance's premiumIndex endpoint does not report open interest."
        ),
    )
    data_source: str
    notice: str | None = None


FUNDING_RATE_EXAMPLE = {
    "generated_at": {"utc": "2026-09-04T12:00:00Z", "kst": "2026-09-04 21:00:00 KST"},
    "symbol": "BTCUSDT",
    "funding_rate": 0.0001,
    "funding_rate_percentage": 0.01,
    "predicted_rate": 0.0001,
    "next_funding_time": {"utc": "2026-09-04T16:00:00Z", "kst": "2026-09-05 01:00:00 KST"},
    "funding_interval_hours": 8,
    "mark_price": 64250.5,
    "index_price": 64248.1,
    "open_interest_usd": 1234567890.0,
    "data_source": "bybit",
    "notice": (
        "funding_rate is the rate scheduled to take effect at the next settlement "
        "(next_funding_time). Neither Bybit nor Binance exposes a separate 'predicted' "
        "field, so predicted_rate is identical to funding_rate. open_interest_usd is "
        "only available via the Bybit path - it is null on the Binance fallback."
    ),
}


class SpotOhlcvCandle(BaseModel):
    open_time: TimestampPair
    open: float
    high: float
    low: float
    close: float
    volume: float


class MarketSpotOhlcvResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    interval: Optional[str] = None
    current_price_usd: Optional[float] = Field(
        default=None,
        description="Close price of the most recent candle (candles[-1].close) - not a separate live ticker call.",
    )
    candle_count: Optional[int] = None
    candles: list[SpotOhlcvCandle] = Field(
        default_factory=list,
        description="Oldest-to-newest. Capped at 300 rows per request (Coinbase Exchange fallback's own limit).",
    )
    data_source: Optional[str] = None
    notice: Optional[str] = None


MARKET_SPOT_OHLCV_EXAMPLE = {
    "generated_at": {"utc": "2026-12-20T09:00:00Z", "kst": "2026-12-20 18:00:00 KST"},
    "symbol": "BTCUSDT",
    "interval": "1d",
    "current_price_usd": 46458.1,
    "candle_count": 3,
    "candles": [
        {
            "open_time": {"utc": "2026-12-18T00:00:00Z", "kst": "2026-12-18 09:00:00 KST"},
            "open": 44839.1, "high": 46228.9, "low": 43821.8, "close": 45744.4, "volume": 21385.975336,
        },
        {
            "open_time": {"utc": "2026-12-19T00:00:00Z", "kst": "2026-12-19 09:00:00 KST"},
            "open": 45744.4, "high": 47483.4, "low": 45714.6, "close": 47076.1, "volume": 16981.464252,
        },
        {
            "open_time": {"utc": "2026-12-20T00:00:00Z", "kst": "2026-12-20 09:00:00 KST"},
            "open": 47076.1, "high": 47079.6, "low": 46143.1, "close": 46458.1, "volume": 5580.907631,
        },
    ],
    "data_source": "bybit",
    "notice": (
        "candles are sorted oldest-to-newest. Data source is Bybit spot klines (primary), "
        "falling back to Coinbase Exchange public candles if Bybit is unavailable - check "
        "data_source. Binance is deliberately not used here (this server's shared Render IP "
        "has a documented history of 451/418 blocks from Binance). limit is capped at 300 "
        "regardless of the value requested, matching Coinbase Exchange's own per-request cap."
    ),
}


# Hyperliquid 무기한선물의 mid가 oracle/mark에서 몇 bp 벌어졌는지 - 순수 계산값.
# elevated는 고정 임계값 비교 결과일 뿐 "조작 판정"이 아니다(logic.py의
# get_oracle_gap 참고).
class OracleGapResponse(BaseModel):
    generated_at: TimestampPair
    coin: str
    mid_price: float | None = None
    mark_price: float | None = None
    oracle_price: float | None = None
    mid_oracle_gap_bp: float | None = Field(
        default=None,
        description="(mid_price - oracle_price) / oracle_price * 10000, in basis points.",
    )
    mark_oracle_gap_bp: float | None = Field(
        default=None,
        description="(mark_price - oracle_price) / oracle_price * 10000, in basis points.",
    )
    elevated: bool = Field(
        description=(
            "True when abs(mid_oracle_gap_bp) >= alert_threshold_bp. A fixed-threshold "
            "boolean, not a manipulation determination - see notice."
        ),
    )
    alert_threshold_bp: float
    data_source: str
    notice: str | None = None


ORACLE_GAP_EXAMPLE = {
    "generated_at": {"utc": "2026-10-13T06:00:00Z", "kst": "2026-10-13 15:00:00 KST"},
    "coin": "ETH",
    "mid_price": 2505.3,
    "mark_price": 2500.1,
    "oracle_price": 2500.0,
    "mid_oracle_gap_bp": 21.2,
    "mark_oracle_gap_bp": 0.4,
    "elevated": True,
    "alert_threshold_bp": 15.0,
    "data_source": "hyperliquid",
    "notice": (
        "This is a single snapshot (no multi-minute trade-flow analysis) and elevated is "
        "a fixed-threshold boolean (abs(mid_oracle_gap_bp) >= alert_threshold_bp), not a "
        "manipulation determination - a large gap can also happen during real fast-moving "
        "markets. Hyperliquid's own mark/oracle prices are unaffected by short-lived mid "
        "swings (they blend multiple sources), which is why a protocol that prices directly "
        "off the mid instead of mark/oracle is exposed to this - see the 2026-10-10 "
        "Papertrade incident on HyperEVM."
    ),
}


# 2026-10-18 저가 티어 - 기존 FundingRateResponse/OracleGapResponse의 얇은
# wrapper. app/logic.py의 get_funding_rate_value/get_oracle_gap_bp 참고.
class FundingRateValueResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    funding_rate: float | None = None
    funding_rate_percentage: float | None = None
    data_source: str
    notice: str | None = None


FUNDING_RATE_VALUE_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "symbol": "BTCUSDT",
    "funding_rate": 0.0001,
    "funding_rate_percentage": 0.01,
    "data_source": "bybit",
    "notice": (
        "Thin wrapper around derivatives.funding_rate - same underlying call, just the "
        "rate number without mark/index price or open interest."
    ),
}


class OracleGapBpResponse(BaseModel):
    generated_at: TimestampPair
    coin: str
    mid_oracle_gap_bp: float | None = None
    mark_oracle_gap_bp: float | None = None
    elevated: bool = Field(
        description=(
            "True when abs(mid_oracle_gap_bp) >= alert_threshold_bp. A fixed-threshold "
            "boolean, not a manipulation determination."
        ),
    )
    alert_threshold_bp: float
    data_source: str
    notice: str | None = None


ORACLE_GAP_BP_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "coin": "ETH",
    "mid_oracle_gap_bp": 21.2,
    "mark_oracle_gap_bp": 0.4,
    "elevated": True,
    "alert_threshold_bp": 15.0,
    "data_source": "hyperliquid",
    "notice": (
        "Thin wrapper around market.oracle_gap - same underlying call, just the two bp "
        "gap numbers and the elevated flag, without the absolute mid/mark/oracle prices."
    ),
}


class FundingAprMatrixResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    funding_rate_percentage: float | None = None
    funding_interval_hours: int | None = None
    periods_per_year: int | None = None
    annualized_rate_pct: float | None = None
    funding_collector_side: str | None = None
    daily_funding_income_pct: float | None = None
    assumed_round_trip_cost_pct: float
    breakeven_days: float | None = None
    data_source: str
    notice: str | None = None


FUNDING_APR_EXAMPLE = {
    "generated_at": {"utc": "2026-09-07T12:00:00Z", "kst": "2026-09-07 21:00:00 KST"},
    "symbol": "BTCUSDT",
    "funding_rate_percentage": 0.01,
    "funding_interval_hours": 8,
    "periods_per_year": 1095,
    "annualized_rate_pct": 10.95,
    "funding_collector_side": "SHORT",
    "daily_funding_income_pct": 0.03,
    "assumed_round_trip_cost_pct": 0.2,
    "breakeven_days": 6.67,
    "data_source": "bybit",
    "notice": (
        "annualized_rate_pct is a flat extrapolation of the CURRENT funding rate "
        "(periods_per_year x current rate) - it assumes the rate stays constant, which "
        "funding rates rarely do over a full year. breakeven_days assumes a constant "
        "funding_collector_side position and a flat assumed_round_trip_cost_pct covering "
        "entry+exit trading fees on both the spot and perpetual legs - it excludes margin "
        "borrow cost, spot-perp basis risk, and perp liquidation risk. Re-verify with your "
        "actual exchange fee tier before sizing a real carry trade."
    ),
}



class SlippageTier(BaseModel):
    trade_size_usd: float = Field(
        description="Fixed hypothetical trade size in USD for this tier ($1,000 / $5,000 / $10,000)."
    )
    estimated_price_impact_pct: float | None = Field(
        default=None,
        description=(
            "Estimated price impact percentage at this trade size, using the same "
            "constant-product (x*y=k) 50:50 approximation as estimated_slippage_pct."
        ),
    )
    warning_level: str | None = Field(
        default=None,
        description=(
            "Heuristic risk label for this tier: LOW (<1% impact), MEDIUM (1-3%), or "
            "HIGH (>3%). This is AlphaPipeline's own threshold, not an industry standard."
        ),
    )


# quote_token_is_stablecoin이 false/null일 때, 그래도 이 토큰에 USD 직결 풀이
# 존재한다면 그 풀 정보를 담는다 - 멀티홉 없이 재조회할 수 있게 하기 위함.
# (주의: 이 클래스는 docstring을 쓰지 않는다 - BaseModel의 docstring은
# model_json_schema()에 description으로 그대로 노출되어 Bazaar 확장 스키마를
# 통해 공개 402 응답에 그대로 실린다. 다른 nested model들과 동일하게 Field()로만
# 설명을 넣는다.)
class AlternateDirectPool(BaseModel):
    pool_address: str | None = Field(default=None, description="The alternate pool's contract address.")
    pool_name: str | None = None
    liquidity_usd: float | None = None
    quote_token_symbol: str | None = None


class DexSlippageResponse(BaseModel):
    generated_at: TimestampPair
    network: str
    pool_address: str | None = None
    token_address: str | None = None
    pool_name: str | None = None
    liquidity_usd: float | None = None
    volume_24h_usd: float | None = None
    trade_size_usd: float
    estimated_slippage_pct: float | None = None
    price_impact_model: str
    slippage_tiers: list[SlippageTier] | None = Field(
        default=None,
        description=(
            "Fixed $1,000/$5,000/$10,000 price-impact tiers computed from the same pool "
            "liquidity data, independent of the trade_size_usd query parameter - lets an "
            "agent gauge depth at a glance without multiple calls."
        ),
    )
    quote_token_symbol: str | None = Field(
        default=None,
        description=(
            "Parsed from GeckoTerminal's pool_name (e.g. 'USDC' from 'WETH / USDC 0.05%'). "
            "Null when the pool name doesn't match the expected 'BASE / QUOTE' format."
        ),
    )
    quote_token_is_stablecoin: bool | None = Field(
        default=None,
        description=(
            "Whether quote_token_symbol is a known USD stablecoin (USDC/USDbC/USDT/DAI/etc.). "
            "If false or null, this pool does not quote directly against USD - converting the "
            "output to USD requires an additional hop/swap that this estimate does not account "
            "for. This endpoint always picks the single most-liquid pool for a token, which is "
            "not guaranteed to be USD-quoted."
        ),
    )
    pool_fee_pct: float | None = Field(
        default=None,
        description=(
            "Swap fee tier of the selected pool (e.g. 0.05 for a 0.05% Uniswap v3 tier), "
            "parsed from pool_name. Disclosed for your own accounting only - NOT "
            "subtracted from estimated_slippage_pct or slippage_tiers."
        ),
    )
    assumed_gas_cost_usd: float | None = Field(
        default=None,
        description=(
            "Flat per-swap gas cost estimate for this network (same table used by "
            "arb-spread-matrix), not a live on-chain gas quote."
        ),
    )
    direct_stablecoin_pool_exists: bool | None = Field(
        default=None,
        description=(
            "Whether ANY pool for this token (not just the single most-liquid one "
            "selected above) is quoted directly against a USD stablecoin. Null when "
            "you passed pool_address directly instead of token_address - the full "
            "pool list for the token was never fetched, so this can't be checked."
        ),
    )
    alternate_direct_pool: AlternateDirectPool | None = Field(
        default=None,
        description=(
            "Only populated when quote_token_is_stablecoin is false/null AND a "
            "stablecoin-quoted pool exists elsewhere for this token - gives that "
            "pool's address/name/liquidity so you can re-query this endpoint with "
            "that pool_address instead of assuming a multi-hop route is required."
        ),
    )
    data_source: str
    notice: str | None = None


DEX_SLIPPAGE_EXAMPLE = {
    "generated_at": {"utc": "2026-09-04T12:00:00Z", "kst": "2026-09-04 21:00:00 KST"},
    "network": "base",
    "pool_address": "0xd0b53d9277642d899df5c87a3966a349a798f224",
    "token_address": None,
    "pool_name": "WETH / USDC 0.05%",
    "liquidity_usd": 25000000.0,
    "volume_24h_usd": 8500000.0,
    "trade_size_usd": 10000.0,
    "estimated_slippage_pct": 0.08,
    "price_impact_model": "constant_product_50_50_approximation",
    "slippage_tiers": [
        {"trade_size_usd": 1000.0, "estimated_price_impact_pct": 0.008, "warning_level": "LOW"},
        {"trade_size_usd": 5000.0, "estimated_price_impact_pct": 0.04, "warning_level": "LOW"},
        {"trade_size_usd": 10000.0, "estimated_price_impact_pct": 0.08, "warning_level": "LOW"},
    ],
    "quote_token_symbol": "USDC",
    "quote_token_is_stablecoin": True,
    "pool_fee_pct": 0.05,
    "assumed_gas_cost_usd": 0.05,
    "direct_stablecoin_pool_exists": True,
    "alternate_direct_pool": None,
    "data_source": "geckoterminal",
    "notice": (
        "Slippage is an approximation computed only from the pool's aggregate USD "
        "liquidity as reported by GeckoTerminal - it assumes the pool is a standard "
        "constant-product (x*y=k) AMM with the two tokens in a 50:50 ratio. Actual "
        "slippage can differ significantly for Uniswap v3-style concentrated-liquidity "
        "pools or stableswap pools - always re-verify with an on-chain quote before "
        "trading. slippage_tiers uses the same approximation at three fixed sizes "
        "regardless of the trade_size_usd you passed in; warning_level thresholds (LOW "
        "<1%, MEDIUM 1-3%, HIGH >3%) are AlphaPipeline's own heuristic, not an industry "
        "standard. assumed_gas_cost_usd is a flat per-swap estimate, not a live gas "
        "quote. quote_token_is_stablecoin tells you whether this pool's quote side is a "
        "USD stablecoin - if false or null, converting to USD requires an additional "
        "hop this estimate does not account for; direct_stablecoin_pool_exists/"
        "alternate_direct_pool tell you whether a different pool for this same token "
        "could be used instead to avoid that hop entirely."
    ),
}


class ArbSpreadResponse(BaseModel):
    generated_at: TimestampPair
    symbol: str
    network: str
    pool_address: str | None = None
    status_message: str
    is_profitable: bool
    gross_spread_pct: float | None = None
    net_spread_pct: float | None = None
    direction: str | None = None
    cex_price_usd: float | None = None
    dex_price_usd: float | None = None
    trade_size_usd: float
    assumed_gas_cost_usd: float
    pool_fee_pct: float | None = Field(
        default=None,
        description=(
            "DEX pool's fee tier parsed from GeckoTerminal's pool name (e.g. 0.05 for "
            "a 0.05% pool). Informational only - net_spread_pct does NOT subtract it."
        ),
    )
    min_spread_threshold_pct: float
    data_source: str
    notice: str | None = None


ARB_SPREAD_EXAMPLE = {
    "generated_at": {"utc": "2026-09-07T12:00:00Z", "kst": "2026-09-07 21:00:00 KST"},
    "symbol": "SUI",
    "network": "base",
    "pool_address": "0x4a3636608d7bc5776cb19eb72caa36ebb9bd9e5b",
    "status_message": "Spread is 0.45%, below 0.8% threshold (Unprofitable).",
    "is_profitable": False,
    "gross_spread_pct": 0.52,
    "net_spread_pct": 0.45,
    "direction": "DEX_TO_CEX",
    "cex_price_usd": 3.521,
    "dex_price_usd": 3.503,
    "trade_size_usd": 1000.0,
    "assumed_gas_cost_usd": 0.05,
    "pool_fee_pct": 0.3,
    "min_spread_threshold_pct": 0.8,
    "data_source": "coinbase+geckoterminal",
    "notice": (
        "CEX-side price is Coinbase spot (CoinGecko fallback), not a specific exchange "
        "orderbook - it does not reflect actual tradable depth on any single exchange. "
        "DEX-side price is read from GeckoTerminal's pool price fields. net_spread_pct "
        "only subtracts an assumed flat gas cost - it does NOT subtract the DEX pool's "
        "own swap fee (see pool_fee_pct), CEX trading fees, CEX deposit/withdrawal "
        "availability, or slippage beyond trade_size_usd. A spread that looks profitable "
        "before the pool fee may not be after it - re-verify with live quotes before "
        "executing a real trade."
    ),
}


class TimeRemaining(BaseModel):
    days: int
    hours: int
    minutes: int


class MacroCalendarEventBrief(BaseModel):
    event_name: str
    event_type: str
    event_datetime: TimestampPair
    impact_level: str
    tags: list[str] = []


class MacroDdayResponse(BaseModel):
    generated_at: TimestampPair
    event_name: str | None = None
    event_type: str | None = None
    event_datetime: TimestampPair | None = None
    d_day: int | None = None
    time_remaining: TimeRemaining | None = None
    impact_level: str | None = None
    tags: list[str] = []
    description: str | None = None
    upcoming_events: list[MacroCalendarEventBrief] = []
    data_source: str
    notice: str | None = None


MACRO_DDAY_EXAMPLE = {
    "generated_at": {"utc": "2026-09-03T12:00:00Z", "kst": "2026-09-03 21:00:00 KST"},
    "event_name": "FOMC Rate Decision (September, includes SEP)",
    "event_type": "FOMC",
    "event_datetime": {"utc": "2026-09-16T18:00:00Z", "kst": "2026-09-17 03:00:00 KST"},
    "d_day": 13,
    "time_remaining": {"days": 13, "hours": 6, "minutes": 0},
    "impact_level": "HIGH",
    "tags": ["rate-decision", "fomc", "interest-rates"],
    "description": "Federal Reserve interest rate decision and policy statement.",
    "upcoming_events": [
        {
            "event_name": "CPI (September 2026)",
            "event_type": "CPI",
            "event_datetime": {"utc": "2026-10-14T12:30:00Z", "kst": "2026-10-14 21:30:00 KST"},
            "impact_level": "HIGH",
            "tags": ["inflation", "cpi", "cpi-report"],
        },
        {
            "event_name": "NFP (September 2026)",
            "event_type": "NFP",
            "event_datetime": {"utc": "2026-10-02T12:30:00Z", "kst": "2026-10-02 21:30:00 KST"},
            "impact_level": "HIGH",
            "tags": ["employment", "nfp", "jobs-report"],
        },
    ],
    "data_source": "static_2026_macro_calendar",
    "notice": (
        "This calendar statically embeds the 2026 FOMC rate decision, US CPI, and US "
        "employment (NFP) schedule based on official Federal Reserve/BLS release dates - "
        "no live external API is called. The Fed/BLS can change these dates later and the "
        "2027 schedule is not yet included, so re-verify against official sources "
        "(federalreserve.gov, bls.gov) before any important decision."
    ),
}


class PredictionNegRiskArbitrageResponse(BaseModel):
    generated_at: TimestampPair
    event_slug: str
    num_outcomes: int
    basket_ask_sum: float | None = None
    basket_bid_sum: float | None = None
    buy_basket_gross_edge_usd: float | None = None
    sell_basket_gross_edge_usd: float | None = None
    assumed_round_trip_cost_pct: float
    buy_basket_net_edge_usd: float | None = None
    sell_basket_net_edge_usd: float | None = None
    buy_basket_capacity_shares: float
    sell_basket_capacity_shares: float
    buy_basket_capacity_notional_usd: float | None = None
    sell_basket_capacity_notional_usd: float | None = None
    buy_basket_capacity_vwap_notional_usd: float | None = Field(
        default=None,
        description=(
            "Same capacity as buy_basket_capacity_shares, but priced by walking the "
            "actual order-book depth (volume-weighted) instead of using each leg's "
            "top-of-book price - a more realistic fill cost than "
            "buy_basket_capacity_notional_usd. Null if depth data was insufficient."
        ),
    )
    sell_basket_capacity_vwap_notional_usd: float | None = Field(
        default=None,
        description=(
            "VWAP-priced equivalent of sell_basket_capacity_notional_usd - see "
            "buy_basket_capacity_vwap_notional_usd."
        ),
    )
    opportunity: str
    arbitrage_viable: bool
    oldest_book_snapshot_time: TimestampPair | None = Field(
        default=None,
        description=(
            "The oldest of each leg's own order-book snapshot timestamp - the staleness "
            "bottleneck across all legs, since the whole basket calculation is only as "
            "fresh as its stalest leg. Null if no leg reported a timestamp."
        ),
    )
    data_source: str
    notice: str | None = None


NEG_RISK_ARBITRAGE_EXAMPLE = {
    "generated_at": {"utc": "2026-09-08T12:00:00Z", "kst": "2026-09-08 21:00:00 KST"},
    "event_slug": "presidential-election-winner-2028",
    "num_outcomes": 5,
    "basket_ask_sum": 0.94,
    "basket_bid_sum": 0.88,
    "buy_basket_gross_edge_usd": 0.06,
    "sell_basket_gross_edge_usd": -0.12,
    "assumed_round_trip_cost_pct": 1.5,
    "buy_basket_net_edge_usd": 0.045,
    "sell_basket_net_edge_usd": -0.135,
    "buy_basket_capacity_shares": 42.0,
    "sell_basket_capacity_shares": 0.0,
    "buy_basket_capacity_notional_usd": 39.48,
    "sell_basket_capacity_notional_usd": 0.0,
    "buy_basket_capacity_vwap_notional_usd": 39.71,
    "sell_basket_capacity_vwap_notional_usd": None,
    "opportunity": "buy_basket",
    "arbitrage_viable": True,
    "oldest_book_snapshot_time": {"utc": "2026-09-08T11:59:58Z", "kst": "2026-09-08 20:59:58 KST"},
    "data_source": "polymarket-gamma+clob",
    "notice": (
        "*_capacity_shares is how many full baskets (1 share of every outcome) you could "
        "execute right now within max_slippage_pct of each leg's best price - "
        "arbitrage_viable=false with a positive edge usually means the edge is real but "
        "too thin to size meaningfully. *_capacity_notional_usd prices that capacity at "
        "each leg's top-of-book price, which is optimistic for any size beyond the first "
        "price level - *_capacity_vwap_notional_usd instead prices it by walking the same "
        "depth used to compute capacity_shares, so it reflects the actual average cost of "
        "filling that size (null if depth data was insufficient). oldest_book_snapshot_time "
        "is the staleness bottleneck across all legs. Cross-check the specific "
        "leg you intend to trade with prediction.exit_capacity_audit before sizing a real "
        "position."
    ),
}


class PredictionExitCapacityAuditResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    side: str
    position_size_shares: float
    executable: bool
    best_quote: float | None = None
    avg_exit_price: float | None = None
    price_impact_pct: float | None = None
    max_executable_shares: float
    book_snapshot_time: TimestampPair | None = Field(
        default=None,
        description="The order book's own reported snapshot timestamp, so you can judge how fresh this read is.",
    )
    tick_size: float | None = Field(
        default=None,
        description="Polymarket's own reported minimum price increment for this market. Null if the book response didn't include it.",
    )
    min_order_size: float | None = Field(
        default=None,
        description="Polymarket's own reported minimum order size for this market. Null if the book response didn't include it.",
    )
    data_source: str
    notice: str | None = None


EXIT_CAPACITY_AUDIT_EXAMPLE = {
    "generated_at": {"utc": "2026-09-08T12:00:00Z", "kst": "2026-09-08 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "side": "sell",
    "position_size_shares": 500.0,
    "executable": True,
    "best_quote": 0.62,
    "avg_exit_price": 0.609,
    "price_impact_pct": 1.77,
    "max_executable_shares": 500.0,
    "book_snapshot_time": {"utc": "2026-09-08T11:59:59Z", "kst": "2026-09-08 20:59:59 KST"},
    "tick_size": 0.01,
    "min_order_size": 5.0,
    "data_source": "polymarket-clob",
    "notice": (
        "executable=false means the current book cannot fully fill this size - "
        "max_executable_shares is how much you could get out of (or into) right now at "
        "the prices already walked through above. This is a live, point-in-time "
        "snapshot, not an average or historical liquidity figure - book_snapshot_time is "
        "the order book's own reported snapshot timestamp, so you can judge how fresh "
        "this read is. tick_size and min_order_size are Polymarket's own reported "
        "order-sizing constraints for this market (null if the book response didn't "
        "include them)."
    ),
}


# 2026-10-18 Phase 2 두 번째 항목 (architecture-roadmap.md "TWAP/VWAP Metrics")
# - exit_capacity_audit와 같은 Polymarket 오더북 데이터를 재사용. 신규
# 업스트림 의존성 없음. app/logic.py의 get_order_split_guide 참고.
class PredictionOrderSplitGuideResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    side: str
    position_size_shares: float
    max_price_impact_pct_per_slice: float
    executable_now: bool = Field(
        description="Whether the FULL position_size_shares fills on this same book right now, same definition as exit_capacity_audit's `executable`."
    )
    full_size_price_impact_pct: float | None = Field(
        default=None,
        description="Price impact if the whole position were filled in one shot on this book right now - the baseline that splitting is meant to improve on.",
    )
    max_single_clip_shares: float = Field(
        description="The largest single clip, from this snapshot's best price, that keeps price impact at or under max_price_impact_pct_per_slice."
    )
    recommended_slice_count: int | None = Field(
        default=None, description="ceil(position_size_shares / max_single_clip_shares). Null if the book has no depth at all."
    )
    recommended_slice_size_shares: float | None = Field(
        default=None, description="position_size_shares / recommended_slice_count, i.e. an even split."
    )
    book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str | None = None


ORDER_SPLIT_GUIDE_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "side": "sell",
    "position_size_shares": 2000.0,
    "max_price_impact_pct_per_slice": 1.0,
    "executable_now": True,
    "full_size_price_impact_pct": 4.1,
    "max_single_clip_shares": 500.0,
    "recommended_slice_count": 4,
    "recommended_slice_size_shares": 500.0,
    "book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "Single-snapshot order-book calculation - it has no idea whether the book refills "
        "between clips in real trading, so max_single_clip_shares and the recommended slice "
        "count are only valid 'if you replayed this exact snapshot repeatedly', not a "
        "guarantee about live execution. Not investment advice."
    ),
}


# 2026-10-18 Phase 3 "Pre-Flight Quantitative Risk Metrics" (3종) -
# exit_capacity_audit와 같은 Polymarket 오더북 데이터를 재사용. 신규
# 업스트림 의존성 없음. 전부 판정(verdict) 필드 없음 - architecture-roadmap.md
# 원칙 1(Deterministic Metric Delivery)과 일치.
class PredictionBidAskSpreadPctResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    mid_price: float | None = None
    spread_abs: float | None = None
    spread_pct: float | None = Field(
        default=None, description="(best_ask - best_bid) / mid_price * 100. Null if either side of the book is empty."
    )
    book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str | None = None


BID_ASK_SPREAD_PCT_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "best_bid": 0.47,
    "best_ask": 0.49,
    "mid_price": 0.48,
    "spread_abs": 0.02,
    "spread_pct": 4.167,
    "book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "Single-snapshot top-of-book spread - not a liquidity or executability measure "
        "(use exit_capacity_audit/order_split_guide for that)."
    ),
}


class PredictionOrderbookImbalanceRatioResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    depth_band_pct: float
    best_bid: float | None = None
    best_ask: float | None = None
    bid_depth_shares: float
    ask_depth_shares: float
    imbalance_ratio: float | None = Field(
        default=None,
        description="bid_depth_shares / (bid_depth_shares + ask_depth_shares). 0.5 = balanced, closer to 1.0 = bid-side depth dominant, closer to 0.0 = ask-side dominant. Null if both sides are empty.",
    )
    book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str | None = None


ORDERBOOK_IMBALANCE_RATIO_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "depth_band_pct": 5.0,
    "best_bid": 0.47,
    "best_ask": 0.49,
    "bid_depth_shares": 1200.0,
    "ask_depth_shares": 800.0,
    "imbalance_ratio": 0.6,
    "book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "Depth is summed within depth_band_pct of each side's own best quote, not a fixed "
        "number of levels. imbalance_ratio is a descriptive statistic only - not a "
        "prediction of price direction."
    ),
}


class PredictionLiquidityDepthAfterHaircutResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    side: str
    haircut_pct: float
    max_price_impact_pct: float
    best_quote: float | None = None
    depth_shares_before_haircut: float
    depth_shares_after_haircut: float = Field(
        description="Same calculation as depth_shares_before_haircut, but with the top-of-book level's size discounted by haircut_pct first."
    )
    book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str | None = None


LIQUIDITY_DEPTH_AFTER_HAIRCUT_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "side": "sell",
    "haircut_pct": 10.0,
    "max_price_impact_pct": 5.0,
    "best_quote": 0.47,
    "depth_shares_before_haircut": 2200.0,
    "depth_shares_after_haircut": 1980.0,
    "book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "The haircut models the risk that a resting order at the very best price gets "
        "cancelled before you can trade against it - it does not detect or flag actual "
        "spoofing. Not investment advice."
    ),
}


# ===== prediction.polymarket_fee_estimate (2026-10-18) - Engineering Precision
# Backlog 3 "Polymarket 동적 수수료율". fee_rate는 하드코딩 없이 Polymarket
# 공식 GET /fee-rate에서 매 호출 실측 - app/logic.py's get_polymarket_fee_estimate
# 모듈 코멘트에 조사 근거 전체 정리돼 있음. =====
class PredictionPolymarketFeeEstimateResponse(BaseModel):
    generated_at: TimestampPair
    token_id: str
    market_slug: str | None = None
    shares: float
    price: float
    price_source: str = Field(
        description="'explicit' if you passed price yourself, else 'book_best_sell'/'book_best_buy' "
        "depending on side."
    )
    base_fee_bp: float = Field(
        description="Raw basis-point value read live from Polymarket's own GET /fee-rate for this "
        "exact token_id - never hardcoded."
    )
    fee_rate: float = Field(description="base_fee_bp / 10000.")
    fee_usd: float = Field(
        description="shares * fee_rate * price * (1 - price) - Polymarket's own bell-curve taker-fee "
        "formula, peaking at a $0.50 price."
    )
    book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str | None = None


POLYMARKET_FEE_ESTIMATE_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "token_id": "78901234567890123456789012345678901234567890123456789012345678",
    "market_slug": "will-btc-hit-150k-by-2028",
    "shares": 100.0,
    "price": 0.47,
    "price_source": "book_best_sell",
    "base_fee_bp": 30.0,
    "fee_rate": 0.003,
    "fee_usd": 0.07473,
    "book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "Taker fee only - Polymarket makers pay 0 across every category (see "
        "docs.polymarket.com/trading/fees). fee_rate is read live from Polymarket's own GET "
        "/fee-rate endpoint for this exact token_id (base_fee, basis points) - never hardcoded, "
        "since per-category rates have changed more than once according to Polymarket's own "
        "reference docs. fee_usd = shares * fee_rate * price * (1 - price), the official "
        "bell-curve formula (peaks at a $0.50 price, falls toward zero near $0/$1) - verified "
        "against docs.polymarket.com/trading/fees on 2026-10-18, not an unverified third-party "
        "claim. Rounded to 5 decimals with a 0.00001 USDC floor on any nonzero fee, per "
        "Polymarket's own stated rounding rule. This is Polymarket's exchange fee only - it does "
        "not include gas, slippage, or AlphaPipeline's own charge for this call."
    ),
}


# ===== prediction.polymarket_mispricing (2026-10-18) - Engineering Precision
# Backlog 4 "Polymarket용 internal_mispricing 확장". 정산조건 동일성은 서버가
# 추론하지 않고 호출자가 보증 - app/logic.py's get_polymarket_mispricing 모듈
# 코멘트에 조사 근거 전체 정리돼 있음. =====
class PolymarketMispricingViolation(BaseModel):
    lower_strike: float
    lower_token_id: str
    lower_strike_yes_price: float
    higher_strike: float
    higher_token_id: str
    higher_strike_yes_price: float
    violation_bp: float = Field(
        description="(higher_strike_yes_price - lower_strike_yes_price) * 10000. Always positive "
        "when present - a positive value is what makes this a violation."
    )
    max_riskless_profit_per_usd: float = Field(
        description="Textbook upper bound (= the violation size itself) per $1 notional on the "
        "smaller leg, before fees/slippage/execution risk. Not investment advice."
    )


class PredictionPolymarketMispricingResponse(BaseModel):
    generated_at: TimestampPair
    rungs_checked: int
    rungs_skipped_empty_book: int = Field(
        description="Rungs whose order book had neither a bid nor an ask - excluded from the "
        "monotonicity check entirely."
    )
    violation_count: int
    violations: list[PolymarketMispricingViolation]
    oldest_book_snapshot_time: TimestampPair | None = None
    data_source: str
    notice: str


POLYMARKET_MISPRICING_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "rungs_checked": 3,
    "rungs_skipped_empty_book": 0,
    "violation_count": 1,
    "violations": [
        {
            "lower_strike": 100000.0,
            "lower_token_id": "78901234567890123456789012345678901234567890123456789012345678",
            "lower_strike_yes_price": 0.40,
            "higher_strike": 110000.0,
            "higher_token_id": "11223344556677889900112233445566778899001122334455667788990011",
            "higher_strike_yes_price": 0.45,
            "violation_bp": 500.0,
            "max_riskless_profit_per_usd": 0.05,
        }
    ],
    "oldest_book_snapshot_time": {"utc": "2026-10-18T11:59:59Z", "kst": "2026-10-18 20:59:59 KST"},
    "data_source": "polymarket-clob",
    "notice": (
        "IMPORTANT: this endpoint does NOT verify or infer settlement-condition equivalence "
        "between the rungs you supply - Polymarket's Gamma API has no reliable field for that "
        "(conditionId/questionId are unique per market, and negRisk groups are mutually-"
        "exclusive-outcome groups, not strike ladders). You are asserting that every "
        "token_id/market_slug you pass already shares the same underlying asset and the same "
        "expiry/resolution date; passing unrelated markets will produce a meaningless or false "
        "arbitrage signal. Only a pure monotonicity check runs here - higher strike must not be "
        "priced above a lower strike. max_riskless_profit_per_usd is a textbook upper bound (the "
        "violation size itself): it ignores trading fees (see prediction.polymarket_fee_estimate), "
        "slippage, position limits, and the risk that one leg fails to fill. Not investment advice."
    ),
}


# ===== prediction.polymarket_search (2026-12-20) - Glama Completeness gap: a
# keyword search/discovery tool so callers don't need to already know an
# event_slug/market_slug before using the other Polymarket tools. =====
class PolymarketSearchMarket(BaseModel):
    market_slug: str | None = None
    question: str | None = None
    condition_id: str | None = None
    outcomes: list[str] | None = Field(
        default=None, description="Usually ['Yes', 'No'], parallel-indexed with outcome_prices/token_ids."
    )
    outcome_prices: list[float | None] | None = None
    token_ids: list[str] | None = Field(
        default=None, description="CLOB token IDs, parallel-indexed with outcomes."
    )
    volume_usd: float | None = None
    liquidity_usd: float | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    end_date_utc: str | None = None


class PolymarketSearchEvent(BaseModel):
    event_slug: str | None = None
    title: str | None = None
    volume_usd: float | None = None
    end_date_utc: str | None = None
    market_count: int
    markets: list[PolymarketSearchMarket]


class PredictionPolymarketSearchResponse(BaseModel):
    success: bool
    generated_at: TimestampPair
    query: str
    event_count: int
    total_matches_available: int | None = Field(
        default=None, description="Gamma API's own total match count across all pages - usually far larger than event_count."
    )
    events: list[PolymarketSearchEvent]
    notice: str


POLYMARKET_SEARCH_EXAMPLE = {
    "success": True,
    "generated_at": {"utc": "2026-12-20T12:00:00Z", "kst": "2026-12-20 21:00:00 KST"},
    "query": "bitcoin price december",
    "event_count": 1,
    "total_matches_available": 834,
    "events": [
        {
            "event_slug": "what-price-will-bitcoin-hit-in-december-2026",
            "title": "What price will Bitcoin hit in December 2026?",
            "volume_usd": 10566365.12,
            "end_date_utc": "2027-01-01T05:00:00Z",
            "market_count": 2,
            "markets": [
                {
                    "market_slug": "will-bitcoin-reach-95000-by-december-31-2026-from-june-8",
                    "question": "Will Bitcoin reach $95,000 by December 31, 2026?",
                    "condition_id": "0xacec7e5b90ccb1ac4c950e3aff18156d6ce1bb7b0c87c001a281279412dca784",
                    "outcomes": ["Yes", "No"],
                    "outcome_prices": [0.0015, 0.9985],
                    "token_ids": [
                        "37011650970792437921328530439273985710481032638212715110420998355785945483754",
                        "101492056351751833920629364005167338435431925816936377971961169353021340085257",
                    ],
                    "volume_usd": 2404005.35,
                    "liquidity_usd": 142495.75,
                    "best_bid": 0.001,
                    "best_ask": 0.002,
                    "end_date_utc": "2027-01-01T05:00:00Z",
                },
                {
                    "market_slug": "will-bitcoin-dip-to-60k-by-december-31-2026-from-june-8-887",
                    "question": "Will Bitcoin dip to $60,000 by December 31, 2026?",
                    "condition_id": "0xa157e53c8320fcd217eaa4ae32e1af69baa8a4268e8143b61961238f21a747d6",
                    "outcomes": ["Yes", "No"],
                    "outcome_prices": [1.0, 0.0],
                    "token_ids": [
                        "82701536399559950620636707741560958668163621404509157462083334619240092288417",
                        "83305373320022434844236884673251973645009893895890167837183145588405400137299",
                    ],
                    "volume_usd": 137448.13,
                    "liquidity_usd": None,
                    "best_bid": 0.999,
                    "best_ask": 1.0,
                    "end_date_utc": "2027-01-01T05:00:00Z",
                },
            ],
        }
    ],
    "notice": (
        "Only active, unresolved markets are included (an event can stay 'active' while "
        "individual markets inside it have already resolved - filtered here). Use "
        "market_slug + outcome ('yes'/'no') with prediction.exit_capacity_audit, "
        "prediction.order_split_guide, prediction.bid_ask_spread_pct, "
        "prediction.orderbook_imbalance_ratio, prediction.liquidity_depth_after_haircut or "
        "prediction.polymarket_fee_estimate - or event_slug with prediction.neg_risk_arbitrage "
        "for multi-outcome baskets. Gamma API search is approximate full-text matching over "
        "titles/descriptions, not exact - verify the question text matches your intent before "
        "trading on it."
    ),
}


class TokenSearchTokenRef(BaseModel):
    address: str | None = None
    symbol: str | None = None
    name: str | None = None
    decimals: int | None = None


class TokenSearchResult(BaseModel):
    network: str | None = Field(default=None, description="GeckoTerminal network slug (e.g. 'base', 'eth') - pass to dex.liquidity_slippage as-is.")
    chain_id: int | None = Field(default=None, description="EVM chain id, only set for the 7 chains this project's security.* tools map (Base/Ethereum/BSC/Polygon/Arbitrum/Optimism/Avalanche).")
    dex: str | None = None
    pool_address: str | None = None
    pool_name: str | None = None
    base_token: TokenSearchTokenRef
    quote_token: TokenSearchTokenRef | None = None
    price_usd: float | None = None
    liquidity_usd: float | None = None
    volume_24h_usd: float | None = None
    fdv_usd: float | None = None
    market_cap_usd: float | None = None
    pool_created_at: str | None = None


class DexTokenSearchResponse(BaseModel):
    success: bool
    generated_at: TimestampPair
    query: str
    network_filter: str | None = Field(default=None, description="The network you passed in, or null if you searched across all chains.")
    result_count: int
    results: list[TokenSearchResult]
    notice: str


TOKEN_SEARCH_EXAMPLE = {
    "success": True,
    "generated_at": {"utc": "2026-12-20T12:00:00Z", "kst": "2026-12-20 21:00:00 KST"},
    "query": "PEPE",
    "network_filter": "base",
    "result_count": 1,
    "results": [
        {
            "network": "base",
            "chain_id": 8453,
            "dex": "Uniswap V3 (Base)",
            "pool_address": "0xacb29927e1cc4b897807bdc2afa40cfb831feec2",
            "pool_name": "PEPE / WETH 1%",
            "base_token": {
                "address": "0x52b492a33e447cdb854c7fc19f1e57e8bfa1777d",
                "symbol": "PEPE",
                "name": "Pepe",
                "decimals": 18,
            },
            "quote_token": {
                "address": "0x4200000000000000000000000000000000000006",
                "symbol": "WETH",
                "name": "Wrapped Ether",
                "decimals": 18,
            },
            "price_usd": 0.0000041,
            "liquidity_usd": 55592293.77,
            "volume_24h_usd": 1245000.5,
            "fdv_usd": 1685476919.28,
            "market_cap_usd": 1713655619.58,
            "pool_created_at": "2023-08-01T10:00:00Z",
        }
    ],
    "notice": (
        "GeckoTerminal DEX pool search (not Polymarket, not a CEX) - finds the "
        "contract/pool addresses the other tools need when you only know a symbol or "
        "name. Results are sorted by liquidity_usd (desc), not search relevance, to "
        "surface the real pool first - ticker symbols are freely reusable on-chain and "
        "scam tokens routinely copy a popular name, so always confirm base_token.address "
        "matches the project you actually mean before trusting it. Use network + "
        "base_token.address (or pool_address) with dex.liquidity_slippage directly. "
        "chain_id is only set when network maps to one of the 7 chains this project's "
        "security.* tools cover (Base, Ethereum, BSC, Polygon, Arbitrum, Optimism, "
        "Avalanche) - when set, use chain_id + base_token.address with "
        "security.token_risk, security.contract_health_audit, security.token_prescreen, "
        "security.token_authenticity or security.token_diagnostic. price_usd/fdv_usd/"
        "market_cap_usd/volume_24h_usd are as reported by GeckoTerminal for this one "
        "pool, not an aggregate across all pools for the token."
    ),
}


class Hip4Side(BaseModel):
    name: str = Field(description="Side label - usually 'Yes'/'No', sometimes a competitor's short name.")
    price: float | None = Field(
        default=None, description="Live mid-price for this side (0.0-1.0, an implied probability)."
    )


class Hip4StandaloneMarket(BaseModel):
    outcome_id: int
    template: str = Field(description="Hyperliquid's own market-type name for this outcome, verbatim.")
    fields: dict[str, str] = Field(
        description="Parsed 'key:value' pairs from Hyperliquid's own description string, verbatim - not curated."
    )
    sides: list[Hip4Side]


class Hip4NamedOutcome(BaseModel):
    outcome_id: int
    label: str = Field(description="Participant name if available, else the outcome's own template name.")
    price: float | None = None


class Hip4Fallback(BaseModel):
    outcome_id: int
    label: str = "none_of_the_above"
    price: float | None = None


class Hip4GroupedQuestion(BaseModel):
    question_id: int
    template: str
    fields: dict[str, str]
    fallback: Hip4Fallback | None = None
    outcomes: list[Hip4NamedOutcome]


class PredictionHip4SnapshotResponse(BaseModel):
    generated_at: TimestampPair
    template_filter: str | None = None
    underlying_filter: str | None = None
    standalone_count: int
    grouped_question_count: int
    standalone_markets: list[Hip4StandaloneMarket]
    grouped_questions: list[Hip4GroupedQuestion]
    data_source: str
    notice: str | None = None


HIP4_SNAPSHOT_EXAMPLE = {
    "generated_at": {"utc": "2026-09-28T15:30:00Z", "kst": "2026-09-29 00:30:00 KST"},
    "template_filter": None,
    "underlying_filter": "BTC",
    "standalone_count": 1,
    "grouped_question_count": 0,
    "standalone_markets": [
        {
            "outcome_id": 6297,
            "template": "Recurring",
            "fields": {
                "class": "priceBinary",
                "underlying": "BTC",
                "expiry": "20260929-0600",
                "targetPrice": "83142",
                "period": "1d",
            },
            "sides": [
                {"name": "Yes", "price": 0.399},
                {"name": "No", "price": 0.601},
            ],
        }
    ],
    "grouped_questions": [],
    "data_source": "hyperliquid_info_api",
    "notice": (
        "Every field under `fields` is parsed verbatim from Hyperliquid's own "
        "'key:value|key2:value2'-structured description string for that outcome/question - "
        "there is no curated market list here. `price` is the live mid-price for that "
        "specific side (0.0-1.0, i.e. an implied probability). The mapping used to join "
        "outcomeMeta to allMids is not documented by Hyperliquid and was reverse-engineered "
        "from live data - treat any single price as a signal to cross-check, not a certainty."
    ),
}


class Hip4LadderRung(BaseModel):
    outcome_id: int
    strike: float = Field(description="The outcome's own targetPrice field, parsed as a number.")
    expiry: str | None = None
    period: str | None = None
    yes_price: float | None = Field(
        default=None, description="Live mid-price for the 'Yes' side (0.0-1.0, an implied probability)."
    )


class PredictionHip4PriceLadderResponse(BaseModel):
    generated_at: TimestampPair
    underlying: str
    rung_count: int
    skipped_unparsable_count: int = Field(
        description="Matching outcomes whose targetPrice wasn't a parseable number - excluded from rungs."
    )
    rungs: list[Hip4LadderRung]
    data_source: str
    notice: str | None = None


HIP4_PRICE_LADDER_EXAMPLE = {
    "generated_at": {"utc": "2026-10-01T12:00:00Z", "kst": "2026-10-01 21:00:00 KST"},
    "underlying": "BTC",
    "rung_count": 2,
    "skipped_unparsable_count": 0,
    "rungs": [
        {"outcome_id": 6297, "strike": 83142.0, "expiry": "20260929-0600", "period": "1d", "yes_price": 0.399},
        {"outcome_id": 6301, "strike": 90000.0, "expiry": "20260929-0600", "period": "1d", "yes_price": 0.081},
    ],
    "data_source": "hyperliquid_info_api",
    "notice": (
        "Derived from the same hip4_snapshot data (outcomeMeta + allMids, both cached) - no "
        "separate upstream call. Only standalone 'priceBinary' outcomes for the given "
        "underlying are included. Hyperliquid's public API does not expose per-outcome "
        "volume for HIP-4 markets, so this ladder has no volume field."
    ),
}


# 2026-10-18 저가 티어 - hip4_price_ladder의 얇은 wrapper (전체 사다리 대신
# 요청한 strike에 가장 가까운 rung 하나만). app/logic.py의 get_hip4_price 참고.
class Hip4PriceResponse(BaseModel):
    generated_at: TimestampPair
    underlying: str
    requested_strike: float
    matched_strike: float | None = Field(
        default=None,
        description="The closest available rung's strike - NOT guaranteed to equal requested_strike.",
    )
    yes_price: float | None = None
    expiry: str | None = None
    data_source: str
    notice: str | None = None


HIP4_PRICE_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "underlying": "BTC",
    "requested_strike": 85000.0,
    "matched_strike": 85000.0,
    "yes_price": 0.42,
    "expiry": "20261031-0600",
    "data_source": "hyperliquid_info_api",
    "notice": (
        "Thin wrapper around hip4_price_ladder - matched_strike is the closest rung, not "
        "necessarily an exact match. Compare it against requested_strike before relying "
        "on yes_price."
    ),
}


# 2026-10-18 Phase 2: prediction.hip4_mispricing - architecture-roadmap.md's
# "internal_mispricing". Reuses hip4_price_ladder's cache, no new upstream
# call. See app/logic.py's get_hip4_mispricing for the settlement-condition-
# equivalence design note (pending-backlog-2026-09-10.md item 8).
class Hip4MispricingViolation(BaseModel):
    expiry: str | None = None
    period: str | None = None
    lower_strike: float
    lower_strike_yes_price: float
    higher_strike: float
    higher_strike_yes_price: float
    violation_bp: float = Field(
        description="(higher_strike_yes_price - lower_strike_yes_price) * 10000. Always positive "
        "when present - a positive value is what makes this a violation."
    )
    max_riskless_profit_per_usd: float = Field(
        description="Textbook upper bound (= the violation size itself) per $1 notional on the "
        "smaller leg, before fees/slippage/execution risk. Not investment advice."
    )


class PredictionHip4MispricingResponse(BaseModel):
    generated_at: TimestampPair
    underlying: str
    expiry_groups_checked: int = Field(
        description="Number of distinct (expiry, period) rung groups actually compared."
    )
    total_rungs_checked: int
    violation_count: int
    violations: list[Hip4MispricingViolation]
    settlement_condition_note: str
    data_source: str
    notice: str | None = None


HIP4_MISPRICING_EXAMPLE = {
    "generated_at": {"utc": "2026-10-18T12:00:00Z", "kst": "2026-10-18 21:00:00 KST"},
    "underlying": "BTC",
    "expiry_groups_checked": 3,
    "total_rungs_checked": 7,
    "violation_count": 1,
    "violations": [
        {
            "expiry": "20261031-0600",
            "period": "1d",
            "lower_strike": 83000.0,
            "lower_strike_yes_price": 0.40,
            "higher_strike": 90000.0,
            "higher_strike_yes_price": 0.45,
            "violation_bp": 500.0,
            "max_riskless_profit_per_usd": 0.05,
        }
    ],
    "settlement_condition_note": (
        "Rungs are grouped by (expiry, period) before comparing, so a violation only fires "
        "between markets that settle on the same date under the same period framing - never "
        "across markets with different settlement terms."
    ),
    "data_source": "hyperliquid_info_api",
    "notice": (
        "Pure monotonicity check within get_hip4_price_ladder's cache - no new upstream call. "
        "'above $X' priceBinary markets must have yes_price non-increasing as strike rises; "
        "any rung pair with a higher strike priced higher is a logical inconsistency. "
        "max_riskless_profit_per_usd ignores fees/slippage/execution risk. Not investment advice."
    ),
}


# ===== market.cycle_compare (2026-10-10) =====
# Scoped down from the original "historical dominance comparison" idea - see
# app/logic.py's get_btc_cycle_compare() module comment for why.
class CycleCoinMetrics(BaseModel):
    price_usd_today: float | None = None
    price_usd_on_current_halving: float | None = Field(
        default=None, description="Price on the current cycle's halving date (2024-04-20)."
    )
    return_since_halving_pct: float | None = Field(
        default=None, description="% change from price_usd_on_current_halving to today."
    )
    return_since_halving_pct_2016_cycle_same_day: float | None = Field(
        default=None,
        description=(
            "What the % return since halving was for the 2016 cycle, at the same "
            "days_since_halving offset. Null if price history doesn't reach back that far "
            "(see notice)."
        ),
    )
    return_vs_2016_cycle_pct: float | None = Field(
        default=None,
        description="return_since_halving_pct minus the 2016-cycle figure (percentage points).",
    )
    return_since_halving_pct_2020_cycle_same_day: float | None = Field(
        default=None, description="Same as the 2016 field, but for the 2020 cycle."
    )
    return_vs_2020_cycle_pct: float | None = Field(
        default=None, description="return_since_halving_pct minus the 2020-cycle figure."
    )
    data_ok: bool


class CycleCompareResponse(BaseModel):
    generated_at: TimestampPair
    cache_generated_at_utc: str | None = Field(
        default=None,
        description="When the underlying daily cache was last refreshed - prices can be up to ~24h stale.",
    )
    current_cycle_halving_date: str
    days_since_halving: int
    btc: CycleCoinMetrics
    eth: CycleCoinMetrics
    btc_dominance_pct_today: float | None = Field(
        default=None, description="Real BTC market-cap dominance, TODAY only - no historical comparison (see notice)."
    )
    dxy_level: float | None = None
    us10y_yield_pct: float | None = None
    data_source: str
    notice: str | None = None


CYCLE_COMPARE_EXAMPLE = {
    "generated_at": {"utc": "2026-10-10T08:40:39Z", "kst": "2026-10-10 17:40:39 KST"},
    "cache_generated_at_utc": "2026-10-10T08:40:39.726604+00:00",
    "current_cycle_halving_date": "2024-04-20",
    "days_since_halving": 903,
    "btc": {
        "price_usd_today": 82749.64,
        "price_usd_on_current_halving": 60636.86,
        "return_since_halving_pct": 36.47,
        "return_since_halving_pct_2016_cycle_same_day": 499.14,
        "return_vs_2016_cycle_pct": -462.67,
        "return_since_halving_pct_2020_cycle_same_day": 116.63,
        "return_vs_2020_cycle_pct": -80.16,
        "data_ok": True,
    },
    "eth": {
        "price_usd_today": 2491.83,
        "price_usd_on_current_halving": 3147.29,
        "return_since_halving_pct": -20.83,
        "return_since_halving_pct_2016_cycle_same_day": None,
        "return_vs_2016_cycle_pct": None,
        "return_since_halving_pct_2020_cycle_same_day": 658.95,
        "return_vs_2020_cycle_pct": -679.78,
        "data_ok": True,
    },
    "btc_dominance_pct_today": 59.11,
    "dxy_level": 102.21,
    "us10y_yield_pct": 5.24,
    "data_source": "yahoo_finance+coingecko_global",
    "notice": (
        "Price fields compare BTC/ETH's own USD price (Yahoo Finance) today vs the same "
        "day-offset from each cycle's halving date - NOT total-market dominance compared "
        "across cycles (that needs paid data everywhere checked). btc_dominance_pct_today "
        "is real but is TODAY's value only, with no historical comparison. A null eth "
        "2016-cycle field means Yahoo's ETH-USD history doesn't reach back that far."
    ),
}


# ===== risk.btc_range (2026-12-20, revised same day) - BTC 30d/90d 변동성
# 기반 가격 범위, 2014년 이후 주간 워크포워드 백테스트로 검증됨. 180일 수평선은
# 제외(백테스트 커버리지 69.3% < 목표 80% - claude/design-spec-2026-12-15-risk-
# btc-range-endpoint.md 참고). REVISION: 원래 CoinMetrics Community API의
# MVRV를 상태벡터+하방 리스크 계산에 썼으나, 그 API의 무료 데이터가 CC BY-NC
# 4.0(비상업적 전용) 라이선스로 명시돼 있어 유료 API에 쓰기 부적절 - MVRV 의존
# 필드(mvrv, mvrv_bucket, downside_risk_90d_*)를 전부 제거하고 Yahoo Finance
# 가격만으로 재검증했다 (claude/compliance-2026-12-20-coinmetrics-commercial-
# use.md 참고). cycle_compare와 같은 "일일 캐시 재서빙" 패턴 -
# scripts/collect_risk_btc_range.py가 매일 1회 채워두는
# data-public/risk_btc_range_cache.json을 그대로 읽는다. =====
class BtcRangeHorizon(BaseModel):
    horizon_days: int = Field(description="Forecast horizon in days (30 or 90 - 180d excluded, see notice)")
    range_low_price: float = Field(description="Lower bound of the forecast price range, USD")
    range_high_price: float = Field(description="Upper bound of the forecast price range, USD")
    range_low_pct: float = Field(description="Lower bound as a return from spot price")
    range_high_pct: float = Field(description="Upper bound as a return from spot price")
    backtest_hit_rate_pct: float = Field(
        description="Share of historical weekly backtest samples whose actual outcome fell inside this range"
    )
    backtest_sample_count: int = Field(description="Number of backtest samples underlying backtest_hit_rate_pct")


class BtcRangeResponse(BaseModel):
    generated_at: TimestampPair
    cache_generated_at_utc: Optional[str] = Field(
        default=None,
        description="When the underlying daily cache was last refreshed - price/backtest figures can be up to ~24h stale.",
    )
    spot_price_usd: float
    horizons: list[BtcRangeHorizon] = Field(description="30d and 90d forecast ranges (180d excluded, see notice)")
    backtest_asof: str = Field(description="Date the backtest/cache was last refreshed")
    data_source: str
    notice: Optional[str] = None


BTC_RANGE_EXAMPLE = {
    "generated_at": {"utc": "2026-12-20T08:04:39Z", "kst": "2026-12-20 17:04:39 KST"},
    "cache_generated_at_utc": "2026-12-20T08:04:39.821888+00:00",
    "spot_price_usd": 46504.58,
    "horizons": [
        {
            "horizon_days": 30,
            "range_low_price": 33665.8,
            "range_high_price": 67581.09,
            "range_low_pct": -0.2763,
            "range_high_pct": 0.4531,
            "backtest_hit_rate_pct": 85.3,
            "backtest_sample_count": 586,
        },
        {
            "horizon_days": 90,
            "range_low_price": 27483.11,
            "range_high_price": 91886.46,
            "range_low_pct": -0.4092,
            "range_high_pct": 0.9758,
            "backtest_hit_rate_pct": 80.8,
            "backtest_sample_count": 568,
        },
    ],
    "backtest_asof": "2026-12-20",
    "data_source": "Yahoo Finance (BTC-USD daily close, full history); weekly walk-forward backtest since 2014",
    "notice": (
        "Backtest uses overlapping weekly samples since 2014 (BTC-USD's own history on Yahoo "
        "Finance starts 2014-09-17) - roughly 45-50 statistically independent samples at the "
        "90-day horizon, fewer at 30-day's shorter cadence. The price range's width is "
        "calibrated (not a naive 80% normal interval) so BOTH horizons clear 80% actual "
        "coverage in this backtest. Hit rates are the realized share of "
        "outcomes that fell inside the stated range, not a theoretical confidence level. "
        "180-day horizon omitted: backtested coverage (69.3%) fell short of the stated 80% "
        "range target. MVRV-conditional downside-risk estimate removed 2026-12-20 - see "
        "data_source for why. Pure re-serve of a cache file refreshed once daily - prices "
        "can be up to ~24h stale."
    ),
}


# ===== HIP-4 확률 급변 웹훅 이벤트 (2026-09-30 추가, EXPERIMENTAL) =====
# app/events.py 모듈 docstring 참고 - 스펙이 아직 초안이라 필드가 나중에 바뀔 수 있다.
class Hip4AlertsSubscribeRequest(BaseModel):
    webhook_url: str = Field(description="https:// URL to receive Standard Webhooks-signed POST requests. Private/loopback IPs are rejected.")
    secret: str = Field(min_length=16, description="Shared secret you generate yourself (e.g. `openssl rand -base64 32`), used to HMAC-SHA256 sign each delivery. Never sent back to you - keep your own copy.")
    event_types: list[str] | None = Field(
        default=None,
        description="Subset of supported event types to receive (default: all). See GET /v1/prediction/hip4-alerts/event-types.",
    )
    underlying: str | None = Field(default=None, description="Optional filter: only receive events for this crypto underlying (e.g. 'BTC').")
    threshold_pct: float | None = Field(default=None, description="Optional per-subscription override of the prob_jump threshold (0.0-1.0 scale). Defaults to the server's HIP4_EVENTS_JUMP_THRESHOLD_PCT.")


class Hip4AlertsSubscribeResponse(BaseModel):
    subscription_id: str
    webhook_url: str
    event_types: list[str]
    underlying: str | None = None
    threshold_pct: float | None = None
    status: str
    created_at: float
    expires_at: float
    notice: str


HIP4_ALERTS_SUBSCRIBE_EXAMPLE = {
    "subscription_id": "sub_3f9a7c2e1b4d5f6a7b8c",
    "webhook_url": "https://example.com/webhooks/alphapipeline",
    "event_types": ["hip4.prob_jump", "hip4.market_created"],
    "underlying": "BTC",
    "threshold_pct": None,
    "status": "active",
    "created_at": 1790700000.0,
    "expires_at": 1790786400.0,
    "notice": (
        "EXPERIMENTAL - based on a draft MCP Events spec that has not stabilized. This is "
        "5-minute-interval polling, not a true push feed. Subscriptions are not guaranteed "
        "to survive a server restart. Renew by subscribing again before expires_at."
    ),
}


class Hip4AlertsUnsubscribeRequest(BaseModel):
    subscription_id: str
    secret: str = Field(description="Must match the secret supplied at subscribe time.")


class Hip4AlertsUnsubscribeResponse(BaseModel):
    cancelled: bool

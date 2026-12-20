"""
AlphaPipeline 원격 MCP 서버 (Streamable HTTP, stateless) - 기존 7개 x402 유료
REST 엔드포인트를 Cursor/Claude Desktop/커스텀 에이전트가 MCP tools/call로 바로
호출할 수 있게 감싸는 얇은 어댑터.

## 설계 요약 (왜 이렇게 만들었나)
- MCP 표준 자체에는 402에 대응하는 개념이 없다 - 결제는 HTTP 트랜스포트
  레벨에서 처리된다(공식 x402 MCP 통합 가이드들이 공통으로 문서화한 관례:
  docs.x402.org/guides/mcp-server-with-x402, systemprompt.io, eco.com 2026
  가이드 참고). 그래서 `tools/call`이 유료 도구를 가리키면, 이 어댑터는
  **이미 검증된 기존 PaymentMiddlewareASGI 결제 게이트를 그대로 재사용**하기
  위해 같은 프로세스 안에서 해당 REST GET 엔드포인트로 셀프 ASGI 호출을 한다
  (httpx.ASGITransport) - payment.py는 전혀 건드리지 않는다.
- `PaymentMiddlewareASGI`는 URL 경로(`"METHOD /path"`)로만 가격을 구분하므로,
  도구마다 다른 단가를 유지하려면 `/mcp` 한 경로에 전부 때려박을 수 없다.
  대신 이미 가격이 매겨져 있는 기존 GET REST 경로를 그대로 재호출해서, 단가
  기준이 REST/MCP 두 표면 사이에서 절대 어긋나지 않게(single source of
  truth) 만들었다.
- `/mcp` 자체는 결제 라우트 dict(app/payment.py의 build_routes())에 등록하지
  않는다 - `initialize`/`tools/list`는 항상 무료로 열려 있어야 에이전트가
  "뭘 살 수 있는지" 먼저 확인할 수 있다("free discovery, paid execution"
  원칙, 위 가이드들이 공통으로 강조).
- 업스트림(내부 self-call) 응답이 402면 그 상태코드/본문을 그대로 이 요청의
  HTTP 응답으로 릴레이한다 - JSON-RPC 에러 객체로 감싸지 않는다. 이게
  x402-aware 클라이언트(x402-httpx/x402-fetch류 페이먼트 인터셉터를 쓰는
  봇 개발자 코드)가 기대하는 정확한 신호다. 참고: 순정 Claude Desktop/Cursor
  같은 사람 대상 앱은 자체 지갑이 없어서 이 402를 자동으로 결제하지
  못한다 - 이 MCP 서버는 "자체 지갑을 가진 에이전트/봇 프레임워크"를 위한
  것이지, 사람이 쓰는 채팅 UI에서 자동 결제가 되는 게 아니다(2026-09
  리서치로 확인 - Coinbase AgentKit MCP 확장 문서에도 x402 자동결제 언급
  없음, 여러 서드파티 "에이전트 지갑" MCP 서버가 별도로 존재하는 이유).
- MCP 스펙은 2026-07-28 리비전에서 프로토콜 코어 자체가 완전히 stateless로
  바뀌었다(Mcp-Session-Id 제거) - 우리 도구는 원래 세션 상태가 필요 없는
  단순 읽기 전용 데이터 조회라서, 처음부터 세션을 아예 추적하지 않는
  방식으로 만들었다 (모든 버전의 클라이언트와 호환).

## 알아두어야 할 점 (정직하게 밝혀둠)
- `tools/list`에 넣은 `_meta.x402` 필드(가격/네트워크/수신주소)는 MCP
  코어 스펙의 공식 필드가 아니라, `_meta`(스펙이 명시적으로 허용하는 확장
  지점)를 이용한 우리 자체 표기다 - 아직 업계 공통 표준(`x-x402` 등)이
  굳어지지 않아서, 이해 못 하는 클라이언트는 그냥 무시하는 안전한 방식을
  택했다.
- GET(SSE 스트리밍) 요청은 지원하지 않는다 - 도구들이 전부 짧은 동기 조회라
  서버가 먼저 보낼 알림이 없다. 스펙이 명시적으로 허용하는 대로 405를
  반환한다.
- JSON-RPC 배치(여러 요청을 배열로 한 번에)는 지원하지 않는다 - 2025-06-18
  스펙에서 이미 제거되었다.
"""
import json
import logging

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.config import settings
from app.payment import ACTIVE_NETWORK

logger = logging.getLogger("alphapipeline")

_PROTOCOL_VERSION_FALLBACK = "2025-06-18"

_SERVER_INSTRUCTIONS = (
    "Every AlphaPipeline tool must be paid per call in USDC on Base mainnet (x402 'exact' "
    "scheme). Each tool's _meta.x402 field in tools/list carries its price, network, and "
    "recipient address. Calling tools/call without payment makes this request's own HTTP "
    "response come back as 402, with an x402 accepts array in the body (price, asset, "
    "recipient address, nonce, and everything else needed to pay) - build an EIP-3009 "
    "transferWithAuthorization signature, attach it as the X-PAYMENT header, and retry the "
    "same request. Plain human chat UIs such as stock Claude Desktop/Cursor have no wallet "
    "of their own and cannot settle this payment automatically - this server is meant for "
    "agent/bot code equipped with an x402 payment interceptor (x402-httpx, x402-fetch, etc.)."
)

# 각 도구 -> 기존에 이미 결제가 걸려 있는 REST GET 엔드포인트로 매핑한다.
# input_schema는 app/payment.py의 build_routes()에 등록된 Bazaar discovery
# extension의 input_schema와 동일한 내용으로 맞췄다(단가/스펙이 REST와 항상
# 일치하도록 - 이 파일이 별도로 값을 정의하지 않고 그대로 베낀 이유).
_TIMESTAMP_PAIR_SCHEMA = {
    "type": "object",
    "properties": {"utc": {"type": "string"}, "kst": {"type": "string"}},
    "required": ["utc", "kst"],
}

_READ_ONLY_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False}

KIMCHI_ALERT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "upbit_price_krw": {"type": "number"},
        "binance_price_usdt": {
            "type": "number",
            "description": "Legacy field name kept for backward compatibility - NOT a live Binance price, see notice/cex_price_source.",
        },
        "cex_reference_price_usdt": {
            "type": "number",
            "description": "Same value as binance_price_usdt under an honestly-named field.",
        },
        "cex_price_source": {"type": "string"},
        "notice": {"type": "string"},
        "usdkrw_rate_estimate": {"type": "number"},
        "kimchi_premium_pct": {"type": "number"},
        "premium_change_1h_pct": {"type": "number"},
        "alerts": {
            "type": "object",
            "properties": {
                "reverse_premium": {"type": "boolean"},
                "premium_surge_1h": {"type": "boolean"},
            },
            "required": ["reverse_premium", "premium_surge_1h"],
        },
        "thresholds": {
            "type": "object",
            "properties": {
                "reverse_premium_pct": {"type": "number"},
                "surge_1h_pct": {"type": "number"},
            },
            "required": ["reverse_premium_pct", "surge_1h_pct"],
        },
    },
    "required": [
        "generated_at", "symbol", "upbit_price_krw", "binance_price_usdt",
        "usdkrw_rate_estimate", "kimchi_premium_pct", "premium_change_1h_pct",
        "alerts", "thresholds",
    ],
}

AI_MARKDOWN_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
        "title": {"type": "string"},
        "markdown": {"type": "string"},
        "char_count": {"type": "integer"},
    },
    "required": ["url", "title", "markdown", "char_count"],
}

TOKEN_RISK_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "chain_id": {"type": "integer"},
        "contract_address": {"type": "string"},
        "token_name": {"type": ["string", "null"]},
        "token_symbol": {"type": ["string", "null"]},
        "is_honeypot": {"type": ["boolean", "null"]},
        "buy_tax_pct": {"type": ["number", "null"]},
        "sell_tax_pct": {"type": ["number", "null"]},
        "is_mintable": {"type": ["boolean", "null"]},
        "is_open_source": {"type": ["boolean", "null"]},
        "owner_renounced": {"type": ["boolean", "null"]},
        "owner_address": {"type": ["string", "null"]},
        "holder_count": {"type": ["integer", "null"]},
        "is_in_dex": {"type": ["boolean", "null"]},
        "cannot_buy": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "cannot_sell_all": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "hidden_owner": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "transfer_pausable": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "selfdestruct": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "is_proxy": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Informational only - does not feed risk_flags."},
        "is_blacklisted": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "slippage_modifiable": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Feeds risk_flags."},
        "trading_cooldown": {"type": ["boolean", "null"], "description": "GoPlus-only, null on Honeypot.is fallback. Informational only - does not feed risk_flags."},
        "owner_percent": {"type": ["number", "null"], "description": "Owner's % of total supply, GoPlus-only. Feeds 'high_owner_concentration' risk_flag at >=50%."},
        "risk_level": {"type": "string"},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "chain_id", "contract_address", "risk_level",
        "risk_flags", "data_source",
    ],
}

CONTRACT_HEALTH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "chain_id": {"type": "integer"},
        "contract_address": {"type": "string"},
        "token_name": {"type": ["string", "null"]},
        "token_symbol": {"type": ["string", "null"]},
        "lp_total_supply": {"type": ["number", "null"]},
        "lp_holder_count": {"type": ["integer", "null"]},
        "lp_locked_pct": {"type": ["number", "null"]},
        "lp_burned_pct": {"type": ["number", "null"]},
        "top_unlocked_holder_pct": {"type": ["number", "null"]},
        "top5_unlocked_holder_pct": {
            "type": ["number", "null"],
            "description": "Sum of the top 5 non-locked/non-burned LP holders - catches concentration spread across several wallets that top_unlocked_holder_pct (single largest holder only) would miss.",
        },
        "liquidity_health": {"type": "string"},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "chain_id", "contract_address", "liquidity_health",
        "risk_flags", "data_source",
    ],
}

TOKEN_PRESCREEN_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "chain_id": {"type": "integer"},
        "contract_address": {"type": "string"},
        "liquidity_usd": {
            "type": ["number", "null"],
            "description": "Top pool's aggregate USD liquidity from GeckoTerminal (same source as dex.liquidity_slippage) - null when chain_id isn't mapped to a GeckoTerminal network, or no pool was found.",
        },
        "liquidity_health": {
            "type": "string",
            "description": "Same categories/thresholds as security.contract_health_audit's own liquidity_health: LOCKED / PARTIALLY_LOCKED / UNLOCKED / NO_LP_DATA / UNKNOWN.",
        },
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "chain_id", "contract_address", "liquidity_health",
        "risk_flags", "data_source",
    ],
}

TOKEN_AUTHENTICITY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "chain_id": {"type": "integer"},
        "contract_address": {"type": "string"},
        "token_name": {"type": ["string", "null"]},
        "token_symbol": {"type": ["string", "null"]},
        "flagged_as_counterfeit": {
            "type": ["boolean", "null"],
            "description": "True when GoPlus's fake_token.value == 1. False means no such flag was found (not proof of authenticity). Null only when the GoPlus lookup itself failed.",
        },
        "true_token_address": {
            "type": ["string", "null"],
            "description": "Only non-null when flagged_as_counterfeit is true - GoPlus's claimed address of the genuine asset being impersonated, on the same chain.",
        },
        "trust_list": {
            "type": ["boolean", "null"],
            "description": "True when GoPlus's trust_list flags this contract as a known, trustworthy token. Sparsely populated - absent/false does not imply risk.",
        },
        "honeypot_with_same_creator": {
            "type": ["integer", "null"],
            "description": "Count of other honeypot-flagged tokens deployed by the same creator address, per GoPlus.",
        },
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "chain_id", "contract_address", "risk_flags", "data_source",
    ],
}

TOKEN_DIAGNOSTIC_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "chain_id": {"type": "integer"},
        "contract_address": {"type": "string"},
        "token_name": {"type": ["string", "null"]},
        "token_symbol": {"type": ["string", "null"]},
        "is_honeypot": {"type": ["boolean", "null"]},
        "buy_tax_pct": {"type": ["number", "null"]},
        "sell_tax_pct": {"type": ["number", "null"]},
        "is_mintable": {"type": ["boolean", "null"]},
        "is_open_source": {"type": ["boolean", "null"]},
        "owner_renounced": {"type": ["boolean", "null"]},
        "holder_count": {"type": ["integer", "null"]},
        "liquidity_health": {"type": "string"},
        "lp_locked_pct": {"type": ["number", "null"]},
        "lp_burned_pct": {"type": ["number", "null"]},
        "top_unlocked_holder_pct": {"type": ["number", "null"]},
        "top5_unlocked_holder_pct": {"type": ["number", "null"]},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "risk_flags_count": {"type": "integer"},
        "checks_completed": {"type": "integer"},
        "checks_total": {"type": "integer"},
        "data_sources": {"type": "array", "items": {"type": "string"}},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "chain_id", "contract_address", "liquidity_health",
        "risk_flags", "risk_flags_count", "checks_completed", "checks_total",
        "data_sources",
    ],
}

FUNDING_RATE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "funding_rate": {"type": ["number", "null"]},
        "funding_rate_percentage": {"type": ["number", "null"]},
        "predicted_rate": {"type": ["number", "null"]},
        "next_funding_time": {"anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}]},
        "funding_interval_hours": {"type": ["integer", "null"]},
        "mark_price": {
            "type": ["number", "null"],
            "description": "Perpetual futures mark price at lookup time. Populated on both the Bybit and Binance paths.",
        },
        "index_price": {
            "type": ["number", "null"],
            "description": "Underlying spot index price feeding the perpetual's funding calculation. Populated on both the Bybit and Binance paths.",
        },
        "open_interest_usd": {
            "type": ["number", "null"],
            "description": "Total open interest in USD notional. Only available via the Bybit path - always null on the Binance fallback, since Binance's premiumIndex endpoint does not report open interest.",
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "symbol", "data_source"],
}

ORACLE_GAP_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "coin": {"type": "string"},
        "mid_price": {"type": ["number", "null"]},
        "mark_price": {"type": ["number", "null"]},
        "oracle_price": {"type": ["number", "null"]},
        "mid_oracle_gap_bp": {
            "type": ["number", "null"],
            "description": "(mid_price - oracle_price) / oracle_price * 10000, in basis points.",
        },
        "mark_oracle_gap_bp": {
            "type": ["number", "null"],
            "description": "(mark_price - oracle_price) / oracle_price * 10000, in basis points.",
        },
        "elevated": {
            "type": "boolean",
            "description": "True when abs(mid_oracle_gap_bp) >= alert_threshold_bp. A fixed-threshold boolean, not a manipulation determination - see notice.",
        },
        "alert_threshold_bp": {"type": "number"},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "coin", "elevated", "alert_threshold_bp", "data_source"],
}

# 2026-10-18 저가 티어 - 기존 FUNDING_RATE_OUTPUT_SCHEMA/ORACLE_GAP_OUTPUT_SCHEMA의
# 얇은 wrapper 스키마.
FUNDING_RATE_VALUE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "funding_rate": {"type": ["number", "null"]},
        "funding_rate_percentage": {"type": ["number", "null"]},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "symbol", "data_source"],
}

ORACLE_GAP_BP_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "coin": {"type": "string"},
        "mid_oracle_gap_bp": {"type": ["number", "null"]},
        "mark_oracle_gap_bp": {"type": ["number", "null"]},
        "elevated": {
            "type": "boolean",
            "description": "True when abs(mid_oracle_gap_bp) >= alert_threshold_bp. A fixed-threshold boolean, not a manipulation determination.",
        },
        "alert_threshold_bp": {"type": "number"},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "coin", "elevated", "alert_threshold_bp", "data_source"],
}

MARKET_SPOT_OHLCV_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "interval": {"type": ["string", "null"]},
        "current_price_usd": {
            "type": ["number", "null"],
            "description": "Close price of the most recent candle (candles[-1].close) - not a separate live ticker call.",
        },
        "candle_count": {"type": ["integer", "null"]},
        "candles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "open_time": _TIMESTAMP_PAIR_SCHEMA,
                    "open": {"type": "number"},
                    "high": {"type": "number"},
                    "low": {"type": "number"},
                    "close": {"type": "number"},
                    "volume": {"type": "number"},
                },
            },
            "description": "Oldest-to-newest. Capped at 300 rows per request.",
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "symbol", "data_source"],
}

FUNDING_APR_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "funding_rate_percentage": {"type": ["number", "null"]},
        "funding_interval_hours": {"type": ["integer", "null"]},
        "periods_per_year": {"type": ["integer", "null"]},
        "annualized_rate_pct": {"type": ["number", "null"]},
        "funding_collector_side": {"type": ["string", "null"]},
        "daily_funding_income_pct": {"type": ["number", "null"]},
        "assumed_round_trip_cost_pct": {"type": "number"},
        "breakeven_days": {"type": ["number", "null"]},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "symbol", "assumed_round_trip_cost_pct", "data_source"],
}

DEX_SLIPPAGE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "network": {"type": "string"},
        "pool_address": {"type": ["string", "null"]},
        "token_address": {"type": ["string", "null"]},
        "pool_name": {"type": ["string", "null"]},
        "liquidity_usd": {"type": ["number", "null"]},
        "volume_24h_usd": {"type": ["number", "null"]},
        "trade_size_usd": {"type": "number"},
        "estimated_slippage_pct": {"type": ["number", "null"]},
        "price_impact_model": {"type": "string"},
        "slippage_tiers": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "trade_size_usd": {"type": "number"},
                    "estimated_price_impact_pct": {"type": ["number", "null"]},
                    "warning_level": {"type": ["string", "null"]},
                },
                "required": ["trade_size_usd"],
            },
        },
        "quote_token_symbol": {
            "type": ["string", "null"],
            "description": "Parsed from pool_name (e.g. 'USDC' from 'WETH / USDC 0.05%').",
        },
        "quote_token_is_stablecoin": {
            "type": ["boolean", "null"],
            "description": "If false or null, this pool isn't USD-quoted - an extra hop is needed to reach USD, not accounted for in the slippage estimate.",
        },
        "pool_fee_pct": {
            "type": ["number", "null"],
            "description": "Swap fee tier of the selected pool, parsed from pool_name. Disclosed for reference only - not subtracted from the slippage estimate.",
        },
        "assumed_gas_cost_usd": {
            "type": ["number", "null"],
            "description": "Flat per-swap gas estimate for this network, not a live gas quote.",
        },
        "direct_stablecoin_pool_exists": {
            "type": ["boolean", "null"],
            "description": "Whether ANY pool for this token (not just the one selected above) is quoted directly against a USD stablecoin. Null when pool_address was passed directly (no full pool list was fetched).",
        },
        "alternate_direct_pool": {
            "type": ["object", "null"],
            "description": "Only set when quote_token_is_stablecoin is false/null AND a stablecoin-quoted pool exists elsewhere for this token - lets you re-query with that pool_address instead of assuming a multi-hop route.",
            "properties": {
                "pool_address": {"type": ["string", "null"]},
                "pool_name": {"type": ["string", "null"]},
                "liquidity_usd": {"type": ["number", "null"]},
                "quote_token_symbol": {"type": ["string", "null"]},
            },
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "network", "trade_size_usd", "price_impact_model",
        "data_source",
    ],
}

ARB_SPREAD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "symbol": {"type": "string"},
        "network": {"type": "string"},
        "pool_address": {"type": ["string", "null"]},
        "status_message": {"type": "string"},
        "is_profitable": {"type": "boolean"},
        "gross_spread_pct": {"type": ["number", "null"]},
        "net_spread_pct": {"type": ["number", "null"]},
        "direction": {"type": ["string", "null"]},
        "cex_price_usd": {"type": ["number", "null"]},
        "dex_price_usd": {"type": ["number", "null"]},
        "trade_size_usd": {"type": "number"},
        "assumed_gas_cost_usd": {"type": "number"},
        "pool_fee_pct": {
            "type": ["number", "null"],
            "description": (
                "DEX pool's fee tier (e.g. 0.05 for 0.05%), parsed from the pool name. "
                "Informational only - net_spread_pct does not subtract it."
            ),
        },
        "min_spread_threshold_pct": {"type": "number"},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "symbol", "network", "status_message", "is_profitable",
        "trade_size_usd", "assumed_gas_cost_usd", "min_spread_threshold_pct",
        "data_source",
    ],
}

NEG_RISK_ARBITRAGE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "event_slug": {"type": "string"},
        "num_outcomes": {"type": "integer"},
        "basket_ask_sum": {"type": ["number", "null"]},
        "basket_bid_sum": {"type": ["number", "null"]},
        "buy_basket_gross_edge_usd": {"type": ["number", "null"]},
        "sell_basket_gross_edge_usd": {"type": ["number", "null"]},
        "assumed_round_trip_cost_pct": {"type": "number"},
        "buy_basket_net_edge_usd": {"type": ["number", "null"]},
        "sell_basket_net_edge_usd": {"type": ["number", "null"]},
        "buy_basket_capacity_shares": {"type": "number"},
        "sell_basket_capacity_shares": {"type": "number"},
        "buy_basket_capacity_notional_usd": {"type": ["number", "null"]},
        "sell_basket_capacity_notional_usd": {"type": ["number", "null"]},
        "buy_basket_capacity_vwap_notional_usd": {
            "type": ["number", "null"],
            "description": (
                "Volume-weighted price of filling buy_basket_capacity_shares by walking "
                "the order book depth, instead of pricing it at top-of-book like "
                "buy_basket_capacity_notional_usd does - more realistic actual fill cost."
            ),
        },
        "sell_basket_capacity_vwap_notional_usd": {"type": ["number", "null"]},
        "opportunity": {"type": "string"},
        "arbitrage_viable": {"type": "boolean"},
        "oldest_book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
            "description": "The oldest of each leg's own order-book snapshot timestamp - the staleness bottleneck across all legs, since the whole basket calculation is only as fresh as its stalest leg. Null if no leg reported a timestamp.",
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "event_slug", "num_outcomes", "assumed_round_trip_cost_pct",
        "buy_basket_capacity_shares", "sell_basket_capacity_shares", "opportunity",
        "arbitrage_viable", "data_source",
    ],
}

EXIT_CAPACITY_AUDIT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "side": {"type": "string"},
        "position_size_shares": {"type": "number"},
        "executable": {"type": "boolean"},
        "best_quote": {"type": ["number", "null"]},
        "avg_exit_price": {"type": ["number", "null"]},
        "price_impact_pct": {"type": ["number", "null"]},
        "max_executable_shares": {"type": "number"},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
            "description": "The order book's own reported snapshot timestamp, so you can judge how fresh this read is.",
        },
        "tick_size": {
            "type": ["number", "null"],
            "description": "Polymarket's own reported minimum price increment for this market. Null if the book response didn't include it.",
        },
        "min_order_size": {
            "type": ["number", "null"],
            "description": "Polymarket's own reported minimum order size for this market. Null if the book response didn't include it.",
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "token_id", "side", "position_size_shares", "executable",
        "max_executable_shares", "data_source",
    ],
}

# 2026-10-18 Phase 2 (architecture-roadmap.md "TWAP/VWAP Metrics") -
# EXIT_CAPACITY_AUDIT_OUTPUT_SCHEMA와 같은 오더북 데이터를 재사용.
ORDER_SPLIT_GUIDE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "side": {"type": "string"},
        "position_size_shares": {"type": "number"},
        "max_price_impact_pct_per_slice": {"type": "number"},
        "executable_now": {"type": "boolean"},
        "full_size_price_impact_pct": {"type": ["number", "null"]},
        "max_single_clip_shares": {"type": "number"},
        "recommended_slice_count": {"type": ["integer", "null"]},
        "recommended_slice_size_shares": {"type": ["number", "null"]},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "token_id", "side", "position_size_shares",
        "max_price_impact_pct_per_slice", "executable_now", "max_single_clip_shares",
        "data_source",
    ],
}

# 2026-10-18 Phase 3 "Pre-Flight Quantitative Risk Metrics" (3종) -
# 전부 EXIT_CAPACITY_AUDIT_OUTPUT_SCHEMA와 같은 오더북 데이터를 재사용.
BID_ASK_SPREAD_PCT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "best_bid": {"type": ["number", "null"]},
        "best_ask": {"type": ["number", "null"]},
        "mid_price": {"type": ["number", "null"]},
        "spread_abs": {"type": ["number", "null"]},
        "spread_pct": {"type": ["number", "null"]},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "token_id", "data_source"],
}

ORDERBOOK_IMBALANCE_RATIO_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "depth_band_pct": {"type": "number"},
        "best_bid": {"type": ["number", "null"]},
        "best_ask": {"type": ["number", "null"]},
        "bid_depth_shares": {"type": "number"},
        "ask_depth_shares": {"type": "number"},
        "imbalance_ratio": {"type": ["number", "null"]},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "token_id", "depth_band_pct", "bid_depth_shares",
        "ask_depth_shares", "data_source",
    ],
}

LIQUIDITY_DEPTH_AFTER_HAIRCUT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "side": {"type": "string"},
        "haircut_pct": {"type": "number"},
        "max_price_impact_pct": {"type": "number"},
        "best_quote": {"type": ["number", "null"]},
        "depth_shares_before_haircut": {"type": "number"},
        "depth_shares_after_haircut": {"type": "number"},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "token_id", "side", "haircut_pct", "max_price_impact_pct",
        "depth_shares_before_haircut", "depth_shares_after_haircut", "data_source",
    ],
}

# 2026-10-18 Engineering Precision Backlog 3 "Polymarket 동적 수수료율".
POLYMARKET_FEE_ESTIMATE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "token_id": {"type": "string"},
        "market_slug": {"type": ["string", "null"]},
        "shares": {"type": "number"},
        "price": {"type": "number"},
        "price_source": {"type": "string"},
        "base_fee_bp": {"type": "number"},
        "fee_rate": {"type": "number"},
        "fee_usd": {"type": "number"},
        "book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "token_id", "shares", "price", "price_source",
        "base_fee_bp", "fee_rate", "fee_usd", "data_source",
    ],
}

# 2026-10-18 Engineering Precision Backlog 4 "Polymarket용 internal_mispricing
# 확장" - 정산조건 동일성은 호출자가 보증(서버는 추론하지 않음).
POLYMARKET_MISPRICING_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "rungs_checked": {"type": "integer"},
        "rungs_skipped_empty_book": {"type": "integer"},
        "violation_count": {"type": "integer"},
        "violations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "lower_strike": {"type": "number"},
                    "lower_token_id": {"type": "string"},
                    "lower_strike_yes_price": {"type": "number"},
                    "higher_strike": {"type": "number"},
                    "higher_token_id": {"type": "string"},
                    "higher_strike_yes_price": {"type": "number"},
                    "violation_bp": {"type": "number"},
                    "max_riskless_profit_per_usd": {"type": "number"},
                },
                "required": [
                    "lower_strike", "lower_token_id", "lower_strike_yes_price",
                    "higher_strike", "higher_token_id", "higher_strike_yes_price",
                    "violation_bp", "max_riskless_profit_per_usd",
                ],
            },
        },
        "oldest_book_snapshot_time": {
            "anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}],
        },
        "data_source": {"type": "string"},
        "notice": {"type": "string"},
    },
    "required": [
        "generated_at", "rungs_checked", "rungs_skipped_empty_book",
        "violation_count", "violations", "data_source", "notice",
    ],
}

POLYMARKET_SEARCH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "query": {"type": "string"},
        "event_count": {"type": "integer"},
        "total_matches_available": {"type": ["integer", "null"]},
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "event_slug": {"type": ["string", "null"]},
                    "title": {"type": ["string", "null"]},
                    "volume_usd": {"type": ["number", "null"]},
                    "end_date_utc": {"type": ["string", "null"]},
                    "market_count": {"type": "integer"},
                    "markets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "market_slug": {"type": ["string", "null"]},
                                "question": {"type": ["string", "null"]},
                                "condition_id": {"type": ["string", "null"]},
                                "outcomes": {
                                    "type": ["array", "null"],
                                    "items": {"type": "string"},
                                },
                                "outcome_prices": {
                                    "type": ["array", "null"],
                                    "items": {"type": ["number", "null"]},
                                },
                                "token_ids": {
                                    "type": ["array", "null"],
                                    "items": {"type": "string"},
                                },
                                "volume_usd": {"type": ["number", "null"]},
                                "liquidity_usd": {"type": ["number", "null"]},
                                "best_bid": {"type": ["number", "null"]},
                                "best_ask": {"type": ["number", "null"]},
                                "end_date_utc": {"type": ["string", "null"]},
                            },
                        },
                    },
                },
                "required": ["market_count", "markets"],
            },
        },
        "notice": {"type": "string"},
    },
    "required": ["success", "generated_at", "query", "event_count", "events", "notice"],
}

_TOKEN_SEARCH_TOKEN_REF_SCHEMA = {
    "type": "object",
    "properties": {
        "address": {"type": ["string", "null"]},
        "symbol": {"type": ["string", "null"]},
        "name": {"type": ["string", "null"]},
        "decimals": {"type": ["integer", "null"]},
    },
}

TOKEN_SEARCH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "query": {"type": "string"},
        "network_filter": {"type": ["string", "null"]},
        "result_count": {"type": "integer"},
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "network": {"type": ["string", "null"]},
                    "chain_id": {"type": ["integer", "null"]},
                    "dex": {"type": ["string", "null"]},
                    "pool_address": {"type": ["string", "null"]},
                    "pool_name": {"type": ["string", "null"]},
                    "base_token": _TOKEN_SEARCH_TOKEN_REF_SCHEMA,
                    "quote_token": {
                        "anyOf": [_TOKEN_SEARCH_TOKEN_REF_SCHEMA, {"type": "null"}],
                    },
                    "price_usd": {"type": ["number", "null"]},
                    "liquidity_usd": {"type": ["number", "null"]},
                    "volume_24h_usd": {"type": ["number", "null"]},
                    "fdv_usd": {"type": ["number", "null"]},
                    "market_cap_usd": {"type": ["number", "null"]},
                    "pool_created_at": {"type": ["string", "null"]},
                },
                "required": ["base_token"],
            },
        },
        "notice": {"type": "string"},
    },
    "required": ["success", "generated_at", "query", "result_count", "results", "notice"],
}

_HIP4_SIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "price": {"type": ["number", "null"]},
    },
    "required": ["name"],
}

_HIP4_NAMED_OUTCOME_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome_id": {"type": "integer"},
        "label": {"type": "string"},
        "price": {"type": ["number", "null"]},
    },
    "required": ["outcome_id", "label"],
}

HIP4_SNAPSHOT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "template_filter": {"type": ["string", "null"]},
        "underlying_filter": {"type": ["string", "null"]},
        "standalone_count": {"type": "integer"},
        "grouped_question_count": {"type": "integer"},
        "standalone_markets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "outcome_id": {"type": "integer"},
                    "template": {"type": "string"},
                    "fields": {"type": "object", "additionalProperties": {"type": "string"}},
                    "sides": {"type": "array", "items": _HIP4_SIDE_SCHEMA},
                },
                "required": ["outcome_id", "template", "fields", "sides"],
            },
        },
        "grouped_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question_id": {"type": "integer"},
                    "template": {"type": "string"},
                    "fields": {"type": "object", "additionalProperties": {"type": "string"}},
                    "fallback": {
                        "anyOf": [_HIP4_NAMED_OUTCOME_SCHEMA, {"type": "null"}],
                        "description": "The residual 'none of the named outcomes' price.",
                    },
                    "outcomes": {"type": "array", "items": _HIP4_NAMED_OUTCOME_SCHEMA},
                },
                "required": ["question_id", "template", "fields", "outcomes"],
            },
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "standalone_count", "grouped_question_count",
        "standalone_markets", "grouped_questions", "data_source",
    ],
}

HIP4_PRICE_LADDER_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "underlying": {"type": "string"},
        "rung_count": {"type": "integer"},
        "skipped_unparsable_count": {"type": "integer"},
        "rungs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "outcome_id": {"type": "integer"},
                    "strike": {"type": "number"},
                    "expiry": {"type": ["string", "null"]},
                    "period": {"type": ["string", "null"]},
                    "yes_price": {"type": ["number", "null"]},
                },
                "required": ["outcome_id", "strike"],
            },
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "underlying", "rung_count", "skipped_unparsable_count", "rungs", "data_source"],
}

# 2026-10-18 저가 티어 - HIP4_PRICE_LADDER_OUTPUT_SCHEMA의 얇은 wrapper
# (전체 사다리 대신 요청한 strike에 가장 가까운 rung 하나).
HIP4_PRICE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "underlying": {"type": "string"},
        "requested_strike": {"type": "number"},
        "matched_strike": {
            "type": ["number", "null"],
            "description": "The closest available rung's strike - NOT guaranteed to equal requested_strike.",
        },
        "yes_price": {"type": ["number", "null"]},
        "expiry": {"type": ["string", "null"]},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "underlying", "requested_strike", "data_source"],
}

# 2026-10-18 Phase 2 (architecture-roadmap.md "internal_mispricing") -
# HIP4_PRICE_LADDER_OUTPUT_SCHEMA의 캐시를 재사용하는 단조성 검사 결과.
HIP4_MISPRICING_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "underlying": {"type": "string"},
        "expiry_groups_checked": {"type": "integer"},
        "total_rungs_checked": {"type": "integer"},
        "violation_count": {"type": "integer"},
        "violations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "expiry": {"type": ["string", "null"]},
                    "period": {"type": ["string", "null"]},
                    "lower_strike": {"type": "number"},
                    "lower_strike_yes_price": {"type": "number"},
                    "higher_strike": {"type": "number"},
                    "higher_strike_yes_price": {"type": "number"},
                    "violation_bp": {"type": "number"},
                    "max_riskless_profit_per_usd": {"type": "number"},
                },
                "required": [
                    "lower_strike",
                    "lower_strike_yes_price",
                    "higher_strike",
                    "higher_strike_yes_price",
                    "violation_bp",
                    "max_riskless_profit_per_usd",
                ],
            },
        },
        "settlement_condition_note": {"type": "string"},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at",
        "underlying",
        "expiry_groups_checked",
        "total_rungs_checked",
        "violation_count",
        "violations",
        "settlement_condition_note",
        "data_source",
    ],
}

_CYCLE_COIN_METRICS_SCHEMA = {
    "type": "object",
    "properties": {
        "price_usd_today": {"type": ["number", "null"]},
        "price_usd_on_current_halving": {"type": ["number", "null"]},
        "return_since_halving_pct": {"type": ["number", "null"]},
        "return_since_halving_pct_2016_cycle_same_day": {"type": ["number", "null"]},
        "return_vs_2016_cycle_pct": {"type": ["number", "null"]},
        "return_since_halving_pct_2020_cycle_same_day": {"type": ["number", "null"]},
        "return_vs_2020_cycle_pct": {"type": ["number", "null"]},
        "data_ok": {"type": "boolean"},
    },
    "required": ["data_ok"],
}

CYCLE_COMPARE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "cache_generated_at_utc": {"type": ["string", "null"]},
        "current_cycle_halving_date": {"type": "string"},
        "days_since_halving": {"type": "integer"},
        "btc": _CYCLE_COIN_METRICS_SCHEMA,
        "eth": _CYCLE_COIN_METRICS_SCHEMA,
        "btc_dominance_pct_today": {"type": ["number", "null"]},
        "dxy_level": {"type": ["number", "null"]},
        "us10y_yield_pct": {"type": ["number", "null"]},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "current_cycle_halving_date", "days_since_halving", "btc", "eth", "data_source"],
}

_BTC_RANGE_HORIZON_SCHEMA = {
    "type": "object",
    "properties": {
        "horizon_days": {"type": "integer"},
        "range_low_price": {"type": "number"},
        "range_high_price": {"type": "number"},
        "range_low_pct": {"type": "number"},
        "range_high_pct": {"type": "number"},
        "backtest_hit_rate_pct": {"type": "number"},
        "backtest_sample_count": {"type": "integer"},
    },
    "required": [
        "horizon_days", "range_low_price", "range_high_price",
        "range_low_pct", "range_high_pct", "backtest_hit_rate_pct", "backtest_sample_count",
    ],
}

BTC_RANGE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "cache_generated_at_utc": {"type": ["string", "null"]},
        "spot_price_usd": {"type": "number"},
        "horizons": {"type": "array", "items": _BTC_RANGE_HORIZON_SCHEMA},
        "backtest_asof": {"type": "string"},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "spot_price_usd", "horizons", "backtest_asof", "data_source"],
}

WHALE_AUDIT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "wallet_address": {"type": "string"},
        "account_value_usd": {"type": ["number", "null"]},
        "total_margin_used_usd": {"type": ["number", "null"]},
        "total_notional_position_usd": {"type": ["number", "null"]},
        "withdrawable_usd": {"type": ["number", "null"]},
        "margin_usage_pct": {"type": ["number", "null"]},
        "open_position_count": {"type": "integer"},
        "positions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "coin": {"type": "string"},
                    "side": {"type": "string"},
                    "size": {"type": "number"},
                    "entry_price": {"type": ["number", "null"]},
                    "mark_price": {"type": ["number", "null"]},
                    "position_value_usd": {"type": ["number", "null"]},
                    "leverage": {"type": ["number", "null"]},
                    "leverage_type": {"type": "string"},
                    "max_leverage": {
                        "type": ["number", "null"],
                        "description": "Hyperliquid's own reported leverage ceiling for this asset/account setting - not the leverage actually in use.",
                    },
                    "unrealized_pnl_usd": {"type": ["number", "null"]},
                    "return_on_equity_pct": {
                        "type": ["number", "null"],
                        "description": "Hyperliquid's own reported ROE for this position, as a percentage - not derived by this tool.",
                    },
                    "liquidation_price": {"type": ["number", "null"]},
                    "distance_to_liquidation_pct": {"type": ["number", "null"]},
                },
                "required": ["coin", "side", "size", "leverage_type"],
            },
        },
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "wallet_address", "open_position_count", "positions",
        "risk_flags", "data_source",
    ],
}

MACRO_DDAY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "event_name": {"type": ["string", "null"]},
        "event_type": {"type": ["string", "null"]},
        "event_datetime": {"anyOf": [_TIMESTAMP_PAIR_SCHEMA, {"type": "null"}]},
        "d_day": {"type": ["integer", "null"]},
        "time_remaining": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer"},
                        "hours": {"type": "integer"},
                        "minutes": {"type": "integer"},
                    },
                    "required": ["days", "hours", "minutes"],
                },
                {"type": "null"},
            ],
        },
        "impact_level": {"type": ["string", "null"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "description": {"type": ["string", "null"]},
        "upcoming_events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "event_name": {"type": "string"},
                    "event_type": {"type": "string"},
                    "event_datetime": _TIMESTAMP_PAIR_SCHEMA,
                    "impact_level": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["event_name", "event_type", "event_datetime", "impact_level"],
            },
        },
        "data_source": {"type": "string"},
        "notice": {"type": ["string", "null"]},
    },
    "required": ["generated_at", "tags", "upcoming_events", "data_source"],
}

DUMP_RISK_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "generated_at": _TIMESTAMP_PAIR_SCHEMA,
        "window_days": {"type": ["integer", "null"]},
        "supply_pct_threshold": {"type": "number"},
        "protocols_scanned": {"type": "integer"},
        "count": {"type": "integer"},
        "unlocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "token": {"type": "string"},
                    "onchain_contract": {"type": ["string", "null"]},
                    "unlock_date_utc": {"type": ["string", "null"]},
                    "days_until_unlock": {"type": ["number", "null"]},
                    "timing_precision": {"type": ["string", "null"]},
                    "unlock_supply_pct": {"type": "number"},
                    "unlock_amount": {"type": ["number", "null"]},
                    "vesting_deposit_amount": {
                        "type": ["number", "null"],
                        "description": "On-chain-only field (Sablier's depositAmount, aggregated across streams). Total amount originally scheduled to vest. Null on the DropsTab path and when unavailable.",
                    },
                    "vesting_withdrawn_amount": {
                        "type": ["number", "null"],
                        "description": "On-chain-only field (Sablier's withdrawnAmount, aggregated across streams). Amount already claimed/withdrawn so far. Null on the DropsTab path and when unavailable.",
                    },
                    "vesting_progress_pct": {
                        "type": ["number", "null"],
                        "description": "On-chain-only field: vesting_withdrawn_amount / vesting_deposit_amount * 100 - how far along the vesting schedule already is. Null on the DropsTab path and when deposit data wasn't available.",
                    },
                    "is_insider_vc_team": {"type": ["boolean", "null"]},
                    "category": {"type": "string"},
                    "risk_level": {"type": "string"},
                    "volume_impact_pct": {"type": ["number", "null"]},
                    "data_source": {"type": ["string", "null"]},
                },
                "required": ["token", "unlock_supply_pct", "category", "risk_level"],
            },
        },
        "notice": {"type": ["string", "null"]},
        "data_source": {"type": ["string", "null"]},
        "coverage_notice": {"type": ["string", "null"]},
    },
    "required": [
        "generated_at", "supply_pct_threshold", "protocols_scanned", "count",
        "unlocks",
    ],
}

_TOOLS: list[dict] = [
    {
        "name": "market.kimchi_alert",
        "path": "/v1/market/kimchi-alert",
        "price_attr": "PRICE_KIMCHI_ALERT_USDC",
        "description": (
            "Use this tool when evaluating Korean exchange price premiums, the 'kimchi "
            "premium', Upbit price gaps vs a global reference price, cross-border crypto "
            "arbitrage, or sudden Korea-specific price anomalies. Real-time Upbit vs "
            "Coinbase spot (CoinGecko fallback) - NOT a live Binance orderbook, despite "
            "the legacy binance_price_usdt field name kept for backward compatibility - "
            "with reverse-premium and surge alerts. Do not use for general USD spot "
            "prices or on-chain DEX swaps. Paid in USDC on Base (free while "
            "KIMCHI_ALERT_ENABLED=false)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Crypto ticker symbol to check, e.g. BTC, ETH, SOL. Defaults to BTC.",
                }
            },
            "required": [],
        },
        "output_schema": KIMCHI_ALERT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
        "kimchi_alert_only": True,
    },
    {
        "name": "tools.ai_markdown",
        "path": "/v1/tools/ai-markdown",
        "price_attr": "PRICE_AI_MARKDOWN_USDC",
        "description": (
            "Use this tool when an agent needs to parse clean webpage article content "
            "without wasting context tokens on ads, scripts, navigation, and HTML "
            "boilerplate, or when summarizing a specific URL. Converts any URL into "
            "clean Markdown optimized for LLM context windows. Do not use for raw API "
            "endpoints or binary files (PDF/images). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "format": "uri",
                    "description": "Full http(s) URL of the webpage to convert to Markdown.",
                }
            },
            "required": ["url"],
        },
        "output_schema": AI_MARKDOWN_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "security.token_risk",
        "path": "/v1/security/token-risk",
        "price_attr": "PRICE_TOKEN_RISK_USDC",
        "description": (
            "Use this tool before executing any on-chain swap to verify if an ERC-20 "
            "contract is a honeypot, rug-pull risk, or has malicious buy/sell taxes and "
            "mintability backdoors. GoPlus/Honeypot.is-backed security audit for a given "
            "contract address - beyond is_honeypot, also surfaces individual GoPlus risk "
            "signals (cannot_buy, cannot_sell_all, hidden_owner, transfer_pausable, "
            "selfdestruct, is_blacklisted, slippage_modifiable, owner_percent) into "
            "risk_flags, plus is_proxy/trading_cooldown as informational-only fields (not "
            "flagged, since both are common in legitimate contracts). All of these are "
            "null when the Honeypot.is fallback path is used. Do not use for market price "
            "discovery or liquidity depth. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "chain_id": {
                    "type": "integer",
                    "description": "EVM chain id, e.g. 8453 for Base.",
                },
                "contract_address": {
                    "type": "string",
                    "description": "Token contract address (0x...).",
                },
            },
            "required": ["chain_id", "contract_address"],
        },
        "output_schema": TOKEN_RISK_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "security.contract_health_audit",
        "path": "/v1/security/contract-health-audit",
        "price_attr": "PRICE_CONTRACT_HEALTH_USDC",
        "description": (
            "Use this tool to check whether a token's liquidity pool is locked, "
            "burned, or freely held by a single wallet before trusting its liquidity - "
            "a rug-pull signal that security.token_risk does not cover. Reuses the "
            "same GoPlus data as token_risk (no extra upstream call) and rolls it up "
            "into a liquidity_health category (LOCKED/PARTIALLY_LOCKED/UNLOCKED/"
            "NO_LP_DATA). Does not include any qualitative 'suspicious transaction' "
            "judgment - only GoPlus's own lock/burn numbers. Do not use for honeypot "
            "or tax checks (use security.token_risk) or market price data. Paid in "
            "USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "chain_id": {
                    "type": "integer",
                    "description": "EVM chain id, e.g. 8453 for Base.",
                },
                "contract_address": {
                    "type": "string",
                    "description": "Token contract address (0x...).",
                },
            },
            "required": ["chain_id", "contract_address"],
        },
        "output_schema": CONTRACT_HEALTH_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "security.token_prescreen",
        "path": "/v1/security/token-prescreen",
        "price_attr": "PRICE_TOKEN_PRESCREEN_USDC",
        "description": (
            "Use this tool to cheaply drop obviously-bad candidates out of a batch "
            "before spending the pricier security.token_risk / "
            "security.token_diagnostic calls on survivors - built for exactly the "
            "high-volume new-pool screening pattern where most candidates fail a "
            "basic liquidity/LP-lock check anyway. Combines GoPlus's LP lock/burn "
            "status (same underlying call as security.contract_health_audit, no "
            "extra upstream cost) with GeckoTerminal's top-pool USD liquidity (same "
            "source as dex.liquidity_slippage) into one minimal response. Does NOT "
            "check honeypot/tax/mint risk and does NOT give the full LP-holder "
            "breakdown - use security.token_risk / security.contract_health_audit for "
            "that. liquidity_usd is null when chain_id isn't mapped to a "
            "GeckoTerminal network (currently Base, Ethereum, BSC, Polygon, "
            "Arbitrum, Optimism, Avalanche). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "chain_id": {
                    "type": "integer",
                    "description": "EVM chain id, e.g. 8453 for Base.",
                },
                "contract_address": {
                    "type": "string",
                    "description": "Token contract address (0x...).",
                },
            },
            "required": ["chain_id", "contract_address"],
        },
        "output_schema": TOKEN_PRESCREEN_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "security.token_authenticity",
        "path": "/v1/security/token-authenticity",
        "price_attr": "PRICE_TOKEN_AUTHENTICITY_USDC",
        "description": (
            "Use this tool to check whether a contract impersonates a known "
            "mainstream asset (e.g. a fake 'USDC'), using GoPlus's "
            "fake_token/trust_list/honeypot_with_same_creator fields - same "
            "underlying token_security call as security.token_risk / "
            "contract_health_audit / token_prescreen, no extra upstream cost. "
            "flagged_as_counterfeit=false is NOT proof of authenticity - it only "
            "means GoPlus found no such flag at query time. true_token_address is "
            "only set when flagged_as_counterfeit is true. No honeypot/tax/LP "
            "checks here - use security.token_risk / security.contract_health_audit "
            "for those. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "chain_id": {
                    "type": "integer",
                    "description": "EVM chain id, e.g. 8453 for Base.",
                },
                "contract_address": {
                    "type": "string",
                    "description": "Token contract address (0x...).",
                },
            },
            "required": ["chain_id", "contract_address"],
        },
        "output_schema": TOKEN_AUTHENTICITY_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "security.token_diagnostic",
        "path": "/v1/security/token-diagnostic",
        "price_attr": "PRICE_TOKEN_DIAGNOSTIC_USDC",
        "description": (
            "Use this tool right before buying or swapping an unfamiliar token when "
            "you need a single-call combined security check: runs security.token_risk "
            "and security.contract_health_audit in parallel against the same GoPlus "
            "data and returns both, plus a deduped union of risk_flags and a plain "
            "risk_flags_count. Deliberately does not compute a composite score or "
            "letter grade - every field is copied unchanged from the two underlying "
            "tools. Cheaper than calling both separately. Do not use for token "
            "unlock/vesting risk (use unlocks.dump_risk) or if you only need one of "
            "the two checks (call that tool directly and pay less). Paid in USDC on "
            "Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "chain_id": {
                    "type": "integer",
                    "description": "EVM chain id, e.g. 8453 for Base.",
                },
                "contract_address": {
                    "type": "string",
                    "description": "Token contract address (0x...).",
                },
            },
            "required": ["chain_id", "contract_address"],
        },
        "output_schema": TOKEN_DIAGNOSTIC_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "derivatives.funding_rate",
        "path": "/v1/derivatives/funding-rate",
        "price_attr": "PRICE_FUNDING_RATE_USDC",
        "description": (
            "Use this tool when analyzing perpetual futures funding rates, long/short "
            "market sentiment crowding, or timing hedging strategies before settlement "
            "periods. Aggregates Bybit (primary) and Binance (fallback) perpetual "
            "funding rates, plus mark_price/index_price (both paths) and "
            "open_interest_usd (Bybit path only - null on the Binance fallback). "
            "Do not use for spot market volume or token security checks. Paid in "
            "USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                }
            },
            "required": ["symbol"],
        },
        "output_schema": FUNDING_RATE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "derivatives.funding_rate_value",
        "path": "/v1/derivatives/funding-rate-value",
        "price_attr": "PRICE_FUNDING_RATE_VALUE_USDC",
        "description": (
            "Cheapest-tier thin wrapper around derivatives.funding_rate - use this when "
            "you only need the funding rate number itself (decimal and percentage), not "
            "mark_price/index_price/open_interest_usd. Same Bybit-primary/Binance-"
            "fallback data. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                }
            },
            "required": ["symbol"],
        },
        "output_schema": FUNDING_RATE_VALUE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "derivatives.funding_apr_matrix",
        "path": "/v1/derivatives/funding-apr-matrix",
        "price_attr": "PRICE_FUNDING_APR_USDC",
        "description": (
            "Use this tool to evaluate a spot+perpetual carry trade: annualizes the "
            "current perpetual funding rate into an APR, flags which side (SHORT or "
            "LONG perp) currently collects funding, and computes how many days of that "
            "funding income it takes to recoup an assumed round-trip trading cost. "
            "Pure calculation on top of funding_rate data - no extra upstream call. "
            "Do not use for the raw current funding rate alone (use "
            "derivatives.funding_rate) or for spot price data. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                },
                "assumed_round_trip_cost_pct": {
                    "type": "number",
                    "description": (
                        "Combined entry+exit trading fee percentage across both the "
                        "spot and perpetual legs. Defaults to 0.2."
                    ),
                },
            },
            "required": ["symbol"],
        },
        "output_schema": FUNDING_APR_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "dex.liquidity_slippage",
        "path": "/v1/dex/liquidity-slippage",
        "price_attr": "PRICE_DEX_SLIPPAGE_USDC",
        "description": (
            "Use this tool to calculate expected DEX price slippage, pool liquidity "
            "depth, and optimal routing before executing an on-chain token swap. "
            "GeckoTerminal-backed pool analytics with constant-product slippage "
            "estimation for the requested trade_size_usd, plus a slippage_tiers array "
            "with the same estimate at fixed $1,000/$5,000/$10,000 sizes so an agent "
            "can gauge depth at a glance without extra calls. When called with "
            "token_address, also returns direct_stablecoin_pool_exists and, when the "
            "selected pool isn't USD-quoted, alternate_direct_pool - a different pool "
            "for the same token that is, so you know before swapping whether a "
            "multi-hop route is actually required or whether a direct pool exists "
            "elsewhere. Do not use for centralized exchange (CEX) orderbooks or "
            "contract risk analysis. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "network": {
                    "type": "string",
                    "description": "GeckoTerminal network id, e.g. base, eth. Defaults to base.",
                },
                "pool_address": {
                    "type": "string",
                    "description": "Specific DEX pool contract address (optional if token_address is given).",
                },
                "token_address": {
                    "type": "string",
                    "description": "Token contract address - the most liquid pool is auto-selected (optional if pool_address is given).",
                },
                "trade_size_usd": {
                    "type": "number",
                    "description": "Hypothetical trade size in USD to estimate slippage for.",
                },
            },
            "required": ["trade_size_usd"],
        },
        "output_schema": DEX_SLIPPAGE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "arb.spread_matrix",
        "path": "/v1/arb/spread-matrix",
        "price_attr": "PRICE_ARB_SPREAD_USDC",
        "description": (
            "Use this tool before executing a cross-venue arbitrage trade to check "
            "whether a global reference price (Coinbase spot, CoinGecko fallback - not a "
            "specific exchange orderbook) and a DEX pool price diverge enough to be "
            "worth trading after an assumed flat gas cost. Returns gross/net spread "
            "percentages and an is_profitable boolean - note net_spread_pct does NOT "
            "subtract the DEX pool's own swap fee (see pool_fee_pct), CEX trading fees, "
            "or slippage, so a spread that clears the threshold before those costs may "
            "not clear it after. Do not use for DEX-only liquidity depth checks or "
            "contract security. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol, e.g. SUI, BTC, ETH.",
                },
                "network": {
                    "type": "string",
                    "description": "GeckoTerminal network id, e.g. base, eth. Defaults to base.",
                },
                "trade_size_usd": {
                    "type": "number",
                    "description": "Hypothetical trade size in USD. Defaults to 1000.",
                },
                "min_spread_threshold_pct": {
                    "type": "number",
                    "description": "Net spread threshold (%) above which is_profitable is true. Defaults to 0.8.",
                },
                "pool_address": {
                    "type": "string",
                    "description": "Specific DEX pool contract address (optional if token_address is given).",
                },
                "token_address": {
                    "type": "string",
                    "description": "Token contract address - the most liquid pool is auto-selected (optional if pool_address is given).",
                },
            },
            "required": ["symbol"],
        },
        "output_schema": ARB_SPREAD_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "derivatives.whale_position_audit",
        "path": "/v1/derivatives/whale-position-audit",
        "price_attr": "PRICE_WHALE_AUDIT_USDC",
        "description": (
            "Use this tool to audit a Hyperliquid wallet address you already know: "
            "every open perpetual position with side, size, leverage, max_leverage, "
            "unrealized PnL, return_on_equity_pct, liquidation price, and "
            "distance-to-liquidation percentage (max_leverage and return_on_equity_pct "
            "are Hyperliquid's own reported fields, not derived by this tool). This does "
            "not discover or rank 'smart money' wallets - Hyperliquid's public API has "
            "no leaderboard or large-trader disclosure endpoint, so it only audits an "
            "address you supply. risk_flags (HIGH_LEVERAGE, NEAR_LIQUIDATION) come from "
            "fixed numeric thresholds only. Do not use for spot price data or any "
            "exchange other than Hyperliquid. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Hyperliquid/EVM wallet address to audit (0x...).",
                }
            },
            "required": ["address"],
        },
        "output_schema": WHALE_AUDIT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "calendar.macro_dday",
        "path": "/v1/calendar/macro-dday",
        "price_attr": "PRICE_MACRO_DDAY_USDC",
        "description": (
            "Use this tool when an agent plans trading schedules around major US "
            "macroeconomic volatility, specifically days remaining until FOMC rate "
            "decisions, CPI prints, or NFP jobs reports. Zero-dependency static 2026 "
            "macro calendar with 100% uptime and no upstream failure risk. Do not use "
            "for real-time market price data or economic forecast consensus figures. "
            "No input parameters. Paid in USDC on Base."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": MACRO_DDAY_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.neg_risk_arbitrage",
        "path": "/v1/prediction/neg-risk-arbitrage",
        "price_attr": "PRICE_NEG_RISK_ARBITRAGE_USDC",
        "description": (
            "Detect basket arbitrage in a Polymarket neg-risk (mutually-exclusive, "
            "multi-outcome) event - a full YES basket across all outcomes always "
            "settles to exactly $1, so a basket price away from $1 (after costs) is "
            "a near risk-free edge. Also returns buy/sell_basket_capacity_shares, "
            "the actual liquidity-bottleneck size executable right now, so this "
            "isn't just a top-of-book mirage - note *_capacity_notional_usd still "
            "prices that size at top-of-book (optimistic), so use "
            "*_capacity_vwap_notional_usd for the realistic fill cost. Also returns "
            "oldest_book_snapshot_time, the staleness bottleneck across all legs. "
            "Polymarket only. Do not use for binary Yes/No markets (no basket to "
            "arbitrage) or for Kalshi (its Data ToS forbids this use). Paid in USDC "
            "on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_slug": {
                    "type": "string",
                    "description": "Polymarket event slug, from the event's URL on polymarket.com.",
                },
                "assumed_round_trip_cost_pct": {
                    "type": "number",
                    "description": (
                        "Gas + fees + slippage buffer, as a percentage of $1 basket "
                        "notional. Defaults to 1.5."
                    ),
                },
                "max_slippage_pct": {
                    "type": "number",
                    "description": "How far past each leg's best price to walk the book when sizing capacity. Defaults to 1.0.",
                },
                "min_net_edge_pct": {
                    "type": "number",
                    "description": "Minimum net edge (%) required to flag arbitrage_viable: true. Defaults to 1.0.",
                },
            },
            "required": ["event_slug"],
        },
        "output_schema": NEG_RISK_ARBITRAGE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.exit_capacity_audit",
        "path": "/v1/prediction/exit-capacity-audit",
        "price_attr": "PRICE_EXIT_CAPACITY_AUDIT_USDC",
        "description": (
            "Walk a single Polymarket outcome's live order book to determine how "
            "much of a given position size can actually be filled right now, at "
            "what average price, and with how much price impact versus the best "
            "quote - a live snapshot, not historical liquidity. Also returns "
            "book_snapshot_time (the book's own reported timestamp) and Polymarket's "
            "own tick_size/min_order_size for this market (null if the book response "
            "didn't include them). Accepts either a "
            "raw token_id or a market_slug (+ outcome) to resolve it automatically "
            "- exact slug only, no fuzzy keyword search. Do not use for "
            "multi-outcome basket arbitrage detection (use "
            "prediction.neg_risk_arbitrage instead). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "position_size_shares": {
                    "type": "number",
                    "description": "Number of outcome shares to sell (or buy). Must be positive.",
                },
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
                "side": {
                    "type": "string",
                    "description": "\"sell\" (default) or \"buy\".",
                },
            },
            "required": ["position_size_shares"],
        },
        "output_schema": EXIT_CAPACITY_AUDIT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.order_split_guide",
        "path": "/v1/prediction/order-split-guide",
        "price_attr": "PRICE_ORDER_SPLIT_GUIDE_USDC",
        "description": (
            "Walks a Polymarket outcome's live order book to recommend how many "
            "clips to split a large position into, so each clip's own price "
            "impact stays at or under max_price_impact_pct_per_slice (default "
            "1.0%). Also returns full_size_price_impact_pct - the baseline "
            "impact if filled in one shot right now, for comparison. "
            "Single-snapshot calculation - it has no idea whether the book "
            "refills between clips in real trading. Accepts either a raw "
            "token_id or a market_slug (+ outcome) to resolve it automatically "
            "- exact slug only, no fuzzy keyword search. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "position_size_shares": {
                    "type": "number",
                    "description": "Total number of outcome shares to sell (or buy). Must be positive.",
                },
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
                "side": {
                    "type": "string",
                    "description": "\"sell\" (default) or \"buy\".",
                },
                "max_price_impact_pct_per_slice": {
                    "type": "number",
                    "description": "Target ceiling on each clip's own price impact, in percent. Defaults to 1.0.",
                },
            },
            "required": ["position_size_shares"],
        },
        "output_schema": ORDER_SPLIT_GUIDE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.bid_ask_spread_pct",
        "path": "/v1/prediction/bid-ask-spread-pct",
        "price_attr": "PRICE_BID_ASK_SPREAD_PCT_USDC",
        "description": (
            "Cheap tier - a single Polymarket outcome's live top-of-book bid/ask "
            "spread as a percentage of mid_price. Not a liquidity or "
            "executability measure (use prediction.exit_capacity_audit/"
            "order_split_guide for that). Accepts either a raw token_id or a "
            "market_slug (+ outcome) to resolve it automatically - exact slug "
            "only, no fuzzy keyword search. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
            },
            "required": [],
        },
        "output_schema": BID_ASK_SPREAD_PCT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.orderbook_imbalance_ratio",
        "path": "/v1/prediction/orderbook-imbalance-ratio",
        "price_attr": "PRICE_ORDERBOOK_IMBALANCE_RATIO_USDC",
        "description": (
            "A single Polymarket outcome's bid-side vs ask-side order-book depth "
            "ratio, summed within depth_band_pct (default 5.0%) of each side's "
            "own best quote. 0.5 = balanced, closer to 1.0 = bid-side depth "
            "dominant, closer to 0.0 = ask-side dominant. A descriptive "
            "statistic only - not a prediction of price direction. Accepts "
            "either a raw token_id or a market_slug (+ outcome) to resolve it "
            "automatically. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
                "depth_band_pct": {
                    "type": "number",
                    "description": "How far into the book, as a percent of each side's own best quote, to sum depth. Defaults to 5.0.",
                },
            },
            "required": [],
        },
        "output_schema": ORDERBOOK_IMBALANCE_RATIO_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.liquidity_depth_after_haircut",
        "path": "/v1/prediction/liquidity-depth-after-haircut",
        "price_attr": "PRICE_LIQUIDITY_DEPTH_AFTER_HAIRCUT_USDC",
        "description": (
            "A single Polymarket outcome's executable depth within "
            "max_price_impact_pct (default 5.0%) of the best quote, both "
            "before and after discounting the top-of-book level's size by "
            "haircut_pct (default 10.0%) to model the risk that the very best "
            "resting order gets cancelled before you can trade against it. "
            "Does not detect or flag actual spoofing (out of scope). Accepts "
            "either a raw token_id or a market_slug (+ outcome) to resolve it "
            "automatically. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
                "side": {
                    "type": "string",
                    "description": "\"sell\" (default) or \"buy\".",
                },
                "haircut_pct": {
                    "type": "number",
                    "description": "Percent to discount the top-of-book level's size by, modeling cancellation risk. Defaults to 10.0.",
                },
                "max_price_impact_pct": {
                    "type": "number",
                    "description": "Price-impact bound (percent of best quote) within which depth is summed. Defaults to 5.0.",
                },
            },
            "required": [],
        },
        "output_schema": LIQUIDITY_DEPTH_AFTER_HAIRCUT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.polymarket_fee_estimate",
        "path": "/v1/prediction/polymarket-fee-estimate",
        "price_attr": "PRICE_POLYMARKET_FEE_ESTIMATE_USDC",
        "description": (
            "Polymarket's own taker fee (NOT gas, slippage, or AlphaPipeline's own charge) "
            "for a hypothetical fill of `shares` at `price`, using the official bell-curve "
            "formula shares * fee_rate * price * (1 - price). fee_rate is read live from "
            "Polymarket's own GET /fee-rate for the exact token_id - never hardcoded, since "
            "per-category rates have changed before. Makers pay 0 across every category - "
            "this is the taker fee only. Omit price to use the live best book quote for "
            "side. Accepts either a raw token_id or a market_slug (+ outcome) to resolve it "
            "automatically. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "shares": {
                    "type": "number",
                    "description": "Hypothetical fill size, in shares. Must be > 0.",
                },
                "token_id": {
                    "type": "string",
                    "description": "The outcome's CLOB token_id / asset_id, if already known.",
                },
                "market_slug": {
                    "type": "string",
                    "description": "Exact Polymarket market slug, used to resolve token_id automatically.",
                },
                "outcome": {
                    "type": "string",
                    "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                },
                "side": {
                    "type": "string",
                    "description": "\"sell\" (default) or \"buy\" - which side of the book to read price from when price is omitted.",
                },
                "price": {
                    "type": "number",
                    "description": "Hypothetical fill price (0-1 exclusive). Omit to use the live best book quote for side.",
                },
            },
            "required": ["shares"],
        },
        "output_schema": POLYMARKET_FEE_ESTIMATE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.polymarket_mispricing",
        "path": "/v1/prediction/polymarket-mispricing",
        "price_attr": "PRICE_POLYMARKET_MISPRICING_USDC",
        "description": (
            "Monotonicity check (higher strike must not be priced above a lower strike) "
            "across a set of Polymarket markets that YOU have already confirmed share the "
            "same underlying asset and expiry/resolution date. Does NOT verify or infer "
            "that settlement-condition equivalence itself - Polymarket's API has no "
            "reliable field for it; passing unrelated markets produces a meaningless or "
            "false arbitrage signal. Accepts token_ids or market_slugs (+ optional "
            "outcomes, default all 'yes'), same length/order as strikes. Not investment "
            "advice. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "strikes": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Strike for each rung, same order as token_ids/market_slugs. At least 2 required.",
                },
                "token_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "CLOB token_id per rung, if already known. Mutually exclusive with market_slugs.",
                },
                "market_slugs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Polymarket market slug per rung, used to resolve token_ids automatically.",
                },
                "outcomes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "\"yes\"/\"no\" per rung when using market_slugs (default: all \"yes\").",
                },
            },
            "required": ["strikes"],
        },
        "output_schema": POLYMARKET_MISPRICING_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.polymarket_search",
        "path": "/v1/prediction/polymarket-search",
        "price_attr": "PRICE_POLYMARKET_SEARCH_USDC",
        "description": (
            "Keyword search over Polymarket events/markets (Gamma API full-text search) - "
            "use this when you don't already know the event_slug/market_slug that every "
            "other Polymarket tool here requires. Returns market_slug/event_slug/"
            "condition_id/token_ids/outcomes/outcome_prices for active, unresolved markets "
            "only. Approximate text matching, not exact - verify the returned question text "
            "matches your intent before trading on it. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword(s) to search Polymarket event titles/descriptions for.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max events to return, 1-20 (default 5).",
                },
            },
            "required": ["query"],
        },
        "output_schema": POLYMARKET_SEARCH_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "dex.token_search",
        "path": "/v1/dex/token-search",
        "price_attr": "PRICE_TOKEN_SEARCH_USDC",
        "description": (
            "Symbol/name search for DEX token and pool addresses (GeckoTerminal) - use "
            "this when you only know a token's symbol or name and need its contract/pool "
            "address for dex.liquidity_slippage or any security.* tool (token_risk, "
            "contract_health_audit, token_prescreen, token_authenticity, token_diagnostic), "
            "all of which require an address as input. Returns network, chain_id (when "
            "mapped), pool_address, and base/quote token contract addresses/symbols/names, "
            "sorted by liquidity_usd (descending), not search relevance - ticker symbols are "
            "freely reusable on-chain and scam tokens routinely copy a popular name, so "
            "always confirm base_token.address matches the project you mean before trusting "
            "it. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Symbol or name keyword(s) to search DEX pools for.",
                },
                "network": {
                    "type": "string",
                    "description": "Optional GeckoTerminal network slug (e.g. 'base', 'eth', 'bsc') to narrow the search to one chain. Omit to search across all chains.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results to return, 1-20 (default 5).",
                },
            },
            "required": ["query"],
        },
        "output_schema": TOKEN_SEARCH_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.hip4_snapshot",
        "path": "/v1/prediction/hip4-snapshot",
        "price_attr": "PRICE_HIP4_SNAPSHOT_USDC",
        "description": (
            "Real-time probability snapshot of Hyperliquid's HIP-4 outcome (prediction) "
            "markets - crypto price binaries, sports game winners, tournament winners, "
            "Fed rate decisions, and any other market type Hyperliquid adds, all in one "
            "call. No curated market list - every field under 'fields' on each row is "
            "parsed verbatim from Hyperliquid's own description string, so new HIP-4 "
            "market types appear automatically. standalone_markets covers two-sided "
            "markets (most crypto/sports games); grouped_questions covers "
            "mutually-exclusive multi-outcome groups (e.g. a league winner) with a "
            "fallback price for 'none of the above'. Optional template/underlying "
            "filters narrow the result. Do not use for Polymarket data (use "
            "prediction.neg_risk_arbitrage/exit_capacity_audit instead). Paid in USDC "
            "on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "template": {
                    "type": "string",
                    "description": "Optional substring filter on the market's template name (e.g. 'sportsContestWinner', 'priceBinary').",
                },
                "underlying": {
                    "type": "string",
                    "description": "Optional asset symbol filter for crypto markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows per list (standalone_markets / grouped_questions each). Defaults to 100, max 500.",
                },
            },
            "required": [],
        },
        "output_schema": HIP4_SNAPSHOT_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.hip4_price_ladder",
        "path": "/v1/prediction/hip4-price-ladder",
        "price_attr": "PRICE_HIP4_PRICE_LADDER_USDC",
        "description": (
            "Use this tool to see one underlying's Hyperliquid HIP-4 'above $X' "
            "price-binary markets laid out as a strike-sorted ladder, each rung with its "
            "live Yes probability - e.g. to read the market's implied BTC price "
            "distribution at a glance. Reuses the same cached data as "
            "prediction.hip4_snapshot - no new upstream call. No volume field "
            "(Hyperliquid doesn't expose per-outcome volume for HIP-4). Do not use for "
            "mutually-exclusive multi-outcome groups (use prediction.hip4_snapshot's "
            "grouped_questions instead) or for Polymarket data. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rungs returned. Defaults to 100, max 500.",
                },
            },
            "required": ["underlying"],
        },
        "output_schema": HIP4_PRICE_LADDER_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.hip4_price",
        "path": "/v1/prediction/hip4-price",
        "price_attr": "PRICE_HIP4_PRICE_USDC",
        "description": (
            "Cheapest-tier thin wrapper around prediction.hip4_price_ladder - use this "
            "when you only need one strike's Yes probability, not the full ladder. "
            "Returns the single rung closest to the requested strike - check "
            "matched_strike against your requested strike before relying on yes_price; "
            "a large gap means no rung exists near your target (use "
            "hip4_price_ladder to see what's actually available). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                },
                "strike": {
                    "type": "number",
                    "description": "Target price to look up - the closest available rung is returned.",
                },
            },
            "required": ["underlying", "strike"],
        },
        "output_schema": HIP4_PRICE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "prediction.hip4_mispricing",
        "path": "/v1/prediction/hip4-mispricing",
        "price_attr": "PRICE_HIP4_MISPRICING_USDC",
        "description": (
            "Finds monotonicity violations among Hyperliquid HIP-4 'above $X' "
            "price-binary markets: within the same underlying/expiry/period, a higher "
            "strike's Yes price should never exceed a lower strike's - any reversal is "
            "a logical inconsistency, quantified as violation_bp and a textbook "
            "max_riskless_profit_per_usd (before fees/slippage/execution risk - not "
            "investment advice). Reuses prediction.hip4_price_ladder's cache - no new "
            "upstream call. Only rungs sharing the exact same (expiry, period) are "
            "ever compared. Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                },
            },
            "required": ["underlying"],
        },
        "output_schema": HIP4_MISPRICING_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "market.cycle_compare",
        "path": "/v1/market/cycle-compare",
        "price_attr": "PRICE_CYCLE_COMPARE_USDC",
        "description": (
            "Use this tool to see BTC/ETH's own price position vs the same day-offset "
            "in the 2016 and 2020 halving cycles, plus today's real BTC dominance. This "
            "is NOT a historical dominance comparison (no free data source exists for "
            "that - see the response's notice field). Derived from a cache refreshed "
            "once daily, so prices can be up to ~24h stale. No input params. Paid in "
            "USDC on Base."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": CYCLE_COMPARE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "risk.btc_range",
        "path": "/v1/risk/btc-range",
        "price_attr": "PRICE_RISK_BTC_RANGE_USDC",
        "description": (
            "Use this tool for a BTC price range over the next 30 and 90 days, each "
            "backed by its own realized hit rate from a weekly walk-forward backtest "
            "since 2014 (no look-ahead). Derived from a cache refreshed once daily, "
            "so prices can be up to ~24h stale. 180-day horizon excluded (backtested "
            "coverage fell short of target - see response notice). No input params. "
            "Paid in USDC on Base."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": BTC_RANGE_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "market.oracle_gap",
        "path": "/v1/market/oracle-gap",
        "price_attr": "PRICE_ORACLE_GAP_USDC",
        "description": (
            "Use this tool to check whether a protocol pricing off Hyperliquid's raw mid "
            "(instead of mark/oracle) is currently exposed to a mid-price swing - the "
            "exact failure mode behind the 2026-10-10 Papertrade incident on HyperEVM. "
            "elevated is a fixed-threshold flag (abs(mid_oracle_gap_bp) >= "
            "alert_threshold_bp), not a manipulation determination. Single snapshot, no "
            "trade-flow/volume data (Hyperliquid doesn't expose it). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "coin": {"type": "string", "description": "Hyperliquid perpetual ticker, e.g. ETH or BTC."}
            },
            "required": ["coin"],
        },
        "output_schema": ORACLE_GAP_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "market.oracle_gap_bp",
        "path": "/v1/market/oracle-gap-bp",
        "price_attr": "PRICE_ORACLE_GAP_BP_USDC",
        "description": (
            "Cheapest-tier thin wrapper around market.oracle_gap - use this when you "
            "only need mid_oracle_gap_bp/mark_oracle_gap_bp and the elevated flag, not "
            "the absolute mid/mark/oracle prices. Same Hyperliquid data. Paid in USDC "
            "on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "coin": {"type": "string", "description": "Hyperliquid perpetual ticker, e.g. ETH or BTC."}
            },
            "required": ["coin"],
        },
        "output_schema": ORACLE_GAP_BP_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "market.spot_ohlcv",
        "path": "/v1/market/spot-ohlcv",
        "price_attr": "PRICE_MARKET_SPOT_OHLCV_USDC",
        "description": (
            "Use this tool for a generic current price or recent OHLCV candle history "
            "for ANY symbol - not just BTC (see risk.btc_range for BTC-specific long-run "
            "backtested ranges, and market.cycle_compare for halving-cycle comparison). "
            "Returns current_price_usd (the most recent candle's close) plus an "
            "oldest-to-newest array of OHLCV candles. Data source is Bybit spot klines "
            "(primary), falling back to Coinbase Exchange public candles if Bybit is "
            "unavailable - check data_source. Binance is deliberately not used (this "
            "server's shared Render IP has a documented history of 451/418 blocks from "
            "Binance). Paid in USDC on Base."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT."},
                "interval": {"type": "string", "description": "One of '1h', '6h', '1d' (default '1d')."},
                "limit": {"type": "integer", "description": "Max candles to return, 1-300 (default 100)."},
            },
            "required": ["symbol"],
        },
        "output_schema": MARKET_SPOT_OHLCV_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "unlocks.dump_risk",
        "path": "/v1/unlocks/dump-risk",
        "price_attr": "PRICE_DUMP_RISK_USDC",
        "description": (
            "Use this tool to evaluate token unlock/vesting supply overhang risk before "
            "taking mid-to-long term positions - returns tokens whose currently-locked or "
            "unlock-eligible supply exceeds a materiality threshold, each with a computed "
            "risk_level (LOW/MEDIUM/HIGH). Default data source (on-chain Sablier vesting, "
            "the current configuration - no DropsTab key set) does NOT classify VC/team vs. "
            "other holders (is_insider_vc_team is always null) and does NOT provide exact "
            "unlock timing (days_until_unlock is always null, "
            "timing_precision='pending_schema_verification') - it only reports the currently-"
            "locked supply ratio. It does report vesting_deposit_amount/"
            "vesting_withdrawn_amount (Sablier's own depositAmount/withdrawnAmount, "
            "aggregated across streams) and vesting_progress_pct (withdrawn/deposit * 100), "
            "showing how far along the vesting schedule already is. Treat a null value as "
            "'unknown', never as 'no risk'. Always check the response's coverage_notice "
            "field. Do not use for intra-day slippage or real-time transaction simulation. "
            "Paid in USDC on Base (free while DUMP_RISK_ENABLED=false)."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": DUMP_RISK_OUTPUT_SCHEMA,
        "annotations": _READ_ONLY_ANNOTATIONS,
        "dump_risk_only": True,
    },
]
_TOOL_BY_NAME = {t["name"]: t for t in _TOOLS}


def _dump_risk_enabled() -> bool:
    # 실제 config.py에 이미 존재하는 플래그(REST build_routes()가 이미 씀) -
    # 혹시 몰라 getattr로 방어적으로 읽는다.
    return bool(getattr(settings, "DUMP_RISK_ENABLED", True))


def _kimchi_alert_enabled() -> bool:
    # 2026-09-19 추가 - dump-risk와 동일한 패턴. 제미나이 PMF 진단
    # (claude/gemini-pmf-diagnosis-2026-09-19.md) 결과에 따라 kimchi-alert를
    # 유료 핵심 자산(보안 3종)에서 분리해 무료 온보딩 도구로 전환.
    return bool(getattr(settings, "KIMCHI_ALERT_ENABLED", True))


def _build_tool_list() -> list[dict]:
    # 2026-09 수정: dump_risk_enabled=False는 "기능 꺼짐"이 아니라 app/payment.py
    # build_routes()의 실제 의미대로 "결제 게이트 없이 무료로 서빙 중"이다(REST와
    # 동일). 그래서 도구를 목록에서 숨기거나 tools/call을 거부하지 않고, 항상
    # 노출하되 가격만 0으로 정확히 표시한다 - REST가 무료로 응답하는데 MCP가
    # "이 도구는 없다"고 하면 표면 간에 사실이 어긋난다.
    tools = []
    for t in _TOOLS:
        is_free_now = (
            bool(t.get("dump_risk_only")) and not _dump_risk_enabled()
        ) or (
            bool(t.get("kimchi_alert_only")) and not _kimchi_alert_enabled()
        )
        if is_free_now:
            price = 0.0
            description = t["description"].replace(
                "Paid in USDC on Base.",
                "FREE ONBOARDING TOOL - Zero payment required by default. Kept free so "
                "autonomous agents can verify network connectivity, latency, and output "
                "schema validity before initiating x402 paid pipelines.",
            )
        else:
            price = getattr(settings, t["price_attr"])
            description = t["description"]
        tools.append(
            {
                "name": t["name"],
                "description": description,
                "inputSchema": t["input_schema"],
                "outputSchema": t["output_schema"],
                "annotations": t["annotations"],
                "_meta": {
                    "x402": {
                        "price_usdc": price,
                        "network": ACTIVE_NETWORK,
                        "asset": "USDC",
                        "pay_to": settings.RECEIVER_WALLET_ADDRESS,
                        "rest_equivalent": f"GET {t['path']}",
                        "currently_free": is_free_now,
                    }
                },
            }
        )
    return tools


def _jsonrpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


# 2026-09-03 실제 배포본에 curl로 직접 확인한 결과: 이 세션이 쓰는 x402 SDK
# 버전은 402 응답의 실제 결제 조건(accepts 배열 등)을 본문이 아니라
# "payment-required" 응답 헤더에 base64(JSON)로 싣는다 - 본문은 그냥 "{}"다.
# 그래서 본문만 릴레이하면 클라이언트가 결제 조건을 전혀 못 받는다 - 아래
# hop-by-hop/길이 관련 헤더만 빼고 나머지는 전부 그대로 릴레이해서
# payment-required가 반드시 같이 넘어가게 한다(방향은 바뀔 수 있는 SDK
# 세부사항이라 특정 헤더 이름 하나만 하드코딩하지 않았다).
_HOP_BY_HOP_RESPONSE_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "upgrade",
    "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "content-length", "content-encoding", "date", "server",
}


def _relay_headers(upstream: httpx.Response) -> dict[str, str]:
    """내부 self-call 응답 헤더 중 hop-by-hop/길이 관련만 빼고 그대로 릴레이한다.

    402(결제 조건)와 200(결제 정산 영수증) 양쪽 다 이걸 쓴다 - 두 경우 모두
    실제 정보가 본문이 아니라 헤더에 실려 오기 때문이다.
    """
    return {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS}


async def _call_tool(body: dict, request: Request, client: httpx.AsyncClient) -> Response:
    req_id = body.get("id")
    params = body.get("params") or {}
    name = params.get("name")
    arguments = params.get("arguments") or {}

    tool = _TOOL_BY_NAME.get(name)
    if tool is None:
        return JSONResponse(content=_jsonrpc_error(req_id, -32602, f"Unknown tool name: {name}"))

    query = {k: v for k, v in arguments.items() if v is not None}
    forward_headers = {}
    # x402 v2(우리 서버가 실제로 쓰는 버전)는 재시도 결제 헤더 이름이
    # "PAYMENT-SIGNATURE"다 - "X-PAYMENT"는 구버전(v1) 전용이다(설치된
    # x402==2.21.0의 x402/http/x402_http_client_base.py에서 직접 확인).
    # 어느 쪽으로 오든 그대로 실어 보내도록 둘 다 확인한다.
    payment_signature = request.headers.get("payment-signature")
    if payment_signature:
        forward_headers["PAYMENT-SIGNATURE"] = payment_signature
    legacy_x_payment = request.headers.get("x-payment")
    if legacy_x_payment:
        forward_headers["X-PAYMENT"] = legacy_x_payment

    try:
        upstream = await client.get(tool["path"], params=query, headers=forward_headers)
    except Exception as e:
        logger.exception("MCP tools/call internal self-call failed: %s", name)
        return JSONResponse(content=_jsonrpc_error(req_id, -32000, f"Internal call failed: {e}"))

    if upstream.status_code == 402:
        # x402 결제 필요 - 실제 결제 조건은 본문이 아니라 payment-required
        # 헤더에 실려 있다(위 _HOP_BY_HOP_RESPONSE_HEADERS 주석 참고) - 본문과
        # 헤더를 함께 그대로 릴레이한다. MCP에는 402에 대응하는 JSON-RPC
        # 에러 코드가 없으므로, 이 요청 자체의 HTTP 응답을 그대로 402로
        # 릴레이한다(모듈 docstring 참고).
        return Response(content=upstream.content, status_code=402, headers=_relay_headers(upstream))
    if upstream.status_code >= 400:
        return JSONResponse(
            content=_jsonrpc_error(
                req_id, -32000, f"Upstream error ({upstream.status_code}): {upstream.text[:500]}"
            )
        )

    data = upstream.json()
    result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}
    # 결제 성공 시에도 정산 영수증(payment-response류 헤더 - 402 때와 마찬가지로
    # 정확한 이름을 하드코딩하지 않았다)이 실려 있으므로, 클라이언트가
    # get_payment_settle_response()로 읽을 수 있도록 그대로 같이 릴레이한다.
    return JSONResponse(content=_jsonrpc_result(req_id, result), headers=_relay_headers(upstream))


# ===== MCP Events (added 2026-09-30, EXPERIMENTAL) =====
# See app/events.py's module docstring - loosely modeled on the still-draft
# MCP Events extension spec
# (github.com/modelcontextprotocol/experimental-ext-triggers-events), only
# events/list, events/subscribe, events/unsubscribe implemented so far.
# Reuses the same self-ASGI-call pattern as tools/call (below), so
# events/subscribe's actual payment gating rides on the REST route's own gate
# (GET /v1/prediction/hip4-alerts/subscribe - originally POST, changed to
# GET/query params on 2026-09-30; a CDP Facilitator rejection that briefly
# looked method/URL-related turned out to be a resource.description length
# limit, fixed in app/payment.py by shortening the description - no separate
# payment logic is duplicated in this file).
#
# capabilities 선언 키("io.modelcontextprotocol/events")는 아직 확정된 스펙이
# 아니라 PR #7에서 논의 중인 이름을 그대로 가져온 것 - 공식 SEP 번호가 나오면
# 바뀔 수 있다.
_EVENTS_CAPABILITY_KEY = "io.modelcontextprotocol/events"


async def _events_list(body: dict, client: httpx.AsyncClient) -> Response:
    req_id = body.get("id")
    try:
        upstream = await client.get("/v1/prediction/hip4-alerts/event-types")
    except Exception as e:
        logger.exception("MCP events/list internal self-call failed")
        return JSONResponse(content=_jsonrpc_error(req_id, -32000, f"Internal call failed: {e}"))
    if upstream.status_code >= 400:
        return JSONResponse(
            content=_jsonrpc_error(req_id, -32000, f"Upstream error ({upstream.status_code}): {upstream.text[:500]}")
        )
    return JSONResponse(content=_jsonrpc_result(req_id, upstream.json()))


async def _events_subscribe(body: dict, request: Request, client: httpx.AsyncClient) -> Response:
    req_id = body.get("id")
    params = body.get("params") or {}
    forward_headers = {}
    payment_signature = request.headers.get("payment-signature")
    if payment_signature:
        forward_headers["PAYMENT-SIGNATURE"] = payment_signature
    legacy_x_payment = request.headers.get("x-payment")
    if legacy_x_payment:
        forward_headers["X-PAYMENT"] = legacy_x_payment

    try:
        # 2026-09-30: the REST side moved from POST/JSON body to GET/query
        # params. httpx's params= auto-serializes list values (event_types)
        # as repeated query params.
        upstream = await client.get("/v1/prediction/hip4-alerts/subscribe", params=params, headers=forward_headers)
    except Exception as e:
        logger.exception("MCP events/subscribe internal self-call failed")
        return JSONResponse(content=_jsonrpc_error(req_id, -32000, f"Internal call failed: {e}"))

    if upstream.status_code == 402:
        # tools/call과 동일 - 실제 결제 조건은 payment-required 헤더에 있다.
        return Response(content=upstream.content, status_code=402, headers=_relay_headers(upstream))
    if upstream.status_code == 400:
        return JSONResponse(
            content=_jsonrpc_error(req_id, -32602, f"Invalid params: {upstream.text[:500]}")
        )
    if upstream.status_code >= 400:
        return JSONResponse(
            content=_jsonrpc_error(req_id, -32000, f"Upstream error ({upstream.status_code}): {upstream.text[:500]}")
        )
    return JSONResponse(content=_jsonrpc_result(req_id, upstream.json()), headers=_relay_headers(upstream))


async def _events_unsubscribe(body: dict, client: httpx.AsyncClient) -> Response:
    req_id = body.get("id")
    params = body.get("params") or {}
    try:
        upstream = await client.post("/v1/prediction/hip4-alerts/unsubscribe", json=params)
    except Exception as e:
        logger.exception("MCP events/unsubscribe internal self-call failed")
        return JSONResponse(content=_jsonrpc_error(req_id, -32000, f"Internal call failed: {e}"))
    if upstream.status_code >= 400:
        return JSONResponse(
            content=_jsonrpc_error(req_id, -32000, f"Upstream error ({upstream.status_code}): {upstream.text[:500]}")
        )
    return JSONResponse(content=_jsonrpc_result(req_id, upstream.json()))


async def _dispatch(body, request: Request, client: httpx.AsyncClient) -> Response:
    if isinstance(body, list):
        return JSONResponse(
            status_code=400,
            content=_jsonrpc_error(
                None, -32600, "Batch JSON-RPC requests are not supported (removed in MCP 2025-06-18+) - send requests individually."
            ),
        )
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or "method" not in body:
        return JSONResponse(
            status_code=400,
            content=_jsonrpc_error(body.get("id") if isinstance(body, dict) else None, -32600, "Invalid Request"),
        )

    method = body["method"]
    req_id = body.get("id")
    is_notification = "id" not in body

    if method == "initialize":
        client_params = body.get("params") or {}
        protocol_version = client_params.get("protocolVersion") or _PROTOCOL_VERSION_FALLBACK
        result = {
            "protocolVersion": protocol_version,
            "capabilities": {
                "tools": {},
                # EXPERIMENTAL - app/events.py 모듈 docstring 참고. 아직 초안인
                # MCP Events 확장을 느슨하게 본떠 만든 자체 구현이라, 키
                # 이름/형태가 공식 스펙이 확정되면 바뀔 수 있다.
                "extensions": {
                    _EVENTS_CAPABILITY_KEY: {
                        "status": "experimental",
                        "methods": ["events/list", "events/subscribe", "events/unsubscribe"],
                    }
                },
            },
            "serverInfo": {"name": "alphapipeline-mcp", "version": "1.0.0"},
            "instructions": _SERVER_INSTRUCTIONS,
        }
        return JSONResponse(content=_jsonrpc_result(req_id, result))

    if is_notification or method == "notifications/initialized":
        # JSON-RPC 알림(id 없음)에는 응답 본문을 보내지 않는다.
        return Response(status_code=202)

    if method == "ping":
        return JSONResponse(content=_jsonrpc_result(req_id, {}))

    if method == "tools/list":
        return JSONResponse(content=_jsonrpc_result(req_id, {"tools": _build_tool_list()}))

    if method == "tools/call":
        return await _call_tool(body, request, client)

    if method == "events/list":
        return await _events_list(body, client)
    if method == "events/subscribe":
        return await _events_subscribe(body, request, client)
    if method == "events/unsubscribe":
        return await _events_unsubscribe(body, client)

    return JSONResponse(content=_jsonrpc_error(req_id, -32601, f"Method not found: {method}"))


def register_mcp_routes(app: FastAPI) -> None:
    """main.py에서 앱 생성 직후 한 번만 호출한다.

    /mcp 는 의도적으로 app/payment.py의 결제 라우트 dict에 등록하지 않는다 -
    initialize/tools/list는 항상 무료로 열려 있어야 하고, tools/call의 실제
    결제 게이팅은 내부 self-call이 이미 결제가 걸려 있는 기존 REST 경로를
    타면서 자동으로 적용된다 (모듈 docstring 참고).
    """
    internal_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp-internal")

    @app.post("/mcp", include_in_schema=False)
    async def mcp_endpoint(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content=_jsonrpc_error(None, -32700, "Parse error"))
        return await _dispatch(body, request, internal_client)

    @app.get("/mcp", include_in_schema=False)
    async def mcp_streaming_not_supported():
        return JSONResponse(
            status_code=405,
            content={
                "error": "method_not_allowed",
                "message": (
                    "This MCP server is stateless Streamable HTTP - POST only. There is no "
                    "SSE streaming (GET) because the server never sends unsolicited "
                    "notifications."
                ),
            },
        )

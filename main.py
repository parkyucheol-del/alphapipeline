"""
AlphaPipeline - 초미세 결제 기반 온체인 데이터 파이프라인 API
사업계획서 Step 1~3 MVP 엔트리포인트.

로컬 실행: uvicorn main:app --reload --port 8000
"""
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from threading import Lock
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.config import settings
from app.scheduler import start_scheduler
from app.logic import (
    get_arb_spread_matrix,
    get_btc_cycle_compare,
    get_btc_risk_range,
    get_contract_health_audit,
    get_dex_liquidity_slippage,
    get_dump_risk,
    get_exit_capacity_audit,
    get_order_split_guide,
    get_bid_ask_spread_pct,
    get_orderbook_imbalance_ratio,
    get_liquidity_depth_after_haircut,
    get_polymarket_fee_estimate,
    get_polymarket_mispricing,
    get_polymarket_search,
    get_token_search,
    get_funding_apr_matrix,
    get_funding_rate,
    get_funding_rate_value,
    get_hip4_mispricing,
    get_hip4_price,
    get_hip4_price_ladder,
    get_hip4_snapshot,
    get_kimchi_alert,
    get_macro_calendar_dday,
    get_neg_risk_arbitrage,
    get_oracle_gap,
    get_market_spot_ohlcv,
    get_oracle_gap_bp,
    get_token_authenticity,
    get_token_diagnostic,
    get_token_prescreen,
    get_token_risk,
    get_whale_position_audit,
    refresh_unlock_cache,
)
from app.llms_txt import build_llms_txt
from app.markdown_tool import url_to_markdown
from app.payment import ACTIVE_NETWORK, USE_CDP_FACILITATOR, build_resource_server, build_routes
from app.events import cancel_subscription, create_subscription, list_event_types
from app.schemas import (
    ArbSpreadResponse,
    BtcRangeResponse,
    ContractHealthAuditResponse,
    CycleCompareResponse,
    DexSlippageResponse,
    DumpRiskResponse,
    ErrorResponse,
    FundingAprMatrixResponse,
    FundingRateResponse,
    FundingRateValueResponse,
    Hip4AlertsSubscribeResponse,
    Hip4AlertsUnsubscribeRequest,
    Hip4AlertsUnsubscribeResponse,
    Hip4PriceResponse,
    PredictionHip4MispricingResponse,
    KimchiAlertResponse,
    MacroDdayResponse,
    MarkdownResponse,
    MarketSpotOhlcvResponse,
    OracleGapBpResponse,
    OracleGapResponse,
    PredictionExitCapacityAuditResponse,
    PredictionOrderSplitGuideResponse,
    PredictionBidAskSpreadPctResponse,
    PredictionOrderbookImbalanceRatioResponse,
    PredictionLiquidityDepthAfterHaircutResponse,
    PredictionPolymarketFeeEstimateResponse,
    PredictionPolymarketMispricingResponse,
    PredictionPolymarketSearchResponse,
    DexTokenSearchResponse,
    PredictionHip4PriceLadderResponse,
    PredictionHip4SnapshotResponse,
    PredictionNegRiskArbitrageResponse,
    TokenAuthenticityResponse,
    TokenDiagnosticResponse,
    TokenPrescreenResponse,
    TokenRiskResponse,
    WhalePositionAuditResponse,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("alphapipeline")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.is_wallet_configured():
        logger.warning(
            "RECEIVER_WALLET_ADDRESS가 설정되지 않았습니다. "
            ".env에 실제 지갑 주소를 넣기 전까지는 결제 수신이 불완전합니다."
        )
    if settings.PAYMENT_BYPASS_FOR_TESTING:
        logger.warning("PAYMENT_BYPASS_FOR_TESTING=true : x402 결제 미들웨어가 장착되지 않았습니다 (테스트 모드, 전 엔드포인트 무료).")

    start_scheduler()
    # DropsTab 키가 있든 없든(온체인 Sablier 폴백) 이제 dump-risk는 항상 실제
    # 데이터 경로를 갖고 있으므로, DUMP_RISK_ENABLED와 무관하게 캐시를 미리 채운다.
    # DUMP_RISK_ENABLED는 이제 "데이터가 있는지"가 아니라 "이 라우트에 x402 과금을
    # 적용할지"만 제어한다 (app/payment.py의 build_routes 참고).
    try:
        await refresh_unlock_cache()
    except Exception:
        logger.exception("초기 unlock 캐시 생성 실패 (스케줄러가 다음 주기에 재시도합니다)")
    yield


app = FastAPI(
    title="AlphaPipeline API",
    description="Pay-per-call ($0.005-$0.03 USDC) market/on-chain data API for AI agents and trading bots",
    version="0.3.0",
    lifespan=lifespan,
    # /openapi.json, /docs에 표시되는 태그 그룹 설명. x402 Bazaar 스펙과는 무관하지만,
    # OpenAPI 스펙을 그대로 읽는 에이전트 디렉토리(예: Agentic.Market 후보군)를 위해
    # 사람이 읽어도, 기계가 읽어도 되는 문서를 갖춰두는 차원.
    openapi_tags=[
        {"name": "market", "description": "Real-time price and on-chain event market data"},
        {"name": "tools", "description": "Utility tools for AI agents"},
    ],
)

# ===== x402 라우트 가격표 (결제 게이트 ON/OFF와 무관하게 항상 조립) =====
# 2026-10-26: 아래 root()의 공개 가격표(price_per_call_usdc)가 이 dict에서 직접
# 파생되도록 바꿨다 - build_routes()는 순수 데이터 조립이라 (네트워크 호출 없음)
# PAYMENT_BYPASS_FOR_TESTING과 무관하게 항상 안전하게 호출 가능해서, 미들웨어
# 장착 여부와 분리했다. 자세한 이유는 root() 안 _price_per_call_usdc() 참고.
_x402_routes = build_routes(
    dump_risk_enabled=settings.DUMP_RISK_ENABLED,
    kimchi_alert_enabled=settings.KIMCHI_ALERT_ENABLED,
    hip4_events_enabled=settings.HIP4_EVENTS_ENABLED,
)

# ===== x402 공식 결제 미들웨어 장착 =====
# PAYMENT_BYPASS_FOR_TESTING=true인 동안은 미들웨어를 아예 장착하지 않는다 -
# 로컬에서 지갑/CDP 키 없이도 전체 흐름을 빠르게 테스트하기 위함.
# (실서비스에서는 render.yaml처럼 반드시 false로 배포해야 함)
if not settings.PAYMENT_BYPASS_FOR_TESTING:
    from x402.http.middleware.fastapi import PaymentMiddlewareASGI

    _x402_server = build_resource_server()
    app.add_middleware(PaymentMiddlewareASGI, routes=_x402_routes, server=_x402_server)


# 2026-10-26: "/" 응답의 가격표(price_per_call_usdc)는 과거엔 이 바로 아래 딕셔너리를
# 손으로 직접 유지했는데, 그러면 실제 결제 금액을 결정하는 app/payment.py의
# build_routes() 결과와 완전히 별개의 사본이라, 가격을 바꾸면서 한쪽만 고치면
# 공개 가격표와 실제 402 청구 금액이 조용히 어긋나는 위험이 있었다(2026-10-25
# x402 결제 가드 작업에서 지적된 "서버 쪽 /pricing.json이 실제 402 응답과 항상
# 정확히 일치해야 한다"는 문제의 축소판 — 이 서버 자체에 이미 그 위험이 있었음).
# 지금은 _x402_routes(=build_routes())를 유일한 소스로 두고 여기선 값만 뽑아온다 -
# 구조적으로 어긋날 수 없다. 순서는 2026-09-19 제미나이 PMF 진단에 따라 정한
# 기존 표시 순서(보안 3종 먼저)를 그대로 유지.
_PRICE_DISPLAY_ORDER = [
    "/v1/security/token-risk",
    "/v1/security/contract-health-audit",
    "/v1/security/token-prescreen",
    "/v1/security/token-authenticity",
    "/v1/security/token-diagnostic",
    "/v1/dex/liquidity-slippage",
    "/v1/dex/token-search",
    "/v1/derivatives/whale-position-audit",
    "/v1/derivatives/funding-rate",
    "/v1/derivatives/funding-rate-value",
    "/v1/derivatives/funding-apr-matrix",
    "/v1/arb/spread-matrix",
    "/v1/prediction/neg-risk-arbitrage",
    "/v1/prediction/exit-capacity-audit",
    "/v1/prediction/order-split-guide",
    "/v1/prediction/bid-ask-spread-pct",
    "/v1/prediction/orderbook-imbalance-ratio",
    "/v1/prediction/liquidity-depth-after-haircut",
    "/v1/prediction/polymarket-fee-estimate",
    "/v1/prediction/polymarket-mispricing",
    "/v1/prediction/polymarket-search",
    "/v1/prediction/hip4-snapshot",
    "/v1/prediction/hip4-price-ladder",
    "/v1/prediction/hip4-price",
    "/v1/prediction/hip4-mispricing",
    "/v1/market/cycle-compare",
    "/v1/market/oracle-gap",
    "/v1/market/oracle-gap-bp",
    "/v1/market/spot-ohlcv",
    "/v1/calendar/macro-dday",
    "/v1/tools/ai-markdown",
    "/v1/market/kimchi-alert",
    "/v1/unlocks/dump-risk",
]


def _price_per_call_usdc() -> dict[str, float]:
    """_x402_routes(app/payment.py build_routes())에서 직접 뽑은 "경로 -> 실제
    청구 금액(USDC)" dict. _x402_routes에 없는 경로(=dump_risk_enabled/
    kimchi_alert_enabled가 False라 결제 게이트 자체에서 빠진 무료 엔드포인트)는
    0.0으로 표시한다 - PRICE_*_USDC 설정값이 아니라 build_routes()가 실제로
    과금 라우트에 등록했는지 여부로만 판단하므로, 플래그가 꺼져 있는데 가격만
    남아있는 상태가 생길 수 없다.
    """
    live_prices: dict[str, float] = {}
    for route_key, route_config in _x402_routes.items():
        _, _, path = route_key.partition(" ")
        accepts = getattr(route_config, "accepts", None) or []
        if not accepts:
            continue
        live_prices[path] = float(str(accepts[0].price).lstrip("$"))
    return {path: live_prices.get(path, 0.0) for path in _PRICE_DISPLAY_ORDER}


# ===== 법적 성격 명시 헤더 (2026-09 추가) =====
# 모든 응답(402/200/에러 불문)에 "정보/리서치 목적, 거래 체결/베팅 서비스 아님"을
# 기계가 읽을 수 있는 형태로도 박아둔다. app.add_middleware()가 이미 위에서 x402
# 미들웨어를 등록한 "뒤"에 이 데코레이터로 추가하는 이유: Starlette은 나중에 등록된
# 미들웨어일수록 스택의 바깥쪽(요청을 가장 먼저 받고 응답을 가장 나중에 손보는 쪽)에
# 놓이므로, 이렇게 해야 x402가 반환하는 402 응답에도 이 헤더가 확실히 붙는다.
@app.middleware("http")
async def add_disclaimer_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Data-Disclaimer"] = (
        "Informational and research data only. No trade execution, brokerage, or gambling services provided."
    )
    return response


# 2026-09-19: 이 서비스는 원래 "기계 우선(machine-first)" API라 루트(/)가 JSON
# 상태체크만 반환하도록 설계했는데, 사람이 awesome-list 등 큐레이션 사이트에서
# 직접 이 링크를 클릭해 들어오는 경우가 실제로 생기면서 다른(사람용 홈페이지가
# 있는) 서비스들 옆에서 밋밋해 보인다는 피드백으로 추가함. 에이전트/curl 등
# 기존 소비자는 절대 깨지지 않도록: Accept 헤더가 명확히 "text/html"로 시작하는
# 요청(=브라우저의 주소창 직접 접속)에만 사람용 랜딩페이지를 보여주고, 그 외
# (Accept 헤더 없음, */*, application/json 등 — 즉 지금까지의 모든 실사용
# 소비자)는 기존과 동일한 JSON을 그대로 반환한다. 응답 스키마/필드는 전혀
# 안 바뀜 - 순수 추가 기능.
def _render_root_landing_html(payload: dict) -> str:
    prices = payload["price_per_call_usdc"]

    def _price_label(v: float) -> str:
        return "Free" if not v else f"${v:.3f}".rstrip("0").rstrip(".")

    rows = "\n".join(
        f'<tr><td><code>{path}</code></td><td>{_price_label(price)}</td></tr>'
        for path, price in prices.items()
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AlphaPipeline &mdash; pay-per-call data API for AI trading agents</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 2.5rem 1.25rem 4rem;
    background: #0b0d10; color: #e6e8eb;
    font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  }}
  main {{ max-width: 720px; margin: 0 auto; }}
  h1 {{ font-size: 1.6rem; margin: 0 0 .5rem; }}
  .tag {{ color: #9aa4b2; font-size: 1.02rem; margin: 0 0 1.75rem; }}
  .badges a {{ color: #7dd3fc; text-decoration: none; margin-right: 1rem; font-size: .92rem; }}
  .badges a:hover {{ text-decoration: underline; }}
  .card {{
    background: #14171c; border: 1px solid #24282f; border-radius: 12px;
    padding: 1.25rem 1.4rem; margin: 1.25rem 0;
  }}
  .card h2 {{ font-size: .95rem; text-transform: uppercase; letter-spacing: .04em;
    color: #9aa4b2; margin: 0 0 .9rem; }}
  pre {{
    background: #0b0d10; border: 1px solid #24282f; border-radius: 8px;
    padding: .9rem 1rem; overflow-x: auto; font-size: .88rem; color: #d1fae5;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: .9rem; }}
  td {{ padding: .35rem 0; border-bottom: 1px solid #1c1f25; }}
  td:last-child {{ text-align: right; color: #9aa4b2; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
  .links a {{
    display: inline-block; margin: 0 .6rem .5rem 0; padding: .5rem .9rem;
    border: 1px solid #24282f; border-radius: 8px; color: #e6e8eb; text-decoration: none; font-size: .9rem;
  }}
  .links a:hover {{ border-color: #7dd3fc; }}
  footer {{ color: #6b7280; font-size: .8rem; margin-top: 2rem; }}
</style>
</head>
<body>
<main>
  <h1>AlphaPipeline</h1>
  <p class="tag">A pre-flight safety gate for on-chain trading agents &mdash; rug-pull/honeypot checks before you buy, plus market/derivatives data &mdash; pay-per-call USDC on Base, no signup, no API key, no OAuth.</p>
  <div class="badges">
    <a href="https://github.com/parkyucheol-del/alphapipeline">GitHub</a>
    <a href="/docs">API docs</a>
    <a href="/llms.txt">llms.txt</a>
  </div>

  <div class="card">
    <h2>Try it now &mdash; no wallet needed</h2>
    <pre>npx check-my-slippage</pre>
    <p style="color:#9aa4b2; font-size:.9rem; margin:.5rem 0 0;">Runs a real, live query against this service&rsquo;s free preview endpoint so you can see actual data before paying for anything.</p>
  </div>

  <div class="card">
    <h2>Endpoints &amp; pricing</h2>
    <table>{rows}</table>
  </div>

  <div class="card">
    <h2>Connect as an MCP server</h2>
    <pre>{{"mcpServers": {{"alphapipeline": {{"url": "https://alphapipeline-eu.onrender.com/mcp"}}}}}}</pre>
  </div>

  <div class="links">
    <a href="/docs">Swagger / OpenAPI</a>
    <a href="/openapi.json">openapi.json</a>
    <a href="https://github.com/parkyucheol-del/alphapipeline#readme">Full README</a>
  </div>

  <footer>This is a read-only data API &mdash; informational and research purposes only, no trade execution, brokerage, or gambling services. Machine clients: this same URL returns JSON when called without an HTML Accept header.</footer>
</main>
</body>
</html>"""


@app.get("/")
async def root(request: Request):
    payload = {
        "service": "AlphaPipeline",
        "status": "ok",
        # 2026-09부터 전 엔드포인트 단일가가 아니라 데이터 가치 기반 차등 요금제로
        # 전환함 (app/payment.py의 build_routes 참고) - 그래서 단일 숫자 대신
        # 엔드포인트별 가격표를 내려준다.
        "price_per_call_usdc": _price_per_call_usdc(),
        "payment": {
            "protocol": "x402",
            "network": ACTIVE_NETWORK,
            "facilitator": "cdp" if USE_CDP_FACILITATOR else "x402.org-testnet-fallback",
            "bypassed_for_testing": settings.PAYMENT_BYPASS_FOR_TESTING,
        },
        "endpoints": list(_price_per_call_usdc().keys()),
        "coming_soon_endpoints": [],
        "docs": "/docs",
        "openapi_spec": "/openapi.json",
        "agent_spec": "/llms.txt",
    }
    accept = request.headers.get("accept", "")
    if accept.strip().lower().startswith("text/html"):
        return HTMLResponse(content=_render_root_landing_html(payload))
    return JSONResponse(content=payload)


@app.get("/healthz")
async def healthz():
    return {"status": "healthy"}


@app.get(
    "/llms.txt",
    include_in_schema=False,  # x402 결제 대상 데이터 엔드포인트가 아니라 크롤러용 정적 문서라 OpenAPI 스펙에서는 뺌
)
async def llms_txt_endpoint():
    # 결제 게이트(app/payment.py의 build_routes)에 절대 등록하지 않는다 - 에이전트가
    # 돈을 내지 않고도 "이 서비스가 뭘 하는지"를 먼저 읽을 수 있어야 발견이 되기 때문.
    return PlainTextResponse(content=build_llms_txt(), media_type="text/plain; charset=utf-8")


@app.get(
    "/.well-known/glama.json",
    include_in_schema=False,  # Glama 도메인 소유권 검증용 정적 파일 - 결제 대상 아님
)
async def glama_domain_claim():
    # Glama가 alphapipeline-eu.onrender.com 도메인 소유권을 확인하기 위한 HTTP-file
    # 검증 라우트. 결제 게이트에 절대 등록하지 않는다 (llms_txt_endpoint와 동일 이유).
    # 이 값이 바뀌면(재검증 등) Glama Admin > Claim ownership 화면에서 새 JSON을 받아
    # 이 dict만 교체하면 된다.
    return JSONResponse(
        content={
            "$schema": "https://glama.ai/mcp/schemas/connector.json",
            "claim": "glama_claim_OLBVDF7dRebQ7V_nlcjJYzRAjeS02n7I",
        }
    )


@app.get(
    "/v1/unlocks/dump-risk",
    tags=["market"],
    summary="Detect tokens at risk of sell pressure from unlocks/vesting",
    description=(
        "Use this endpoint when you need to assess whether a token carries dumping risk from "
        "token unlocks or ongoing vesting schedules - before entering a position, when screening "
        "a token list for a trading strategy, or when a user asks 'is this token safe from unlocks'. "
        "Returns tokens whose currently-locked or unlock-eligible supply exceeds a materiality "
        "threshold (default 3% of circulating supply), each with a computed risk_level "
        "(LOW/MEDIUM/HIGH). Data source varies automatically: when a precise unlock calendar is "
        "configured it includes days_until_unlock; otherwise (the current default, sourced from "
        "on-chain Sablier vesting contracts) it reports only the currently-locked amount, with "
        "days_until_unlock=null and timing_precision='pending_schema_verification' - treat a null "
        "value as 'timing unknown', never as 'no risk'. On the on-chain path it also reports "
        "vesting_deposit_amount/vesting_withdrawn_amount (Sablier's own depositAmount/"
        "withdrawnAmount, aggregated across streams) and vesting_progress_pct (withdrawn/deposit "
        "* 100), showing how far along the vesting schedule already is. No input parameters. "
        "Do not treat the "
        "absence of a token in this list as proof it has no lockup - coverage is limited to "
        "supported vesting mechanisms; always check the coverage_notice field in the response."
    ),
    responses={
        200: {"model": DumpRiskResponse, "description": "Unlock/vesting dump-risk data"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (DropsTab/Sablier/CoinGecko) error"},
    },
)
async def dump_risk_endpoint():
    try:
        data = await get_dump_risk()
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("dump-risk 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/market/kimchi-alert",
    tags=["market"],
    summary="Detect Korea-vs-global crypto price arbitrage (kimchi premium)",
    description=(
        "Use this endpoint when you need to know whether a cryptocurrency is trading at a "
        "premium or discount on Korean exchanges (Upbit) versus a global reference price, "
        "commonly known as the 'kimchi premium'. The global side is Coinbase spot (CoinGecko "
        "fallback), NOT a live Binance orderbook - the legacy field name binance_price_usdt is "
        "kept for backward compatibility only (see cex_reference_price_usdt / cex_price_source "
        "for the honestly-labeled fields). Call this when asked about cross-exchange arbitrage "
        "opportunities in Korean crypto markets, to detect a reverse premium (localized crash "
        "risk, triggered at -1.5% or below), or to detect a sudden premium surge within the last "
        "hour (3 percentage points or more). Returns the current premium percentage, its 1-hour "
        "change, and boolean alert flags. Input: optional `symbol` query parameter (e.g. BTC, "
        "ETH, SOL - default BTC). This is a live snapshot only - do not call it for historical "
        "or backtesting data, or for non-Korean-exchange comparisons. Free by default "
        "(KIMCHI_ALERT_ENABLED=false) as an onboarding tool - see the root `/` response's "
        "price_per_call_usdc for the live price, which is always authoritative regardless of "
        "what this static doc says."
    ),
    responses={
        200: {"model": KimchiAlertResponse, "description": "Kimchi premium calculation result"},
        402: {"description": "x402 payment required (only if KIMCHI_ALERT_ENABLED=true)"},
        502: {"model": ErrorResponse, "description": "Upstream (Upbit/Coinbase) error"},
    },
)
async def kimchi_alert_endpoint(symbol: str = Query("BTC", description="e.g. BTC, ETH, SOL")):
    # KIMCHI_ALERT_ENABLED=false(기본값)이면 app/payment.py의 build_routes()가 이 경로를
    # 결제 게이트 dict에 아예 등록하지 않으므로, x402 PaymentMiddlewareASGI를 그냥
    # 통과해서 무료로 여기까지 온다 - dump-risk와 동일한 패턴. true로 켜면 미들웨어가
    # 라우트 진입 전에 결제를 검증하고, 여기까지 왔다는 건 결제가 확인됐다는 뜻이 된다.
    try:
        data = await get_kimchi_alert(symbol.upper())
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("kimchi-alert 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/tools/ai-markdown",
    tags=["tools"],
    summary="Convert any webpage into clean, agent-ready Markdown",
    description=(
        "Use this endpoint when you need to read the actual content of a webpage but want to "
        "avoid wasting tokens on HTML tags, ads, navigation menus, and scripts - or when raw "
        "HTML parsing is causing hallucinations in downstream reasoning. Call this before "
        "summarizing, extracting facts from, or answering questions about any arbitrary URL. "
        "Input: required `url` query parameter (the full http/https URL to convert). Returns the "
        "page title, character count, and clean Markdown body text. Do not call this for URLs "
        "requiring authentication/login, or for non-HTML resources such as PDFs or binary files - "
        "those are not supported."
    ),
    responses={
        200: {"model": MarkdownResponse, "description": "Cleaned Markdown"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Target URL access/parsing error"},
    },
)
async def ai_markdown_endpoint(url: str = Query(..., description="Webpage URL to convert")):
    try:
        data = await url_to_markdown(url)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("ai-markdown 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/security/token-risk",
    tags=["security"],
    summary="Check a token contract for honeypot/scam risk before buying",
    description=(
        "Use this endpoint when you need to know whether a token contract is safe to buy - "
        "call it right before entering a position on an unfamiliar or newly-listed token. "
        "Returns is_honeypot, buy/sell tax percentages, mintability, open-source status, "
        "ownership renouncement, holder count, individual GoPlus risk signals "
        "(cannot_buy, cannot_sell_all, hidden_owner, transfer_pausable, selfdestruct, "
        "is_blacklisted, slippage_modifiable, owner_percent - these feed risk_flags), "
        "is_proxy/trading_cooldown (informational only, not flagged), and a summarized "
        "risk_level (LOW/MEDIUM/HIGH/UNKNOWN) with risk_flags. All GoPlus-only fields "
        "are null on the Honeypot.is fallback path. Data source is GoPlus Security "
        "(primary), falling back to Honeypot.is if GoPlus is unavailable - check the "
        "data_source and notice fields to see which was used. Input: required "
        "`chain_id` (EVM chain id, e.g. 8453 for Base) and `contract_address` query "
        "parameters. Do not treat a null field as 'safe' - it means that field could not "
        "be determined; check risk_level and risk_flags instead."
    ),
    responses={
        200: {"model": TokenRiskResponse, "description": "Token security / honeypot risk data"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GoPlus/Honeypot.is) error"},
    },
)
async def token_risk_endpoint(
    chain_id: int = Query(..., description="EVM chain id, e.g. 8453 for Base"),
    contract_address: str = Query(..., description="Token contract address (0x...)"),
):
    try:
        data = await get_token_risk(chain_id, contract_address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("token-risk 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/security/contract-health-audit",
    tags=["market"],
    summary="Audit LP lock/burn status for a token contract (GoPlus)",
    description=(
        "Use this endpoint to check whether a token's liquidity pool tokens are locked, "
        "burned, or freely held by a single wallet before trusting its liquidity - a key "
        "rug-pull signal that security.token_risk does not cover. Reuses the same GoPlus "
        "Security data as token-risk (no extra upstream call): lp_locked_pct (recognized "
        "third-party lockers), lp_burned_pct (sent to a known burn address), "
        "top_unlocked_holder_pct (largest single non-locked LP holder), and "
        "top5_unlocked_holder_pct (top 5 non-locked holders summed), rolled up into a "
        "liquidity_health category (LOCKED / PARTIALLY_LOCKED / UNLOCKED / NO_LP_DATA). "
        "Deliberately does not include any qualitative 'suspicious transaction' judgment - "
        "only GoPlus's own numbers. Input: `chain_id` (e.g. 8453 for Base) and "
        "`contract_address` (required). Has no fallback if GoPlus fails, since Honeypot.is "
        "does not expose LP lock data."
    ),
    responses={
        200: {"model": ContractHealthAuditResponse, "description": "LP lock/burn audit result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GoPlus) error"},
    },
)
async def contract_health_audit_endpoint(
    chain_id: int = Query(..., description="EVM chain id, e.g. 8453 for Base"),
    contract_address: str = Query(..., description="Token contract address (0x...)"),
):
    try:
        data = await get_contract_health_audit(chain_id, contract_address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("contract-health-audit 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/security/token-prescreen",
    tags=["market"],
    summary="Cheap liquidity + LP-lock pre-filter before a full security check (GoPlus + GeckoTerminal)",
    description=(
        "Use this endpoint to cheaply drop obviously-bad candidates out of a batch before "
        "spending the pricier security.token_risk / security.token_diagnostic calls on the "
        "survivors - this is the exact workflow the dogfooding trading bot's own new-pool "
        "discovery loop needed (2026-09-14 feedback): most new-pool candidates fail a basic "
        "liquidity/LP-lock check anyway. Combines GoPlus's LP lock/burn status (same "
        "underlying call as contract-health-audit, no extra upstream cost) with "
        "GeckoTerminal's top-pool USD liquidity (same source as dex-liquidity-slippage) "
        "into one minimal response: `liquidity_usd` and `liquidity_health` (same categories "
        "as contract-health-audit: LOCKED / PARTIALLY_LOCKED / UNLOCKED / NO_LP_DATA / "
        "UNKNOWN). Does NOT check honeypot/tax/mint risk and does NOT give the full "
        "LP-holder breakdown (top_unlocked_holder_pct, lp_holder_count, etc.) - use "
        "security.token_risk / security.contract_health_audit for that. `liquidity_usd` is "
        "null when `chain_id` isn't one this endpoint maps to a GeckoTerminal network for "
        "(currently Base, Ethereum, BSC, Polygon, Arbitrum, Optimism, Avalanche) - LP lock "
        "data is unaffected, since GoPlus takes chain_id directly. Input: `chain_id` (e.g. "
        "8453 for Base) and `contract_address` (required)."
    ),
    responses={
        200: {"model": TokenPrescreenResponse, "description": "Cheap liquidity + LP-lock pre-screen result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GoPlus/GeckoTerminal) error"},
    },
)
async def token_prescreen_endpoint(
    chain_id: int = Query(..., description="EVM chain id, e.g. 8453 for Base"),
    contract_address: str = Query(..., description="Token contract address (0x...)"),
):
    try:
        data = await get_token_prescreen(chain_id, contract_address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("token-prescreen 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/security/token-authenticity",
    tags=["market"],
    summary="Flags contracts impersonating a known mainstream asset (GoPlus fake_token/trust_list)",
    description=(
        "Checks whether this contract impersonates a known mainstream asset (e.g. a "
        "fake 'USDC'), using GoPlus's fake_token/trust_list/honeypot_with_same_creator "
        "fields - same underlying token_security call as security.token_risk / "
        "contract_health_audit / token_prescreen, no extra upstream cost. "
        "`flagged_as_counterfeit=false` is NOT proof of authenticity - it only means "
        "GoPlus found no such flag on this contract at query time. `true_token_address` "
        "is only set when flagged_as_counterfeit is true. No honeypot/tax/LP checks "
        "here - use security.token_risk / security.contract_health_audit for those. "
        "No Honeypot.is fallback exists for these fields, so a GoPlus lookup failure "
        "returns null fields with data_source=none. Input: `chain_id` (e.g. 8453 for "
        "Base) and `contract_address` (required)."
    ),
    responses={
        200: {"model": TokenAuthenticityResponse, "description": "Contract impersonation check result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GoPlus) error"},
    },
)
async def token_authenticity_endpoint(
    chain_id: int = Query(..., description="EVM chain id, e.g. 8453 for Base"),
    contract_address: str = Query(..., description="Token contract address (0x...)"),
):
    try:
        data = await get_token_authenticity(chain_id, contract_address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("token-authenticity 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/security/token-diagnostic",
    tags=["market"],
    summary="Bundle token_risk + contract_health_audit into one objective diagnostic report",
    description=(
        "Runs security.token_risk (honeypot/tax/mint/ownership) and "
        "security.contract_health_audit (LP lock/burn) in parallel against the same "
        "GoPlus data and returns both result sets combined, plus a deduped union of "
        "their risk_flags and a plain risk_flags_count. Deliberately does NOT compute "
        "a composite score or letter grade (A-F) - every field here is copied "
        "unchanged from the two underlying tools, no new weighting or judgment logic. "
        "Cheaper than calling both separately ($0.03 vs $0.04). Does not cover token "
        "unlock/vesting risk - use unlocks.dump_risk separately for that. Input: "
        "`chain_id` (e.g. 8453 for Base) and `contract_address` (required)."
    ),
    responses={
        200: {"model": TokenDiagnosticResponse, "description": "Combined diagnostic result (no composite score)"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GoPlus) error"},
    },
)
async def token_diagnostic_endpoint(
    chain_id: int = Query(..., description="EVM chain id, e.g. 8453 for Base"),
    contract_address: str = Query(..., description="Token contract address (0x...)"),
):
    try:
        data = await get_token_diagnostic(chain_id, contract_address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("token-diagnostic 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/derivatives/whale-position-audit",
    tags=["market"],
    summary="Audit a Hyperliquid wallet's open perp positions (leverage, liquidation risk, PnL)",
    description=(
        "Input a Hyperliquid wallet address you already know (from an explorer, a "
        "leaderboard screenshot, on-chain sleuthing, etc.) and get back its current "
        "perpetual futures exposure: every open position with side, size, leverage, "
        "max_leverage, unrealized PnL, return_on_equity_pct, liquidation price, and "
        "distance-to-liquidation percentage (max_leverage and return_on_equity_pct are "
        "Hyperliquid's own reported fields, not derived by this endpoint). "
        "This is deliberately an audit tool, not a 'smart money' discovery tool - "
        "Hyperliquid's public API has no leaderboard or large-trader disclosure "
        "endpoint, so this does not attempt to identify or rank wallets itself. "
        "risk_flags (HIGH_LEVERAGE, NEAR_LIQUIDATION) are computed from fixed numeric "
        "thresholds only, never a qualitative judgment. Input: `address` (required, "
        "Hyperliquid/EVM wallet address, 0x...)."
    ),
    responses={
        200: {"model": WhalePositionAuditResponse, "description": "Wallet position audit result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def whale_position_audit_endpoint(
    address: str = Query(..., description="Hyperliquid/EVM wallet address to audit (0x...)"),
):
    try:
        data = await get_whale_position_audit(address)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("whale-position-audit 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/derivatives/funding-rate",
    tags=["market"],
    summary="Get perpetual futures funding rate (Bybit primary, Binance fallback)",
    description=(
        "Use this endpoint when you need to gauge long/short crowding in perpetual "
        "futures before entering or hedging a position, or when asked about funding "
        "rate arbitrage / carry trade opportunities. Returns the current funding rate "
        "(as a decimal and as a percentage), the timestamp of the next funding "
        "settlement, and the funding interval in hours when available. Data source is "
        "Bybit (primary), falling back to Binance USDT-M futures if Bybit is "
        "unavailable - check data_source and notice to see which was used and read the "
        "notice for why predicted_rate equals funding_rate (neither exchange exposes a "
        "separate forecast field). Also returns mark_price and index_price (populated on "
        "both the Bybit and Binance paths) and open_interest_usd (Bybit path only - "
        "always null on the Binance fallback, since Binance's premiumIndex endpoint does "
        "not report open interest). Input: required `symbol` query parameter (e.g. BTC, "
        "ETH, or BTCUSDT - non-USDT-suffixed symbols are normalized to USDT pairs)."
    ),
    responses={
        200: {"model": FundingRateResponse, "description": "Perpetual futures funding rate data"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Bybit/Binance) error"},
    },
)
async def funding_rate_endpoint(symbol: str = Query(..., description="e.g. BTC, ETH, or BTCUSDT")):
    try:
        data = await get_funding_rate(symbol)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("funding-rate 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/derivatives/funding-rate-value",
    tags=["market"],
    summary="Cheapest-tier: just the funding rate number (no mark/index price)",
    description=(
        "Thin, cheapest-tier wrapper around derivatives.funding-rate - use this when you "
        "only need the funding rate number itself (decimal and percentage), not "
        "mark_price/index_price/open_interest_usd. Same Bybit-primary/Binance-fallback "
        "data, same `symbol` input - see funding-rate for the fuller response and the "
        "predicted_rate caveat (neither exchange exposes a separate forecast field). "
        "Input: required `symbol` query parameter (e.g. BTC, ETH, or BTCUSDT)."
    ),
    responses={
        200: {"model": FundingRateValueResponse, "description": "Funding rate number only"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Bybit/Binance) error"},
    },
)
async def funding_rate_value_endpoint(symbol: str = Query(..., description="e.g. BTC, ETH, or BTCUSDT")):
    try:
        data = await get_funding_rate_value(symbol)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("funding-rate-value 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/market/oracle-gap",
    tags=["market"],
    summary="Hyperliquid perpetual mid price's gap from its oracle/mark price (bp)",
    description=(
        "Use this when checking whether a protocol that prices off Hyperliquid's raw "
        "mid (instead of mark/oracle) is currently exposed to a mid-price swing - the "
        "exact failure mode behind the 2026-10-10 Papertrade incident on HyperEVM "
        "(a wallet moved ETH on Hyperliquid itself to swing the mid, netting roughly "
        "$1.28M from a DEX that used that mid as its reference price). Returns "
        "mid_price/mark_price/oracle_price plus mid_oracle_gap_bp and "
        "mark_oracle_gap_bp (pure (a-oracle)/oracle*10000 calculations), and an "
        "elevated boolean that is true when abs(mid_oracle_gap_bp) >= "
        "alert_threshold_bp (default 15bp, configurable via ORACLE_GAP_ALERT_THRESHOLD_BP - "
        "tuned from a 2026-10-13 quiet-market measurement where a 5bp threshold fired on "
        "40-72% of samples). "
        "elevated is a fixed-threshold flag, not a manipulation determination - read the "
        "notice field. This is a single snapshot with no trade-flow/volume analysis "
        "(Hyperliquid's public API does not expose per-market volume). Input: required "
        "`coin` query parameter (Hyperliquid perpetual ticker, e.g. ETH or BTC)."
    ),
    responses={
        200: {"model": OracleGapResponse, "description": "Mid/mark/oracle price gap for one Hyperliquid perpetual"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def oracle_gap_endpoint(coin: str = Query(..., description="Hyperliquid perpetual ticker, e.g. ETH or BTC")):
    try:
        data = await get_oracle_gap(coin)
        return JSONResponse(content=data)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "bad_request", "message": str(e)})
    except Exception as e:
        logger.exception("oracle-gap 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/market/oracle-gap-bp",
    tags=["market"],
    summary="Cheapest-tier: just the mid/mark-vs-oracle bp gap (no absolute prices)",
    description=(
        "Thin, cheapest-tier wrapper around market.oracle-gap - use this when you only "
        "need mid_oracle_gap_bp/mark_oracle_gap_bp and the elevated flag, not the "
        "absolute mid/mark/oracle prices. Same Hyperliquid data, same `coin` input - see "
        "oracle-gap for the fuller response and why elevated is a fixed-threshold flag, "
        "not a manipulation determination. Input: required `coin` query parameter "
        "(Hyperliquid perpetual ticker, e.g. ETH or BTC)."
    ),
    responses={
        200: {"model": OracleGapBpResponse, "description": "Mid/mark vs oracle bp gap only"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def oracle_gap_bp_endpoint(coin: str = Query(..., description="Hyperliquid perpetual ticker, e.g. ETH or BTC")):
    try:
        data = await get_oracle_gap_bp(coin)
        return JSONResponse(content=data)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "bad_request", "message": str(e)})
    except Exception as e:
        logger.exception("oracle-gap-bp 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/market/spot-ohlcv",
    tags=["market"],
    summary="General-purpose spot price + OHLCV candle history (Bybit primary, Coinbase Exchange fallback)",
    description=(
        "Use this when you need a generic current price or recent OHLCV candle history "
        "for ANY symbol - not just BTC (see risk.btc-range for BTC-specific long-run "
        "backtested ranges, and market.cycle-compare for halving-cycle comparison). "
        "Returns current_price_usd (the most recent candle's close) plus an oldest-to-"
        "newest array of OHLCV candles. Data source is Bybit spot klines (primary), "
        "falling back to Coinbase Exchange public candles if Bybit is unavailable - check "
        "data_source. Binance is deliberately not used (this server's shared Render IP has "
        "a documented history of 451/418 blocks from Binance). Input: required `symbol` "
        "query parameter (e.g. BTC, ETH, or BTCUSDT), optional `interval` (one of '1h', "
        "'6h', '1d' - default '1d') and `limit` (1-300, default 100)."
    ),
    responses={
        200: {"model": MarketSpotOhlcvResponse, "description": "Spot price + OHLCV candle history"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Bybit/Coinbase Exchange) error"},
    },
)
async def spot_ohlcv_endpoint(
    symbol: str = Query(..., description="e.g. BTC, ETH, or BTCUSDT"),
    interval: str = Query("1d", description="One of '1h', '6h', '1d' (default '1d')"),
    limit: int = Query(100, description="Max candles to return, 1-300 (default 100)"),
):
    try:
        data = await get_market_spot_ohlcv(symbol, interval=interval, limit=limit)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("spot-ohlcv 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/derivatives/funding-apr-matrix",
    tags=["market"],
    summary="Annualize a perpetual funding rate into APR + carry-trade breakeven days",
    description=(
        "Use this endpoint to evaluate a spot+perpetual carry trade (cash-and-carry): it "
        "takes the current funding rate (same data as funding-rate) and annualizes it into "
        "an APR, tells you which side (SHORT or LONG perp) currently collects funding, and "
        "computes how many days of that funding income it takes to recoup an assumed "
        "round-trip trading cost. This is a pure calculation layer on top of funding-rate - "
        "no extra upstream API call. Input: required `symbol` (e.g. BTC, ETH, or BTCUSDT) "
        "and optional `assumed_round_trip_cost_pct` (default 0.2 - the combined entry+exit "
        "trading fee percentage across both the spot and perpetual legs; pass your own "
        "actual fee tier for an accurate breakeven_days). Does not account for margin "
        "borrow cost, spot-perp basis risk, or perp liquidation risk."
    ),
    responses={
        200: {"model": FundingAprMatrixResponse, "description": "Annualized funding APR and carry-trade breakeven days"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Bybit/Binance) error"},
    },
)
async def funding_apr_matrix_endpoint(
    symbol: str = Query(..., description="e.g. BTC, ETH, or BTCUSDT"),
    assumed_round_trip_cost_pct: float = Query(
        0.2, description="Combined entry+exit trading fee % across both legs, used for breakeven_days"
    ),
):
    try:
        data = await get_funding_apr_matrix(symbol, assumed_round_trip_cost_pct=assumed_round_trip_cost_pct)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("funding-apr-matrix 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/dex/liquidity-slippage",
    tags=["market"],
    summary="Estimate DEX pool liquidity and trade slippage (GeckoTerminal)",
    description=(
        "Use this endpoint when you need to size a trade or check whether a DEX pool has "
        "enough depth before swapping - call it before executing a swap to estimate price "
        "impact, or when comparing pools for a given token. Returns the pool's total USD "
        "liquidity, 24h volume, an ESTIMATED slippage percentage for the given trade size, "
        "and a slippage_tiers array with the same estimate at fixed $1,000/$5,000/$10,000 "
        "sizes (independent of trade_size_usd) so an agent can gauge depth at a glance. "
        "Computed under a documented approximation (see notice) since GeckoTerminal's free "
        "API only exposes combined USD liquidity, not per-token reserve amounts. Input: "
        "`network` (e.g. base, eth - default base), `trade_size_usd` (required), and either "
        "`pool_address` (a specific pool) or `token_address` (the most liquid pool for that "
        "token is selected automatically) - one of the two is required. Do not treat "
        "estimated_slippage_pct or slippage_tiers as an exact on-chain quote - always "
        "re-verify with a live quote before executing, especially for concentrated-liquidity "
        "or stableswap pools. When called with `token_address`, also returns "
        "`direct_stablecoin_pool_exists` (whether ANY pool for this token - not just the "
        "selected one - is quoted directly against a USD stablecoin) and, when the selected "
        "pool isn't USD-quoted, `alternate_direct_pool` (a different pool for the same token "
        "that is), so a multi-hop route is never assumed without checking first."
    ),
    responses={
        200: {"model": DexSlippageResponse, "description": "DEX liquidity/slippage estimate data"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GeckoTerminal) error or input error"},
    },
)
async def dex_liquidity_slippage_endpoint(
    trade_size_usd: float = Query(..., description="Hypothetical trade size in USD"),
    network: str = Query("base", description="GeckoTerminal network id, e.g. base, eth"),
    pool_address: str | None = Query(None, description="Specific pool contract address"),
    token_address: str | None = Query(
        None, description="Token contract address (picks the most liquid pool automatically)"
    ),
):
    try:
        data = await get_dex_liquidity_slippage(
            network=network,
            trade_size_usd=trade_size_usd,
            pool_address=pool_address,
            token_address=token_address,
        )
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("dex-liquidity-slippage 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/arb/spread-matrix",
    tags=["market"],
    summary="CEX-DEX arbitrage spread calculator",
    description=(
        "Use this endpoint before executing a cross-venue arbitrage trade to check "
        "whether a global reference price (Coinbase spot, CoinGecko fallback - NOT a "
        "specific exchange orderbook) and a DEX pool price (GeckoTerminal) diverge enough "
        "to be worth trading after an assumed flat gas cost. Returns gross/net spread "
        "percentages, a direction flag, and an is_profitable boolean against your "
        "min_spread_threshold_pct. Input: `symbol` (required), `network` (default base), "
        "`trade_size_usd` (default 1000), `min_spread_threshold_pct` (default 0.8), and "
        "either `pool_address` or `token_address` (most liquid pool auto-selected) - one "
        "of the two is required. net_spread_pct does NOT subtract the DEX pool's own "
        "swap fee (see `pool_fee_pct`, typically 0.05-1%), CEX trading fees, CEX "
        "deposit/withdrawal availability, or slippage beyond trade_size_usd - a spread "
        "that clears the threshold before those costs may not clear it after, so always "
        "re-verify with live quotes before executing."
    ),
    responses={
        200: {"model": ArbSpreadResponse, "description": "Arbitrage spread calculation result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Coinbase/CoinGecko/GeckoTerminal) error or input error"},
    },
)
async def arb_spread_matrix_endpoint(
    symbol: str = Query(..., description="Ticker symbol, e.g. SUI, BTC, ETH"),
    network: str = Query("base", description="GeckoTerminal network id, e.g. base, eth"),
    trade_size_usd: float = Query(1000.0, description="Hypothetical trade size in USD"),
    min_spread_threshold_pct: float = Query(
        0.8, description="Net spread threshold (%) above which is_profitable is true"
    ),
    pool_address: str | None = Query(None, description="Specific DEX pool contract address"),
    token_address: str | None = Query(
        None, description="Token contract address (picks the most liquid pool automatically)"
    ),
):
    try:
        data = await get_arb_spread_matrix(
            symbol=symbol,
            network=network,
            trade_size_usd=trade_size_usd,
            pool_address=pool_address,
            token_address=token_address,
            min_spread_threshold_pct=min_spread_threshold_pct,
        )
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("arb-spread-matrix 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/calendar/macro-dday",
    tags=["market"],
    summary="Countdown to the nearest major US macro event (FOMC/CPI/NFP)",
    description=(
        "Use this endpoint when you need to know how much time is left before the next "
        "market-moving US macro release - a Fed interest rate decision (FOMC), CPI inflation "
        "report, or nonfarm payrolls (NFP) release - to plan position sizing or avoid holding "
        "risk into a high-impact print. Returns the nearest event's name, exact date/time (UTC "
        "and KST), a D-Day countdown, exact time remaining (days/hours/minutes), an impact "
        "level, and the next few upcoming events for context. Data is a static, pre-loaded "
        "2026 calendar sourced from official Federal Reserve and BLS release schedules - no "
        "live external API call is made, so this endpoint is fast and never fails on an "
        "upstream outage. No input parameters required."
    ),
    responses={
        200: {"model": MacroDdayResponse, "description": "Macro event D-Day calendar data"},
        402: {"description": "x402 payment required"},
        500: {"model": ErrorResponse, "description": "Internal processing error"},
    },
)
async def macro_dday_endpoint():
    try:
        data = await get_macro_calendar_dday()
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("macro-dday 처리 실패")
        return JSONResponse(status_code=500, content={"error": "internal_error", "message": str(e)})


@app.get(
    "/v1/prediction/neg-risk-arbitrage",
    tags=["market"],
    summary="Detect basket arbitrage in a Polymarket neg-risk multi-outcome event",
    description=(
        "Use this endpoint to scan a specific Polymarket neg-risk (mutually-exclusive, "
        "multi-outcome) event for a risk-free or near risk-free basket arbitrage: since "
        "owning exactly 1 YES share of every outcome always settles to exactly $1, a "
        "basket price away from $1 is an edge - after subtracting assumed_round_trip_cost_pct "
        "(gas + fees + slippage buffer). Also computes buy/sell_basket_capacity_shares, the "
        "actual liquidity-bottleneck size the thinnest outcome's order book can support "
        "within max_slippage_pct, so arbitrage_viable reflects what's really executable, "
        "not just a top-of-book mirage - though `*_capacity_notional_usd` still prices "
        "that size at top-of-book (optimistic beyond the first price level); use "
        "`*_capacity_vwap_notional_usd` for the realistic average fill cost. Also returns "
        "`oldest_book_snapshot_time`, the staleness bottleneck across all legs (the oldest "
        "of each leg's own order-book snapshot timestamp). Input: "
        "required `event_slug` (from the event's URL "
        "on polymarket.com) and optional `assumed_round_trip_cost_pct` (default 1.5), "
        "`max_slippage_pct` (default 1.0), `min_net_edge_pct` (default 1.0). Polymarket only "
        "- Kalshi's Data ToS explicitly forbids this kind of commercial reuse of their data, "
        "so it is never used here. Pair with exit-capacity-audit on an individual leg before "
        "sizing a real position."
    ),
    responses={
        200: {"model": PredictionNegRiskArbitrageResponse, "description": "Neg-risk basket arbitrage result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def neg_risk_arbitrage_endpoint(
    event_slug: str = Query(..., description="Polymarket event slug, from the event's URL on polymarket.com"),
    assumed_round_trip_cost_pct: float = Query(
        1.5, description="Gas + fees + slippage buffer, as a percentage of $1 basket notional"
    ),
    max_slippage_pct: float = Query(
        1.0, description="How far past each leg's best price to walk the book when sizing basket capacity"
    ),
    min_net_edge_pct: float = Query(
        1.0, description="Minimum net edge (% of $1 basket notional) required to flag arbitrage_viable: true"
    ),
):
    _t0 = time.monotonic()
    try:
        data = await get_neg_risk_arbitrage(
            event_slug=event_slug,
            assumed_round_trip_cost_pct=assumed_round_trip_cost_pct,
            max_slippage_pct=max_slippage_pct,
            min_net_edge_pct=min_net_edge_pct,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("neg-risk-arbitrage 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/exit-capacity-audit",
    tags=["market"],
    summary="Audit real executable liquidity for a Polymarket outcome position",
    description=(
        "Use this endpoint to check whether a given position size in a specific Polymarket "
        "outcome can actually be filled right now - walks the live order book and returns "
        "whether it's fully executable, the average fill price, and the price impact versus "
        "the best quote. This is a live, point-in-time snapshot, not historical/average "
        "liquidity. Also returns `book_snapshot_time` (the book's own reported snapshot "
        "timestamp) and Polymarket's own `tick_size`/`min_order_size` for this market (null "
        "if the book response didn't include them). Input: required `position_size_shares`, "
        "and either `token_id` (if already "
        "known) or `market_slug` (+ optional `outcome`, default 'yes') to resolve it "
        "automatically - only an exact Polymarket market slug is supported, this endpoint "
        "does not do fuzzy keyword search since a wrong silent match would be worse than an "
        "error. Optional `side` ('sell' default, or 'buy'). Pair this with "
        "neg-risk-arbitrage to validate one leg of a detected opportunity before sizing it."
    ),
    responses={
        200: {"model": PredictionExitCapacityAuditResponse, "description": "Executable liquidity audit result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def exit_capacity_audit_endpoint(
    position_size_shares: float = Query(..., description="Number of outcome shares to sell (or buy). Must be positive."),
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
    side: str = Query("sell", description="'sell' (default) or 'buy'"),
):
    _t0 = time.monotonic()
    try:
        data = await get_exit_capacity_audit(
            position_size_shares=position_size_shares,
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
            side=side,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("exit-capacity-audit 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/order-split-guide",
    tags=["market"],
    summary="How many clips to split a large Polymarket position into",
    description=(
        "Use this endpoint to walk a Polymarket outcome's live order book and recommend "
        "how many clips to split a large position into, so each clip's own price impact "
        "stays at or under `max_price_impact_pct_per_slice` (default 1.0%). Also returns "
        "`full_size_price_impact_pct` - the impact if the whole position were filled in "
        "one shot right now, as a baseline for why splitting helps. This is a "
        "single-snapshot calculation: it has no idea whether the book refills between "
        "clips in real trading, so treat `max_single_clip_shares` and "
        "`recommended_slice_count` as 'if you replayed this exact snapshot repeatedly', "
        "not a guarantee about live execution. Input: required `position_size_shares`, "
        "and either `token_id` (if already known) or `market_slug` (+ optional "
        "`outcome`, default 'yes') to resolve it automatically. Optional `side` ('sell' "
        "default, or 'buy') and `max_price_impact_pct_per_slice` (default 1.0)."
    ),
    responses={
        200: {"model": PredictionOrderSplitGuideResponse, "description": "Order-splitting guide result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def order_split_guide_endpoint(
    position_size_shares: float = Query(..., description="Total number of outcome shares to sell (or buy). Must be positive."),
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
    side: str = Query("sell", description="'sell' (default) or 'buy'"),
    max_price_impact_pct_per_slice: float = Query(1.0, description="Target ceiling on each clip's own price impact, in percent."),
):
    _t0 = time.monotonic()
    try:
        data = await get_order_split_guide(
            position_size_shares=position_size_shares,
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
            side=side,
            max_price_impact_pct_per_slice=max_price_impact_pct_per_slice,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("order-split-guide 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/bid-ask-spread-pct",
    tags=["market"],
    summary="Live top-of-book bid/ask spread for a Polymarket outcome, cheap tier",
    description=(
        "Cheap tier - use this endpoint for a single Polymarket outcome's live "
        "top-of-book bid/ask spread as a percentage of mid_price. Not a liquidity or "
        "executability measure (use exit-capacity-audit/order-split-guide for that). "
        "Input: either `token_id` (if already known) or `market_slug` (+ optional "
        "`outcome`, default 'yes') to resolve it automatically."
    ),
    responses={
        200: {"model": PredictionBidAskSpreadPctResponse, "description": "Bid/ask spread result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def bid_ask_spread_pct_endpoint(
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
):
    _t0 = time.monotonic()
    try:
        data = await get_bid_ask_spread_pct(
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("bid-ask-spread-pct 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/orderbook-imbalance-ratio",
    tags=["market"],
    summary="Bid-side vs ask-side order-book depth ratio for a Polymarket outcome",
    description=(
        "Use this endpoint for a single Polymarket outcome's bid-side vs ask-side "
        "order-book depth ratio, summed within `depth_band_pct` (default 5.0%) of each "
        "side's own best quote. 0.5 = balanced, closer to 1.0 = bid-side depth dominant, "
        "closer to 0.0 = ask-side dominant. A descriptive statistic only - not a "
        "prediction of price direction, no confidence or verdict field. Input: either "
        "`token_id` (if already known) or `market_slug` (+ optional `outcome`, default "
        "'yes') to resolve it automatically. Optional `depth_band_pct` (default 5.0)."
    ),
    responses={
        200: {"model": PredictionOrderbookImbalanceRatioResponse, "description": "Orderbook imbalance ratio result"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def orderbook_imbalance_ratio_endpoint(
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
    depth_band_pct: float = Query(
        5.0, description="How far into the book, as a percent of each side's own best quote, to sum depth."
    ),
):
    _t0 = time.monotonic()
    try:
        data = await get_orderbook_imbalance_ratio(
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
            depth_band_pct=depth_band_pct,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("orderbook-imbalance-ratio 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/liquidity-depth-after-haircut",
    tags=["market"],
    summary="Executable Polymarket depth before/after a top-of-book cancellation haircut",
    description=(
        "Use this endpoint for a single Polymarket outcome's executable depth within "
        "`max_price_impact_pct` (default 5.0%) of the best quote, both before and after "
        "discounting the top-of-book level's size by `haircut_pct` (default 10.0%) to "
        "model the risk that the very best resting order gets cancelled before you can "
        "trade against it. Does not detect or flag actual spoofing (out of scope). "
        "Input: either `token_id` (if already known) or `market_slug` (+ optional "
        "`outcome`, default 'yes') to resolve it automatically. Optional `side` ('sell' "
        "default, or 'buy'), `haircut_pct` (default 10.0), `max_price_impact_pct` "
        "(default 5.0)."
    ),
    responses={
        200: {
            "model": PredictionLiquidityDepthAfterHaircutResponse,
            "description": "Liquidity depth before/after haircut result",
        },
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def liquidity_depth_after_haircut_endpoint(
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
    side: str = Query("sell", description="'sell' (default) or 'buy'"),
    haircut_pct: float = Query(
        10.0, description="Percent to discount the top-of-book level's size by, modeling cancellation risk."
    ),
    max_price_impact_pct: float = Query(
        5.0, description="Price-impact bound (percent of best quote) within which depth is summed."
    ),
):
    _t0 = time.monotonic()
    try:
        data = await get_liquidity_depth_after_haircut(
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
            side=side,
            haircut_pct=haircut_pct,
            max_price_impact_pct=max_price_impact_pct,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("liquidity-depth-after-haircut 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/polymarket-fee-estimate",
    tags=["market"],
    summary="Polymarket's own taker fee for a hypothetical fill",
    description=(
        "Use this endpoint to estimate Polymarket's own taker fee (NOT including gas, "
        "slippage, or AlphaPipeline's own charge for this call) for a hypothetical fill of "
        "`shares` at `price`, using the official bell-curve formula "
        "`shares * fee_rate * price * (1 - price)`. `fee_rate` is read live from "
        "Polymarket's own `GET /fee-rate` for the exact `token_id` - never a hardcoded "
        "category table, since per-category rates have changed before (see response "
        "`notice`). Makers pay 0 across every category; this is the taker fee only. Omit "
        "`price` to use the live best book quote for `side`. Input: either `token_id` (if "
        "already known) or `market_slug` (+ optional `outcome`, default 'yes') to resolve "
        "it automatically."
    ),
    responses={
        200: {
            "model": PredictionPolymarketFeeEstimateResponse,
            "description": "Polymarket taker fee estimate",
        },
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def polymarket_fee_estimate_endpoint(
    shares: float = Query(..., description="Hypothetical fill size, in shares. Must be > 0."),
    token_id: str | None = Query(None, description="The outcome's CLOB token_id / asset_id, if already known"),
    market_slug: str | None = Query(
        None, description="Exact Polymarket market slug, used to resolve token_id automatically"
    ),
    outcome: str = Query("yes", description="'yes' (default) or 'no' - which side to resolve when using market_slug"),
    side: str = Query("sell", description="'sell' (default) or 'buy' - which side of the book to read price from when price is omitted"),
    price: float | None = Query(
        None, description="Hypothetical fill price (0-1 exclusive). Omit to use the live best book quote for `side`."
    ),
):
    _t0 = time.monotonic()
    try:
        data = await get_polymarket_fee_estimate(
            shares=shares,
            token_id=token_id,
            market_slug=market_slug,
            outcome=outcome,
            side=side,
            price=price,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("polymarket-fee-estimate 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/polymarket-mispricing",
    tags=["market"],
    summary="Monotonicity violations across caller-asserted-equivalent Polymarket markets",
    description=(
        "Use this endpoint to find monotonicity violations (higher strike priced above a "
        "lower strike) across a set of Polymarket markets that YOU have already confirmed "
        "share the same underlying asset and expiry/resolution date. This endpoint does "
        "NOT verify or infer that equivalence itself - Polymarket's API has no reliable "
        "field for it (see response `notice`); passing unrelated markets produces a "
        "meaningless or false arbitrage signal. Input: `strikes` (>=2) plus either "
        "`token_ids` or `market_slugs` (+ optional `outcomes`, default all 'yes'), same "
        "length and order as `strikes`. Not investment advice."
    ),
    responses={
        200: {
            "model": PredictionPolymarketMispricingResponse,
            "description": "Polymarket monotonicity-violation report",
        },
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket) error or input error"},
    },
)
async def polymarket_mispricing_endpoint(
    strikes: list[float] = Query(..., description="Strike for each rung, same order as token_ids/market_slugs. At least 2 required."),
    token_ids: list[str] | None = Query(
        None, description="CLOB token_id per rung, if already known. Mutually exclusive with market_slugs."
    ),
    market_slugs: list[str] | None = Query(
        None, description="Polymarket market slug per rung, used to resolve token_ids automatically."
    ),
    outcomes: list[str] | None = Query(
        None, description="'yes'/'no' per rung when using market_slugs (default: all 'yes')."
    ),
):
    _t0 = time.monotonic()
    try:
        data = await get_polymarket_mispricing(
            strikes=strikes,
            token_ids=token_ids,
            market_slugs=market_slugs,
            outcomes=outcomes,
        )
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("polymarket-mispricing 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/polymarket-search",
    tags=["market"],
    summary="Keyword search for Polymarket events/markets (Gamma API full-text search)",
    description=(
        "Use this when you don't already know a Polymarket event_slug/market_slug - every "
        "other Polymarket tool here (neg_risk_arbitrage, exit_capacity_audit, "
        "order_split_guide, bid_ask_spread_pct, orderbook_imbalance_ratio, "
        "liquidity_depth_after_haircut, polymarket_fee_estimate, polymarket_mispricing) "
        "requires one as input. Searches Polymarket's Gamma API full-text search over event "
        "titles/descriptions, keeping only active, unresolved markets, and returns "
        "market_slug/event_slug/condition_id/token_ids/outcomes/outcome_prices ready to feed "
        "into those other tools. Approximate text matching, not exact - verify the returned "
        "question text matches your intent before trading on it. Input: required `query` "
        "keyword string, optional `limit` (max events to return, 1-20, default 5)."
    ),
    responses={
        200: {"model": PredictionPolymarketSearchResponse, "description": "Matching active Polymarket events/markets"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Polymarket Gamma API) error"},
    },
)
async def polymarket_search_endpoint(
    query: str = Query(..., description="Keyword(s) to search Polymarket event titles/descriptions for."),
    limit: int = Query(5, description="Max events to return, 1-20 (default 5)."),
):
    try:
        data = await get_polymarket_search(query, limit=limit)
        return JSONResponse(content=data)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "bad_request", "message": str(e)})
    except Exception as e:
        logger.exception("polymarket-search 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/dex/token-search",
    tags=["market"],
    summary="Symbol/name search for DEX token and pool addresses (GeckoTerminal)",
    description=(
        "Use this when you only know a token's symbol or name and need its contract/pool "
        "address for dex.liquidity-slippage or any security.* endpoint (token-risk, "
        "contract-health-audit, token-prescreen, token-authenticity, token-diagnostic) - all "
        "of those require an address as input. Searches GeckoTerminal's full-text pool search "
        "and returns network, chain_id (when mapped), pool_address, and base/quote token "
        "contract addresses/symbols/names, sorted by liquidity_usd (descending) rather than "
        "search relevance - ticker symbols are freely reusable on-chain and scam tokens "
        "routinely copy a popular name, so always confirm base_token.address matches the "
        "project you actually mean before trusting it. Input: required `query` keyword, "
        "optional `network` (GeckoTerminal slug, e.g. base/eth/bsc, to narrow to one chain), "
        "optional `limit` (max results, 1-20, default 5)."
    ),
    responses={
        200: {"model": DexTokenSearchResponse, "description": "Matching DEX pools/tokens"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (GeckoTerminal) error"},
    },
)
async def token_search_endpoint(
    query: str = Query(..., description="Symbol or name keyword(s) to search DEX pools for."),
    network: str | None = Query(None, description="Optional GeckoTerminal network slug (e.g. base, eth, bsc) to narrow the search to one chain."),
    limit: int = Query(5, description="Max results to return, 1-20 (default 5)."),
):
    try:
        data = await get_token_search(query, network=network, limit=limit)
        return JSONResponse(content=data)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "bad_request", "message": str(e)})
    except Exception as e:
        logger.exception("token-search 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/hip4-snapshot",
    tags=["market"],
    summary="Real-time probability snapshot of Hyperliquid HIP-4 outcome markets",
    description=(
        "Use this endpoint to pull a live snapshot of Hyperliquid's HIP-4 outcome "
        "(prediction) markets - crypto price binaries, sports game winners, tournament "
        "winners, Fed rate decisions, and any other market type Hyperliquid adds, all in "
        "one call. There is no curated market list: every field under `fields` on each "
        "row is parsed verbatim from Hyperliquid's own 'key:value|key2:value2' "
        "description string, so new HIP-4 market types appear automatically without any "
        "change on our side. Standalone two-sided markets (most crypto/sports games) are "
        "returned under `standalone_markets`; mutually-exclusive multi-outcome groups "
        "(e.g. a league winner, a rate-decision) are returned under `grouped_questions` "
        "with each named possibility's price plus a `fallback` for 'none of the above'. "
        "Input: optional `template` (substring filter on the market type, e.g. "
        "'sportsContestWinner'), `underlying` (asset symbol filter for crypto markets, "
        "e.g. 'BTC'), and `limit` (default 100, max 500, applied separately to each "
        "list). No wallet or API key needed upstream. Read the response `notice` field - "
        "the mapping used to join Hyperliquid's market metadata to its live prices is not "
        "documented by Hyperliquid and was reverse-engineered from live data."
    ),
    responses={
        200: {"model": PredictionHip4SnapshotResponse, "description": "HIP-4 outcome market snapshot"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def hip4_snapshot_endpoint(
    template: str | None = Query(
        None, description="Optional substring filter on the market's template name (e.g. 'sportsContestWinner', 'priceBinary')."
    ),
    underlying: str | None = Query(
        None, description="Optional asset symbol filter for crypto markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE')."
    ),
    limit: int = Query(100, description="Max rows per list (standalone_markets / grouped_questions each). Max 500."),
):
    _t0 = time.monotonic()
    try:
        data = await get_hip4_snapshot(template=template, underlying=underlying, limit=limit)
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("hip4-snapshot 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/hip4-price-ladder",
    tags=["market"],
    summary="HIP-4 'price above $X' markets as a strike-sorted ladder",
    description=(
        "Use this endpoint to see a single underlying's Hyperliquid HIP-4 price-binary "
        "markets (e.g. 'BTC above $X by <date>') laid out as a ladder sorted by strike, "
        "each with its live Yes probability. Reuses the same cached data as "
        "hip4-snapshot - no new upstream call. Input: required `underlying` (asset "
        "symbol, e.g. 'BTC', 'ETH', 'SOL', 'HYPE') and optional `limit` (default 100, "
        "max 500). Hyperliquid's public API does not expose per-outcome trading volume "
        "for HIP-4 markets, so rungs have no volume field - do not assume liquidity "
        "depth from a rung's presence. Read the response `notice` field for the same "
        "reverse-engineered-mapping caveat as hip4-snapshot."
    ),
    responses={
        200: {"model": PredictionHip4PriceLadderResponse, "description": "HIP-4 price ladder for one underlying"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def hip4_price_ladder_endpoint(
    underlying: str = Query(..., description="Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE')."),
    limit: int = Query(100, description="Max rungs returned. Max 500."),
):
    _t0 = time.monotonic()
    try:
        data = await get_hip4_price_ladder(underlying=underlying, limit=limit)
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("hip4-price-ladder 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/hip4-price",
    tags=["market"],
    summary="Cheapest-tier: a single HIP-4 strike's Yes probability (no full ladder)",
    description=(
        "Thin, cheapest-tier wrapper around hip4-price-ladder - use this when you only "
        "need one strike's Yes probability, not the full ladder. Returns the single rung "
        "closest to the requested `strike` - check `matched_strike` against your "
        "requested value before relying on `yes_price`; a large gap means no rung exists "
        "near your target (use hip4-price-ladder to see what's actually available). "
        "Input: required `underlying` (e.g. 'BTC', 'ETH', 'SOL', 'HYPE') and `strike` "
        "(target price)."
    ),
    responses={
        200: {"model": Hip4PriceResponse, "description": "Single HIP-4 rung's Yes probability"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def hip4_price_endpoint(
    underlying: str = Query(..., description="Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE')."),
    strike: float = Query(..., description="Target price to look up - the closest available rung is returned."),
):
    try:
        data = await get_hip4_price(underlying=underlying, strike=strike)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("hip4-price 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/prediction/hip4-mispricing",
    tags=["market"],
    summary="Monotonicity violations across HIP-4 'above $X' price-binary markets",
    description=(
        "Use this endpoint to find logical inconsistencies among a single underlying's "
        "Hyperliquid HIP-4 'above $X' price-binary markets: within the same expiry/period, "
        "a higher strike's Yes price should never exceed a lower strike's. Any reversal is "
        "quantified as `violation_bp` and a textbook `max_riskless_profit_per_usd` (the "
        "violation size itself, before fees/slippage/execution risk - not investment "
        "advice). Reuses hip4-price-ladder's cached data - no new upstream call. Only rungs "
        "sharing the exact same (expiry, period) are ever compared - see the response's "
        "`settlement_condition_note`. Input: required `underlying` (e.g. 'BTC', 'ETH', "
        "'SOL', 'HYPE')."
    ),
    responses={
        200: {"model": PredictionHip4MispricingResponse, "description": "HIP-4 monotonicity-violation report"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (Hyperliquid) error"},
    },
)
async def hip4_mispricing_endpoint(
    underlying: str = Query(..., description="Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE')."),
):
    _t0 = time.monotonic()
    try:
        data = await get_hip4_mispricing(underlying=underlying)
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("hip4-mispricing 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/market/cycle-compare",
    tags=["market"],
    summary="BTC/ETH price performance vs. prior post-halving cycles, plus macro context",
    description=(
        "Use this endpoint to see how far BTC/ETH price performance since the current "
        "halving (2024-04-20) compares to the same point in the 2016 and 2020 post-halving "
        "cycles, plus today's real BTC dominance and macro context (DXY, US 10Y yield). "
        "Reads from a daily-refreshed cache (no live upstream call at request time). "
        "Note: this compares raw price return, not true market-cap dominance history - "
        "free dominance-history data does not exist, so 2016-cycle dominance comparison "
        "is not included (see response `notice` field). ETH has no 2016-cycle figures "
        "since ETH did not exist yet."
    ),
    responses={
        200: {"model": CycleCompareResponse, "description": "BTC/ETH cycle-relative price comparison"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (cache read) error"},
    },
)
async def cycle_compare_endpoint():
    _t0 = time.monotonic()
    try:
        data = await get_btc_cycle_compare()
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("cycle-compare 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


@app.get(
    "/v1/risk/btc-range",
    tags=["market"],
    summary="BTC 30d/90d backtested price range",
    description=(
        "Use this endpoint for a BTC price range over the next 30 and 90 days, each "
        "backed by its own realized hit rate from a weekly walk-forward backtest since "
        "2014 (no look-ahead). Reads from a daily-refreshed cache (no live upstream call "
        "at request time). 180-day horizon deliberately excluded - its backtested "
        "coverage fell short of the stated range target (see response `notice` field)."
    ),
    responses={
        200: {"model": BtcRangeResponse, "description": "BTC 30d/90d price range"},
        402: {"description": "x402 payment required"},
        502: {"model": ErrorResponse, "description": "Upstream (cache read) error"},
    },
)
async def btc_risk_range_endpoint():
    _t0 = time.monotonic()
    try:
        data = await get_btc_risk_range()
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("risk/btc-range 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


# ===== HIP-4 확률 급변 웹훅 이벤트 (2026-09-30 추가, EXPERIMENTAL) =====
# app/events.py 모듈 docstring 참고. event-types는 무료(카탈로그 조회일 뿐),
# subscribe는 유료(app/payment.py의 build_routes()에 등록), unsubscribe는
# 무료(자기 구독을 끊는 건 과금 대상이 아님 - secret으로만 인증).
@app.get(
    "/v1/prediction/hip4-alerts/event-types",
    tags=["market"],
    summary="[EXPERIMENTAL] List supported HIP-4 webhook event types (free)",
    description=(
        "Free catalog endpoint - lists the event types GET hip4-alerts/subscribe "
        "accepts, the poll interval, default jump threshold, and subscription TTL. "
        "No payment required. Read this before calling subscribe."
    ),
)
async def hip4_alerts_event_types_endpoint():
    return JSONResponse(content=await list_event_types())


@app.get(
    "/v1/prediction/hip4-alerts/subscribe",
    tags=["market"],
    summary="[EXPERIMENTAL] Subscribe to HIP-4 probability-jump webhook alerts",
    description=(
        "Register a webhook to receive Standard Webhooks-signed POST notifications "
        "(webhook-id / webhook-timestamp / webhook-signature headers, HMAC-SHA256 over "
        "'id.timestamp.body') when a HIP-4 outcome's probability jumps by at least the "
        "configured threshold, or a new HIP-4 market appears. This is polling under the "
        "hood (every HIP4_EVENTS_POLL_INTERVAL_SECONDS, default 300s) against Hyperliquid's "
        "free info API, not a true real-time push from upstream - see the notice field in "
        "the response. EXPERIMENTAL: modeled loosely on a draft MCP Events spec "
        "(github.com/modelcontextprotocol/experimental-ext-triggers-events) that has not "
        "stabilized - the request/response shape may change. Subscriptions are not "
        "guaranteed to survive a server restart. Requires HIP4_EVENTS_ENABLED=true on the "
        "server or deliveries never fire even after a successful subscribe. Paid in USDC "
        "on Base. NOTE: this is GET with query parameters (not POST with a JSON body) - "
        "see the 'secret' parameter's own description for the resulting security trade-off."
    ),
    responses={
        200: {"model": Hip4AlertsSubscribeResponse},
        400: {"model": ErrorResponse, "description": "Invalid webhook_url, secret, or event_types"},
        402: {"description": "x402 payment required"},
    },
)
async def hip4_alerts_subscribe_endpoint(
    webhook_url: str = Query(
        description="https:// URL to receive Standard Webhooks-signed POST requests. Private/loopback IPs are rejected."
    ),
    secret: str = Query(
        min_length=16,
        description=(
            "Shared secret you generate yourself (e.g. `openssl rand -base64 32`), used to "
            "HMAC-SHA256 sign each delivery. Never sent back to you - keep your own copy. "
            "SECURITY NOTE: because this endpoint is GET, this value travels in the URL "
            "query string and so is HTTPS-encrypted in transit but may be recorded in "
            "server/CDN access logs (ours and any intermediary's) the way any URL is. "
            "Treat it as a moderate-sensitivity value: rotate it if you suspect exposure, "
            "and do not reuse a secret you rely on elsewhere."
        ),
    ),
    event_types: list[str] | None = Query(
        default=None,
        description="Subset of supported event types to receive (default: all). See GET /v1/prediction/hip4-alerts/event-types.",
    ),
    underlying: str | None = Query(
        default=None, description="Optional filter: only receive events for this crypto underlying (e.g. 'BTC')."
    ),
    threshold_pct: float | None = Query(
        default=None,
        description="Optional per-subscription override of the prob_jump threshold (0.0-1.0 scale). Defaults to the server's HIP4_EVENTS_JUMP_THRESHOLD_PCT.",
    ),
):
    if not settings.HIP4_EVENTS_ENABLED:
        # 이중 방어: HIP4_EVENTS_ENABLED=false면 애초에 build_routes()가 이
        # 경로를 결제 게이트에 등록하지 않아 요금이 안 붙지만(위 add_middleware
        # 호출부 참고), PAYMENT_BYPASS_FOR_TESTING=true인 로컬 실행 등 결제
        # 미들웨어 자체가 없는 경로로도 여기 도달할 수 있어 한 번 더 막는다.
        # 배달 안 되는 구독을 만들어주는 상황(무료든 유료든)을 원천 차단한다.
        return JSONResponse(
            status_code=503,
            content={
                "error": "feature_disabled",
                "message": "HIP-4 event subscriptions are not enabled on this server yet (HIP4_EVENTS_ENABLED=false).",
            },
        )
    try:
        record = await create_subscription(
            webhook_url=webhook_url,
            secret=secret,
            event_types=event_types,
            underlying=underlying,
            threshold_pct=threshold_pct,
        )
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "invalid_request", "message": str(e)})
    except Exception as e:
        logger.exception("hip4-alerts subscribe 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})
    return JSONResponse(
        content={
            "subscription_id": record["subscription_id"],
            "webhook_url": record["webhook_url"],
            "event_types": record["event_types"],
            "underlying": record["underlying"],
            "threshold_pct": record["threshold_pct"],
            "status": record["status"],
            "created_at": record["created_at"],
            "expires_at": record["expires_at"],
            "notice": (
                "EXPERIMENTAL - based on a draft MCP Events spec that has not stabilized. "
                "This is polling, not a true push feed. Subscriptions are not guaranteed to "
                "survive a server restart. Renew by subscribing again before expires_at."
            ),
        }
    )


@app.post(
    "/v1/prediction/hip4-alerts/unsubscribe",
    tags=["market"],
    summary="[EXPERIMENTAL] Cancel a HIP-4 webhook alert subscription (free)",
    description=(
        "Free - cancelling your own subscription is not a paid action. Requires the "
        "exact secret supplied at subscribe time; a wrong or missing secret returns "
        "cancelled: false without revealing whether the subscription_id exists."
    ),
    responses={200: {"model": Hip4AlertsUnsubscribeResponse}},
)
async def hip4_alerts_unsubscribe_endpoint(payload: Hip4AlertsUnsubscribeRequest):
    cancelled = await cancel_subscription(subscription_id=payload.subscription_id, secret=payload.secret)
    return JSONResponse(content={"cancelled": cancelled})


# --- 무료 CLI 프리뷰 (check-my-slippage): 결제 게이트 없음, IP당 분당 N회 제한 ---
# app/payment.py의 build_routes()에 이 경로를 절대 등록하지 말 것 - 등록하면 유료화됨.
class _SlidingWindowRateLimiter:
    """IP당 분당 호출 수 제한용 초경량 인메모리 리미터.
    단일 프로세스에서만 유효 - 인스턴스를 여러 개로 늘리면 공유 저장소 필요."""

    def __init__(self, max_calls: int, window_seconds: int = 60):
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window_seconds:
                q.popleft()
            if len(q) >= self.max_calls:
                return False
            q.append(now)
            return True


_slippage_preview_limiter = _SlidingWindowRateLimiter(
    max_calls=settings.SLIPPAGE_PREVIEW_RATE_LIMIT_PER_MINUTE
)


@app.get(
    "/v1/prediction/preview-slippage",
    tags=["market"],
    summary="Free, rate-limited preview of exit-capacity-audit on a fixed benchmark market",
    description=(
        "No payment required. Runs exit-capacity-audit against a fixed benchmark "
        "market/position size (server-configured, not caller-supplied) so agents and "
        "developers can verify data quality before paying for the real endpoint. "
        "Rate-limited per IP. For arbitrary markets/sizes, use exit-capacity-audit."
    ),
)
async def preview_slippage_endpoint(request: Request):
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    if not _slippage_preview_limiter.allow(client_ip):
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limited", "message": "Too many requests - try again in a minute."},
        )
    _t0 = time.monotonic()
    try:
        data = await get_exit_capacity_audit(
            position_size_shares=settings.SLIPPAGE_PREVIEW_POSITION_SIZE_SHARES,
            market_slug=settings.SLIPPAGE_PREVIEW_MARKET_SLUG,
            outcome=settings.SLIPPAGE_PREVIEW_OUTCOME,
            side=settings.SLIPPAGE_PREVIEW_SIDE,
        )
        data["preview"] = True
        data["latency_ms"] = round((time.monotonic() - _t0) * 1000)
        return JSONResponse(content=data)
    except Exception as e:
        logger.exception("preview-slippage 처리 실패")
        return JSONResponse(status_code=502, content={"error": "upstream_error", "message": str(e)})


from app.mcp_server import register_mcp_routes as _register_mcp_routes  # noqa: E402

_register_mcp_routes(app)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=settings.PORT, reload=True)

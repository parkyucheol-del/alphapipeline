"""
x402 결제 게이트 - 공식 Coinbase `x402` 파이썬 SDK + CDP Facilitator 기반.

## 왜 바꿨나
이전 버전은 web3.py로 직접 온체인 트랜잭션을 조회해서 "우리 지갑으로 USDC가
왔는지"만 확인하는 자체(비표준) 검증이었다. 이 방식은 x402 Bazaar나
Agentic.Market 같은 공식 인덱서/마켓플레이스에 등록될 수 없다 - 이들은 공식
파실리테이터(facilitator)가 EIP-3009(`transferWithAuthorization`) 서명 기반의
표준 "exact" 결제 스킴으로 검증·정산한 거래만 인식하기 때문이다. 그래서 이
파일은 자체 검증 로직을 전부 걷어내고, 공식 `x402` 패키지가 제공하는
`PaymentMiddlewareASGI`를 조립해주는 역할만 한다.

## 동작 방식 (중요한 구조 변화)
이전에는 각 라우트 핸들러 안에서 `payment_gate(request)`를 직접 호출해서
"통과/거절"을 판단했다. 공식 SDK는 이 방식이 아니라, FastAPI 앱 생성 시
`app.add_middleware(PaymentMiddlewareASGI, routes=..., server=...)`로
**한 번만** 장착하는 ASGI 미들웨어 방식이다 - 요청이 라우트 핸들러에
도달하기도 전에 미들웨어가 결제 헤더를 검사하고, 없거나 유효하지 않으면
표준 402 응답(Bazaar 인덱서가 읽는 `accepts`/`extensions.bazaar` 스키마 포함)을
대신 반환한다. 그래서 main.py에서 이 모듈의 `build_resource_server()` /
`build_routes()`로 미들웨어를 조립하고, 각 라우트 핸들러 코드에서는 결제
관련 코드가 전부 사라졌다 (main.py 참고).

## CDP Facilitator vs 테스트넷 파실리테이터
- `CDP_API_KEY_ID` / `CDP_API_KEY_SECRET`(.env)이 둘 다 채워져 있으면,
  Coinbase Developer Platform의 공식 CDP Facilitator를 사용한다. 이건
  메인넷(Base, chain id 8453) USDC 결제를 실제로 검증·정산할 수 있는
  유일한 경로다. CDP 키는 https://portal.cdp.coinbase.com 에서 발급받는다.
- 키가 없으면 Coinbase가 운영하는 공개 테스트넷 파실리테이터
  (`https://x402.org/facilitator`)로 자동 대체된다. 이건 무료지만
  **Base Sepolia 테스트넷 결제만 검증**할 수 있어서, 이 경우
  `X402_NETWORK` 설정과 무관하게 네트워크를 강제로 테스트넷으로
  전환한다 - 실제 메인넷 USDC는 이 상태에서 정산되지 않는다.

## x402 Bazaar 등록용 메타데이터 (2026-09 업데이트, 아래 "버그 수정" 절 참고)
Render 배포(https://alphapipeline.onrender.com)가 실제로 살아있는 걸 확인한 뒤,
Bazaar 인덱서가 카탈로그에 반영할 때 읽는 `extensions.bazaar` 스키마를 각 라우트에
채워 넣었다. `RouteConfig`의 실제 필드는 공식 GitHub 소스(coinbase/x402,
python/x402/http/types.py)로 확인했다 - `resource`(절대 URL 문자열),
`extensions`(자유 형식 dict)가 존재해서, 여기에 `bazaar.info.input`/`output`
(입출력 스펙+예시)을 넣는다. 절대 URL이 필요한 이유: Bazaar 문서
(docs.x402.org/extensions/bazaar)가 "relative URLs"를 흔한 등록 실패 사유로
명시하고 있어서, `PUBLIC_BASE_URL`(.env, 기본값이 이미 Render 주소로 설정됨) +
라우트 경로로 절대 URL을 만든다.

**등록이 실제로 되려면**: Bazaar는 "신청" 절차가 없다 - 공식 x402 클라이언트
SDK를 쓰는 누군가가 이 bazaar extension을 echo하면서 실제 결제를 완료하는
순간, 그 결제를 처리한 파실리테이터(우리는 CDP Facilitator)가 카탈로그에
반영한다. 즉 이 메타데이터를 넣는 것만으로는 카탈로그에 즉시 뜨지 않고,
실제 결제 트래픽이 최소 1건 있어야 한다 (README "x402 Bazaar 등록" 절 참고).

## 버그 수정 (2026-09-03): "invalid discovery configuration" 거부 해결
실결제 테스트 도중 Render 로그에 실제로 이 거부가 찍혔다:
`{"bazaar": {"status": "rejected", "rejectedReason": "invalid discovery configuration"}}`

원인: 이전 버전은 `serviceName`/`tags`를 `extensions.bazaar` 안에 `info`와
나란히 넣었다. 공식 문서(docs.x402.org/extensions/bazaar, "Service Metadata"
절)를 다시 정확히 대조해보니, `serviceName`/`tags`/`iconUrl`은
`extensions.bazaar` 안이 아니라 **`RouteConfig` 자체의 별도 필드**
(`service_name`/`tags`/`icon_url`)로 들어가야 하는 게 맞다 - `extensions.bazaar`
안에는 오직 `info`(input/output)만 있어야 한다. 즉 `extensions.bazaar`가
"info" 옆에 낯선 키(serviceName/tags)를 더 들고 있었던 게 인덱서의 스키마
검증(엄격한 additionalProperties 제약으로 추정)에 걸려 통째로 거부당한
것으로 보인다.

수정: `_bazaar_extension()`은 이제 `info`만 만들고, `serviceName`/`tags`는
`_make_route_config()`가 `RouteConfig`의 최상위 필드로 직접 붙인다. 또한
문서가 명시적으로 "hand-rolling 하지 말고 공식 SDK 헬퍼를 쓰라"고 권장하므로,
가능하면 `x402.extensions.bazaar.declare_discovery_extension()` 공식 헬퍼를
쓰고, 어떤 이유로든(구버전 SDK 등) 그게 안 되면 문서의 "Response Schema"
예시와 정확히 같은 모양으로 수동 구성하는 폴백을 쓴다.

**정직하게 밝혀둘 점**: 이 세션은 x402 패키지를 실제로 설치해서 검증할
네트워크 접근이 없었다(README/design 문서에 명시된 샌드박스 제약). 그래서
`_make_route_config()`는 설치된 `RouteConfig`가 `service_name`/`tags`/`icon_url`
필드를 실제로 지원하는지 런타임에 `dataclasses.fields()`로 확인해서, 지원 안
하면 조용히 빼고 경고 로그만 남긴다 (서버가 죽는 대신 최소한 결제/데이터
기능은 정상 동작). 배포 후 Render 로그에서 이 경고가 뜨는지 꼭 확인할 것 -
뜨면 `pip install -U x402`로 SDK를 올려야 서비스명/태그까지 카탈로그에 반영된다.

## 알아두어야 할 점 (정직하게 밝혀둠)
- `iconUrl`은 아직 안 넣었다 - 공개적으로 접근 가능한 이미지 URL이 있어야 하는데
  아직 호스팅해둔 아이콘이 없어서다. 나중에 아이콘 이미지를 하나 만들어서 어딘가에
  올리고, `_make_route_config()` 호출부에 `icon_url=` 키를 추가하면 된다.
- x402 패키지 버전에 따라 import 경로가 바뀔 수 있다 (이 파일은 2.21.0 기준).
- 위 수정을 실제 배포 후, 결제를 1건 더 발생시켜 Render 로그에서
  `"status": "rejected"`가 사라지고 `"success"`(또는 `"processing"`)로 바뀌는지
  반드시 재확인해야 한다 - 이 세션은 그 재검증까지는 못 했다.
"""
import dataclasses
import logging

from x402.http import FacilitatorConfig, HTTPFacilitatorClient, PaymentOption
from x402.http.types import RouteConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.server import x402ResourceServer

from app.config import settings
from app.schemas import (
    BtcRangeResponse,
    BTC_RANGE_EXAMPLE,
    ARB_SPREAD_EXAMPLE,
    CONTRACT_HEALTH_EXAMPLE,
    CYCLE_COMPARE_EXAMPLE,
    DEX_SLIPPAGE_EXAMPLE,
    DUMP_RISK_EXAMPLE,
    EXIT_CAPACITY_AUDIT_EXAMPLE,
    ORDER_SPLIT_GUIDE_EXAMPLE,
    BID_ASK_SPREAD_PCT_EXAMPLE,
    ORDERBOOK_IMBALANCE_RATIO_EXAMPLE,
    LIQUIDITY_DEPTH_AFTER_HAIRCUT_EXAMPLE,
    POLYMARKET_FEE_ESTIMATE_EXAMPLE,
    POLYMARKET_MISPRICING_EXAMPLE,
    POLYMARKET_SEARCH_EXAMPLE,
    TOKEN_SEARCH_EXAMPLE,
    FUNDING_APR_EXAMPLE,
    FUNDING_RATE_EXAMPLE,
    MARKET_SPOT_OHLCV_EXAMPLE,
    FUNDING_RATE_VALUE_EXAMPLE,
    HIP4_ALERTS_SUBSCRIBE_EXAMPLE,
    HIP4_MISPRICING_EXAMPLE,
    HIP4_PRICE_EXAMPLE,
    HIP4_PRICE_LADDER_EXAMPLE,
    HIP4_SNAPSHOT_EXAMPLE,
    KIMCHI_ALERT_EXAMPLE,
    MACRO_DDAY_EXAMPLE,
    MARKDOWN_EXAMPLE,
    NEG_RISK_ARBITRAGE_EXAMPLE,
    ORACLE_GAP_BP_EXAMPLE,
    ORACLE_GAP_EXAMPLE,
    TOKEN_AUTHENTICITY_EXAMPLE,
    TOKEN_DIAGNOSTIC_EXAMPLE,
    TOKEN_PRESCREEN_EXAMPLE,
    TOKEN_RISK_EXAMPLE,
    WHALE_AUDIT_EXAMPLE,
    ArbSpreadResponse,
    ContractHealthAuditResponse,
    CycleCompareResponse,
    DexSlippageResponse,
    DumpRiskResponse,
    FundingAprMatrixResponse,
    FundingRateResponse,
    MarketSpotOhlcvResponse,
    FundingRateValueResponse,
    Hip4AlertsSubscribeResponse,
    Hip4PriceResponse,
    PredictionHip4MispricingResponse,
    KimchiAlertResponse,
    MacroDdayResponse,
    MarkdownResponse,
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

logger = logging.getLogger("alphapipeline")

# 공식 헬퍼가 있으면 우선 사용한다 (문서가 hand-rolling 대신 이걸 쓰라고 명시적으로
# 권장함). 설치된 x402 버전이 이 모듈/함수를 아직 갖고 있지 않을 수도 있어서
# ImportError를 잡아 폴백한다 - 이 세션에서 실제 설치 검증을 못 했기 때문에
# 방어적으로 작성했다 (위 클래스 docstring "버그 수정" 절 참고).
try:
    from x402.extensions.bazaar import OutputConfig, declare_discovery_extension

    _HAS_DISCOVERY_HELPER = True
except ImportError as e:
    OutputConfig = None
    declare_discovery_extension = None
    _HAS_DISCOVERY_HELPER = False
    logger.warning("bazaar 헬퍼 임포트 실패 - 실제 원인: %r", e)
    logger.warning(
        "x402.extensions.bazaar.declare_discovery_extension을 임포트하지 못했습니다 "
        "(설치된 x402 버전이 이 헬퍼를 지원하지 않을 수 있음) - 수동으로 구성한 "
        "extensions.bazaar dict로 대체합니다. 'pip install -U x402'로 최신 버전을 "
        "설치하면 공식 헬퍼를 쓰도록 자동 전환됩니다."
    )

# RouteConfig가 실제로 지원하는 필드 목록 (설치된 x402 버전에 따라 달라질 수 있음).
_ROUTECONFIG_FIELD_NAMES = {f.name for f in dataclasses.fields(RouteConfig)}

# 테스트넷 파실리테이터(x402.org/facilitator)는 Base Sepolia만 검증 가능하다.
TESTNET_FALLBACK_NETWORK = "eip155:84532"  # Base Sepolia

USE_CDP_FACILITATOR = bool(settings.CDP_API_KEY_ID and settings.CDP_API_KEY_SECRET)

# CDP 키 유무에 따라 실제로 결제를 검증할 네트워크 (라우트 등록/가격 표시에 공용으로 사용)
ACTIVE_NETWORK = settings.X402_NETWORK if USE_CDP_FACILITATOR else TESTNET_FALLBACK_NETWORK


def _build_facilitator_client() -> HTTPFacilitatorClient:
    if USE_CDP_FACILITATOR:
        # cdp-sdk가 CDP_API_KEY_ID / CDP_API_KEY_SECRET 환경변수를 직접 읽어서
        # 인증된 파실리테이터 설정을 만들어준다. main.py의 load_dotenv()가 먼저
        # 실행되어 이 값들이 이미 os.environ에 들어있어야 한다.
        from cdp.x402 import create_facilitator_config

        logger.info(
            "CDP Facilitator(메인넷, %s)로 x402 결제를 검증/정산합니다.", settings.X402_NETWORK
        )
        return HTTPFacilitatorClient(create_facilitator_config())

    logger.warning(
        "CDP_API_KEY_ID/CDP_API_KEY_SECRET이 설정되지 않아 공개 테스트넷 파실리테이터"
        "(x402.org/facilitator, %s)로 대체합니다. 이 상태로는 실제 메인넷 USDC 결제가 "
        "정산되지 않습니다 - 실서비스 전에는 반드시 CDP Facilitator를 쓰도록 CDP 키를 넣으세요.",
        TESTNET_FALLBACK_NETWORK,
    )
    return HTTPFacilitatorClient(FacilitatorConfig(url="https://x402.org/facilitator"))


def build_resource_server() -> x402ResourceServer:
    """PaymentMiddlewareASGI에 넘길 x402ResourceServer를 조립한다 (앱 시작 시 1회 호출)."""
    server = x402ResourceServer(_build_facilitator_client())
    server.register(ACTIVE_NETWORK, ExactEvmServerScheme())
    return server


def _payment_option(price_usdc: float) -> PaymentOption:
    """
    2026-09 업데이트(차등 요금제): 엔드포인트마다 다른 가격을 매길 수 있도록
    가격을 인자로 받는다. 예전에는 전 라우트가 settings.PRICE_PER_CALL_USDC
    하나만 썼는데, 이제 build_routes()가 라우트별로 settings.PRICE_*_USDC
    값을 넘겨준다.
    """
    return PaymentOption(
        scheme="exact",
        pay_to=settings.RECEIVER_WALLET_ADDRESS,
        price=f"${price_usdc}",
        network=ACTIVE_NETWORK,
    )


def _resource_url(path: str) -> str:
    """PUBLIC_BASE_URL + 라우트 경로 -> Bazaar가 요구하는 절대 URL."""
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}{path}"


def _inline_schema_defs(schema: dict) -> dict:
    """pydantic model_json_schema()가 만든 $defs/$ref를 전부 실제 값으로 풀어서
    (inline) $defs 없는 자기 완결적 스키마로 만든다.

    x402==2.21.0의 declare_discovery_extension() 내부(_create_query_discovery_extension)는
    output.schema를 output_schema["properties"]["example"] 위치에 그대로 병합하는데,
    이러면 pydantic이 스키마 최상위에 넣어둔 "$defs"가 더 이상 최상위가 아니게 되어
    "#/$defs/..." 형태의 $ref가 깨진다("PointerToNowhere" 에러). 실제 결제 테스트에서
    Bazaar가 계속 "invalid discovery configuration"으로 거부한 진짜 원인이 이것으로
    확인됐다(2026-09-03 밤). $ref를 미리 다 풀어버리면 이 문제를 근본적으로 피할 수 있다.
    """
    defs = schema.get("$defs", {})
    if not defs:
        return schema

    def _resolve(node, _seen=frozenset()):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                key = ref.split("/")[-1]
                if key in _seen:
                    return {}
                target = defs.get(key, {})
                merged = {k: v for k, v in node.items() if k != "$ref"}
                return _resolve({**target, **merged}, _seen | {key})
            return {k: _resolve(v, _seen) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [_resolve(item, _seen) for item in node]
        return node

    return _resolve(schema)


def _bazaar_extension(
    *,
    method: str = "GET",
    input_example: dict,
    input_schema: dict,
    output_example=None,
    output_schema=None,
) -> dict:
    """Build the x402 Bazaar discovery extension read by facilitators/indexers.

    2026-09-30 ROOT CAUSE FOUND (superseding the 2026-09-03/09-07 notes below,
    which were based on an incorrect read of the SDK): this function used to
    call the installed `declare_discovery_extension()` with a pre-wrapped
    `input={"type": "http", "method": method, "queryParams": input_example}`.
    Reading the actual installed SDK source
    (x402/extensions/bazaar/resource_service.py) shows that's wrong on two
    counts:

    1. `declare_discovery_extension()` takes the RAW example data as `input`
       (just the query params or body, e.g. `{"query": "example"}`) and wraps
       it itself into a QueryInput/BodyInput model - passing our own
       pre-wrapped dict meant the whole thing got stuffed into the inner
       `queryParams` field, producing the double-nested
       `input.queryParams.{type,method,queryParams}` shape visible in every
       captured payload.
    2. More importantly, which extension TYPE gets built - Query
       (`QueryDiscoveryExtension`, schema restricts `method` to
       `["GET","HEAD","DELETE"]`) vs Body (`BodyDiscoveryExtension`, schema
       restricts `method` to `["POST","PUT","PATCH"]`) - is controlled
       entirely by whether `body_type` is passed, NOT by any `method`
       argument (there isn't one). Since we never passed `body_type`, EVERY
       route - including POST ones - got a Query-type extension whose schema
       hardcodes the GET/HEAD/DELETE enum.

    At request time, `BazaarResourceServerExtension.enrich_declaration()`
    (x402/extensions/bazaar/server.py) injects the REAL HTTP method from the
    live request into `info.input.method` and marks it required in the
    schema, but never touches the enum. So for
    `POST /v1/prediction/hip4-alerts/subscribe` the server was shipping
    `info.input.method = "POST"` alongside a schema that only allows
    GET/HEAD/DELETE for that same field - a self-contradictory
    extensions.bazaar blob. CDP Facilitator's payload-shape validation choked
    on this (surfaced as the confusing top-level "must match one of
    [x402V2PaymentPayload, x402V1PaymentPayload]... requires 'scheme'" error,
    since a malformed `extensions` value made the whole payload fail to match
    either known shape) - confirmed by capturing the real payload sent to CDP
    via the X-Debug-Payload-Sent response header and comparing method="POST"
    hip4-alerts (rejected) against method="GET" macro-dday (accepted, same
    double-nesting quirk, but its method value satisfies the Query schema's
    enum).

    Fix: pass the raw example straight through as `input`, and pass
    `body_type="json"` whenever the route's method is POST/PUT/PATCH so the
    SDK builds the correct Body-type extension (method enum
    ["POST","PUT","PATCH"]) instead of a Query-type one. This also
    incidentally fixes the double-nesting for every route, GET ones included.

    --- superseded notes, kept for history ---
    2026-09-03/09-07: earlier attempts to fix a startup UserWarning
    ("input: 'method' is a required property") by hand-wrapping `input` as
    `{"type","method","queryParams"}`. That warning was real but the fix was
    incomplete - it didn't address the method-enum mismatch above, which only
    started mattering once the first POST route (hip4-alerts/subscribe) was
    added. Do not revert to that hand-wrapped shape.
    """
    if not _HAS_DISCOVERY_HELPER:
        logger.warning(
            "x402.extensions.bazaar.declare_discovery_extension is unavailable - "
            "this route will be served without Bazaar discovery metadata. "
            "'pip install -U x402' should restore it automatically."
        )
        return {}

    output = None
    if output_example is not None or output_schema is not None:
        output = OutputConfig(example=output_example, schema=output_schema)

    is_body_method = method.upper() in ("POST", "PUT", "PATCH")
    return declare_discovery_extension(
        input=input_example,
        input_schema=input_schema,
        body_type="json" if is_body_method else None,
        output=output,
    )


def _make_route_config(*, service_name: str, tags: list[str], icon_url: str | None = None, **kwargs) -> RouteConfig:
    """
    RouteConfig(...)를 만들되, 설치된 x402 SDK 버전이 service_name/tags/icon_url을
    아직 지원하지 않으면(구버전) 그 필드만 조용히 빼고 나머지(결제/데이터 기능에
    필수인 accepts/resource/description/extensions 등)는 정상적으로 채운다 -
    이 세션은 실제 패키지를 설치해 확인할 네트워크 접근이 없었기 때문에 방어적으로
    작성했다. 지원되면 자동으로 살아나고, 지원 안 되면 경고 로그만 남기고 서버는
    정상 기동한다.
    """
    metadata = {"service_name": service_name, "tags": tags}
    if icon_url:
        metadata["icon_url"] = icon_url
    supported_metadata = {k: v for k, v in metadata.items() if k in _ROUTECONFIG_FIELD_NAMES}
    dropped = sorted(set(metadata) - set(supported_metadata))
    if dropped:
        logger.warning(
            "설치된 x402 SDK의 RouteConfig가 %s 필드를 지원하지 않아 제외했습니다. "
            "'pip install -U x402'로 업그레이드하면 Bazaar 카탈로그에 서비스명/태그가 노출됩니다.",
            dropped,
        )
    return RouteConfig(**kwargs, **supported_metadata)


def build_routes(
    dump_risk_enabled: bool, kimchi_alert_enabled: bool = False, hip4_events_enabled: bool = False
) -> dict[str, RouteConfig]:
    """
    PaymentMiddlewareASGI에 넘길 라우트별 결제 스펙 + Bazaar 노출 메타데이터.
    여기 등록된 "METHOD /path" 조합만 결제가 필요해지고, 등록되지 않은 라우트는
    미들웨어를 그냥 통과한다 - dump_risk_enabled=False일 때 dump-risk를 이 dict에서
    빼두면, 그 요청은 결제 검사 없이 바로 핸들러로 가서 (온체인/DropsTab) 데이터를
    무료로 내보낸다 (main.py/app/logic.py의 dump-risk 재설계 참고).

    kimchi_alert_enabled도 동일한 패턴 (2026-09-19 추가) - 제미나이 PMF 진단
    (claude/gemini-pmf-diagnosis-2026-09-19.md) 결과 kimchi-alert가 도그푸딩
    봇의 실거래 전략으로 단 한 번도 전환되지 못한 실사용 신호가 확인되어,
    기본값 False(무료 온보딩 엔드포인트)로 전환한다 - 유료 핵심 자산인 보안
    3종(token_risk/contract_health_audit/token_diagnostic)에 포지셔닝을 집중.

    각 라우트의 output_schema는 app/schemas.py의 Pydantic 모델에서 그대로 뽑아써서
    (model_json_schema()), Bazaar/OpenAPI에 노출되는 스펙이 실제 응답 모양과
    어긋나지 않게 한다 - Pydantic v2 기본 $ref는 "#/$defs/..." 형태라 Bazaar 문서가
    금지하는 외부 참조($ref가 "#"로 시작하지 않는 경우)에 해당하지 않는다.

    ## 차등 요금제 (Tiered Pricing, 2026-09)
    라우트마다 별도의 PaymentOption을 만들어서 서로 다른 가격을 매긴다 - 대체
    가능한 단순 유틸리티(ai-markdown)는 싸게, 어디서나 못 구하는 핵심 알파
    데이터(dump-risk)는 비싸게. 실제 단가는 app/config.py의
    PRICE_KIMCHI_ALERT_USDC / PRICE_AI_MARKDOWN_USDC / PRICE_DUMP_RISK_USDC로
    코드 수정 없이 .env에서 조정 가능하다.
    """
    kimchi_option = _payment_option(settings.PRICE_KIMCHI_ALERT_USDC)
    ai_markdown_option = _payment_option(settings.PRICE_AI_MARKDOWN_USDC)
    dump_risk_option = _payment_option(settings.PRICE_DUMP_RISK_USDC)
    token_risk_option = _payment_option(settings.PRICE_TOKEN_RISK_USDC)
    contract_health_option = _payment_option(settings.PRICE_CONTRACT_HEALTH_USDC)
    token_prescreen_option = _payment_option(settings.PRICE_TOKEN_PRESCREEN_USDC)
    token_authenticity_option = _payment_option(settings.PRICE_TOKEN_AUTHENTICITY_USDC)
    funding_rate_option = _payment_option(settings.PRICE_FUNDING_RATE_USDC)
    spot_ohlcv_option = _payment_option(settings.PRICE_MARKET_SPOT_OHLCV_USDC)
    funding_apr_option = _payment_option(settings.PRICE_FUNDING_APR_USDC)
    dex_slippage_option = _payment_option(settings.PRICE_DEX_SLIPPAGE_USDC)
    arb_spread_option = _payment_option(settings.PRICE_ARB_SPREAD_USDC)
    whale_audit_option = _payment_option(settings.PRICE_WHALE_AUDIT_USDC)
    token_diagnostic_option = _payment_option(settings.PRICE_TOKEN_DIAGNOSTIC_USDC)
    neg_risk_arbitrage_option = _payment_option(settings.PRICE_NEG_RISK_ARBITRAGE_USDC)
    exit_capacity_audit_option = _payment_option(settings.PRICE_EXIT_CAPACITY_AUDIT_USDC)
    order_split_guide_option = _payment_option(settings.PRICE_ORDER_SPLIT_GUIDE_USDC)
    bid_ask_spread_pct_option = _payment_option(settings.PRICE_BID_ASK_SPREAD_PCT_USDC)
    orderbook_imbalance_ratio_option = _payment_option(settings.PRICE_ORDERBOOK_IMBALANCE_RATIO_USDC)
    liquidity_depth_after_haircut_option = _payment_option(
        settings.PRICE_LIQUIDITY_DEPTH_AFTER_HAIRCUT_USDC
    )
    hip4_snapshot_option = _payment_option(settings.PRICE_HIP4_SNAPSHOT_USDC)
    hip4_price_ladder_option = _payment_option(settings.PRICE_HIP4_PRICE_LADDER_USDC)
    hip4_events_subscribe_option = _payment_option(settings.PRICE_HIP4_EVENTS_SUBSCRIBE_USDC)
    cycle_compare_option = _payment_option(settings.PRICE_CYCLE_COMPARE_USDC)
    risk_btc_range_option = _payment_option(settings.PRICE_RISK_BTC_RANGE_USDC)
    oracle_gap_option = _payment_option(settings.PRICE_ORACLE_GAP_USDC)

    # 2026-10-18 저가 티어 실험 - app/config.py의 "2026-10-18 저가 티어" 섹션 참고.
    funding_rate_value_option = _payment_option(settings.PRICE_FUNDING_RATE_VALUE_USDC)
    oracle_gap_bp_option = _payment_option(settings.PRICE_ORACLE_GAP_BP_USDC)
    hip4_price_option = _payment_option(settings.PRICE_HIP4_PRICE_USDC)
    hip4_mispricing_option = _payment_option(settings.PRICE_HIP4_MISPRICING_USDC)

    # 2026-10-18 Engineering Precision Backlog 3/4 - Polymarket 동적 수수료율 /
    # Polymarket용 internal_mispricing 확장.
    polymarket_fee_estimate_option = _payment_option(settings.PRICE_POLYMARKET_FEE_ESTIMATE_USDC)
    polymarket_mispricing_option = _payment_option(settings.PRICE_POLYMARKET_MISPRICING_USDC)
    polymarket_search_option = _payment_option(settings.PRICE_POLYMARKET_SEARCH_USDC)
    token_search_option = _payment_option(settings.PRICE_TOKEN_SEARCH_USDC)

    macro_dday_option = _payment_option(settings.PRICE_MACRO_DDAY_USDC)
    routes: dict[str, RouteConfig] = {
        "GET /v1/calendar/macro-dday": _make_route_config(
            accepts=[macro_dday_option],
            mime_type="application/json",
            description=(
                "Static 2026 macro calendar - countdown to the nearest FOMC rate "
                "decision, US CPI, or US Employment Situation (NFP) release, with "
                "impact tags and the next few upcoming events. No live external API "
                "call is made; dates are pre-loaded from official Fed/BLS schedules. "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/calendar/macro-dday"),
            extensions=_bazaar_extension(
                input_example={},
                input_schema={"type": "object", "properties": {}, "required": []},
                output_example=MACRO_DDAY_EXAMPLE,
                output_schema=_inline_schema_defs(MacroDdayResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Macro Calendar",
            tags=["macro", "calendar", "fomc", "cpi", "nfp"],
        ),
        "GET /v1/tools/ai-markdown": _make_route_config(
            accepts=[ai_markdown_option],
            mime_type="application/json",
            description=(
                "Convert any webpage URL into clean, ad-free Markdown text "
                "optimized for LLM context windows. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/tools/ai-markdown"),
            extensions=_bazaar_extension(
                input_example={"url": "https://example.com"},
                input_schema={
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
                output_example=MARKDOWN_EXAMPLE,
                output_schema=_inline_schema_defs(MarkdownResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline AI Markdown",
            tags=["ai-tools", "web-scraping", "markdown", "llm"],
        ),
        "GET /v1/security/token-risk": _make_route_config(
            accepts=[token_risk_option],
            mime_type="application/json",
            description=(
                "GoPlus/Honeypot.is-backed token security check - honeypot flag, "
                "buy/sell tax, mintability, and ownership renouncement for a given "
                "contract address. A pre-trade safety check a bot runs before it "
                "buys. Screening many candidates? Run the cheaper token-prescreen "
                "first to drop obvious fails. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/security/token-risk"),
            extensions=_bazaar_extension(
                input_example={
                    "chain_id": 8453,
                    "contract_address": "0x4200000000000000000000000000000000000006",
                },
                input_schema={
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
                output_example=TOKEN_RISK_EXAMPLE,
                output_schema=_inline_schema_defs(TokenRiskResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Token Risk Scanner",
            tags=["crypto", "security", "honeypot", "token-risk", "pre-trade-signal"],
        ),
        "GET /v1/security/contract-health-audit": _make_route_config(
            accepts=[contract_health_option],
            mime_type="application/json",
            description=(
                "LP (liquidity pool) lock/burn audit reusing the same GoPlus data as "
                "token-risk - checks whether liquidity is locked, burned, or freely "
                "held by a single wallet, a rug-pull signal token-risk does not cover. "
                "No qualitative judgment, only GoPlus's own lock/burn numbers. For a "
                "cheaper liquidity+LP-lock-only pre-filter, see token-prescreen. Paid "
                "in USDC on Base."
            ),
            resource=_resource_url("/v1/security/contract-health-audit"),
            extensions=_bazaar_extension(
                input_example={
                    "chain_id": 8453,
                    "contract_address": "0x532f27101965dd16442e59d40670faf5ebb142e",
                },
                input_schema={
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
                output_example=CONTRACT_HEALTH_EXAMPLE,
                output_schema=_inline_schema_defs(ContractHealthAuditResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Contract Health Audit",
            tags=["crypto", "security", "liquidity", "lp-lock"],
        ),
        "GET /v1/security/token-prescreen": _make_route_config(
            accepts=[token_prescreen_option],
            mime_type="application/json",
            description=(
                "Cheap first-pass filter for batch-screening candidates before paying "
                "for a full check: combines GoPlus LP lock/burn status (same call as "
                "contract-health-audit) with GeckoTerminal top-pool USD liquidity (same "
                "source as dex-liquidity-slippage). No honeypot/tax check and no "
                "detailed LP-holder breakdown - use token-risk / contract-health-audit "
                "for that. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/security/token-prescreen"),
            extensions=_bazaar_extension(
                input_example={
                    "chain_id": 8453,
                    "contract_address": "0x532f27101965dd16442e59d40670faf5ebb142e",
                },
                input_schema={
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
                output_example=TOKEN_PRESCREEN_EXAMPLE,
                output_schema=_inline_schema_defs(TokenPrescreenResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Token Prescreen",
            tags=["crypto", "security", "liquidity", "low-cost", "pre-filter"],
        ),
        "GET /v1/security/token-authenticity": _make_route_config(
            accepts=[token_authenticity_option],
            mime_type="application/json",
            description=(
                "Flags contracts impersonating a known mainstream asset (e.g. a fake "
                "USDC), using GoPlus's fake_token/trust_list/honeypot_with_same_creator "
                "fields (same call as token-risk/contract-health-audit/token-prescreen, "
                "no extra upstream cost). flagged_as_counterfeit=false is not proof of "
                "authenticity - only that GoPlus found no flag. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/security/token-authenticity"),
            extensions=_bazaar_extension(
                input_example={
                    "chain_id": 8453,
                    "contract_address": "0x4fbeb3fe0f3131efc089bb4094618e5cfaf906f4",
                },
                input_schema={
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
                output_example=TOKEN_AUTHENTICITY_EXAMPLE,
                output_schema=_inline_schema_defs(TokenAuthenticityResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Token Authenticity",
            tags=["crypto", "security", "impersonator", "low-cost"],
        ),
        "GET /v1/security/token-diagnostic": _make_route_config(
            accepts=[token_diagnostic_option],
            mime_type="application/json",
            description=(
                "Single-call combined pre-trade security check - runs token-risk and "
                "contract-health-audit in parallel against the same GoPlus data and "
                "returns both, plus a deduped union of risk_flags. No composite score "
                "or letter grade is computed - every field is copied unchanged from "
                "the two underlying checks. Screening many candidates at once? Run "
                "the cheaper token-prescreen first. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/security/token-diagnostic"),
            extensions=_bazaar_extension(
                input_example={
                    "chain_id": 8453,
                    "contract_address": "0x4200000000000000000000000000000000000006",
                },
                input_schema={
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
                output_example=TOKEN_DIAGNOSTIC_EXAMPLE,
                output_schema=_inline_schema_defs(TokenDiagnosticResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Token Diagnostic",
            tags=["crypto", "security", "diagnostic", "no-score", "pre-trade-signal"],
        ),
        "GET /v1/derivatives/funding-rate": _make_route_config(
            accepts=[funding_rate_option],
            mime_type="application/json",
            description=(
                "Bybit (primary) / Binance (fallback) perpetual futures funding rate - "
                "the key signal for long/short crowding that traders use to time or hedge "
                "positions before the next funding settlement. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/derivatives/funding-rate"),
            extensions=_bazaar_extension(
                input_example={"symbol": "BTC"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                        }
                    },
                    "required": ["symbol"],
                },
                output_example=FUNDING_RATE_EXAMPLE,
                output_schema=_inline_schema_defs(FundingRateResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Funding Rate",
            tags=["crypto", "derivatives", "funding-rate"],
        ),
        "GET /v1/market/spot-ohlcv": _make_route_config(
            accepts=[spot_ohlcv_option],
            mime_type="application/json",
            description=(
                "General-purpose spot price + OHLCV candle history for any symbol - "
                "Bybit spot klines (primary), falling back to Coinbase Exchange public "
                "candles. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/market/spot-ohlcv"),
            extensions=_bazaar_extension(
                input_example={"symbol": "BTC", "interval": "1d", "limit": 100},
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                        },
                        "interval": {
                            "type": "string",
                            "description": "One of '1h', '6h', '1d' (default '1d').",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max candles to return, 1-300 (default 100).",
                        },
                    },
                    "required": ["symbol"],
                },
                output_example=MARKET_SPOT_OHLCV_EXAMPLE,
                output_schema=_inline_schema_defs(MarketSpotOhlcvResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Spot OHLCV",
            tags=["crypto", "market", "price", "ohlcv", "time-series"],
        ),
        "GET /v1/derivatives/funding-rate-value": _make_route_config(
            accepts=[funding_rate_value_option],
            mime_type="application/json",
            description=(
                "Cheapest-tier thin wrapper around funding-rate - just the funding rate "
                "number (decimal and percentage), no mark/index price or open interest. "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/derivatives/funding-rate-value"),
            extensions=_bazaar_extension(
                input_example={"symbol": "BTC"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                        }
                    },
                    "required": ["symbol"],
                },
                output_example=FUNDING_RATE_VALUE_EXAMPLE,
                output_schema=_inline_schema_defs(FundingRateValueResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Funding Rate Value",
            tags=["crypto", "derivatives", "funding-rate", "low-cost", "chain-lookup"],
        ),
        "GET /v1/market/oracle-gap": _make_route_config(
            accepts=[oracle_gap_option],
            mime_type="application/json",
            description=(
                "Hyperliquid perpetual mid price's gap from its oracle/mark price, in basis "
                "points - the exposure a protocol pricing off the raw mid (instead of "
                "mark/oracle) carries, as the 2026-10-10 Papertrade incident on HyperEVM "
                "showed. elevated is a fixed-threshold flag, not a manipulation "
                "determination. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/market/oracle-gap"),
            extensions=_bazaar_extension(
                input_example={"coin": "ETH"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "coin": {
                            "type": "string",
                            "description": "Hyperliquid perpetual ticker, e.g. ETH or BTC.",
                        }
                    },
                    "required": ["coin"],
                },
                output_example=ORACLE_GAP_EXAMPLE,
                output_schema=_inline_schema_defs(OracleGapResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Oracle Gap",
            tags=["crypto", "derivatives", "hyperliquid", "manipulation-risk", "low-cost"],
        ),
        "GET /v1/market/oracle-gap-bp": _make_route_config(
            accepts=[oracle_gap_bp_option],
            mime_type="application/json",
            description=(
                "Cheapest-tier thin wrapper around oracle-gap - just the mid/mark vs "
                "oracle bp gap numbers and the elevated flag, no absolute prices. Paid "
                "in USDC on Base."
            ),
            resource=_resource_url("/v1/market/oracle-gap-bp"),
            extensions=_bazaar_extension(
                input_example={"coin": "ETH"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "coin": {
                            "type": "string",
                            "description": "Hyperliquid perpetual ticker, e.g. ETH or BTC.",
                        }
                    },
                    "required": ["coin"],
                },
                output_example=ORACLE_GAP_BP_EXAMPLE,
                output_schema=_inline_schema_defs(OracleGapBpResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Oracle Gap (bp only)",
            tags=["crypto", "derivatives", "hyperliquid", "low-cost", "chain-lookup"],
        ),
        "GET /v1/derivatives/funding-apr-matrix": _make_route_config(
            accepts=[funding_apr_option],
            mime_type="application/json",
            description=(
                "Annualizes the current perpetual funding rate into an APR, flags which "
                "side (SHORT or LONG perp) currently collects funding, and computes "
                "carry-trade breakeven days against an assumed round-trip trading cost. "
                "Pure calculation on top of funding-rate data. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/derivatives/funding-apr-matrix"),
            extensions=_bazaar_extension(
                input_example={"symbol": "BTC", "assumed_round_trip_cost_pct": 0.2},
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Ticker symbol, e.g. BTC, ETH, or BTCUSDT.",
                        },
                        "assumed_round_trip_cost_pct": {
                            "type": "number",
                            "description": (
                                "Combined entry+exit trading fee percentage across both "
                                "the spot and perpetual legs. Defaults to 0.2."
                            ),
                        },
                    },
                    "required": ["symbol"],
                },
                output_example=FUNDING_APR_EXAMPLE,
                output_schema=_inline_schema_defs(FundingAprMatrixResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Funding APR Matrix",
            tags=["crypto", "derivatives", "funding-rate", "carry-trade"],
        ),
        "GET /v1/dex/liquidity-slippage": _make_route_config(
            accepts=[dex_slippage_option],
            mime_type="application/json",
            description=(
                "GeckoTerminal-backed DEX pool liquidity and estimated trade slippage, "
                "plus fixed $1k/$5k/$10k slippage_tiers for at-a-glance depth checks - "
                "size a trade or compare pools before swapping, with a clearly-flagged "
                "constant-product approximation model. Also flags whether a direct "
                "USD-stablecoin pool exists for the token, so you know before swapping "
                "if a multi-hop route would be needed. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/dex/liquidity-slippage"),
            extensions=_bazaar_extension(
                input_example={
                    "network": "base",
                    "token_address": "0x4200000000000000000000000000000000000006",
                    "trade_size_usd": 10000,
                },
                input_schema={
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
                output_example=DEX_SLIPPAGE_EXAMPLE,
                output_schema=_inline_schema_defs(DexSlippageResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline DEX Slippage",
            tags=["crypto", "dex", "liquidity", "slippage"],
        ),
        "GET /v1/arb/spread-matrix": _make_route_config(
            accepts=[arb_spread_option],
            mime_type="application/json",
            description=(
                "CEX-DEX arbitrage spread calculator - compares a global reference price "
                "(Coinbase spot, CoinGecko fallback) against a DEX pool price and returns "
                "gross/net spread and an is_profitable flag after an assumed gas cost. "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/arb/spread-matrix"),
            extensions=_bazaar_extension(
                input_example={
                    "symbol": "SUI",
                    "network": "base",
                    "token_address": "0x0000000000000000000000000000000000000000",
                    "trade_size_usd": 1000,
                },
                input_schema={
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
                output_example=ARB_SPREAD_EXAMPLE,
                output_schema=_inline_schema_defs(ArbSpreadResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Arb Spread",
            tags=["crypto", "arbitrage", "cex", "dex"],
        ),
        "GET /v1/derivatives/whale-position-audit": _make_route_config(
            accepts=[whale_audit_option],
            mime_type="application/json",
            description=(
                "Audit a Hyperliquid wallet address you already know: every open "
                "perpetual position with side, size, leverage, unrealized PnL, "
                "liquidation price, and distance-to-liquidation percentage. Does not "
                "discover or rank wallets - Hyperliquid's public API has no leaderboard "
                "endpoint, so this only audits an address you supply. Paid in USDC on "
                "Base."
            ),
            resource=_resource_url("/v1/derivatives/whale-position-audit"),
            extensions=_bazaar_extension(
                input_example={"address": "0x31ca8395cf837de08b24da3f660e77761dfb974"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "address": {
                            "type": "string",
                            "description": "Hyperliquid/EVM wallet address to audit (0x...).",
                        },
                    },
                    "required": ["address"],
                },
                output_example=WHALE_AUDIT_EXAMPLE,
                output_schema=_inline_schema_defs(WhalePositionAuditResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Whale Position Audit",
            tags=["crypto", "derivatives", "hyperliquid", "risk"],
        ),
        "GET /v1/prediction/neg-risk-arbitrage": _make_route_config(
            accepts=[neg_risk_arbitrage_option],
            mime_type="application/json",
            description=(
                "Detect basket arbitrage in a Polymarket neg-risk (mutually-exclusive, "
                "multi-outcome) event - since a full YES basket across all outcomes "
                "always settles to exactly $1, a basket price away from $1 is a near "
                "risk-free edge. Also computes buy/sell_basket_capacity_shares, the "
                "actual liquidity-bottleneck size executable right now, so this is not "
                "just a top-of-book mirage. Polymarket only (Kalshi's Data ToS forbids "
                "this use of their data). Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/neg-risk-arbitrage"),
            extensions=_bazaar_extension(
                input_example={"event_slug": "presidential-election-winner-2028"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "event_slug": {
                            "type": "string",
                            "description": "Polymarket event slug, from the event's URL on polymarket.com.",
                        },
                        "assumed_round_trip_cost_pct": {
                            "type": "number",
                            "description": (
                                "Estimated all-in cost (Polygon gas for the neg-risk adapter's "
                                "convert call, taker fees, slippage buffer) as a percentage of "
                                "$1 basket notional. Defaults to 1.5."
                            ),
                        },
                        "max_slippage_pct": {
                            "type": "number",
                            "description": (
                                "How far past each leg's best price to walk the book when "
                                "sizing executable basket capacity. Defaults to 1.0."
                            ),
                        },
                        "min_net_edge_pct": {
                            "type": "number",
                            "description": (
                                "Minimum net edge (% of $1 basket notional) required to flag "
                                "arbitrage_viable: true. Defaults to 1.0."
                            ),
                        },
                    },
                    "required": ["event_slug"],
                },
                output_example=NEG_RISK_ARBITRAGE_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionNegRiskArbitrageResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Neg-Risk Arbitrage",
            tags=["prediction-market", "polymarket", "arbitrage"],
        ),
        "GET /v1/prediction/exit-capacity-audit": _make_route_config(
            accepts=[exit_capacity_audit_option],
            mime_type="application/json",
            description=(
                "Pre-trade liquidity check: walk a single Polymarket outcome's live order "
                "book to determine how much of a given position size can actually be "
                "filled right now, at what average price, and with how much price impact "
                "versus the best quote. Accepts either a raw token_id or a market_slug "
                "(+ outcome) to resolve it automatically - exact slug only, no fuzzy "
                "keyword search. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/exit-capacity-audit"),
            extensions=_bazaar_extension(
                input_example={
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                    "position_size_shares": 500,
                    "side": "sell",
                },
                input_schema={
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
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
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
                output_example=EXIT_CAPACITY_AUDIT_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionExitCapacityAuditResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Exit Capacity Audit",
            tags=["prediction-market", "polymarket", "liquidity", "pre-trade-signal"],
        ),
        # 2026-10-18 Phase 2 (architecture-roadmap.md "TWAP/VWAP Metrics"), Wave 2
        # 동결 해제 후 두 번째 신규 유료 엔드포인트: exit-capacity-audit과 같은
        # 오더북 조회/파싱 헬퍼를 재사용 - 신규 업스트림 호출 없음. 단일 스냅샷
        # 계산이라 클립 간 호가창 리필 여부는 모른다는 caveat을 notice에 명시.
        "GET /v1/prediction/order-split-guide": _make_route_config(
            accepts=[order_split_guide_option],
            mime_type="application/json",
            description=(
                "Walks a Polymarket outcome's live order book to recommend how many "
                "clips to split a large position into, so each clip's own price "
                "impact stays at or under `max_price_impact_pct_per_slice` (default "
                "1.0%). Also returns `full_size_price_impact_pct` - the baseline "
                "impact if filled in one shot right now, for comparison. "
                "Single-snapshot calculation - does not know whether the book "
                "refills between clips. Accepts either a raw token_id or a "
                "market_slug (+ outcome). Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/order-split-guide"),
            extensions=_bazaar_extension(
                input_example={
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                    "position_size_shares": 2000,
                    "side": "sell",
                    "max_price_impact_pct_per_slice": 1.0,
                },
                input_schema={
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
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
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
                output_example=ORDER_SPLIT_GUIDE_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionOrderSplitGuideResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Order Split Guide",
            tags=["prediction-market", "polymarket", "liquidity", "pre-trade-signal"],
        ),
        # 2026-10-18 Phase 3 "Pre-Flight Quantitative Risk Metrics" (3종), Wave 2
        # 동결 해제 후 세 번째 신규 유료 엔드포인트 묶음. 전부 exit-capacity-audit
        # 과 같은 오더북 조회/파싱 헬퍼 재사용 - 신규 업스트림 호출 없음. 정성적
        # 판정 필드 없음 - architecture-roadmap.md 원칙 1과 일치. 실시간 호가
        # 조작(Spoofing) "감지"는 스코프 밖.
        "GET /v1/prediction/bid-ask-spread-pct": _make_route_config(
            accepts=[bid_ask_spread_pct_option],
            mime_type="application/json",
            description=(
                "Cheap tier - a single Polymarket outcome's live top-of-book bid/ask "
                "spread as a percentage of mid_price. Not a liquidity or "
                "executability measure (use exit_capacity_audit/order_split_guide "
                "for that). Accepts either a raw token_id or a market_slug "
                "(+ outcome). Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/bid-ask-spread-pct"),
            extensions=_bazaar_extension(
                input_example={
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                },
                input_schema={
                    "type": "object",
                    "properties": {
                        "token_id": {
                            "type": "string",
                            "description": "The outcome's CLOB token_id / asset_id, if already known.",
                        },
                        "market_slug": {
                            "type": "string",
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
                        },
                        "outcome": {
                            "type": "string",
                            "description": "\"yes\" (default) or \"no\" - which side to resolve when using market_slug.",
                        },
                    },
                    "required": [],
                },
                output_example=BID_ASK_SPREAD_PCT_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionBidAskSpreadPctResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Bid/Ask Spread",
            tags=["prediction-market", "polymarket", "liquidity", "pre-trade-signal"],
        ),
        "GET /v1/prediction/orderbook-imbalance-ratio": _make_route_config(
            accepts=[orderbook_imbalance_ratio_option],
            mime_type="application/json",
            description=(
                "A single Polymarket outcome's bid-side vs ask-side order-book depth "
                "ratio, summed within `depth_band_pct` (default 5.0%) of each side's "
                "own best quote. 0.5 = balanced, closer to 1.0 = bid-side depth "
                "dominant, closer to 0.0 = ask-side dominant. A descriptive statistic "
                "only - not a prediction of price direction. Accepts either a raw "
                "token_id or a market_slug (+ outcome). Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/orderbook-imbalance-ratio"),
            extensions=_bazaar_extension(
                input_example={
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                    "depth_band_pct": 5.0,
                },
                input_schema={
                    "type": "object",
                    "properties": {
                        "token_id": {
                            "type": "string",
                            "description": "The outcome's CLOB token_id / asset_id, if already known.",
                        },
                        "market_slug": {
                            "type": "string",
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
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
                output_example=ORDERBOOK_IMBALANCE_RATIO_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionOrderbookImbalanceRatioResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Orderbook Imbalance Ratio",
            tags=["prediction-market", "polymarket", "liquidity", "pre-trade-signal"],
        ),
        "GET /v1/prediction/liquidity-depth-after-haircut": _make_route_config(
            accepts=[liquidity_depth_after_haircut_option],
            mime_type="application/json",
            description=(
                "A single Polymarket outcome's executable depth within "
                "`max_price_impact_pct` (default 5.0%) of the best quote, both before "
                "and after discounting the top-of-book level's size by `haircut_pct` "
                "(default 10.0%) to model best-quote cancellation risk. Does not "
                "detect or flag spoofing. Accepts either a raw token_id or a "
                "market_slug (+ outcome). Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/liquidity-depth-after-haircut"),
            extensions=_bazaar_extension(
                input_example={
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                    "side": "sell",
                    "haircut_pct": 10.0,
                    "max_price_impact_pct": 5.0,
                },
                input_schema={
                    "type": "object",
                    "properties": {
                        "token_id": {
                            "type": "string",
                            "description": "The outcome's CLOB token_id / asset_id, if already known.",
                        },
                        "market_slug": {
                            "type": "string",
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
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
                output_example=LIQUIDITY_DEPTH_AFTER_HAIRCUT_EXAMPLE,
                output_schema=_inline_schema_defs(
                    PredictionLiquidityDepthAfterHaircutResponse.model_json_schema()
                ),
            ),
            service_name="AlphaPipeline Liquidity Depth After Haircut",
            tags=["prediction-market", "polymarket", "liquidity", "pre-trade-signal"],
        ),
        "GET /v1/prediction/polymarket-fee-estimate": _make_route_config(
            accepts=[polymarket_fee_estimate_option],
            mime_type="application/json",
            description=(
                "Polymarket's own taker fee (shares * fee_rate * price * (1-price), the "
                "official bell-curve formula) for a hypothetical fill, in USDC. fee_rate is "
                "read live from Polymarket's own GET /fee-rate for the exact token_id - "
                "never hardcoded, since category rates have changed before. Omit price to "
                "use the live best book quote. Accepts token_id or market_slug (+outcome). "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/polymarket-fee-estimate"),
            extensions=_bazaar_extension(
                input_example={
                    "shares": 100.0,
                    "market_slug": "will-btc-hit-150k-by-2028",
                    "outcome": "yes",
                    "side": "sell",
                },
                input_schema={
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
                            "description": (
                                "Exact Polymarket market slug, used to resolve token_id "
                                "automatically when not already known."
                            ),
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
                            "description": "Hypothetical fill price (0-1 exclusive). Omit to use the live best book quote for `side`.",
                        },
                    },
                    "required": ["shares"],
                },
                output_example=POLYMARKET_FEE_ESTIMATE_EXAMPLE,
                output_schema=_inline_schema_defs(
                    PredictionPolymarketFeeEstimateResponse.model_json_schema()
                ),
            ),
            service_name="AlphaPipeline Polymarket Fee Estimate",
            tags=["prediction-market", "polymarket", "fees", "pre-trade-signal"],
        ),
        "GET /v1/prediction/polymarket-mispricing": _make_route_config(
            accepts=[polymarket_mispricing_option],
            mime_type="application/json",
            description=(
                "Monotonicity check across Polymarket markets YOU assert already share the "
                "same settlement condition (same underlying/expiry) - higher strike must not "
                "be priced above a lower strike. Does NOT verify settlement-condition "
                "equivalence itself (Polymarket's API has no safe field for that - see "
                "response notice). Accepts token_ids or market_slugs(+outcomes). Not "
                "investment advice. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/polymarket-mispricing"),
            extensions=_bazaar_extension(
                input_example={
                    "strikes": [100000, 110000],
                    "market_slugs": ["btc-above-100k-2026", "btc-above-110k-2026"],
                },
                input_schema={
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
                output_example=POLYMARKET_MISPRICING_EXAMPLE,
                output_schema=_inline_schema_defs(
                    PredictionPolymarketMispricingResponse.model_json_schema()
                ),
            ),
            service_name="AlphaPipeline Polymarket Mispricing",
            tags=["prediction-market", "polymarket", "arbitrage", "pre-trade-signal"],
        ),
        "GET /v1/prediction/polymarket-search": _make_route_config(
            accepts=[polymarket_search_option],
            mime_type="application/json",
            description=(
                "Keyword search over Polymarket events/markets (Gamma API full-text search) - returns event_slug/market_slug/token_id/outcomes/prices for active, unresolved markets only. Use when you don't already know the slug needed by the other Polymarket tools. Approximate text matching, not exact. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/polymarket-search"),
            extensions=_bazaar_extension(
                input_example={"query": "bitcoin price december", "limit": 5},
                input_schema={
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
                output_example=POLYMARKET_SEARCH_EXAMPLE,
                output_schema=_inline_schema_defs(
                    PredictionPolymarketSearchResponse.model_json_schema()
                ),
            ),
            service_name="AlphaPipeline Polymarket Search",
            tags=["prediction-market", "polymarket", "search", "discovery"],
        ),
        "GET /v1/dex/token-search": _make_route_config(
            accepts=[token_search_option],
            mime_type="application/json",
            description=(
                "Symbol/name search for DEX token and pool addresses (GeckoTerminal) - returns network, chain_id, pool_address and base/quote token contract addresses so you can feed them straight into dex.liquidity_slippage or security.* tools without already knowing the address. Sorted by liquidity (not search relevance) to surface the real pool over ticker-squatting scam tokens. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/dex/token-search"),
            extensions=_bazaar_extension(
                input_example={"query": "PEPE", "network": "base", "limit": 5},
                input_schema={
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
                output_example=TOKEN_SEARCH_EXAMPLE,
                output_schema=_inline_schema_defs(
                    DexTokenSearchResponse.model_json_schema()
                ),
            ),
            service_name="AlphaPipeline Token Search",
            tags=["dex", "token", "search", "discovery"],
        ),
        "GET /v1/prediction/hip4-snapshot": _make_route_config(
            accepts=[hip4_snapshot_option],
            mime_type="application/json",
            # 2026-09-30 ROOT CAUSE FOUND: CDP Facilitator's verify() rejection
            # ("'paymentPayload' is invalid: must match one of
            # [x402V2PaymentPayload, x402V1PaymentPayload]...") that looked
            # like a payload-shape bug was actually a resource.description
            # length limit (measured empirically: every route that ever
            # settled successfully had a description <= 458 chars; every
            # route/clone that failed, across 10 rounds of isolation testing
            # covering extensions, tags, service_name, price, path prefix,
            # and specific wording, had a description >= 635 chars - CDP
            # likely enforces a max around 500). This description was
            # rewritten short (<= 500 chars) to fix it - keep it that way.
            description=(
                "Real-time pre-trade signal: a probability snapshot of Hyperliquid's HIP-4 "
                "prediction markets - crypto price binaries, sports outcomes, tournament "
                "winners, Fed rate decisions, and more. Fields are parsed verbatim from "
                "Hyperliquid, so new market types appear automatically. Optional template/"
                "underlying filters narrow the result; limit caps rows (max 500). Subscribe "
                "to webhook alerts via GET /v1/prediction/hip4-alerts/subscribe. Paid in "
                "USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/hip4-snapshot"),
            extensions=_bazaar_extension(
                input_example={"underlying": "BTC"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "template": {
                            "type": "string",
                            "description": (
                                "Optional substring filter on the market's template name "
                                "(e.g. 'sportsContestWinner', 'priceBinary', "
                                "'policyRateDecision')."
                            ),
                        },
                        "underlying": {
                            "type": "string",
                            "description": (
                                "Optional asset symbol filter for crypto markets (e.g. "
                                "'BTC', 'ETH', 'SOL', 'HYPE')."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max rows per list (standalone_markets / grouped_questions each). Defaults to 100, max 500.",
                        },
                    },
                    "required": [],
                },
                output_example=HIP4_SNAPSHOT_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionHip4SnapshotResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline HIP-4 Snapshot",
            tags=["prediction-market", "hyperliquid", "hip4", "pre-trade-signal"],
        ),
        # 2026-10-01: hip4_snapshot의 캐시된 두 무료 API를 재사용하는 파생 뷰라
        # 신규 업스트림 의존성이 없다 - app/logic.py의 get_hip4_price_ladder()
        # 모듈 docstring 참고. description은 반드시 ~450자 미만으로 유지할 것
        # (2026-09-30 CDP 설명문 길이 제한 버그 - 위 hip4-snapshot 주석 참고).
        "GET /v1/prediction/hip4-price-ladder": _make_route_config(
            accepts=[hip4_price_ladder_option],
            mime_type="application/json",
            description=(
                "Price ladder for Hyperliquid HIP-4 'above $X' price-binary markets: "
                "same-underlying outcomes sorted by strike, each with its live Yes "
                "probability. Reuses hip4-snapshot's cached data - no new upstream call. "
                "No volume field (Hyperliquid doesn't expose one for HIP-4). Required "
                "`underlying` (e.g. BTC, ETH, SOL, HYPE); optional `limit` (max 500). "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/hip4-price-ladder"),
            extensions=_bazaar_extension(
                input_example={"underlying": "BTC"},
                input_schema={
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
                output_example=HIP4_PRICE_LADDER_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionHip4PriceLadderResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline HIP-4 Price Ladder",
            tags=["prediction-market", "hyperliquid", "hip4", "pre-trade-signal"],
        ),
        "GET /v1/prediction/hip4-price": _make_route_config(
            accepts=[hip4_price_option],
            mime_type="application/json",
            description=(
                "Cheapest-tier thin wrapper around hip4-price-ladder - a single rung's "
                "Yes probability (the closest strike to the one requested), not the full "
                "ladder. Required `underlying` and `strike`. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/hip4-price"),
            extensions=_bazaar_extension(
                input_example={"underlying": "BTC", "strike": 85000},
                input_schema={
                    "type": "object",
                    "properties": {
                        "underlying": {
                            "type": "string",
                            "description": "Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                        },
                        "strike": {
                            "type": "number",
                            "description": "Target price to look up - the closest available rung is returned (see matched_strike).",
                        },
                    },
                    "required": ["underlying", "strike"],
                },
                output_example=HIP4_PRICE_EXAMPLE,
                output_schema=_inline_schema_defs(Hip4PriceResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline HIP-4 Price",
            tags=["prediction-market", "hyperliquid", "hip4", "low-cost", "chain-lookup"],
        ),
        # 2026-10-18 Phase 2 (architecture-roadmap.md "internal_mispricing", Wave 2
        # 동결 해제 후 첫 신규 유료 엔드포인트): hip4-price-ladder의 캐시를 재사용해
        # 같은 (expiry, period) 안에서 strike-yes_price 단조성 역전을 찾는다. 신규
        # 업스트림 호출 없음 - app/logic.py의 get_hip4_mispricing() 참고.
        "GET /v1/prediction/hip4-mispricing": _make_route_config(
            accepts=[hip4_mispricing_option],
            mime_type="application/json",
            description=(
                "Finds monotonicity violations among Hyperliquid HIP-4 'above $X' "
                "price-binary markets: within the same underlying/expiry/period, a "
                "higher strike's Yes price should never exceed a lower strike's - any "
                "reversal is a logical inconsistency (quantified as violation_bp and a "
                "textbook max_riskless_profit_per_usd, before fees/slippage). Reuses "
                "hip4-price-ladder's cache - no new upstream call. Required "
                "`underlying`. Not investment advice. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/hip4-mispricing"),
            extensions=_bazaar_extension(
                input_example={"underlying": "BTC"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "underlying": {
                            "type": "string",
                            "description": "Asset symbol for crypto price-binary markets (e.g. 'BTC', 'ETH', 'SOL', 'HYPE').",
                        },
                    },
                    "required": ["underlying"],
                },
                output_example=HIP4_MISPRICING_EXAMPLE,
                output_schema=_inline_schema_defs(PredictionHip4MispricingResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline HIP-4 Mispricing",
            tags=["prediction-market", "hyperliquid", "hip4", "arbitrage", "pre-trade-signal"],
        ),
        # 2026-10-10: 원래 "과거 사이클 대비 도미넌스 괴리율" 아이디어는 무료
        # 데이터 소스가 없어서(app/logic.py의 get_btc_cycle_compare() 모듈 주석
        # 참고) BTC/ETH 가격 기반 사이클 비교로 축소. 매일 1회 크론이 채워두는
        # 캐시 파일만 읽는 파생 뷰라 신규 업스트림 호출 없음. description은
        # 반드시 ~450자 미만으로 유지할 것(2026-09-30 CDP 설명문 길이 제한 버그).
        "GET /v1/market/cycle-compare": _make_route_config(
            accepts=[cycle_compare_option],
            mime_type="application/json",
            description=(
                "BTC/ETH price position vs the same day-offset in the 2016 and 2020 "
                "halving cycles, plus today's real BTC dominance. NOT a historical "
                "dominance comparison (no free data source exists for that - see "
                "response notice). Derived from a cache refreshed once daily - no new "
                "upstream call per request. No input params. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/market/cycle-compare"),
            extensions=_bazaar_extension(
                input_example={},
                input_schema={"type": "object", "properties": {}, "required": []},
                output_example=CYCLE_COMPARE_EXAMPLE,
                output_schema=_inline_schema_defs(CycleCompareResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline BTC Cycle Compare",
            tags=["market", "bitcoin", "halving-cycle", "macro"],
        ),
        # 2026-12-20: risk.btc_range - cycle_compare와 같은 "일일 캐시 재서빙"
        # 패턴(신규 업스트림 호출 없음). 가격은 아직 사용자 미확정 - PRICE_RISK_
        # BTC_RANGE_USDC 주석(app/config.py) 참고. description은 반드시 ~450자
        # 미만으로 유지할 것(2026-09-30 CDP 설명문 길이 제한 버그).
        "GET /v1/risk/btc-range": _make_route_config(
            accepts=[risk_btc_range_option],
            mime_type="application/json",
            description=(
                "BTC 30d/90d volatility-based price range, each horizon's own backtested "
                "hit rate (weekly walk-forward since 2014). 180d horizon excluded "
                "(backtested coverage below target - see response notice). Derived from a "
                "cache refreshed once daily - no new upstream call per request. No input "
                "params. Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/risk/btc-range"),
            extensions=_bazaar_extension(
                input_example={},
                input_schema={"type": "object", "properties": {}, "required": []},
                output_example=BTC_RANGE_EXAMPLE,
                output_schema=_inline_schema_defs(BtcRangeResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline BTC Risk Range",
            tags=["market", "bitcoin", "risk", "forecast"],
        ),
    }
    if dump_risk_enabled:
        routes["GET /v1/unlocks/dump-risk"] = _make_route_config(
            accepts=[dump_risk_option],
            mime_type="application/json",
            description=(
                "Tokens with large amounts of currently-locked or vesting supply "
                "relative to circulating supply - a proxy for future sell/dump pressure. "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/unlocks/dump-risk"),
            extensions=_bazaar_extension(
                input_example={},
                input_schema={"type": "object", "properties": {}, "required": []},
                output_example=DUMP_RISK_EXAMPLE,
                output_schema=_inline_schema_defs(DumpRiskResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Dump Risk",
            tags=["crypto", "token-unlock", "risk"],
        )
    if kimchi_alert_enabled:
        routes["GET /v1/market/kimchi-alert"] = _make_route_config(
            accepts=[kimchi_option],
            mime_type="application/json",
            description=(
                "Real-time Korea (Upbit) vs global crypto price premium - the "
                "'kimchi premium' - with reverse-premium and 1h-surge alerts. "
                "Paid in USDC on Base."
            ),
            resource=_resource_url("/v1/market/kimchi-alert"),
            extensions=_bazaar_extension(
                input_example={"symbol": "BTC"},
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Crypto ticker symbol to check, e.g. BTC, ETH, SOL. Defaults to BTC.",
                        }
                    },
                    "required": [],
                },
                output_example=KIMCHI_ALERT_EXAMPLE,
                output_schema=_inline_schema_defs(KimchiAlertResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline Kimchi Alert",
            tags=["crypto", "arbitrage", "korea", "realtime"],
        )
    if hip4_events_enabled:
        # HIP4_EVENTS_ENABLED=false(기본값)면 이 라우트를 아예 결제 게이트에
        # 등록하지 않는다 - main.py의 핸들러 쪽에서도 방어적으로
        # settings.HIP4_EVENTS_ENABLED를 한 번 더 확인해 503을 반환하지만,
        # 애초에 결제를 걸지 않아야 "배달 안 되는 기능에 돈만 받는" 상황을
        # 원천 차단한다 (app/events.py 모듈 docstring 참고).
        #
        # 2026-09-30 ROOT CAUSE FOUND (superseding the POST->GET redesign and
        # the "-v2" resource rename tried earlier, both dead ends): CDP
        # Facilitator's verify() rejection was a resource.description length
        # limit, not a method or resource-URL issue - see the comment on
        # "GET /v1/prediction/hip4-snapshot" above for the full writeup. This
        # route's original description was 785 chars; every route that has
        # ever settled successfully had one <= 458 chars. Shortened below and
        # reverted back to the plain "subscribe" path (the "-v2" suffix was
        # only ever a diagnostic rename and never a real API version).
        routes["GET /v1/prediction/hip4-alerts/subscribe"] = _make_route_config(
            accepts=[hip4_events_subscribe_option],
            mime_type="application/json",
            description=(
                "[EXPERIMENTAL] Subscribe a webhook to receive push notifications when a "
                "HIP-4 outcome's probability jumps past a configurable threshold, or a new "
                "market appears - so an agent no longer has to poll hip4-snapshot itself. "
                "Polls Hyperliquid every ~5 minutes; not a true real-time feed. GET with "
                "query params, not JSON body - secret travels in the URL. See free GET "
                "/v1/prediction/hip4-alerts/event-types for the event catalog. Paid in "
                "USDC on Base."
            ),
            resource=_resource_url("/v1/prediction/hip4-alerts/subscribe"),
            extensions=_bazaar_extension(
                method="GET",
                input_example={
                    "webhook_url": "https://example.com/webhooks/alphapipeline",
                    "secret": "replace-with-your-own-32-byte-random-secret",
                    "event_types": ["hip4.prob_jump"],
                    "underlying": "BTC",
                },
                input_schema={
                    "type": "object",
                    "properties": {
                        "webhook_url": {
                            "type": "string",
                            "format": "uri",
                            "description": "https:// endpoint to receive signed POST deliveries. Private/loopback IPs are rejected.",
                        },
                        "secret": {
                            "type": "string",
                            "description": "Caller-generated shared secret (>=16 chars) used to HMAC-SHA256 sign each delivery. Not stored anywhere you can retrieve it later - keep your own copy. Travels in the URL query string (GET) - see the endpoint description.",
                        },
                        "event_types": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Subset of event types to receive (default: all). See GET hip4-alerts/event-types.",
                        },
                        "underlying": {
                            "type": "string",
                            "description": "Optional filter: only this crypto underlying's markets (e.g. 'BTC').",
                        },
                        "threshold_pct": {
                            "type": "number",
                            "description": "Optional per-subscription override of the prob_jump threshold (0.0-1.0 scale).",
                        },
                    },
                    "required": ["webhook_url", "secret"],
                },
                output_example=HIP4_ALERTS_SUBSCRIBE_EXAMPLE,
                output_schema=_inline_schema_defs(Hip4AlertsSubscribeResponse.model_json_schema()),
            ),
            service_name="AlphaPipeline HIP-4 Alerts",
            tags=["prediction-market", "hyperliquid", "hip4", "webhook", "pre-trade-signal"],
        )
    return routes

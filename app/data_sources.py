"""
외부 데이터 소스 연동 모듈.
- 업비트/바이낸스 실시간 시세
- DropsTab 락업 해제(unlock) 일정
Render 배포 환경(전체 인터넷 접근 가능)을 기준으로 작성됨.
로컬/샌드박스에서 외부망이 막혀 있으면 예외를 던지고, 상위 로직이 캐시된
마지막 값으로 대체하도록 설계되어 있다.

참고: 원래는 DeFiLlama(api.llama.fi/emissions)를 무료로 썼는데, DeFiLlama가
해당 데이터를 유료 Pro API(월 $300~)로 옮겨버려서 DropsTab으로 교체했다.
DropsTab은 Builders Program(학생/스타트업 대상 무료 API 키 신청, 승인제)이나
유료 Advanced 플랜(월 $59, Basic $19에는 tokenUnlocks가 없음. DeFiLlama 대비 훨씬 저렴)으로 접근할 수 있다.
자세한 내용은 README.md의 "락업 데이터 소스 변경 이력" 참고.
"""
import logging

import httpx
from app.config import settings
from app.cache import (
    goplus_cache,
    hip4_cache,
    oracle_gap_cache,
    polymarket_book_cache,
    polymarket_fee_rate_cache,
    ttl_cached,
)

logger = logging.getLogger("alphapipeline")

UPBIT_TICKER_URL = "https://api.upbit.com/v1/ticker"
# 바이낸스는 (1) 미국 리전 IP를 451로 차단하고 (2) 공유 IP에서 짧은 시간에 요청이
# 몰리면 418(자동 밴)을 돌려주는 걸 실제로 겪었다. 도메인을 시세 조회 전용
# data-api.binance.vision으로 바꿔도 여전히 418이 났는데, 이건 도메인이 아니라
# "이 서버 IP" 자체가 바이낸스 쪽에서 이미 밴 상태라는 뜻이다(Render 무료 플랜은
# 여러 사용자가 같은 지역 IP를 공유하므로, 다른 사용자의 트래픽 때문에 밴 먹었을 수 있다).
# 그래서 김치프리미엄 계산에 쓰는 "글로벌 USD 시세"를 바이낸스 대신 CoinGecko
# 공개 API로 교체했다 - 지금까지 이런 지역차단/IP밴 이슈가 보고되지 않았고
# API 키도 필요 없다. (거래대금 기반 dump-risk 계산용 get_binance_24h_stats는
# 어차피 DUMP_RISK_ENABLED=false로 꺼져있어서 당장 급하지 않아 그대로 둔다.)
BINANCE_TICKER_URL = "https://data-api.binance.vision/api/v3/ticker/price"
BINANCE_24H_URL = "https://data-api.binance.vision/api/v3/ticker/24hr"
# Bybit v5 공개 kline(캔들) - spot 카테고리. 인증 불필요, Render에서 지금까지
# 차단 이력 없음(바이낸스 전용 이슈 - 위 BINANCE_TICKER_URL 주석 참고).
BYBIT_KLINE_URL = "https://api.bybit.com/v5/market/kline"
# Coinbase Exchange 공개 candles(OHLCV) - 인증 불필요, 최대 300개/요청.
# Bybit 폴백용 - 이미 결제(CDP Facilitator)/시세조회 양쪽에 쓰고 있는 신뢰된 인프라.
COINBASE_EXCHANGE_CANDLES_URL = "https://api.exchange.coinbase.com/products/{product_id}/candles"
COINGECKO_SIMPLE_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"
COINGECKO_COIN_DETAIL_URL = "https://api.coingecko.com/api/v3/coins/{coin_id}"
COINBASE_SPOT_PRICE_URL = "https://api.coinbase.com/v2/prices/{base}-USD/spot"

# Cloudflare Workers AI 결정 모델(clef-flash). HIP-4 이벤트 노이즈 필터 전용
# (app/events.py) - 계정 ID/토큰은 settings.CLOUDFLARE_ACCOUNT_ID/_API_TOKEN.
CLOUDFLARE_CLEF_FLASH_URL = (
    "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/cloudflare/clef-flash"
)

# GoPlus Security 토큰 보안/허니팟 체크 (무료, 앱키 불필요 - 커뮤니티 래퍼로 검증됨)
GOPLUS_TOKEN_SECURITY_URL = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}"
# Honeypot.is - GoPlus 실패 시 폴백 (공식 문서: API 키 불필요)
HONEYPOT_IS_URL = "https://api.honeypot.is/v2/IsHoneypot"

# dump-risk 온체인 재설계(Sablier)용 GraphQL 엔드포인트.
# Envio가 운영하는 무료/무인증 공개 인덱서 - Base + Ethereum 통합.
# (The Graph의 공식 프로덕션 엔드포인트는 유료/API 키가 필요하고, 무료 "testing"
# 엔드포인트는 일 3,000쿼리로 제한돼 있어서 이쪽을 1순위로 채택함)
SABLIER_GRAPHQL_URL = "https://indexer.hyperindex.xyz/53b7e25/v1/graphql"

# 심볼(BTC 등) -> CoinGecko 코인 id. 자주 쓰이는 것 위주로 등록해뒀고,
# 목록에 없는 심볼이 필요해지면 https://api.coingecko.com/api/v3/coins/list 에서
# 정확한 id를 찾아 추가하면 된다.
_COINGECKO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "ripple",
    "DOGE": "dogecoin", "ADA": "cardano", "AVAX": "avalanche-2", "DOT": "polkadot",
    "LINK": "chainlink", "LTC": "litecoin", "BCH": "bitcoin-cash", "TRX": "tron",
    "ATOM": "cosmos", "UNI": "uniswap", "NEAR": "near", "MATIC": "matic-network",
    "BNB": "binancecoin", "SHIB": "shiba-inu", "PEPE": "pepe", "SUI": "sui",
    "APT": "aptos", "ARB": "arbitrum", "OP": "optimism",
}

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


async def get_upbit_price_krw(market: str) -> dict:
    """예: market='KRW-BTC' -> 업비트 현재가(KRW)"""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(UPBIT_TICKER_URL, params={"markets": market})
        r.raise_for_status()
        data = r.json()
        return data[0] if data else {}


async def get_upbit_usdkrw_rate() -> float:
    """
    업비트 KRW-USDT 마켓 가격을 달러/원 환율의 근사치로 사용한다.
    (스테이블코인 USDT ≈ 1 USD 가정, 외부 유료 환율 API 불필요)
    """
    data = await get_upbit_price_krw("KRW-USDT")
    return float(data.get("trade_price", 0))


async def get_binance_price_usdt(symbol: str) -> float:
    """
    예: symbol='BTCUSDT' -> 글로벌 USD 시세.
    함수 이름은 호출부(app/logic.py)와의 호환을 위해 그대로 뒀지만, 실제로는
    바이낸스가 아니다 (위 상단 주석 참고). CoinGecko 무료 API도 같은 공유 IP
    문제로 429(레이트리밋)를 겪어서, 코인베이스 공개 스팟 시세를 1순위로 쓰고
    CoinGecko는 그게 실패했을 때만 쓰는 폴백으로 내렸다. 코인베이스는 이미
    결제(CDP Facilitator)에도 쓰고 있는 인프라라 시세 조회도 상대적으로
    안정적일 가능성이 높다.
    """
    base = symbol.upper().removesuffix("USDT")

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.get(COINBASE_SPOT_PRICE_URL.format(base=base))
            r.raise_for_status()
            return float(r.json()["data"]["amount"])
    except Exception as e:
        # 조용히 넘어가지 않고 로그를 남긴다 - 이전에 COINBASE_SPOT_PRICE_URL이
        # 정의조차 안 되어 있던 버그를 이 exception이 숨겨버려서 한참 헤맸었다.
        logger.warning("코인베이스 시세 조회 실패, CoinGecko로 폴백합니다: %s", e)

    coin_id = _COINGECKO_IDS.get(base)
    if not coin_id:
        raise ValueError(
            f"지원하지 않는 심볼입니다: {base} "
            f"(현재 지원 목록: {', '.join(sorted(_COINGECKO_IDS))})"
        )
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            COINGECKO_SIMPLE_PRICE_URL, params={"ids": coin_id, "vs_currencies": "usd"}
        )
        r.raise_for_status()
        return float(r.json()[coin_id]["usd"])


async def get_binance_24h_stats(symbol: str) -> dict:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(BINANCE_24H_URL, params={"symbol": symbol})
        r.raise_for_status()
        return r.json()


async def get_bybit_kline(symbol: str, interval: str, limit: int) -> dict:
    """
    Bybit v5 공개 kline(캔들) 조회 - category=spot 고정.
    interval은 Bybit 분 단위 코드("60"=1h, "360"=6h, "D"=1d).
    응답 result.list는 각 행이 [startTime_ms, open, high, low, close, volume, turnover],
    최신순(내림차순) - 호출부(app/logic.py)에서 오래된순으로 뒤집는다.
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            BYBIT_KLINE_URL,
            params={"category": "spot", "symbol": symbol, "interval": interval, "limit": limit},
        )
        r.raise_for_status()
        data = r.json()
        if data.get("retCode") != 0:
            raise RuntimeError(f"Bybit kline error: {data.get('retMsg')}")
        return data["result"]


async def get_coinbase_candles(product_id: str, granularity: int) -> list:
    """
    Coinbase Exchange 공개 candles(OHLCV) 조회 - 인증 불필요, 최대 300개/요청.
    응답 배열의 각 행은 [time(unix sec), low, high, open, close, volume], 최신순(내림차순).
    get_bybit_kline 폴백용(바이낸스는 Render 공유 IP 차단 전례가 있어 제외 - 위
    BINANCE_TICKER_URL 주석 참고).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            COINBASE_EXCHANGE_CANDLES_URL.format(product_id=product_id),
            params={"granularity": granularity},
            headers={"User-Agent": "alphapipeline/1.0"},
        )
        r.raise_for_status()
        return r.json()


async def get_dropstab_token_unlocks(page: int = 0, page_size: int = 100) -> dict:
    """
    DropsTab의 전체 락업 해제 이벤트 개요 조회 (페이지네이션).
    DROPSTAB_API_KEY가 없으면 호출하지 않고 예외를 던진다(상위에서 처리).

    주의: 정확한 응답 필드명은 실제 API 키를 발급받아 1회 호출해보고
    app/logic.py의 파싱 로직과 맞는지 확인이 필요하다 (README 참고).
    """
    if not settings.DROPSTAB_API_KEY:
        raise RuntimeError("DROPSTAB_API_KEY가 설정되지 않았습니다")

    url = f"{settings.DROPSTAB_API_BASE_URL}/tokenUnlocks"
    headers = {"Authorization": f"Bearer {settings.DROPSTAB_API_KEY}"}
    params = {
        "page": page,
        "pageSize": page_size,
        "sortingField": "UNLOCK_PROGRESS_PERCENT",
        "sortingOrder": "DESC",
    }
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(url, headers=headers, params=params)
        r.raise_for_status()
        return r.json()


async def get_dropstab_token_unlock_detail(coin_slug: str) -> dict:
    """
    DropsTab의 특정 코인 락업 해제 상세 조회 (심볼 1개 지정).
    전체 스캔(get_dropstab_token_unlocks)과 달리 특정 티커에 대한 다음 언락
    이벤트를 바로 조회하는 용도 - MCP get_token_dump_risk 도구가 사용한다.

    DROPSTAB_API_KEY가 없으면 호출하지 않고 예외를 던진다(상위에서 처리).

    주의: 정확한 엔드포인트 경로/응답 필드명은 실제 API 키를 발급받아
    1회 호출해보고 확인이 필요하다 (README 참고). 여기서는 DropsTab의
    개요 API와 동일한 베이스에 코인 슬러그를 붙이는 관례를 따른다.
    """
    if not settings.DROPSTAB_API_KEY:
        raise RuntimeError("DROPSTAB_API_KEY가 설정되지 않았습니다")

    url = f"{settings.DROPSTAB_API_BASE_URL}/tokenUnlocks/{coin_slug.lower()}"
    headers = {"Authorization": f"Bearer {settings.DROPSTAB_API_KEY}"}
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(url, headers=headers)
        r.raise_for_status()
        return r.json()


# ============================================================================
# dump-risk 온체인(Sablier) 재설계 - DropsTab 유료 플랜 없이 무료로 서빙하기 위한 경로.
#
# 설계 배경(자세한 비교는 alphapipeline_dump_risk_design.md 참고):
#   1) DropsTab/TokenUnlocks 내부 API 역공학 - ToS 위반/차단 리스크가 커서 기각.
#   2) 무료 공개 API + 자체 스코어링 - 정작 핵심 데이터(락업 캘린더)를 무료로
#      주는 곳이 없어서(DeFiLlama/DropsTab/CryptoRank/CMC 전부 유료화) 기각.
#   3) 온체인 베스팅 컨트랙트(Sablier) 직접 조회 - 채택. "순수 온체인 검증 데이터"
#      라는 타이틀 자체가 차별화 포인트가 되고, 제3자 API 정책에 종속되지 않는다.
#
# 정직하게 밝혀둘 한계: Sablier GraphQL 스키마 중 "cliff/시작/종료 타임스탬프"
# 필드명은 이 세션에서 끝내 확인하지 못했다 (GraphQL introspection을 이 서버
# 환경에서 실행할 방법이 없었음 - WebFetch는 GET 기반이라
# "PersistedQueryNotSupported"로 거부됐고, 직접 POST도 아웃바운드 네트워크가
# 막혀 있어 실패함). 그래서 v1은 "언제" 대신 "지금 얼마나 잠겨있는가"만으로
# 위험도를 계산한다 - 틀린 필드명을 추측해서 쿼리 에러를 내거나, 더 나쁘게는
# 그럴듯하지만 틀린 날짜를 보여주는 것보다 안전한 선택이다.
# 타임스탬프 필드까지 확인되면 get_sablier_active_streams()의 GraphQL 쿼리에
# 필드를 추가하고 app/logic.py의 _refresh_unlock_cache_onchain()에서
# days_until_unlock을 채워주면 된다. 아래가 사용자가 직접 확인할 수 있는 방법:
#
#   curl -X POST https://indexer.hyperindex.xyz/53b7e25/v1/graphql \
#     -H "Content-Type: application/json" \
#     -d '{"query": "{ __type(name: \"LockupStream\") { fields { name } } }"}'
#
# (또는 그냥 브라우저로 위 URL에 접속하면 뜨는 GraphiQL 콘솔에서 실행해도 됨)
# ============================================================================

# 확인된(Sablier 공식 문서 예시에 실제로 등장하는) 필드만 사용한다.
# cliff/startTime/endTime 등은 미확인이라 의도적으로 제외했다 - 위 설명 참고.
_SABLIER_ACTIVE_STREAMS_QUERY = """
query ActiveStreams($limit: Int!) {
  LockupStream(
    where: {canceled: {_eq: false}, intactAmount: {_gt: "0"}}
    limit: $limit
  ) {
    id
    chainId
    depositAmount
    intactAmount
    withdrawnAmount
    canceled
    asset {
      address
      symbol
      decimals
    }
  }
}
"""

_SABLIER_STREAMS_FOR_TOKEN_QUERY = """
query StreamsForToken($tokenAddress: String!, $limit: Int!) {
  LockupStream(
    where: {
      canceled: {_eq: false}
      intactAmount: {_gt: "0"}
      asset: {address: {_eq: $tokenAddress}}
    }
    limit: $limit
  ) {
    id
    chainId
    depositAmount
    intactAmount
    withdrawnAmount
    canceled
    asset {
      address
      symbol
      decimals
    }
  }
}
"""


async def _sablier_graphql(query: str, variables: dict) -> dict:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(
            SABLIER_GRAPHQL_URL,
            json={"query": query, "variables": variables},
        )
        r.raise_for_status()
        body = r.json()
        if "errors" in body and body["errors"]:
            raise RuntimeError(f"Sablier GraphQL 오류: {body['errors']}")
        return body.get("data", {})


async def get_sablier_active_streams(limit: int = 200) -> list[dict]:
    """
    현재 취소되지 않고 잠긴 물량(intactAmount > 0)이 남아있는 베스팅 스트림을
    최신순 상위 `limit`개 스캔한다. dump-risk 전체 목록(/v1/unlocks/dump-risk)
    스캔용 - app/logic.py의 _refresh_unlock_cache_onchain()이 사용한다.

    주의: 이건 "Sablier 프로토콜로 베스팅되는 물량"만 잡는다. 다른 베스팅
    방식(커스텀 컨트랙트, 거래소 자체 락업 등)은 이 방법으로는 안 잡히므로,
    "이 목록에 없다고 락업이 없는 게 아니다"라는 커버리지 한계가 있다
    (응답에 coverage_notice로 명시함).
    """
    data = await _sablier_graphql(_SABLIER_ACTIVE_STREAMS_QUERY, {"limit": limit})
    return data.get("LockupStream", []) or []


async def get_sablier_streams_for_token(contract_address: str, limit: int = 200) -> list[dict]:
    """
    특정 토큰 컨트랙트 주소 하나에 대한 활성 베스팅 스트림만 조회.
    MCP get_token_dump_risk / GET /v1/unlocks/dump-risk?symbol=... 같은
    "심볼 1개 지정" 조회용 - app/logic.py의 _get_symbol_dump_risk_onchain()이 사용한다.
    """
    data = await _sablier_graphql(
        _SABLIER_STREAMS_FOR_TOKEN_QUERY,
        {"tokenAddress": contract_address.lower(), "limit": limit},
    )
    return data.get("LockupStream", []) or []


async def get_coingecko_token_contract_and_supply(coin_id: str) -> dict:
    """
    CoinGecko 코인 상세 조회에서 (1) 체인별 컨트랙트 주소와 (2) 유통량을 뽑아온다.
    Sablier는 "토큰 컨트랙트 주소" 기준으로 스트림을 색인하기 때문에, 심볼(BTC 등)
    -> 컨트랙트 주소로 변환하는 다리 역할이며, 유통량은 "유통량 대비 잠긴 비율(%)"
    계산의 분모로 쓰인다.

    반환 예: {"circulating_supply": 19_800_000.0,
              "platforms": {"ethereum": "0xabc...", "base": "0xdef...", ...}}
    """
    url = COINGECKO_COIN_DETAIL_URL.format(coin_id=coin_id)
    params = {
        "localization": "false",
        "tickers": "false",
        "market_data": "true",
        "community_data": "false",
        "developer_data": "false",
    }
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(url, params=params)
        r.raise_for_status()
        body = r.json()

    market_data = body.get("market_data") or {}
    platforms = body.get("platforms") or {}
    # 값이 빈 문자열인 체인은 걸러낸다 (CoinGecko가 미지원 체인은 "" 로 채워둠)
    platforms = {chain: addr for chain, addr in platforms.items() if addr}

    return {
        "circulating_supply": market_data.get("circulating_supply"),
        "platforms": platforms,
    }



@ttl_cached(
    goplus_cache,
    key_fn=lambda chain_id, contract_address: f"{chain_id}:{contract_address.lower()}",
)
async def get_goplus_token_security(chain_id: int, contract_address: str) -> dict:
    """
    GoPlus Security의 token_security 엔드포인트를 호출한다. 앱키 없이 동작한다
    (공식 문서는 Authorization 헤더를 언급하지만, 실사용 커뮤니티 래퍼 기준으로는
    키 없이도 정상 응답한다 - 2026-09 확인).

    security.token_risk / contract_health_audit / token_diagnostic 3개 엔드포인트가
    전부 이 함수를 호출하므로(token_diagnostic은 asyncio.gather로 둘을 동시 호출),
    GOPLUS_CACHE_TTL_SECONDS 동안 (chain_id, contract_address) 단위로 캐싱해서
    GoPlus 무료 쿼터 소진을 방지한다(app/cache.py의 goplus_cache/ttl_cached 참고).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            GOPLUS_TOKEN_SECURITY_URL.format(chain_id=chain_id),
            params={"contract_addresses": contract_address.lower()},
        )
        r.raise_for_status()
        body = r.json()
        if body.get("code") != 1:
            raise RuntimeError(f"GoPlus 응답 오류: {body.get('message')}")
        result = body.get("result") or {}
        data = result.get(contract_address.lower())
        if not data:
            raise ValueError("GoPlus가 이 컨트랙트에 대한 데이터를 반환하지 않았습니다")
        return data


async def get_honeypot_is_check(chain_id: int, contract_address: str) -> dict:
    """Honeypot.is 폴백 조회. API 키가 필요 없다 (공식 문서 명시)."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            HONEYPOT_IS_URL,
            params={"address": contract_address, "chainID": chain_id},
        )
        r.raise_for_status()
        return r.json()



BYBIT_TICKERS_URL = "https://api.bybit.com/v5/market/tickers"
BINANCE_PREMIUM_INDEX_URL = "https://fapi.binance.com/fapi/v1/premiumIndex"


async def get_bybit_funding_rate(symbol: str) -> dict:
    """
    Bybit v5 공개 티커 API에서 무기한 선물 펀딩비를 조회한다 (인증 불필요).
    category=linear는 USDT 마진 무기한 선물(BTCUSDT 등) 전용이다.
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            BYBIT_TICKERS_URL, params={"category": "linear", "symbol": symbol}
        )
        r.raise_for_status()
        body = r.json()
        if body.get("retCode") != 0:
            raise RuntimeError(f"Bybit 응답 오류: {body.get('retMsg')}")
        items = (body.get("result") or {}).get("list") or []
        if not items:
            raise ValueError(f"Bybit에서 {symbol} 심볼을 찾지 못했습니다")
        return items[0]


async def get_binance_funding_rate(symbol: str) -> dict:
    """
    바이낸스 USDT-M 선물 premiumIndex 폴백 조회. 인증은 불필요하지만, 이 프로젝트가
    호스팅된 IP 대역에서 451(지역 차단)이 날 가능성이 있어 어디까지나 폴백이다
    (위 상단 주석의 바이낸스 지역차단/IP밴 이력 참고).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(BINANCE_PREMIUM_INDEX_URL, params={"symbol": symbol})
        r.raise_for_status()
        return r.json()



GECKOTERMINAL_POOL_URL = "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool_address}"
GECKOTERMINAL_TOKEN_POOLS_URL = "https://api.geckoterminal.com/api/v2/networks/{network}/tokens/{token_address}/pools"


async def get_geckoterminal_pool(network: str, pool_address: str) -> dict:
    """
    GeckoTerminal에서 풀 하나의 데이터를 조회한다 (무료, 키 불필요, ~30req/min).
    DexScreener는 이용약관상 제3자 재판매/유료 서비스 제공 금지 조항이 있어
    데이터 소스로 쓰지 않는다 - GeckoTerminal 단독 사용.
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            GECKOTERMINAL_POOL_URL.format(network=network, pool_address=pool_address)
        )
        r.raise_for_status()
        body = r.json()
        data = body.get("data")
        if not data:
            raise ValueError(f"GeckoTerminal에서 풀 {pool_address}을(를) 찾지 못했습니다")
        return data


async def get_geckoterminal_pools_for_token(network: str, token_address: str) -> list[dict]:
    """토큰 주소만 있을 때, 그 토큰이 걸린 풀 목록을 조회한다 (유동성 큰 풀을 고르기 위함)."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            GECKOTERMINAL_TOKEN_POOLS_URL.format(network=network, token_address=token_address),
            params={"sort": "h24_volume_usd_liquidity_desc"},
        )
        r.raise_for_status()
        body = r.json()
        return body.get("data") or []


# ============================================================================
# derivatives.whale_position_audit (2026-09) - Hyperliquid 공식 무료 info API.
#
# 왜 "smart money 발굴"이 아니라 "지갑 주소 입력 감사"인가: Hyperliquid 공개 API를
# 조사해본 결과 리더보드/대규모 트레이더 순위 엔드포인트가 아예 없다 - 특정 지갑
# 주소를 이미 알고 있어야만 그 지갑의 포지션(clearinghouseState)을 조회할 수 있다.
# "누가 스마트 머니냐"를 우리가 직접 큐레이션한 지갑 리스트로 정하면 그 자체가
# 주관적 판단이고 계속 유지보수해야 하는 목록이 되어(이 프로젝트의 "유지보수 0분/
# 원가 0원" 원칙 위반), 이 프로젝트는 그 방향 대신 "사용자가 이미 알고 있는 지갑
# 주소를 넣으면, 그 지갑의 현재 리스크(레버리지/청산가/미실현손익)를 계산해서
# 반환"하는 감사 도구로 설계했다 (contract_health_audit와 동일한 패턴 - 우리가
# 판단하지 않고, 공식 API의 숫자를 그대로 계산해서 보여줄 뿐).
# ============================================================================
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"



GECKOTERMINAL_SEARCH_POOLS_URL = "https://api.geckoterminal.com/api/v2/search/pools"


async def get_geckoterminal_pool_search(query: str, network: str | None, page: int) -> dict:
    """
    GeckoTerminal\uc758 /search/pools - \uc2ec\ubcfc/\uc774\ub984 \ud0a4\uc6cc\ub4dc\ub85c \ud480\uc744 \uc804\ubb38(full-text)
    \uac80\uc0c9\ud55c\ub2e4 (\uc608: query="PEPE"). network/token_address\ub97c \uc774\ubbf8 \uc54c\uc544\uc57c \ud558\ub294
    get_geckoterminal_pool/get_geckoterminal_pools_for_token\uacfc \ub2ec\ub9ac, \ud1a0\ud070\uc758
    \ucee8\ud2b8\ub799\ud2b8 \uc8fc\uc18c \uc790\uccb4\ub97c \ubaa8\ub97c \ub54c \ucc3e\ub294 \uc6a9\ub3c4 (dex.token_search\uac00 \uc0ac\uc6a9).
    include=base_token,quote_token,dex\ub85c \uad00\uacc4 \ub370\uc774\ud130\uae4c\uc9c0 \ud55c \ubc88\uc5d0 \ubc1b\uc544\uc11c
    \ud1a0\ud070 \uc2ec\ubcfc/\uc774\ub984/\uc8fc\uc18c\ub97c \ucd94\uac00 \ud638\ucd9c \uc5c6\uc774 \ubc14\ub85c \uc5bb\ub294\ub2e4 (2026-12-20 \uc2e4\uce21 \ud655\uc778).
    network\uc744 \uc8fc\uba74 \ud574\ub2f9 \uccb4\uc778\uc73c\ub85c\ub9cc \uc88d\ud788\uace0, \uc0dd\ub7b5\ud558\uba74 \uc804\uccb4 \uccb4\uc778\uc744 \uac80\uc0c9\ud55c\ub2e4.
    """
    params: dict[str, str | int] = {
        "query": query,
        "include": "base_token,quote_token,dex",
        "page": page,
    }
    if network:
        params["network"] = network
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(GECKOTERMINAL_SEARCH_POOLS_URL, params=params)
        r.raise_for_status()
        return r.json()

async def get_hyperliquid_clearinghouse_state(address: str) -> dict:
    """
    Hyperliquid의 공식 무료 info API(clearinghouseState)를 호출한다.
    인증/API 키 불필요, POST 요청에 지갑 주소만 담으면 된다 (공식 문서 기준).
    존재하지 않는/거래 이력 없는 주소도 에러 없이 빈 포지션 응답을 준다
    (Hyperliquid는 온체인 컨트랙트가 아니라 자체 오더북이라 "계정이 없다"는
    개념이 없고, 그냥 잔고/포지션이 전부 0인 상태로 응답한다).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(
            HYPERLIQUID_INFO_URL,
            json={"type": "clearinghouseState", "user": address},
        )
        r.raise_for_status()
        return r.json()


@ttl_cached(oracle_gap_cache, key_fn=lambda: "hl:metaAndAssetCtxs")
async def get_hyperliquid_meta_and_asset_ctxs() -> tuple[dict, list[dict]]:
    """
    Hyperliquid 무기한선물(perp) 전체 유니버스의 메타(자산 목록)와 자산별
    컨텍스트(mid/mark/oracle 가격 등)를 한 번의 호출로 받는다. market.oracle_gap이
    쓴다(2026-10-13, Papertrade 사건 계기 - app/config.py 주석 참고). HIP-4
    예측시장용 outcomeMeta/allMids와는 다른 자산군(perp)이라 별도 호출이다.

    응답은 [meta, ctxs] 2원소 배열 - meta["universe"]가 자산 목록(순서대로
    인덱스 부여), ctxs가 그 순서와 1:1 대응하는 가격 컨텍스트 리스트다(공식
    문서에 명시됨, zip으로 짝지으면 된다).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(HYPERLIQUID_INFO_URL, json={"type": "metaAndAssetCtxs"})
        r.raise_for_status()
        meta, ctxs = r.json()
        return meta, ctxs


# ============================================================================
# prediction.neg_risk_arbitrage / prediction.exit_capacity_audit (2026-09) -
# 예측시장 확장 Wave 1. Polymarket 공식 공개 API만 사용한다(인증 불필요) -
# Gamma API로 이벤트/마켓 메타데이터를, CLOB API로 실시간 오더북을 조회한다.
#
# 왜 Kalshi가 아니라 Polymarket만인가: Kalshi의 공식 Data ToS는 데이터 캐싱 후
# 제3자 제공, 파생 상품/서비스로 가공해 재판매, AI/머신러닝 용도 사용을 전부
# 명시적으로 금지한다 - 이 프로젝트처럼 유료 API로 가공해 파는 모델과 정면
# 충돌해서 법적 리스크로 배제했다(프로젝트 노트 업데이트 32 참고). Polymarket은
# 이 데이터를 제3자 통합 목적의 공개 API로 서빙하고 있고, 궁극적으로는 Polygon
# 온체인 공개 상태이기도 해서 라이선스 리스크가 낮다고 판단했다.
# ============================================================================
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"


async def get_polymarket_event(event_slug: str) -> dict:
    """slug로 Polymarket 이벤트 1개를 조회한다 (Gamma API). 없으면 ValueError."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(f"{GAMMA_API_BASE}/events", params={"slug": event_slug})
        r.raise_for_status()
        events = r.json()
    if not events:
        raise ValueError(f"Polymarket에서 이벤트 slug '{event_slug}'를 찾지 못했습니다")
    return events[0] if isinstance(events, list) else events


async def get_polymarket_market(market_slug: str) -> dict:
    """slug로 Polymarket 마켓 1개를 조회한다 (Gamma API). 없으면 ValueError."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(f"{GAMMA_API_BASE}/markets", params={"slug": market_slug})
        r.raise_for_status()
        markets = r.json()
    if not markets:
        raise ValueError(f"Polymarket에서 마켓 slug '{market_slug}'를 찾지 못했습니다")
    return markets[0] if isinstance(markets, list) else markets


GAMMA_PUBLIC_SEARCH_URL = f"{GAMMA_API_BASE}/public-search"


async def get_polymarket_public_search(query: str, limit_per_type: int) -> dict:
    """
    Polymarket Gamma API의 공개 전문(full-text) 검색(/public-search) - 이벤트
    제목/설명을 키워드로 찾는다. slug를 이미 알아야 하는 get_polymarket_event/
    get_polymarket_market과 달리, slug를 모를 때 찾는 용도 (prediction.
    polymarket_search가 사용). events_status=active로 활성 이벤트만 받되,
    이벤트 안의 개별 마켓은 이미 resolve됐을 수 있어 호출자가 다시 걸러야
    한다. 응답은 {"events": [...], "pagination": {"hasMore", "totalResults"}}
    형태 (2026-12-20 실측 확인 - /events/keyset처럼 next_cursor가 아니라
    hasMore/totalResults임에 주의).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(
            GAMMA_PUBLIC_SEARCH_URL,
            params={"q": query, "limit_per_type": limit_per_type, "events_status": "active"},
        )
        r.raise_for_status()
        return r.json()


# ============================================================================
# prediction.hip4_snapshot (2026-09-28) - 예측시장 확장 Wave 2. Hyperliquid
# 공식 HIP-4(outcome/prediction market) 무료 info API 두 개만 쓴다 - 인증도
# 지갑도 불필요. Wave 1(Polymarket)과 달리 이건 Hyperliquid 온체인 무기한선물
# 데이터를 이미 쓰고 있는 derivatives.whale_position_audit/funding_rate와
# 같은 업스트림(HYPERLIQUID_INFO_URL)이라 신규 의존성이 없다.
#
# outcomeMeta: 전체 아웃컴/질문의 정적 메타데이터(무엇에 대한 마켓인지).
# allMids: 일반 무기한선물 티커와 HIP-4 아웃컴 가격이 섞여서 오는 실시간
# 중간가 - 아웃컴 쪽은 "#<id>" 형태의 키를 쓴다. 이 두 응답을 잇는 매핑
# 규칙(outcome_id -> allMids 키)은 Hyperliquid 공식 문서에 명시돼 있지 않아
# 2026-09-28에 실제 라이브 데이터를 교차검증해서 역추적했다 (app/logic.py의
# get_hip4_snapshot 참고).
# ============================================================================


@ttl_cached(hip4_cache, key_fn=lambda: "hip4:outcomeMeta")
async def get_hyperliquid_outcome_meta() -> dict:
    """HIP-4 아웃컴/질문 전체 메타데이터 (공식 무료 info API, 인증 불필요)."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(HYPERLIQUID_INFO_URL, json={"type": "outcomeMeta"})
        r.raise_for_status()
        return r.json()


@ttl_cached(hip4_cache, key_fn=lambda: "hip4:allMids")
async def get_hyperliquid_all_mids() -> dict:
    """
    전종목 실시간 중간가 - 일반 무기한선물 티커(예: "BTC")와 HIP-4 아웃컴
    가격("#12090" 등)이 한 딕셔너리에 섞여서 온다 (공식 무료 info API).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(HYPERLIQUID_INFO_URL, json={"type": "allMids"})
        r.raise_for_status()
        return r.json()


# 2026-10-18 Engineering Precision Backlog 2 "가변형 TTL 캐시 엔진"의
# 첫 적용 사례. polymarket_book_cache는 더 이상 고정 TTL이 아니라, 이
# ttl_fn이 매 캐시미스마다 "이 책을 몇 초간 캐시할지"를 직접 계산한다 -
# 신규 업스트림 호출은 전혀 없음, 이미 받은 book 응답의 bids[0]/asks[0]/
# timestamp 필드만 쓴다.
#
# 신호 두 가지를 합친다(백로그 문구 "시장 변동성 및 호가 갱신 빈도"를 그대로
# 구현):
#   1. 호가 갱신 빈도: 직전 조회와 완전히 같은 timestamp가 다시 오면, 그
#      사이 업스트림 자체가 호가를 갱신한 적이 없다는 뜻 - 더 길게 캐시해도
#      실시간성 손실이 없으므로 즉시 MAX_TTL.
#   2. 시장 변동성: timestamp가 바뀌었다면, mid price가 직전 조회 대비 얼마나
#      움직였는지(price-point*10000 = bp 단위, 0~1 스케일 확률 가격이라
#      상대비율(%) 대신 절대 변화량을 쓴다 - 안 그러면 가격이 0에 가까운
#      마켓에서 상대비율이 터무니없이 커짐)를 LOW_BP~HIGH_BP 구간에서
#      MAX_TTL~MIN_TTL로 선형보간.
# 비교 기준이 없는 첫 조회, 혹은 호가가 완전히 비어있는 경우는 보수적으로
# MIN_TTL (레이트리밋 방어보다 신선도를 우선).
_polymarket_book_state: dict[str, tuple[float | None, object]] = {}


def _polymarket_book_ttl_fn(key: str, book: dict) -> float:
    min_ttl = settings.POLYMARKET_BOOK_CACHE_MIN_TTL_SECONDS
    max_ttl = settings.POLYMARKET_BOOK_CACHE_MAX_TTL_SECONDS

    timestamp = book.get("timestamp")
    try:
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        best_bid = max((float(l["price"]) for l in bids), default=None)
        best_ask = min((float(l["price"]) for l in asks), default=None)
    except (TypeError, ValueError, KeyError):
        best_bid = best_ask = None

    if best_bid is None and best_ask is None:
        mid = None
    elif best_bid is not None and best_ask is not None:
        mid = (best_bid + best_ask) / 2
    else:
        mid = best_bid if best_bid is not None else best_ask

    last_mid, last_timestamp = _polymarket_book_state.get(key, (None, None))
    _polymarket_book_state[key] = (mid, timestamp)

    if mid is None:
        return min_ttl  # 호가가 비어있는 희박한 상태는 보수적으로 짧게

    if timestamp is not None and last_timestamp is not None and timestamp == last_timestamp:
        return max_ttl  # 업스트림 자체가 그 사이 갱신 안 함 - 길게 캐시해도 안전

    if last_mid is None:
        return min_ttl  # 비교 기준이 없는 첫 조회는 보수적으로 짧게

    moved_bp = abs(mid - last_mid) * 10_000
    low_bp = settings.POLYMARKET_BOOK_VOLATILITY_LOW_BP
    high_bp = settings.POLYMARKET_BOOK_VOLATILITY_HIGH_BP
    if moved_bp >= high_bp:
        return min_ttl
    if moved_bp <= low_bp:
        return max_ttl
    frac = (moved_bp - low_bp) / (high_bp - low_bp)
    return max_ttl - frac * (max_ttl - min_ttl)


@ttl_cached(
    polymarket_book_cache,
    key_fn=lambda token_id: f"book:{token_id}",
    ttl_fn=_polymarket_book_ttl_fn,
)
async def get_polymarket_order_book(token_id: str) -> dict:
    """
    CLOB 오더북 조회 (가변형 TTL 캐시 - POLYMARKET_BOOK_CACHE_MIN_TTL_SECONDS~
    MAX_TTL_SECONDS 사이, 시장 변동성/호가 갱신 빈도에 따라 매번 다르게 계산됨,
    _polymarket_book_ttl_fn 참고). neg_risk_arbitrage가 여러 outcome을
    asyncio.gather로 한 번에 조회할 때, 그리고 exit_capacity_audit이 직후 같은
    토큰을 다시 조회할 때 중복 호출을 줄여서 Polymarket CLOB의 IP
    레이트리밋(429)을 방어한다. x402 결제는 캐시 히트와 무관하게 매 호출
    그대로 징수되므로 마진에는 영향 없다 - app/cache.py의 ttl_cached() 참고).
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(f"{CLOB_API_BASE}/book", params={"token_id": token_id})
        r.raise_for_status()
        return r.json()


# 2026-10-18 Engineering Precision Backlog 3 "Polymarket 동적 수수료율"용.
# docs.polymarket.com/trading/fees/api-reference 2026-10-18 직접 확인:
# GET {CLOB_API_BASE}/fee-rate?token_id=... -> {"base_fee": <int, basis points>}.
# 카테고리별 feeRate 숫자는 변동이 있었다고 공식 문서/제3자 기사 양쪽이 확인했기
# 때문에, 하드코딩된 카테고리 테이블 대신 이 엔드포인트로 마켓(token_id)별
# 실측값을 직접 받는다 - app/logic.py의 get_polymarket_fee_estimate가 쓴다.
@ttl_cached(polymarket_fee_rate_cache, key_fn=lambda token_id: f"fee_rate:{token_id}")
async def get_polymarket_fee_rate(token_id: str) -> dict:
    """
    Polymarket CLOB 공식 수수료율 조회 (적당히 넉넉한 고정 TTL 캐시 -
    POLYMARKET_FEE_RATE_CACHE_TTL_SECONDS, 수수료율은 오더북처럼 초 단위로
    안 변해서 짧게 잡을 필요 없음). 응답의 base_fee는 basis point 단위 -
    get_polymarket_fee_estimate에서 10000으로 나눠 fee_rate(소수)로 환산한다.
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(f"{CLOB_API_BASE}/fee-rate", params={"token_id": token_id})
        r.raise_for_status()
        return r.json()


async def get_clef_flash_signal(state: dict, instructions: str) -> float:
    """
    Cloudflare Workers AI의 clef-flash 결정 모델에 noul(0.0-1.0 확률) 질문 하나를
    던지고 그 값만 돌려준다. 2026-10-12 수동 테스트(세션 로그 참고)에서 확인한
    요청 스키마 그대로다 - model 필드는 "clef-flash"(URL 경로의 전체 모델명이
    아님), state는 객체, 질문은 "instructions" 키를 쓴다.

    app/events.py의 HIP-4 이벤트 노이즈 필터 전용으로 만들었지만, 다른 곳에서도
    재사용 가능하도록 범용으로 뒀다 - state/instructions는 호출부가 채운다.

    settings.CLOUDFLARE_ACCOUNT_ID/_API_TOKEN이 비어있으면 즉시 RuntimeError -
    호출부가 이걸 "필터 불가, fail-open" 신호로 받아야 한다(설정 누락도 장애로
    취급 - app/config.py 주석 참고).
    """
    if not settings.CLOUDFLARE_ACCOUNT_ID or not settings.CLOUDFLARE_API_TOKEN:
        raise RuntimeError("CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN이 설정되지 않았습니다")

    body = {
        "model": "clef-flash",
        "state": state,
        "questions": {
            "signal": {"type": "noul", "instructions": instructions},
        },
    }
    headers = {"Authorization": f"Bearer {settings.CLOUDFLARE_API_TOKEN}"}
    url = CLOUDFLARE_CLEF_FLASH_URL.format(account_id=settings.CLOUDFLARE_ACCOUNT_ID)
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(url, headers=headers, json=body)
        r.raise_for_status()
        payload = r.json()
        if not payload.get("success"):
            raise RuntimeError(f"clef-flash 응답 오류: {payload.get('errors')}")
        return float(payload["result"]["answers"]["signal"]["noul"])

"""
핵심 가공 로직 (Step 1 - 사업계획서 섹션 2).
1) /v1/unlocks/dump-risk : 락업 해제 덤핑 위험도
2) /v1/market/kimchi-alert : 거래소 간 차익/급변 감지
"""
import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from app import data_sources as ds
from app.cache import unlock_cache, price_cache, ttl_cached
from app.config import settings

logger = logging.getLogger("alphapipeline")

KST = timezone(timedelta(hours=9))

# 사업계획서 기준 임계값
DUMP_RISK_SUPPLY_PCT_THRESHOLD = 3.0   # 유통량 대비 3% 이상 해제
DUMP_RISK_WINDOW_DAYS = 7              # D-7 이내
KIMCHI_REVERSE_PREMIUM_THRESHOLD = -1.5  # 역프 -1.5% 이하
KIMCHI_SURGE_THRESHOLD = 3.0             # 1시간 내 프리미엄 3%p 이상 급등

# VC/팀 물량으로 분류할 카테고리 키워드 (DropsTab category/unlockType 필드 기준 추정)
INSIDER_CATEGORY_KEYWORDS = ("insider", "team", "advisor", "investor", "vc", "seed", "private")


def _first(d: dict, *keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _parse_event_date(raw) -> datetime | None:
    """DropsTab 응답의 날짜 필드가 epoch(초/밀리초)든 'YYYY-MM-DD' 문자열이든 파싱."""
    if raw is None:
        return None
    try:
        if isinstance(raw, (int, float)):
            ts = raw / 1000 if raw > 10_000_000_000 else raw  # ms -> s 추정
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        if isinstance(raw, str):
            s = raw.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OSError):
        return None
    return None


def _timestamp_now() -> str:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)
    return {
        "utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kst": now_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
    }


def _is_insider_category(category: str) -> bool:
    if not category:
        return False
    c = category.lower()
    return any(k in c for k in INSIDER_CATEGORY_KEYWORDS)


def _process_event(ev: dict, now: datetime, window_end: datetime) -> dict | None:
    """DropsTab 언락 이벤트 1건을 파싱해 조건에 맞으면 결과 dict, 아니면 None."""
    event_time = _parse_event_date(_first(ev, "date", "unlockDate", "eventDate", "timestamp"))
    if event_time is None or not (now <= event_time <= window_end):
        return None

    supply_pct = _first(ev, "percentage", "unlockPercentage", "percentOfSupply", "supplyPercent")
    try:
        supply_pct = float(supply_pct)
    except (TypeError, ValueError):
        return None
    if supply_pct < DUMP_RISK_SUPPLY_PCT_THRESHOLD:
        return None

    token_symbol = str(_first(ev, "symbol", "coin", "ticker", "name") or "UNKNOWN").upper()
    amount = _first(ev, "amount", "unlockAmount", "noOfTokens")
    category = str(_first(ev, "category", "unlockType", "type") or "")
    is_insider = _is_insider_category(category)

    return {
        "token": token_symbol,
        "unlock_date_utc": event_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_until_unlock": round((event_time - now).total_seconds() / 86400, 1),
        "unlock_supply_pct": round(supply_pct, 2),
        "unlock_amount": amount,
        "is_insider_vc_team": is_insider,
        "category": category or "unknown",
        "risk_level": _risk_level(supply_pct, is_insider, None),
    }


async def _enrich_with_volume_impact(item: dict) -> dict:
    """거래량 대비 충격량(%)을 바이낸스 24h 거래대금으로 계산해 채워넣는다."""
    try:
        stats = await ds.get_binance_24h_stats(f"{item['token']}USDT")
        vol_usd = float(stats.get("quoteVolume", 0))
        price = float(stats.get("lastPrice", 0))
        amount = float(item.get("unlock_amount") or 0)
        if vol_usd > 0 and amount > 0 and price > 0:
            impact_pct = round((amount * price / vol_usd) * 100, 2)
            item["volume_impact_pct"] = impact_pct
            item["risk_level"] = _risk_level(item["unlock_supply_pct"], item["is_insider_vc_team"], impact_pct)
        else:
            item["volume_impact_pct"] = None
    except Exception:
        item["volume_impact_pct"] = None
    return item


async def refresh_unlock_cache() -> dict:
    """
    스케줄러가 settings.UNLOCK_REFRESH_INTERVAL_HOURS 주기(기본 24시간)로 호출.

    DROPSTAB_API_KEY가 있으면 기존 DropsTab 경로(유료 플랜, 정확한 D-day 제공)를
    쓰고, 없으면 Sablier 온체인 조회 경로(무료, 무료인 대신 "지금 얼마나
    잠겨있는가" 기준)로 자동 전환한다. 어느 쪽이든 실제 서빙 상태(coming_soon
    아님)로 동작하는 게 목표 - dump-risk 재설계 배경은
    app/data_sources.py의 "dump-risk 온체인(Sablier) 재설계" 섹션 참고.
    """
    if settings.DROPSTAB_API_KEY:
        return await _refresh_unlock_cache_dropstab()
    return await _refresh_unlock_cache_onchain()


async def _refresh_unlock_cache_dropstab() -> dict:
    """
    DropsTab의 전체 락업 해제 이벤트 목록을 페이지네이션으로 훑어서, D-7 이내
    유통량 3% 이상 해제되는 이벤트만 걸러 위험도를 계산한다.

    (원래 DeFiLlama 무료 API를 썼으나 emissions/unlocks 데이터가 유료 Pro API로
    이전되어 DropsTab으로 교체함 - README "락업 데이터 소스 변경 이력" 참고)

    락업 해제 일정은 몇 주 전에 미리 확정되는 경우가 대부분이라 실시간으로
    갱신할 필요가 없다 - 그래서 이 스캔은 드문 주기로만 실행되고(기본 하루 1회),
    그 결과가 다음 스캔 때까지 캐시된 채로 서빙된다.
    """
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(days=DUMP_RISK_WINDOW_DAYS)

    if not settings.DROPSTAB_API_KEY:
        payload = {
            "generated_at": _timestamp_now(),
            "window_days": DUMP_RISK_WINDOW_DAYS,
            "supply_pct_threshold": DUMP_RISK_SUPPLY_PCT_THRESHOLD,
            "protocols_scanned": 0,
            "count": 0,
            "unlocks": [],
            "notice": (
                "DROPSTAB_API_KEY is not set, so unlock data was not fetched. "
                "See the README's 'Unlock Data Source Change History' section to get a "
                "DropsTab API key and add it to .env."
            ),
        }
        unlock_cache["dump_risk"] = payload
        return payload

    raw_events = []
    scanned = 0
    for page in range(settings.MAX_UNLOCK_SCAN_PAGES):
        try:
            resp = await ds.get_dropstab_token_unlocks(page=page, page_size=settings.DROPSTAB_PAGE_SIZE)
        except Exception:
            break  # API 오류/키 만료 등 - 지금까지 모은 것만 사용

        page_items = _first(resp, "data", "items", "content", "result") or []
        if not page_items:
            break
        raw_events.extend(page_items)
        scanned += len(page_items)
        if len(page_items) < settings.DROPSTAB_PAGE_SIZE:
            break  # 마지막 페이지

    candidates = [_process_event(ev, now, window_end) for ev in raw_events]
    candidates = [c for c in candidates if c is not None]

    results = []
    for item in candidates:
        results.append(await _enrich_with_volume_impact(item))

    results.sort(key=lambda x: x["unlock_supply_pct"], reverse=True)
    payload = {
        "generated_at": _timestamp_now(),
        "window_days": DUMP_RISK_WINDOW_DAYS,
        "supply_pct_threshold": DUMP_RISK_SUPPLY_PCT_THRESHOLD,
        "protocols_scanned": scanned,
        "count": len(results),
        "unlocks": results,
    }
    unlock_cache["dump_risk"] = payload
    return payload


async def _refresh_unlock_cache_onchain() -> dict:
    """
    DropsTab 유료 플랜 없이 돌아가는 무료 경로. Sablier 프로토콜로 온체인
    베스팅되는 물량을 직접 스캔해서, "유통량 대비 아직 안 풀린 잠긴 물량 비율"이
    임계값(DUMP_RISK_SUPPLY_PCT_THRESHOLD) 이상인 토큰만 골라낸다.

    DropsTab 경로와의 핵심 차이(README/design 문서에 상세):
    - 정확한 "D-day"(cliff/베스팅 종료 타임스탬프)는 제공하지 못한다 - Sablier
      GraphQL 스키마의 해당 필드명을 이 세션에서 확인하지 못했기 때문
      (app/data_sources.py 상단 주석 참고). 그래서 days_until_unlock=None,
      timing_precision="pending_schema_verification"으로 명시한다.
    - "락업 해제 예정"이 아니라 "현재 잠겨있는 물량"을 본다 - 즉 몇 %가 앞으로
      언제 풀리는지가 아니라, 지금 이 순간 유통량 대비 얼마나 큰 물량이
      베스팅 컨트랙트에 묶여있는지(잠재적 매도 물량 규모)를 보여준다.
    - Sablier로 베스팅되는 토큰만 잡힌다 - 다른 방식(커스텀 컨트랙트, 거래소
      자체 락업)은 커버하지 못한다. 그래서 coverage_notice를 응답에 포함시켜
      "이 목록에 없다고 안전하다는 뜻이 아니다"를 명시한다.
    """
    try:
        streams = await ds.get_sablier_active_streams(limit=200)
    except Exception as e:
        logger.warning("Sablier 온체인 조회 실패: %s", e)
        streams = []

    # 심볼별로 잠긴 물량(intactAmount, decimals 반영)을 합산
    locked_by_symbol: dict[str, float] = {}
    contract_by_symbol: dict[str, str] = {}
    deposit_by_symbol: dict[str, float] = {}
    withdrawn_by_symbol: dict[str, float] = {}
    for s in streams:
        asset = s.get("asset") or {}
        symbol = str(asset.get("symbol") or "").upper()
        decimals = asset.get("decimals")
        if not symbol or decimals is None:
            continue
        try:
            intact_raw = float(s.get("intactAmount") or 0)
            intact = intact_raw / (10 ** int(decimals))
        except (TypeError, ValueError):
            continue
        if intact <= 0:
            continue
        locked_by_symbol[symbol] = locked_by_symbol.get(symbol, 0.0) + intact
        contract_by_symbol.setdefault(symbol, asset.get("address", ""))
        try:
            deposit_raw = float(s.get("depositAmount") or 0) / (10 ** int(decimals))
            withdrawn_raw = float(s.get("withdrawnAmount") or 0) / (10 ** int(decimals))
        except (TypeError, ValueError):
            deposit_raw = 0.0
            withdrawn_raw = 0.0
        deposit_by_symbol[symbol] = deposit_by_symbol.get(symbol, 0.0) + deposit_raw
        withdrawn_by_symbol[symbol] = withdrawn_by_symbol.get(symbol, 0.0) + withdrawn_raw

    results = []
    for symbol, locked_amount in locked_by_symbol.items():
        coin_id = ds._COINGECKO_IDS.get(symbol)
        if not coin_id:
            continue  # 유통량을 조회할 수 있는 매핑이 없는 심볼은 스킵 (추측하지 않음)
        try:
            info = await ds.get_coingecko_token_contract_and_supply(coin_id)
        except Exception as e:
            logger.warning("CoinGecko 유통량 조회 실패 (%s): %s", symbol, e)
            continue

        circulating_supply = info.get("circulating_supply")
        if not circulating_supply or circulating_supply <= 0:
            continue

        unlock_supply_pct = round((locked_amount / circulating_supply) * 100, 2)
        if unlock_supply_pct < DUMP_RISK_SUPPLY_PCT_THRESHOLD:
            continue

        deposit_total = deposit_by_symbol.get(symbol, 0.0)
        withdrawn_total = withdrawn_by_symbol.get(symbol, 0.0)
        vesting_progress_pct = (
            round(withdrawn_total / deposit_total * 100, 2) if deposit_total > 0 else None
        )

        results.append({
            "token": symbol,
            "onchain_contract": contract_by_symbol.get(symbol),
            "unlock_date_utc": None,
            "days_until_unlock": None,
            "timing_precision": "pending_schema_verification",
            "unlock_supply_pct": unlock_supply_pct,
            "unlock_amount": round(locked_amount, 4),
            "vesting_deposit_amount": round(deposit_total, 4) if deposit_total > 0 else None,
            "vesting_withdrawn_amount": round(withdrawn_total, 4) if deposit_total > 0 else None,
            "vesting_progress_pct": vesting_progress_pct,
            "is_insider_vc_team": None,
            "category": "onchain_vesting_stream (unclassified)",
            "risk_level": _risk_level(unlock_supply_pct, False, None),
            "data_source": "onchain_sablier",
        })

    results.sort(key=lambda x: x["unlock_supply_pct"], reverse=True)
    payload = {
        "generated_at": _timestamp_now(),
        "window_days": None,
        "supply_pct_threshold": DUMP_RISK_SUPPLY_PCT_THRESHOLD,
        "protocols_scanned": len(streams),
        "count": len(results),
        "unlocks": results,
        "data_source": "onchain_sablier",
        "coverage_notice": (
            "This data only covers supply vested on-chain via the Sablier protocol. "
            "Lockups through other mechanisms (custom vesting contracts, exchange-side "
            "lockups, etc.) are not covered, so a token's absence from this list does "
            "not mean it has no lockup. Exact unlock timing (D-day) is not yet "
            "provided; this only computes the 'currently locked' supply ratio "
            "(timing_precision=pending_schema_verification). vesting_progress_pct "
            "(withdrawn_amount / deposit_amount * 100, aggregated across a token's "
            "Sablier streams) shows how far along the vesting schedule already is - "
            "null when deposit data wasn't available."
        ),
    }
    unlock_cache["dump_risk"] = payload
    return payload


def _risk_level(supply_pct: float, is_insider: bool, impact_pct) -> str:
    score = supply_pct
    if is_insider:
        score += 2
    if impact_pct and impact_pct > 50:
        score += 3
    if score >= 8:
        return "HIGH"
    if score >= 4:
        return "MEDIUM"
    return "LOW"


async def get_dump_risk() -> dict:
    cached = unlock_cache.get("dump_risk")
    if cached:
        return cached
    # 캐시가 비어있으면(서버 첫 기동 등) 즉석에서 1회 계산
    return await refresh_unlock_cache()


async def _get_symbol_dump_risk_onchain(symbol: str) -> dict:
    """
    get_symbol_dump_risk()의 온체인(Sablier) 경로. DropsTab 키 없이 특정 심볼
    하나에 대해 "현재 온체인에 잠겨있는 물량 비율"을 계산한다.

    스트림이 하나도 안 잡히면, 이건 "안전하다"는 뜻이 아니라 "Sablier로는
    못 찾았다"는 뜻이므로 reason=no_onchain_vesting_found로 정직하게 표시하고
    안전하다고 암시하는 문구는 절대 넣지 않는다.
    """
    coin_id = ds._COINGECKO_IDS.get(symbol)
    if not coin_id:
        return {
            "available": False,
            "symbol": symbol,
            "reason": "symbol_not_mapped",
            "message": (
                f"No CoinGecko mapping exists for {symbol}, so its contract address/"
                "circulating supply could not be looked up. Add it to _COINGECKO_IDS "
                "in app/data_sources.py to support it."
            ),
        }

    try:
        info = await ds.get_coingecko_token_contract_and_supply(coin_id)
    except Exception as e:
        return {
            "available": False,
            "symbol": symbol,
            "reason": "upstream_error",
            "message": f"CoinGecko lookup failed: {e}",
        }

    circulating_supply = info.get("circulating_supply")
    platforms = info.get("platforms") or {}
    if not circulating_supply or circulating_supply <= 0 or not platforms:
        return {
            "available": False,
            "symbol": symbol,
            "reason": "insufficient_token_metadata",
            "message": f"Could not obtain circulating supply or contract address info for {symbol} from CoinGecko.",
        }

    total_locked = 0.0
    total_deposit = 0.0
    total_withdrawn = 0.0
    matched_contract = None
    for chain, address in platforms.items():
        try:
            streams = await ds.get_sablier_streams_for_token(address)
        except Exception as e:
            logger.warning("Sablier 조회 실패 (%s/%s): %s", symbol, chain, e)
            continue
        for s in streams:
            asset = s.get("asset") or {}
            decimals = asset.get("decimals")
            if decimals is None:
                continue
            try:
                intact = float(s.get("intactAmount") or 0) / (10 ** int(decimals))
            except (TypeError, ValueError):
                continue
            if intact > 0:
                total_locked += intact
                matched_contract = matched_contract or address
                try:
                    total_deposit += float(s.get("depositAmount") or 0) / (10 ** int(decimals))
                    total_withdrawn += float(s.get("withdrawnAmount") or 0) / (10 ** int(decimals))
                except (TypeError, ValueError):
                    pass

    if total_locked <= 0:
        return {
            "available": True,
            "symbol": symbol,
            "reason": "no_onchain_vesting_found",
            "message": (
                f"No active Sablier vesting streams were found for {symbol}. "
                "This does not mean there is no lockup - it means this method did not "
                "find one. Vesting via other mechanisms (custom vesting contracts, "
                "exchange-side lockups) is not detected by this lookup."
            ),
            "generated_at": _timestamp_now(),
        }

    unlock_supply_pct = round((total_locked / circulating_supply) * 100, 2)
    vesting_progress_pct = (
        round(total_withdrawn / total_deposit * 100, 2) if total_deposit > 0 else None
    )
    return {
        "available": True,
        "symbol": symbol,
        "onchain_contract": matched_contract,
        "unlock_date_utc": None,
        "days_until_unlock": None,
        "timing_precision": "pending_schema_verification",
        "unlock_supply_pct": unlock_supply_pct,
        "unlock_amount": round(total_locked, 4),
        "vesting_deposit_amount": round(total_deposit, 4) if total_deposit > 0 else None,
        "vesting_withdrawn_amount": round(total_withdrawn, 4) if total_deposit > 0 else None,
        "vesting_progress_pct": vesting_progress_pct,
        "is_insider_vc_team": None,
        "category": "onchain_vesting_stream (unclassified)",
        "sell_pressure_risk_level": _risk_level(unlock_supply_pct, False, None),
        "data_source": "onchain_sablier",
        "generated_at": _timestamp_now(),
    }


async def get_symbol_dump_risk(symbol: str) -> dict:
    """
    특정 심볼 1개에 대한 락업 해제 D-Day / 유통량 대비 해제 비율 / 매도압력 점수.
    MCP 도구 get_token_dump_risk가 사용하는 진입점.

    DropsTab API 키가 있으면 DropsTab 경로(정확한 D-day 제공)를 쓰고, 없으면
    Sablier 온체인 조회 경로(_get_symbol_dump_risk_onchain, 무료지만 정확한
    날짜 대신 "현재 잠긴 물량 비율"만 제공)로 자동 전환한다.
    """
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return {
            "available": False,
            "symbol": symbol,
            "reason": "invalid_symbol",
            "message": "The symbol parameter is empty. Example: 'ATH', 'AO', 'CPOOL'",
        }

    if not settings.DROPSTAB_API_KEY:
        return await _get_symbol_dump_risk_onchain(symbol)

    try:
        detail = await ds.get_dropstab_token_unlock_detail(symbol)
    except Exception as e:
        return {
            "available": False,
            "symbol": symbol,
            "reason": "upstream_error",
            "message": f"DropsTab lookup failed: {e}",
        }

    events = _first(detail, "events", "unlocks", "data", "items") or []
    if isinstance(detail, list):
        events = detail

    now = datetime.now(timezone.utc)
    upcoming = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        event_time = _parse_event_date(_first(ev, "date", "unlockDate", "eventDate", "timestamp"))
        if event_time is None or event_time < now:
            continue
        supply_pct = _first(ev, "percentage", "unlockPercentage", "percentOfSupply", "supplyPercent")
        try:
            supply_pct = float(supply_pct)
        except (TypeError, ValueError):
            supply_pct = None
        upcoming.append((event_time, ev, supply_pct))

    if not upcoming:
        return {
            "available": True,
            "symbol": symbol,
            "reason": "no_upcoming_unlock",
            "message": f"No upcoming unlock events were found for {symbol}.",
        }

    upcoming.sort(key=lambda t: t[0])
    event_time, ev, supply_pct = upcoming[0]

    amount = _first(ev, "amount", "unlockAmount", "noOfTokens")
    category = str(_first(ev, "category", "unlockType", "type") or "")
    is_insider = _is_insider_category(category)

    result = {
        "available": True,
        "symbol": symbol,
        "unlock_date_utc": event_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_until_unlock": round((event_time - now).total_seconds() / 86400, 1),
        "unlock_supply_pct": round(supply_pct, 2) if supply_pct is not None else None,
        "unlock_amount": amount,
        "is_insider_vc_team": is_insider,
        "category": category or "unknown",
        "generated_at": _timestamp_now(),
    }

    if supply_pct is not None:
        item = {
            "token": symbol,
            "unlock_amount": amount,
            "unlock_supply_pct": round(supply_pct, 2),
            "is_insider_vc_team": is_insider,
        }
        enriched = await _enrich_with_volume_impact(item)
        result["volume_impact_pct"] = enriched.get("volume_impact_pct")
        result["sell_pressure_risk_level"] = enriched.get("risk_level", _risk_level(supply_pct, is_insider, None))
    else:
        result["volume_impact_pct"] = None
        result["sell_pressure_risk_level"] = None

    return result


# 프리미엄 급등 감지를 위해 최근 1시간 값을 짧게 보관 (심볼별)
_premium_history: dict = {}


_KIMCHI_CEX_SOURCE_NOTICE = (
    "binance_price_usdt is a legacy field name kept for backward compatibility - it is "
    "NOT a live Binance orderbook price. The actual source is Coinbase spot (CoinGecko "
    "fallback), same as arb-spread-matrix and dex-liquidity-slippage (see "
    "app/data_sources.py::get_binance_price_usdt for why the name doesn't match the "
    "source: a past Render shared-IP block from Binance forced the switch). New "
    "integrations should read cex_reference_price_usdt / cex_price_source instead."
)


@ttl_cached(price_cache, key_fn=lambda symbol="BTC": f"kimchi:{symbol}")
async def get_kimchi_alert(symbol: str = "BTC") -> dict:
    """
    업비트(KRW-{symbol}) vs 코인베이스/CoinGecko({symbol}) 김치프리미엄 계산.
    app/cache.py의 ttl_cached() 데코레이터로 캐싱한다(TTL은
    settings.KIMCHI_CACHE_TTL_SECONDS, 2026-09 기준 30초 - 봇의 초 단위 연타
    호출로부터 원가를 방어하는 목적. 캐시와 무관하게 호출자는 매번 x402로
    과금된다 - app/cache.py의 ttl_cached() docstring "왜 이게 순마진 100%
    방어인가" 참고).

    정직하게 밝혀둘 점: 응답 필드 `binance_price_usdt`는 실제로는 바이낸스가
    아니라 코인베이스 현물가(폴백 CoinGecko)다 - 이름은 하위호환 때문에 유지하고,
    같은 값을 정직한 이름(`cex_reference_price_usdt`)으로도 같이 내려준다
    (2026-09-14, 도그푸딩 봇 실사용 피드백 반영).
    """
    upbit_data = await ds.get_upbit_price_krw(f"KRW-{symbol}")
    upbit_price_krw = float(upbit_data.get("trade_price", 0))
    usdkrw_rate = await ds.get_upbit_usdkrw_rate()
    binance_price_usdt = await ds.get_binance_price_usdt(f"{symbol}USDT")

    if usdkrw_rate <= 0 or binance_price_usdt <= 0:
        raise ValueError("가격 데이터를 가져오지 못했습니다 (환율 또는 바이낸스 시세 오류)")

    binance_price_krw_equiv = binance_price_usdt * usdkrw_rate
    premium_pct = ((upbit_price_krw / binance_price_krw_equiv) - 1) * 100

    now_ts = time.time()
    history = _premium_history.setdefault(symbol, [])
    history.append((now_ts, premium_pct))
    # 1시간 이전 기록 제거
    cutoff = now_ts - 3600
    _premium_history[symbol] = [h for h in history if h[0] >= cutoff]

    premium_1h_ago = _premium_history[symbol][0][1] if _premium_history[symbol] else premium_pct
    surge_1h_pct = round(premium_pct - premium_1h_ago, 2)

    is_reverse_premium_alert = premium_pct <= KIMCHI_REVERSE_PREMIUM_THRESHOLD
    is_surge_alert = surge_1h_pct >= KIMCHI_SURGE_THRESHOLD

    payload = {
        "generated_at": _timestamp_now(),
        "symbol": symbol,
        "upbit_price_krw": upbit_price_krw,
        "binance_price_usdt": binance_price_usdt,
        "cex_reference_price_usdt": binance_price_usdt,
        "cex_price_source": "coinbase_spot_or_coingecko_fallback",
        "usdkrw_rate_estimate": round(usdkrw_rate, 2),
        "kimchi_premium_pct": round(premium_pct, 3),
        "premium_change_1h_pct": surge_1h_pct,
        "alerts": {
            "reverse_premium": is_reverse_premium_alert,
            "premium_surge_1h": is_surge_alert,
        },
        "thresholds": {
            "reverse_premium_pct": KIMCHI_REVERSE_PREMIUM_THRESHOLD,
            "surge_1h_pct": KIMCHI_SURGE_THRESHOLD,
        },
        "notice": _KIMCHI_CEX_SOURCE_NOTICE,
    }
    return payload



def _bool_or_none(v) -> bool | None:
    """GoPlus는 불리언을 문자열 "1"/"0"으로 주는 경우가 많아 통일해서 변환한다."""
    if v is None:
        return None
    return str(v) == "1" or v is True


async def get_token_risk(chain_id: int, contract_address: str) -> dict:
    """
    GoPlus Security를 1순위로, 실패 시 Honeypot.is로 폴백해서 토큰 보안/허니팟
    위험도를 조회한다. GET /v1/security/token-risk가 사용한다 (main.py 참고).
    """
    contract_address = contract_address.lower()
    owner_address = None
    data_source = "goplus"
    notice = None

    try:
        gp = await ds.get_goplus_token_security(chain_id, contract_address)
        is_honeypot = _bool_or_none(gp.get("is_honeypot"))
        buy_tax = float(gp.get("buy_tax") or 0) * 100
        sell_tax = float(gp.get("sell_tax") or 0) * 100
        is_mintable = _bool_or_none(gp.get("is_mintable"))
        is_open_source = _bool_or_none(gp.get("is_open_source"))
        owner_address = gp.get("owner_address") or None
        owner_renounced = (
            owner_address in ("", "0x0000000000000000000000000000000000000000", None)
            if owner_address is not None
            else None
        )
        holder_count = (
            int(gp["holder_count"]) if gp.get("holder_count") not in (None, "") else None
        )
        is_in_dex = _bool_or_none(gp.get("is_in_dex"))
        token_name = gp.get("token_name") or None
        token_symbol = gp.get("token_symbol") or None
        # 2026-09-18 추가: GoPlus 응답에 이미 들어있는데 그동안 버려지던 개별
        # 위험 신호들 - is_honeypot 하나로는 놓칠 수 있는 신호를 노출한다
        # (추가 업스트림 호출 없음, 이 응답 안에 이미 있던 필드들).
        cannot_buy = _bool_or_none(gp.get("cannot_buy"))
        cannot_sell_all = _bool_or_none(gp.get("cannot_sell_all"))
        hidden_owner = _bool_or_none(gp.get("hidden_owner"))
        transfer_pausable = _bool_or_none(gp.get("transfer_pausable"))
        selfdestruct = _bool_or_none(gp.get("selfdestruct"))
        is_proxy = _bool_or_none(gp.get("is_proxy"))
        is_blacklisted = _bool_or_none(gp.get("is_blacklisted"))
        slippage_modifiable = _bool_or_none(gp.get("slippage_modifiable"))
        trading_cooldown = _bool_or_none(gp.get("trading_cooldown"))
        try:
            owner_percent = round(float(gp.get("owner_percent") or 0) * 100, 2)
        except (TypeError, ValueError):
            owner_percent = None
    except Exception as e:
        logger.warning("GoPlus 조회 실패, Honeypot.is로 폴백합니다: %s", e)
        try:
            hp = await ds.get_honeypot_is_check(chain_id, contract_address)
        except Exception as e2:
            return {
                "generated_at": _timestamp_now(),
                "chain_id": chain_id,
                "contract_address": contract_address,
                "risk_level": "UNKNOWN",
                "risk_flags": ["data_unavailable"],
                "data_source": "none",
                "notice": f"Both GoPlus and Honeypot.is lookups failed: {e2}",
            }
        honeypot_result = hp.get("honeypotResult") or {}
        simulation = hp.get("simulationResult") or {}
        contract_code = hp.get("contractCode") or {}
        token_info = hp.get("token") or {}
        is_honeypot = honeypot_result.get("isHoneypot")
        buy_tax = simulation.get("buyTax")
        sell_tax = simulation.get("sellTax")
        is_mintable = None
        is_open_source = contract_code.get("openSource")
        owner_renounced = None
        holder_count = token_info.get("totalHolders")
        is_in_dex = None
        token_name = token_info.get("name")
        token_symbol = token_info.get("symbol")
        data_source = "honeypot_is"
        notice = "GoPlus lookup failed; using Honeypot.is fallback data (narrower field coverage)."
        # Honeypot.is 폴백 경로는 아래 GoPlus 전용 필드를 제공하지 않는다 - 항상 null.
        cannot_buy = None
        cannot_sell_all = None
        hidden_owner = None
        transfer_pausable = None
        selfdestruct = None
        is_proxy = None
        is_blacklisted = None
        slippage_modifiable = None
        trading_cooldown = None
        owner_percent = None

    flags = []
    if is_honeypot:
        flags.append("honeypot")
    if is_mintable:
        flags.append("mintable")
    if is_open_source is False:
        flags.append("closed_source")
    if owner_renounced is False:
        flags.append("owner_not_renounced")
    if buy_tax and buy_tax >= 10:
        flags.append("high_buy_tax")
    if sell_tax and sell_tax >= 10:
        flags.append("high_sell_tax")
    # 2026-09-18 추가: 새로 노출한 GoPlus 필드 중 그 자체로 명확한 위험 신호인
    # 것만 risk_flags/risk_level 판정에 반영한다 - is_proxy(업그레이드 가능
    # 컨트랙트는 정상적인 DeFi 프로젝트에도 흔함)와 trading_cooldown(봇 방지
    # 목적으로도 흔히 쓰임)은 그 자체로 위험 신호가 아니므로 반영하지 않고
    # 원본 값만 노출한다(오탐으로 정상 토큰을 MEDIUM으로 밀어올리는 것 방지).
    if cannot_buy:
        flags.append("cannot_buy")
    if cannot_sell_all:
        flags.append("cannot_sell_all")
    if hidden_owner:
        flags.append("hidden_owner")
    if transfer_pausable:
        flags.append("transfer_pausable")
    if selfdestruct:
        flags.append("selfdestruct")
    if is_blacklisted:
        flags.append("is_blacklisted")
    if slippage_modifiable:
        flags.append("slippage_modifiable")
    if owner_percent is not None and owner_percent >= 50:
        flags.append("high_owner_concentration")

    if is_honeypot or (sell_tax and sell_tax >= 50):
        risk_level = "HIGH"
    elif flags:
        risk_level = "MEDIUM"
    else:
        risk_level = "LOW"

    return {
        "generated_at": _timestamp_now(),
        "chain_id": chain_id,
        "contract_address": contract_address,
        "token_name": token_name,
        "token_symbol": token_symbol,
        "is_honeypot": is_honeypot,
        "buy_tax_pct": round(buy_tax, 2) if buy_tax is not None else None,
        "sell_tax_pct": round(sell_tax, 2) if sell_tax is not None else None,
        "is_mintable": is_mintable,
        "is_open_source": is_open_source,
        "owner_renounced": owner_renounced,
        "owner_address": owner_address if data_source == "goplus" else None,
        "holder_count": holder_count,
        "is_in_dex": is_in_dex,
        "cannot_buy": cannot_buy,
        "cannot_sell_all": cannot_sell_all,
        "hidden_owner": hidden_owner,
        "transfer_pausable": transfer_pausable,
        "selfdestruct": selfdestruct,
        "is_proxy": is_proxy,
        "is_blacklisted": is_blacklisted,
        "slippage_modifiable": slippage_modifiable,
        "trading_cooldown": trading_cooldown,
        "owner_percent": owner_percent,
        "risk_level": risk_level,
        "risk_flags": flags,
        "data_source": data_source,
        "notice": notice,
    }


_LP_BURN_ADDRESSES = {
    "0x0000000000000000000000000000000000dead",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000000",
}

_CONTRACT_HEALTH_NOTICE = (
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
)


def _compute_lp_lock_health(gp: dict) -> dict:
    """GoPlus token_security 응답(gp)에서 LP 잠금(is_locked)/소각(burn address)
    비율만 뽑아 계산한다 - get_contract_health_audit과 get_token_prescreen이
    똑같은 GoPlus 응답을 받아서 이 계산을 공유한다(추가 업스트림 호출 없음).
    2026-10-11: 저가 프리스크린 티어 추가하면서 중복 코드 없이 재사용하도록 분리."""
    lp_holders_raw = gp.get("lp_holders") or []

    try:
        lp_total_supply = float(gp.get("lp_total_supply") or 0) or None
    except (TypeError, ValueError):
        lp_total_supply = None

    lp_holder_count = len(lp_holders_raw) if lp_holders_raw else None

    locked_pct = 0.0
    burned_pct = 0.0
    unlocked_holder_pcts: list[float] = []
    for h in lp_holders_raw:
        addr = (h.get("address") or "").lower()
        try:
            pct = float(h.get("percent") or 0) * 100
        except (TypeError, ValueError):
            pct = 0.0
        is_locked_flag = str(h.get("is_locked")) in ("1", "true", "True")
        if addr in _LP_BURN_ADDRESSES:
            burned_pct += pct
        elif is_locked_flag:
            locked_pct += pct
        else:
            unlocked_holder_pcts.append(pct)

    unlocked_holder_pcts.sort(reverse=True)
    top_unlocked_holder_pct = unlocked_holder_pcts[0] if unlocked_holder_pcts else 0.0
    # top_unlocked_holder_pct는 "지갑 1개가 50%를 넘게 들고 있나"만 잡는다 - 여러
    # 지갑이 각자 50% 밑으로 나눠 들었지만 합치면 LP 대부분을 쥔 경우는 놓친다.
    # top5_unlocked_holder_pct(상위 5개 지갑 합산)로 그 사각지대를 보강한다
    # (추가 업스트림 호출 없음 - 이미 받아온 lp_holders_raw를 재사용할 뿐).
    top5_unlocked_holder_pct = sum(unlocked_holder_pcts[:5])

    risk_flags: list[str] = []
    if not lp_holders_raw:
        liquidity_health = "NO_LP_DATA"
        risk_flags.append("lp_data_unavailable")
    else:
        secured_pct = locked_pct + burned_pct
        if secured_pct >= 95:
            liquidity_health = "LOCKED"
        elif secured_pct >= 50:
            liquidity_health = "PARTIALLY_LOCKED"
        else:
            liquidity_health = "UNLOCKED"
            risk_flags.append("lp_mostly_unlocked")
        if top_unlocked_holder_pct >= 50:
            risk_flags.append("single_holder_concentration")

    return {
        "lp_total_supply": lp_total_supply,
        "lp_holder_count": lp_holder_count,
        "lp_locked_pct": round(locked_pct, 2) if lp_holders_raw else None,
        "lp_burned_pct": round(burned_pct, 2) if lp_holders_raw else None,
        "top_unlocked_holder_pct": round(top_unlocked_holder_pct, 2) if lp_holders_raw else None,
        "top5_unlocked_holder_pct": round(top5_unlocked_holder_pct, 2) if lp_holders_raw else None,
        "liquidity_health": liquidity_health,
        "risk_flags": risk_flags,
    }


async def get_contract_health_audit(chain_id: int, contract_address: str) -> dict:
    """
    token_risk와 동일한 GoPlus Security token_security 응답(추가 업스트림 호출
    없음)에서 LP(유동성 풀) 보유자의 잠금(is_locked)/소각(burn address) 비율만
    뽑아서 계산하는 경량 감사 도구. GET /v1/security/contract-health-audit가
    사용한다 (main.py 참고).

    의도적으로 하지 않는 것: "의심스러운 트랜잭션" 같은 정성적 판단은 절대 하지
    않는다 - GoPlus가 준 숫자(잠금/소각 비율)만 그대로 계산해서 보여준다.
    Honeypot.is는 LP 락업 데이터를 제공하지 않으므로 이 도구는 GoPlus 실패 시
    폴백이 없다.
    """
    contract_address = contract_address.lower()

    try:
        gp = await ds.get_goplus_token_security(chain_id, contract_address)
    except Exception as e:
        return {
            "generated_at": _timestamp_now(),
            "chain_id": chain_id,
            "contract_address": contract_address,
            "liquidity_health": "UNKNOWN",
            "risk_flags": ["data_unavailable"],
            "data_source": "none",
            "notice": f"GoPlus lookup failed (this tool has no fallback source for LP lock data): {e}",
        }

    token_name = gp.get("token_name") or None
    token_symbol = gp.get("token_symbol") or None
    lp_health = _compute_lp_lock_health(gp)

    return {
        "generated_at": _timestamp_now(),
        "chain_id": chain_id,
        "contract_address": contract_address,
        "token_name": token_name,
        "token_symbol": token_symbol,
        **lp_health,
        "data_source": "goplus",
        "notice": _CONTRACT_HEALTH_NOTICE,
    }


# 2026-10-11 추가: GoPlus의 chain_id(EVM 체인ID)와 GeckoTerminal의 network slug는
# 같은 체인을 가리키지만 표기가 다르다 - token_prescreen이 두 소스(GoPlus LP락 +
# GeckoTerminal 유동성)를 한 번에 묶으려면 둘을 매핑해야 한다. 이 프로젝트가 실제로
# 테스트/운영하는 체인은 Base뿐이고, 나머지는 공개적으로 알려진 GeckoTerminal
# network id를 참고로 추가한 것 - 매핑에 없는 chain_id는 에러 없이 liquidity_usd만
# null로 둔다(아래 get_token_prescreen 참고).
_CHAIN_ID_TO_GECKOTERMINAL_NETWORK = {
    8453: "base",
    1: "eth",
    56: "bsc",
    137: "polygon_pos",
    42161: "arbitrum",
    10: "optimism",
    43114: "avax",
}

_TOKEN_PRESCREEN_NOTICE = (
    "Cheap first-pass filter only - combines GoPlus's LP lock/burn check (same "
    "signal as security.contract_health_audit, same underlying GoPlus call, no "
    "extra upstream cost) with GeckoTerminal's top-pool USD liquidity (same source "
    "as dex.liquidity_slippage). Does NOT check honeypot/tax/mint risk (use "
    "security.token_risk) or give the full LP-holder breakdown (top_unlocked_holder_pct, "
    "lp_holder_count, etc. - use security.contract_health_audit for that). Intended use: "
    "call this first on a batch of candidates to cheaply drop the ones with no real "
    "liquidity or unlocked LP, then only spend the pricier token_risk/token_diagnostic "
    "calls on survivors. liquidity_usd is null when chain_id isn't one this endpoint "
    "maps to a GeckoTerminal network for (currently: Base, Ethereum, BSC, Polygon, "
    "Arbitrum, Optimism, Avalanche) - LP lock data is unaffected by this, since GoPlus "
    "takes chain_id directly. liquidity_health shares the exact same categories and "
    "thresholds as security.contract_health_audit (LOCKED >=95% secured, "
    "PARTIALLY_LOCKED >=50%, else UNLOCKED; NO_LP_DATA when GoPlus has no LP holder data). "
    "liquidity_usd pool selection skips pools whose 24h trading volume is implausibly "
    "tiny relative to their reported reserve (likely corrupted/fake liquidity data) in "
    "favor of a pool with corroborating volume, when one exists - see dex.liquidity_slippage "
    "for the real-world case that prompted this."
)


async def get_token_prescreen(chain_id: int, contract_address: str) -> dict:
    """
    저가 1차 스크리닝: GoPlus LP락(contract_health_audit과 동일 호출, 추가
    업스트림 비용 없음) + GeckoTerminal 최대유동성 풀(dex_liquidity_slippage와
    동일 소스)만 묶어서 가장 가벼운 "이 후보, 더 비싼 전체 검사를 돌릴 가치가
    있나" 필터를 제공한다. GET /v1/security/token-prescreen이 사용한다
    (main.py 참고).

    2026-09-14 도그푸딩 피드백에서 나온 아이디어: 신규 토큰 후보 100개 중
    98개가 유동성/LP락 기본 필터에서 어차피 걸러지는데, 그런 후보에도 전체
    token_diagnostic($0.03)이 그대로 나가는 게 비효율적이라는 실사용 관찰.
    호출당 upstream 비용은 contract_health_audit과 동일(GoPlus 1회 호출
    재사용)하지만, 응답을 의도적으로 최소화해서 더 싼 티어로 제공한다.
    """
    contract_address = contract_address.lower()

    try:
        gp = await ds.get_goplus_token_security(chain_id, contract_address)
        lp_health = _compute_lp_lock_health(gp)
        goplus_ok = True
    except Exception as e:
        lp_health = {
            "liquidity_health": "UNKNOWN",
            "risk_flags": ["lp_data_unavailable"],
        }
        goplus_ok = False
        goplus_error = str(e)

    network = _CHAIN_ID_TO_GECKOTERMINAL_NETWORK.get(chain_id)
    liquidity_usd = None
    risk_flags = list(lp_health.get("risk_flags") or [])
    if network is None:
        risk_flags.append("liquidity_data_unavailable")
    else:
        try:
            pools = await ds.get_geckoterminal_pools_for_token(network, contract_address)
            best_pool = _pick_most_liquid_pool(pools)
            if best_pool:
                attrs = best_pool.get("attributes") or {}
                try:
                    liquidity_usd = float(attrs.get("reserve_in_usd") or 0) or None
                except (TypeError, ValueError):
                    liquidity_usd = None
            if liquidity_usd is None:
                risk_flags.append("liquidity_data_unavailable")
        except Exception:
            risk_flags.append("liquidity_data_unavailable")

    if not goplus_ok:
        data_source = "geckoterminal" if network is not None else "none"
        notice = _TOKEN_PRESCREEN_NOTICE + f" (GoPlus lookup failed, LP lock status unavailable: {goplus_error})"
    elif network is None:
        data_source = "goplus"
        notice = _TOKEN_PRESCREEN_NOTICE
    else:
        data_source = "goplus+geckoterminal"
        notice = _TOKEN_PRESCREEN_NOTICE

    return {
        "generated_at": _timestamp_now(),
        "chain_id": chain_id,
        "contract_address": contract_address,
        "liquidity_usd": liquidity_usd,
        "liquidity_health": lp_health.get("liquidity_health", "UNKNOWN"),
        "risk_flags": sorted(set(risk_flags)),
        "data_source": data_source,
        "notice": notice,
    }


_TOKEN_AUTHENTICITY_NOTICE = (
    "Checks whether this contract impersonates a known mainstream asset, using "
    "GoPlus's fake_token/trust_list/honeypot_with_same_creator fields (same "
    "token_security call as security.token_risk/contract_health_audit/"
    "token_prescreen, no extra upstream cost). flagged_as_counterfeit=false is "
    "NOT proof of authenticity - only that GoPlus found no such flag at query "
    "time. No honeypot/tax/LP checks here - use token_risk/contract_health_audit "
    "for those. No Honeypot.is fallback exists for these fields."
)


async def get_token_authenticity(chain_id: int, contract_address: str) -> dict:
    """
    GoPlus token_security 응답의 fake_token/trust_list/honeypot_with_same_creator
    필드만 뽑아서 "이 컨트랙트가 유명 자산을 사칭하는가"를 알려준다.
    token_risk/contract_health_audit/token_prescreen과 동일한
    ds.get_goplus_token_security 호출을 재사용 - 추가 업스트림 비용 없음.
    GET /v1/security/token-authenticity가 사용한다 (main.py 참고).

    2026-10-11 조사 세션에서 실측 검증: 실제 사칭 토큰(가짜 USDC, Base
    0x4fbEB3fE0F3131eFC089BB4094618E5cfaF906f4)으로 테스트했을 때
    fake_token.value=1, true_token_address가 진짜 Circle USDC 주소
    (0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913)와 정확히 일치하는 것을 확인함.
    진짜 원본 토큰(CLANKER)은 fake_token/trust_list 필드 자체가 응답에서
    생략됨 - 정상 동작(사칭이 아니므로 플래그가 안 붙는 것).
    """
    contract_address = contract_address.lower()
    try:
        gp = await ds.get_goplus_token_security(chain_id, contract_address)
    except Exception as e:
        return {
            "generated_at": _timestamp_now(),
            "chain_id": chain_id,
            "contract_address": contract_address,
            "risk_flags": ["data_unavailable"],
            "data_source": "none",
            "notice": f"{_TOKEN_AUTHENTICITY_NOTICE} (GoPlus lookup failed: {e})",
        }

    token_name = gp.get("token_name") or None
    token_symbol = gp.get("token_symbol") or None

    fake_token = gp.get("fake_token") or {}
    flagged_as_counterfeit = bool(fake_token.get("value")) if fake_token else False
    true_token_address = (
        (fake_token.get("true_token_address") or None) if flagged_as_counterfeit else None
    )

    trust_list_raw = gp.get("trust_list")
    trust_list = bool(trust_list_raw) if trust_list_raw not in (None, "") else False

    try:
        honeypot_with_same_creator = int(gp.get("honeypot_with_same_creator") or 0)
    except (TypeError, ValueError):
        honeypot_with_same_creator = None

    risk_flags = []
    if flagged_as_counterfeit:
        risk_flags.append("flagged_as_counterfeit")
    if honeypot_with_same_creator:
        risk_flags.append("creator_has_other_honeypots")

    return {
        "generated_at": _timestamp_now(),
        "chain_id": chain_id,
        "contract_address": contract_address,
        "token_name": token_name,
        "token_symbol": token_symbol,
        "flagged_as_counterfeit": flagged_as_counterfeit,
        "true_token_address": true_token_address,
        "trust_list": trust_list,
        "honeypot_with_same_creator": honeypot_with_same_creator,
        "risk_flags": risk_flags,
        "data_source": "goplus",
        "notice": _TOKEN_AUTHENTICITY_NOTICE,
    }


_WHALE_AUDIT_NOTICE = (
    "This tool audits a wallet address you already know - it does not discover or rank "
    "'smart money' wallets, because Hyperliquid's public API has no leaderboard or "
    "large-trader disclosure endpoint. mark_price is derived from "
    "position_value_usd / size (Hyperliquid does not return a separate live quote in "
    "this response), so it can lag the true mark price briefly during fast moves. "
    "risk_flags are computed from fixed numeric thresholds only (leverage >= 20x -> "
    "HIGH_LEVERAGE, distance_to_liquidation_pct < 15 -> NEAR_LIQUIDATION), not a "
    "judgment call about the trader. max_leverage and return_on_equity_pct are "
    "Hyperliquid's own reported fields (not derived by this tool) - max_leverage is "
    "the ceiling the trader's account/asset settings allow, not the leverage actually "
    "in use, and return_on_equity_pct is Hyperliquid's own ROE definition, which can "
    "differ from a naive unrealized_pnl_usd / margin_used calculation."
)


async def get_whale_position_audit(address: str) -> dict:
    """
    Hyperliquid clearinghouseState 하나만 호출해서 특정 지갑의 현재 무기한 선물
    포지션 리스크(레버리지/청산가/미실현손익)를 계산한다. GET
    /v1/derivatives/whale-position-audit가 사용한다 (main.py 참고).

    설계 배경(app/data_sources.py의 get_hyperliquid_clearinghouse_state 주석
    참고): Hyperliquid 공개 API에는 "대규모 트레이더 발굴/리더보드" 기능이 없어서,
    이 도구는 "누가 스마트 머니냐"를 판단하지 않고 사용자가 이미 알고 있는 지갑
    주소 하나를 감사(audit)하는 용도로 설계했다. contract_health_audit와 동일한
    철학 - 업스트림 숫자를 그대로 계산해서 보여줄 뿐, 정성적 판단 없음.
    """
    address = (address or "").strip().lower()

    try:
        state = await ds.get_hyperliquid_clearinghouse_state(address)
    except Exception as e:
        return {
            "generated_at": _timestamp_now(),
            "wallet_address": address,
            "open_position_count": 0,
            "positions": [],
            "risk_flags": ["data_unavailable"],
            "data_source": "none",
            "notice": f"Hyperliquid lookup failed: {e}",
        }

    margin_summary = state.get("marginSummary") or {}

    def _f(val, default=None):
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    account_value = _f(margin_summary.get("accountValue"))
    total_margin_used = _f(margin_summary.get("totalMarginUsed"))
    total_notional = _f(margin_summary.get("totalNtlPos"))
    withdrawable = _f(state.get("withdrawable"))
    margin_usage_pct = (
        round(total_margin_used / account_value * 100, 2)
        if total_margin_used is not None and account_value
        else None
    )

    positions: list[dict] = []
    risk_flags: list[str] = []
    for entry in state.get("assetPositions") or []:
        pos = entry.get("position") or {}
        szi = _f(pos.get("szi"), 0.0) or 0.0
        size = abs(szi)
        side = "LONG" if szi >= 0 else "SHORT"
        entry_price = _f(pos.get("entryPx"))
        position_value = _f(pos.get("positionValue"))
        leverage_obj = pos.get("leverage") or {}
        leverage_value = _f(leverage_obj.get("value"))
        leverage_type = leverage_obj.get("type") or "unknown"
        max_leverage = _f(pos.get("maxLeverage"))
        unrealized_pnl = _f(pos.get("unrealizedPnl"))
        liquidation_price = _f(pos.get("liquidationPx"))
        return_on_equity_raw = _f(pos.get("returnOnEquity"))
        return_on_equity_pct = (
            round(return_on_equity_raw * 100, 2) if return_on_equity_raw is not None else None
        )

        mark_price = (
            round(position_value / size, 6) if position_value is not None and size else None
        )
        distance_to_liquidation_pct = None
        if mark_price and liquidation_price is not None:
            distance_to_liquidation_pct = round(
                abs(mark_price - liquidation_price) / mark_price * 100, 2
            )

        if leverage_value is not None and leverage_value >= 20:
            risk_flags.append(f"HIGH_LEVERAGE:{pos.get('coin')}")
        if distance_to_liquidation_pct is not None and distance_to_liquidation_pct < 15:
            risk_flags.append(f"NEAR_LIQUIDATION:{pos.get('coin')}")

        positions.append(
            {
                "coin": pos.get("coin"),
                "side": side,
                "size": size,
                "entry_price": entry_price,
                "mark_price": mark_price,
                "position_value_usd": position_value,
                "leverage": leverage_value,
                "leverage_type": leverage_type,
                "max_leverage": max_leverage,
                "unrealized_pnl_usd": unrealized_pnl,
                "return_on_equity_pct": return_on_equity_pct,
                "liquidation_price": liquidation_price,
                "distance_to_liquidation_pct": distance_to_liquidation_pct,
            }
        )

    return {
        "generated_at": _timestamp_now(),
        "wallet_address": address,
        "account_value_usd": account_value,
        "total_margin_used_usd": total_margin_used,
        "total_notional_position_usd": total_notional,
        "withdrawable_usd": withdrawable,
        "margin_usage_pct": margin_usage_pct,
        "open_position_count": len(positions),
        "positions": positions,
        "risk_flags": risk_flags,
        "data_source": "Hyperliquid clearinghouseState (official public API)",
        "notice": _WHALE_AUDIT_NOTICE,
    }


_TOKEN_DIAGNOSTIC_NOTICE = (
    "This bundles security.token_risk and security.contract_health_audit into one "
    "call (same underlying GoPlus data, no new upstream calls, no new judgment logic) "
    "- it does not compute a composite score or letter grade. risk_flags is a plain "
    "deduped union of both tools' own flags; risk_flags_count is a count, not a "
    "weighted risk score. Does not cover token unlock/vesting risk - use "
    "unlocks.dump_risk separately for that (different input: symbol, not "
    "contract_address)."
)


async def get_token_diagnostic(chain_id: int, contract_address: str) -> dict:
    """
    security.token_risk + security.contract_health_audit를 병렬로 그대로 재호출해서
    하나의 응답으로 합친다. GET /v1/security/token-diagnostic가 사용한다 (main.py
    참고).

    의도적으로 하지 않는 것: 가중치를 매긴 합성 점수(예: "72/100")나 등급(A~F)을
    절대 계산하지 않는다 - 두 기존 도구가 이미 계산해둔 필드/플래그를 그대로
    노출하고, risk_flags는 둘의 합집합(중복 제거)만 낸다. 이건 사용자가 명시적으로
    요청한 설계 방향("점수 매기지 말고 무주관 집계 진단 도구")을 그대로 따른
    것이다. 두 하위 함수 다 GoPlus를 각자 호출하므로(중복 호출), 지연시간을
    줄이기 위해 asyncio.gather로 병렬 실행한다 - GoPlus는 무료라 원가에는 영향 없음.
    """
    risk_task = get_token_risk(chain_id, contract_address)
    health_task = get_contract_health_audit(chain_id, contract_address)
    risk, health = await asyncio.gather(risk_task, health_task)

    risk_flags = list(dict.fromkeys((risk.get("risk_flags") or []) + (health.get("risk_flags") or [])))

    data_sources = list(dict.fromkeys([risk.get("data_source"), health.get("data_source")]))
    checks_completed = sum(1 for d in (risk.get("data_source"), health.get("data_source")) if d and d != "none")

    return {
        "generated_at": _timestamp_now(),
        "chain_id": chain_id,
        "contract_address": contract_address.lower(),
        "token_name": risk.get("token_name") or health.get("token_name"),
        "token_symbol": risk.get("token_symbol") or health.get("token_symbol"),
        "is_honeypot": risk.get("is_honeypot"),
        "buy_tax_pct": risk.get("buy_tax_pct"),
        "sell_tax_pct": risk.get("sell_tax_pct"),
        "is_mintable": risk.get("is_mintable"),
        "is_open_source": risk.get("is_open_source"),
        "owner_renounced": risk.get("owner_renounced"),
        "holder_count": risk.get("holder_count"),
        "liquidity_health": health.get("liquidity_health", "UNKNOWN"),
        "lp_locked_pct": health.get("lp_locked_pct"),
        "lp_burned_pct": health.get("lp_burned_pct"),
        "top_unlocked_holder_pct": health.get("top_unlocked_holder_pct"),
        "top5_unlocked_holder_pct": health.get("top5_unlocked_holder_pct"),
        "risk_flags": risk_flags,
        "risk_flags_count": len(risk_flags),
        "checks_completed": checks_completed,
        "checks_total": 2,
        "data_sources": data_sources,
        "notice": _TOKEN_DIAGNOSTIC_NOTICE,
    }


def _normalize_futures_symbol(symbol: str) -> str:
    """예: "BTC" -> "BTCUSDT". 이미 USDT로 끝나면 그대로 둔다."""
    symbol = (symbol or "").upper().strip()
    if symbol.endswith("USDT"):
        return symbol
    return f"{symbol}USDT"


def _ms_epoch_to_timestamp_pair(ms) -> dict | None:
    """Bybit/바이낸스가 주는 밀리초 epoch 타임스탬프를 {utc, kst} 쌍으로 변환한다."""
    from datetime import datetime, timedelta, timezone

    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return None
    if not ms:
        return None
    kst_tz = timezone(timedelta(hours=9))
    dt_utc = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    dt_kst = dt_utc.astimezone(kst_tz)
    return {
        "utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kst": dt_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
    }


async def get_funding_rate(symbol: str) -> dict:
    """
    Bybit(1순위)/바이낸스(폴백) 무기한 선물 펀딩비 조회.
    GET /v1/derivatives/funding-rate가 사용한다 (main.py 참고).

    predicted_rate에 대한 정직한 설명: Bybit v5/바이낸스 둘 다 "지금 이 순간의
    펀딩비"와 별개로 "예측 펀딩비"를 따로 제공하지 않는다 - 현재 펀딩비 필드
    자체가 이미 다음 정산 시점(next_funding_time)에 적용될 요율이다. 그래서
    predicted_rate는 항상 funding_rate와 같은 값으로 채운다 (틀린 값을 지어내는
    것보다 정직한 선택).
    """
    normalized = _normalize_futures_symbol(symbol)
    base_notice = (
        "The funding rate is the rate that will apply at the next settlement "
        "(next_funding_time). Neither Bybit nor Binance provides a separate "
        "'predicted' field, so predicted_rate is always the same value as funding_rate. "
        "open_interest_usd is only available via the Bybit path - it is null on the "
        "Binance fallback because Binance's premiumIndex endpoint does not include it."
    )

    try:
        data = await ds.get_bybit_funding_rate(normalized)
        funding_rate = float(data.get("fundingRate") or 0)
        next_funding_time = _ms_epoch_to_timestamp_pair(data.get("nextFundingTime"))
        funding_interval_hours = (
            int(data["fundingIntervalHour"]) if data.get("fundingIntervalHour") else None
        )
        data_source = "bybit"
        notice = base_notice
        try:
            mark_price = float(data["markPrice"]) if data.get("markPrice") else None
        except (TypeError, ValueError):
            mark_price = None
        try:
            index_price = float(data["indexPrice"]) if data.get("indexPrice") else None
        except (TypeError, ValueError):
            index_price = None
        try:
            open_interest_usd = (
                float(data["openInterestValue"]) if data.get("openInterestValue") else None
            )
        except (TypeError, ValueError):
            open_interest_usd = None
    except Exception as e:
        logger.warning("Bybit 펀딩비 조회 실패, 바이낸스로 폴백합니다: %s", e)
        try:
            data = await ds.get_binance_funding_rate(normalized)
            funding_rate = float(data.get("lastFundingRate") or 0)
            next_funding_time = _ms_epoch_to_timestamp_pair(data.get("nextFundingTime"))
            funding_interval_hours = None
            data_source = "binance"
            notice = (
                base_notice
                + " (Bybit lookup failed; using Binance fallback data - Binance may "
                "return a 451 block on this server's IP range, so this value does "
                "not always succeed either.)"
            )
            try:
                mark_price = float(data["markPrice"]) if data.get("markPrice") else None
            except (TypeError, ValueError):
                mark_price = None
            try:
                index_price = float(data["indexPrice"]) if data.get("indexPrice") else None
            except (TypeError, ValueError):
                index_price = None
            open_interest_usd = None
        except Exception as e2:
            return {
                "generated_at": _timestamp_now(),
                "symbol": normalized,
                "data_source": "none",
                "notice": f"Both Bybit and Binance lookups failed: {e2}",
            }

    return {
        "generated_at": _timestamp_now(),
        "symbol": normalized,
        "funding_rate": funding_rate,
        "funding_rate_percentage": round(funding_rate * 100, 4),
        "predicted_rate": funding_rate,
        "next_funding_time": next_funding_time,
        "funding_interval_hours": funding_interval_hours,
        "mark_price": mark_price,
        "index_price": index_price,
        "open_interest_usd": open_interest_usd,
        "data_source": data_source,
        "notice": notice,
    }


_SPOT_OHLCV_INTERVALS = {
    # interval 문자열 -> (Bybit 분단위 코드, Coinbase Exchange granularity 초)
    "1h": {"bybit": "60", "coinbase_granularity": 3600},
    "6h": {"bybit": "360", "coinbase_granularity": 21600},
    "1d": {"bybit": "D", "coinbase_granularity": 86400},
}

_SPOT_OHLCV_MAX_LIMIT = 300  # Coinbase Exchange candles의 요청당 상한에 맞춤

_SPOT_OHLCV_NOTICE = (
    "candles are sorted oldest-to-newest. Data source is Bybit spot klines (primary), "
    "falling back to Coinbase Exchange public candles if Bybit is unavailable - check "
    "data_source. Binance is deliberately not used here (this server's shared Render IP "
    "has a documented history of 451/418 blocks from Binance - see "
    "get_binance_price_usdt). limit is capped at 300 regardless of the value requested, "
    "matching Coinbase Exchange's own per-request cap."
)


async def get_market_spot_ohlcv(symbol: str, interval: str = "1d", limit: int = 100) -> dict:
    """
    GET /v1/market/spot-ohlcv가 사용한다. 임의 심볼의 현물 OHLCV 캔들 히스토리를
    Bybit(1순위)/Coinbase Exchange(폴백)로 조회한다 - risk.btc_range(Yahoo
    Finance, BTC 전용 초장기 히스토리)와 달리 임의 심볼의 최근 캔들 조회가
    목적이라 별도 데이터소스를 썼다. 바이낸스는 Render 공유 IP가 451/418로
    차단된 전례가 있어(get_binance_price_usdt 주석 참고) 의도적으로 후보에서
    제외했다.
    """
    interval = (interval or "1d").lower()
    if interval not in _SPOT_OHLCV_INTERVALS:
        return {
            "generated_at": _timestamp_now(),
            "symbol": (symbol or "").upper(),
            "interval": interval,
            "data_source": "none",
            "notice": (
                f"Unsupported interval '{interval}' - use one of "
                f"{sorted(_SPOT_OHLCV_INTERVALS)}."
            ),
        }
    limit = max(1, min(int(limit), _SPOT_OHLCV_MAX_LIMIT))
    spec = _SPOT_OHLCV_INTERVALS[interval]
    normalized = _normalize_futures_symbol(symbol)  # e.g. "BTC" -> "BTCUSDT" (Bybit spot도 동일 표기)
    base = normalized.removesuffix("USDT")
    product_id = f"{base}-USD"

    candles = None
    data_source = None
    notice = _SPOT_OHLCV_NOTICE
    try:
        result = await ds.get_bybit_kline(normalized, spec["bybit"], limit)
        rows = result.get("list") or []
        candles = [
            {
                "open_time": _ms_epoch_to_timestamp_pair(row[0]),
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            }
            for row in reversed(rows)  # Bybit는 최신순(내림차순) -> 오래된순으로 뒤집음
        ]
        data_source = "bybit"
    except Exception as e:
        logger.warning("Bybit kline 조회 실패, Coinbase Exchange로 폴백합니다: %s", e)
        try:
            rows = await ds.get_coinbase_candles(product_id, spec["coinbase_granularity"])
            rows = (rows or [])[:limit]
            candles = [
                {
                    "open_time": _ms_epoch_to_timestamp_pair(int(row[0]) * 1000),
                    "open": float(row[3]),
                    "high": float(row[2]),
                    "low": float(row[1]),
                    "close": float(row[4]),
                    "volume": float(row[5]),
                }
                for row in reversed(rows)  # Coinbase도 최신순 -> 오래된순으로 뒤집음
            ]
            data_source = "coinbase"
            notice = (
                _SPOT_OHLCV_NOTICE
                + " (Bybit lookup failed; using Coinbase Exchange fallback data.)"
            )
        except Exception as e2:
            return {
                "generated_at": _timestamp_now(),
                "symbol": normalized,
                "interval": interval,
                "data_source": "none",
                "notice": f"Both Bybit and Coinbase Exchange lookups failed: {e2}",
            }

    current_price_usd = candles[-1]["close"] if candles else None

    return {
        "generated_at": _timestamp_now(),
        "symbol": normalized,
        "interval": interval,
        "current_price_usd": current_price_usd,
        "candle_count": len(candles),
        "candles": candles,
        "data_source": data_source,
        "notice": notice,
    }


_ORACLE_GAP_NOTICE = (
    "This is a single snapshot (no multi-minute trade-flow analysis) and elevated is "
    "a fixed-threshold boolean (abs(mid_oracle_gap_bp) >= alert_threshold_bp), not a "
    "manipulation determination - a large gap can also happen during real fast-moving "
    "markets. Hyperliquid's own mark/oracle prices are unaffected by short-lived mid "
    "swings (they blend multiple sources), which is why a protocol that prices directly "
    "off the mid instead of mark/oracle is exposed to this - see the 2026-10-10 "
    "Papertrade incident on HyperEVM."
)


async def get_oracle_gap(coin: str) -> dict:
    """
    GET /v1/market/oracle-gap가 사용한다. Hyperliquid 무기한선물의 mid(호가
    중간값)가 oracle/mark 가격에서 몇 bp 벌어졌는지만 순수 계산해서 반환한다.

    2026-10-10 Papertrade 사건(HyperEVM의 1,000배 레버리지 DEX가 Hyperliquid
    mid를 그대로 기준가로 쓰다가 한 지갑이 Hyperliquid 쪽 물량으로 mid를 흔들어
    약 128만 달러를 챙긴 사건) 계기로 추가. "기준가를 mid에 직접 거는 신생
    프로토콜"에게 이 괴리가 바로 익스포저이기 때문 - mark/oracle 자체는 여러
    소스를 블렌딩해서 짧은 mid 스윙에 영향을 덜 받는다(Hyperliquid 공식 설계).

    데일리 알파 2026-10-13 카드는 flow_skew(1분 순체결 방향 쏠림)와 risk_score
    (복합 점수)까지 제안했지만 둘 다 의도적으로 뺐다 - app/config.py의
    ORACLE_GAP_* 설정 주석에 이유를 적어뒀다(요약: flow_skew는 이 프로젝트가
    쓰지 않기로 한 시계열 폴러 인프라가 필요하고, risk_score는 이미 두 번
    반려된 "검증 안 된 복합 판단 필드" 원칙과 충돌한다).
    """
    meta, ctxs = await ds.get_hyperliquid_meta_and_asset_ctxs()
    universe = meta.get("universe") or []
    coin_norm = (coin or "").strip().upper()

    idx = next((i for i, u in enumerate(universe) if (u.get("name") or "").upper() == coin_norm), None)
    if idx is None or idx >= len(ctxs):
        raise ValueError(f"'{coin}'은(는) Hyperliquid 무기한선물 유니버스에 없습니다")

    c = ctxs[idx]
    try:
        mid_price = float(c["midPx"])
        mark_price = float(c["markPx"])
        oracle_price = float(c["oraclePx"])
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"Hyperliquid 응답에서 mid/mark/oracle 가격을 읽지 못했습니다: {e}")

    mid_oracle_gap_bp = (mid_price - oracle_price) / oracle_price * 1e4 if oracle_price else None
    mark_oracle_gap_bp = (mark_price - oracle_price) / oracle_price * 1e4 if oracle_price else None
    threshold = settings.ORACLE_GAP_ALERT_THRESHOLD_BP
    elevated = mid_oracle_gap_bp is not None and abs(mid_oracle_gap_bp) >= threshold

    return {
        "generated_at": _timestamp_now(),
        "coin": coin_norm,
        "mid_price": mid_price,
        "mark_price": mark_price,
        "oracle_price": oracle_price,
        "mid_oracle_gap_bp": round(mid_oracle_gap_bp, 2) if mid_oracle_gap_bp is not None else None,
        "mark_oracle_gap_bp": round(mark_oracle_gap_bp, 2) if mark_oracle_gap_bp is not None else None,
        "elevated": elevated,
        "alert_threshold_bp": threshold,
        "data_source": "hyperliquid",
        "notice": _ORACLE_GAP_NOTICE,
    }


_FUNDING_APR_NOTICE = (
    "annualized_rate_pct is a flat extrapolation of the CURRENT funding rate "
    "(periods_per_year x current rate) - it assumes the rate stays constant, which "
    "funding rates rarely do over a full year. breakeven_days assumes a constant "
    "funding_collector_side position and a flat assumed_round_trip_cost_pct covering "
    "entry+exit trading fees on both the spot and perpetual legs - it excludes margin "
    "borrow cost, spot-perp basis risk, and perp liquidation risk. Re-verify with your "
    "actual exchange fee tier before sizing a real carry trade."
)

_DEFAULT_FUNDING_INTERVAL_HOURS = 8


async def get_funding_apr_matrix(
    symbol: str,
    assumed_round_trip_cost_pct: float = 0.2,
) -> dict:
    """
    기존 get_funding_rate() 결과에 연환산 APR과 캐리 트레이드(현물+반대 방향
    무기한선물 헤지) 손익분기일(breakeven_days)을 계산해서 얹는 순수 계산
    레이어 - 별도 외부 API 호출 없음. GET /v1/derivatives/funding-apr-matrix가
    사용한다 (main.py 참고).
    """
    underlying = await get_funding_rate(symbol)
    symbol_out = underlying.get("symbol", symbol.upper())
    funding_rate_percentage = underlying.get("funding_rate_percentage")
    funding_interval_hours = underlying.get("funding_interval_hours")
    data_source = underlying.get("data_source", "none")

    if funding_rate_percentage is None or data_source == "none":
        return {
            "generated_at": _timestamp_now(),
            "symbol": symbol_out,
            "funding_rate_percentage": None,
            "funding_interval_hours": funding_interval_hours,
            "periods_per_year": None,
            "annualized_rate_pct": None,
            "funding_collector_side": None,
            "daily_funding_income_pct": None,
            "assumed_round_trip_cost_pct": assumed_round_trip_cost_pct,
            "breakeven_days": None,
            "data_source": data_source,
            "notice": underlying.get("notice")
            or "Could not compute APR - underlying funding rate lookup failed.",
        }

    interval_hours = funding_interval_hours or _DEFAULT_FUNDING_INTERVAL_HOURS
    interval_assumed = funding_interval_hours is None
    periods_per_year = round((365 * 24) / interval_hours)
    periods_per_day = 24 / interval_hours

    annualized_rate_pct = round(funding_rate_percentage * periods_per_year, 4)
    daily_funding_income_pct = round(abs(funding_rate_percentage) * periods_per_day, 4)

    if funding_rate_percentage > 0:
        funding_collector_side = "SHORT"
    elif funding_rate_percentage < 0:
        funding_collector_side = "LONG"
    else:
        funding_collector_side = "NEUTRAL"

    breakeven_days = (
        round(assumed_round_trip_cost_pct / daily_funding_income_pct, 2)
        if daily_funding_income_pct > 0
        else None
    )

    notice = _FUNDING_APR_NOTICE
    if interval_assumed:
        notice += (
            " funding_interval_hours was unavailable from the underlying data source "
            f"(fallback exchange), so a standard {_DEFAULT_FUNDING_INTERVAL_HOURS}h "
            "settlement interval was assumed for this calculation."
        )

    return {
        "generated_at": _timestamp_now(),
        "symbol": symbol_out,
        "funding_rate_percentage": funding_rate_percentage,
        "funding_interval_hours": interval_hours,
        "periods_per_year": periods_per_year,
        "annualized_rate_pct": annualized_rate_pct,
        "funding_collector_side": funding_collector_side,
        "daily_funding_income_pct": daily_funding_income_pct,
        "assumed_round_trip_cost_pct": assumed_round_trip_cost_pct,
        "breakeven_days": breakeven_days,
        "data_source": data_source,
        "notice": notice,
    }


_STABLECOIN_QUOTE_SYMBOLS = {"USDC", "USDBC", "USDT", "DAI", "USDE", "FRAX"}
_POOL_FEE_PCT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*$")


def _pool_fee_pct_from_pool_name(pool_name: str | None) -> float | None:
    """GeckoTerminal pool_name 끝의 "0.05%" 같은 수수료 티어 표기를 뽑아낸다.
    라우팅 수수료를 slippage 계산에 반영하는 게 아니라(그러려면 실제 스왑 경로를
    알아야 함), 최소한 어떤 fee tier 풀이 선택됐는지는 그대로 노출해서 클라이언트가
    직접 감안할 수 있게 하기 위함. 패턴이 안 맞으면 None(추측 안 함)."""
    if not pool_name:
        return None
    match = _POOL_FEE_PCT_PATTERN.search(pool_name)
    if not match:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def _quote_symbol_from_pool_name(pool_name: str | None) -> str | None:
    """GeckoTerminal의 pool_name(예: "WETH / USDC 0.05%")에서 quote 쪽 심볼만 뽑아낸다.
    포맷이 예상과 다르면(구분자 없음 등) 추측하지 않고 None을 반환한다 - 주소 대조 없이
    문자열만으로 판단하는 만큼, 애매하면 값을 내보내지 않는 쪽을 택한다."""
    if not pool_name or "/" not in pool_name:
        return None
    quote_part = pool_name.split("/", 1)[1].strip()
    if not quote_part:
        return None
    symbol = quote_part.split()[0].strip().upper()
    return symbol or None


def _pool_reserve_usd(pool: dict) -> float:
    attrs = pool.get("attributes") or {}
    try:
        return float(attrs.get("reserve_in_usd") or 0)
    except (TypeError, ValueError):
        return 0.0


def _pool_volume_24h_usd(pool: dict) -> float:
    attrs = pool.get("attributes") or {}
    volume_obj = attrs.get("volume_usd") or {}
    try:
        return float(volume_obj.get("h24") or 0)
    except (TypeError, ValueError):
        return 0.0


# 2026-10-11 추가: reserve_in_usd만 보고 풀을 고르면 "가짜 유동성" 풀에 속을 수 있다.
# 실사례: WETH의 "ATFS/WETH 0.3%" 풀이 reserve_in_usd $94억을 보였는데 volume_24h_usd는
# $1.1만뿐이었다(같은 토큰의 정상 WETH/USDC 풀은 유동성 $1.48억, 거래량도 정상 범위) -
# ATFS 쪽 컨트랙트의 balanceOf/decimals가 조작됐거나 GeckoTerminal의 reserve 계산이
# 깨진 걸로 추정. 24시간 거래량이 reserve 대비 극단적으로 작은(이 비율 미만) 풀은
# "유동성 숫자를 신뢰할 수 없음"으로 보고 최우선 후보에서 제외한다.
_MIN_VOLUME_TO_RESERVE_RATIO = 0.0001  # 0.01%


def _filter_plausible_liquidity_pools(pools: list[dict]) -> list[dict]:
    """reserve_in_usd가 있는 풀 중, 거래량이 reserve 대비 너무 작아 가짜 유동성으로
    보이는 풀을 제외한다. 후보 전체가 이 기준에 걸리면(거래가 거의 없는 토큰/체인일
    뿐일 수 있음 - "거래량 데이터가 희박하다"와 "유동성이 가짜다"는 구분할 수 없으므로)
    필터 없이 원래 후보 전체를 그대로 반환해 과잉 제외를 피한다."""
    candidates = [p for p in pools if _pool_reserve_usd(p) > 0]
    plausible = [
        p for p in candidates
        if _pool_volume_24h_usd(p) >= _pool_reserve_usd(p) * _MIN_VOLUME_TO_RESERVE_RATIO
    ]
    return plausible if plausible else candidates


def _pick_most_liquid_pool(pools: list[dict]) -> dict | None:
    """토큰의 풀 목록 중 reserve_in_usd(합산 USD 유동성)가 가장 큰 풀을 고른다.
    가짜 유동성 풀은 _filter_plausible_liquidity_pools로 먼저 걸러낸다."""
    best = None
    best_liquidity = -1.0
    for pool in _filter_plausible_liquidity_pools(pools):
        liquidity = _pool_reserve_usd(pool)
        if liquidity > best_liquidity:
            best_liquidity = liquidity
            best = pool
    return best


def _pick_best_stablecoin_pool(pools: list[dict]) -> dict | None:
    """풀 목록 중 quote 쪽이 스테이블코인인 풀들만 추려서 그 중 유동성이 가장 큰 것을
    고른다. 기본으로 선택된 풀(_pick_most_liquid_pool)이 스테이블코인 직결이 아닐 때,
    "그래도 이 토큰에 USD 직결 풀 자체는 존재하는지"를 알려주기 위함 - 실제 도그푸딩
    트레이딩 봇이 CLANKER를 사려다 USDC 직결 풀이 없어 포기한 마찰에서 나온 필드.
    가짜 유동성 풀은 _filter_plausible_liquidity_pools로 먼저 걸러낸다."""
    best = None
    best_liquidity = -1.0
    for pool in _filter_plausible_liquidity_pools(pools):
        attrs = pool.get("attributes") or {}
        quote_symbol = _quote_symbol_from_pool_name(attrs.get("name"))
        if not quote_symbol or quote_symbol not in _STABLECOIN_QUOTE_SYMBOLS:
            continue
        liquidity = _pool_reserve_usd(pool)
        if liquidity > best_liquidity:
            best_liquidity = liquidity
            best = pool
    return best


_DEX_SLIPPAGE_NOTICE = (
    "Slippage is an approximation computed only from the pool's aggregate USD "
    "liquidity as reported by GeckoTerminal - it assumes the pool is a standard "
    "constant-product (x*y=k) AMM with the two tokens in a 50:50 ratio. Actual "
    "slippage can differ significantly for Uniswap v3-style concentrated-liquidity "
    "pools or stableswap pools - always re-verify with an on-chain quote before "
    "trading. slippage_tiers uses the same approximation at three fixed trade sizes "
    "regardless of the trade_size_usd you passed in; warning_level thresholds (LOW "
    "<1%, MEDIUM 1-3%, HIGH >3%) are AlphaPipeline's own heuristic, not an industry "
    "standard. assumed_gas_cost_usd is a flat per-swap estimate (see AlphaPipeline's "
    "arb-spread-matrix endpoint for the same per-network table), not a live gas "
    "quote. quote_token_is_stablecoin tells you whether this pool's quote side is a "
    "USD stablecoin (USDC/USDbC/USDT/DAI/etc.) - if false or null, converting the "
    "output into USD requires an additional hop/swap through the quote token first, "
    "which this estimate does not account for; this endpoint always reports the "
    "single most-liquid pool for a token, which is not guaranteed to be a direct "
    "USD-quoted pool. pool_fee_pct is the swap fee tier of the selected pool (e.g. "
    "0.05 for a 0.05% Uniswap v3 tier), parsed from the pool name - it is disclosed "
    "for your own accounting only and is NOT subtracted from estimated_slippage_pct "
    "or slippage_tiers. direct_stablecoin_pool_exists tells you whether ANY pool for "
    "this token (not just the single one selected above) is quoted directly against "
    "a USD stablecoin - null when you passed pool_address directly instead of "
    "token_address (the full pool list for the token was never fetched, so this "
    "can't be checked). When quote_token_is_stablecoin is false/null and a "
    "stablecoin-quoted pool exists elsewhere for this token, alternate_direct_pool "
    "gives that pool's address/name/liquidity so you can re-query this endpoint with "
    "that pool_address instead of assuming a multi-hop route is required; null if no "
    "such pool exists or wasn't checked. When auto-selecting a pool via token_address, "
    "a pool whose 24h volume is implausibly tiny relative to its reported reserve_in_usd "
    "(under 0.01%) is treated as unreliable liquidity data and skipped in favor of a "
    "pool with corroborating trade volume, when one exists for that token - added after "
    "a real case where GeckoTerminal reported a $9.4B reserve on a pool with ~$12k in "
    "24h volume."
)

_SLIPPAGE_TIER_SIZES_USD = (1000.0, 5000.0, 10000.0)


def _compute_slippage_tiers(half_liquidity_usd: float) -> list[dict]:
    """고정 $1k/$5k/$10k 구간에 대해 동일한 constant-product 근사로 가격 충격을
    계산하고, 자체 휴리스틱(LOW<1%/MEDIUM<3%/HIGH>=3%) 경고 등급을 붙인다."""
    tiers = []
    for size in _SLIPPAGE_TIER_SIZES_USD:
        impact_pct = (size / (half_liquidity_usd + size)) * 100
        if impact_pct < 1:
            warning_level = "LOW"
        elif impact_pct < 3:
            warning_level = "MEDIUM"
        else:
            warning_level = "HIGH"
        tiers.append(
            {
                "trade_size_usd": size,
                "estimated_price_impact_pct": round(impact_pct, 4),
                "warning_level": warning_level,
            }
        )
    return tiers


async def get_dex_liquidity_slippage(
    network: str,
    trade_size_usd: float,
    pool_address: str | None = None,
    token_address: str | None = None,
) -> dict:
    """
    GeckoTerminal(무료, 키 불필요) 기반 DEX 유동성 + 예상 슬리피지 조회.
    GET /v1/dex/liquidity-slippage가 사용한다 (main.py 참고).

    정직하게 밝혀둘 한계: GeckoTerminal 무료 API는 풀의 "합산 USD 유동성"만
    주고 각 토큰별 실제 보유량(reserve)은 주지 않는다. 그래서 슬리피지는
    표준 Uniswap v2류 constant-product(x*y=k) 풀이 정확히 50:50 비율로
    구성되어 있다고 "가정"하고 근사 계산한다 - 이 가정은 항상 notice
    필드에 명시한다 (그럴듯하지만 틀릴 수 있는 값을 조용히 내보내지 않기 위함).
    """
    if not pool_address and not token_address:
        raise ValueError("pool_address 또는 token_address 중 하나는 반드시 필요합니다")

    resolved_pool_address = pool_address
    pools: list[dict] = []
    if not pool_address:
        pools = await ds.get_geckoterminal_pools_for_token(network, token_address)
        best_pool = _pick_most_liquid_pool(pools)
        if not best_pool:
            return {
                "generated_at": _timestamp_now(),
                "network": network,
                "pool_address": None,
                "token_address": token_address,
                "trade_size_usd": trade_size_usd,
                "price_impact_model": "constant_product_50_50_approximation",
                "slippage_tiers": None,
                "quote_token_symbol": None,
                "quote_token_is_stablecoin": None,
                "pool_fee_pct": None,
                "assumed_gas_cost_usd": _ASSUMED_GAS_COST_USD.get(network, _DEFAULT_GAS_COST_USD),
                "direct_stablecoin_pool_exists": False,
                "alternate_direct_pool": None,
                "data_source": "none",
                "notice": f"No pool linked to token {token_address} on {network} was found on GeckoTerminal.",
            }
        pool_data = best_pool
        resolved_pool_address = (pool_data.get("attributes") or {}).get("address")
    else:
        pool_data = await ds.get_geckoterminal_pool(network, pool_address)

    attrs = pool_data.get("attributes") or {}
    try:
        liquidity_usd = float(attrs.get("reserve_in_usd") or 0)
    except (TypeError, ValueError):
        liquidity_usd = 0.0

    volume_24h_usd = None
    volume_obj = attrs.get("volume_usd") or {}
    if volume_obj.get("h24") is not None:
        try:
            volume_24h_usd = float(volume_obj["h24"])
        except (TypeError, ValueError):
            volume_24h_usd = None

    pool_name = attrs.get("name")
    quote_token_symbol = _quote_symbol_from_pool_name(pool_name)
    quote_token_is_stablecoin = (
        quote_token_symbol in _STABLECOIN_QUOTE_SYMBOLS if quote_token_symbol else None
    )
    assumed_gas_cost_usd = _ASSUMED_GAS_COST_USD.get(network, _DEFAULT_GAS_COST_USD)
    pool_fee_pct = _pool_fee_pct_from_pool_name(pool_name)

    # 멀티홉 라우팅 힌트 (2026-10-11 추가): pool_address를 직접 준 경우는 전체 풀
    # 목록을 조회하지 않았으므로 null로 둔다 - token_address 경로에서만 채워진다.
    if pool_address:
        direct_stablecoin_pool_exists = None
        alternate_direct_pool = None
    else:
        # _filter_plausible_liquidity_pools를 거쳐 가짜 유동성 풀은 제외한다 - 안 그러면
        # 이름만 스테이블코인인 가짜 풀 때문에 True가 나오고 alternate_direct_pool은
        # (_pick_best_stablecoin_pool이 같은 필터를 쓰므로) null이 되는 불일치가 생긴다.
        direct_stablecoin_pool_exists = any(
            (
                _quote_symbol_from_pool_name((p.get("attributes") or {}).get("name"))
                in _STABLECOIN_QUOTE_SYMBOLS
            )
            for p in _filter_plausible_liquidity_pools(pools)
        )
        alternate_direct_pool = None
        if not quote_token_is_stablecoin:
            alt_pool = _pick_best_stablecoin_pool(pools)
            if alt_pool:
                alt_attrs = alt_pool.get("attributes") or {}
                try:
                    alt_liquidity_usd = float(alt_attrs.get("reserve_in_usd") or 0)
                except (TypeError, ValueError):
                    alt_liquidity_usd = None
                alternate_direct_pool = {
                    "pool_address": alt_attrs.get("address"),
                    "pool_name": alt_attrs.get("name"),
                    "liquidity_usd": alt_liquidity_usd,
                    "quote_token_symbol": _quote_symbol_from_pool_name(alt_attrs.get("name")),
                }

    if liquidity_usd <= 0:
        return {
            "generated_at": _timestamp_now(),
            "network": network,
            "pool_address": resolved_pool_address,
            "token_address": token_address,
            "pool_name": pool_name,
            "liquidity_usd": liquidity_usd or None,
            "volume_24h_usd": volume_24h_usd,
            "trade_size_usd": trade_size_usd,
            "estimated_slippage_pct": None,
            "price_impact_model": "constant_product_50_50_approximation",
            "slippage_tiers": None,
            "quote_token_symbol": quote_token_symbol,
            "quote_token_is_stablecoin": quote_token_is_stablecoin,
            "pool_fee_pct": pool_fee_pct,
            "assumed_gas_cost_usd": assumed_gas_cost_usd,
            "direct_stablecoin_pool_exists": direct_stablecoin_pool_exists,
            "alternate_direct_pool": alternate_direct_pool,
            "data_source": "geckoterminal",
            "notice": _DEX_SLIPPAGE_NOTICE + " (Could not compute slippage because this pool's liquidity data is unavailable.)",
        }

    half_liquidity_usd = liquidity_usd / 2
    estimated_slippage_pct = (trade_size_usd / (half_liquidity_usd + trade_size_usd)) * 100

    return {
        "generated_at": _timestamp_now(),
        "network": network,
        "pool_address": resolved_pool_address,
        "token_address": token_address,
        "pool_name": pool_name,
        "liquidity_usd": liquidity_usd,
        "volume_24h_usd": volume_24h_usd,
        "trade_size_usd": trade_size_usd,
        "estimated_slippage_pct": round(estimated_slippage_pct, 4),
        "price_impact_model": "constant_product_50_50_approximation",
        "slippage_tiers": _compute_slippage_tiers(half_liquidity_usd),
        "quote_token_symbol": quote_token_symbol,
        "quote_token_is_stablecoin": quote_token_is_stablecoin,
        "pool_fee_pct": pool_fee_pct,
        "assumed_gas_cost_usd": assumed_gas_cost_usd,
        "direct_stablecoin_pool_exists": direct_stablecoin_pool_exists,
        "alternate_direct_pool": alternate_direct_pool,
        "data_source": "geckoterminal",
        "notice": _DEX_SLIPPAGE_NOTICE,
    }


_ARB_SPREAD_NOTICE = (
    "CEX-side price is Coinbase spot (CoinGecko fallback), not a specific exchange "
    "orderbook - it does not reflect actual tradable depth on any single exchange. "
    "DEX-side price is read from GeckoTerminal's pool price fields. net_spread_pct "
    "only subtracts an assumed flat gas cost - it does NOT subtract the DEX pool's "
    "own swap fee (see pool_fee_pct, typically 0.05-1%), CEX trading fees, CEX "
    "deposit/withdrawal availability, or slippage beyond trade_size_usd. A spread "
    "that looks profitable before the pool fee may not be after it - re-verify with "
    "live quotes before executing a real trade."
)

# 체인별 표준 스왑 1회 가스비 추정치(USD). base가 기본이고, 그 외 체인은
# 보수적으로 더 높은 기본값을 쓴다 - 나중에 체인이 늘어나면 이 딕셔너리에
# 추가하기만 하면 된다 (다른 로직 변경 불필요).
_ASSUMED_GAS_COST_USD = {"base": 0.05}
_DEFAULT_GAS_COST_USD = 0.5


def _extract_dex_token_price_usd(pool_data: dict, token_address: str | None) -> float | None:
    """
    GeckoTerminal 풀 데이터에서 우리가 원하는 토큰 쪽의 USD 가격을 뽑아낸다.

    GeckoTerminal 풀 응답은 토큰을 base/quote 두 역할로 나눠서 각각의 가격을
    attributes.base_token_price_usd / quote_token_price_usd에 담아준다. 어느 쪽이
    우리가 찾는 token_address인지는 relationships.base_token/quote_token.data.id
    (형식: "{network}_{address}")를 target 주소와 대소문자 무시 비교해서 판별한다.
    token_address가 없을 때(pool_address로 직접 조회한 경우)는 base_token 가격을
    기본값으로 쓴다 - 어느 쪽이 우리가 원하는 토큰인지 알 방법이 없기 때문이다.
    """
    attrs = pool_data.get("attributes") or {}
    relationships = pool_data.get("relationships") or {}

    if token_address:
        target = token_address.lower()
        base_id = ((relationships.get("base_token") or {}).get("data") or {}).get("id", "") or ""
        quote_id = ((relationships.get("quote_token") or {}).get("data") or {}).get("id", "") or ""
        if target in base_id.lower():
            price = attrs.get("base_token_price_usd")
        elif target in quote_id.lower():
            price = attrs.get("quote_token_price_usd")
        else:
            price = attrs.get("base_token_price_usd")
    else:
        price = attrs.get("base_token_price_usd")

    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


async def get_arb_spread_matrix(
    symbol: str,
    network: str = "base",
    trade_size_usd: float = 1000.0,
    pool_address: str | None = None,
    token_address: str | None = None,
    min_spread_threshold_pct: float = 0.8,
) -> dict:
    """
    글로벌 기준가(Coinbase 현물, CoinGecko 폴백) vs DEX 풀 가격의 차익거래
    스프레드를 계산한다. GET /v1/arb/spread-matrix가 사용한다 (main.py 참고).

    dex_liquidity_slippage와 동일한 패턴으로 pool_address 또는 token_address
    중 하나만 받고, token_address만 주어지면 가장 유동성 큰 풀을 자동으로
    고른다(_pick_most_liquid_pool 재사용).

    정직하게 밝혀둘 한계: "CEX 가격"은 특정 거래소 오더북이 아니라 코인베이스
    현물가(폴백: CoinGecko)다 - get_binance_price_usdt라는 함수명과 달리 실제
    바이낸스를 호출하지 않는다(과거 바이낸스 지역차단(451) 이슈로 코인베이스로
    전환됨, app/data_sources.py 참고). 그래서 이 스프레드는 "실제로 특정
    거래소에 지금 이 가격에 넣을 수 있는 주문이 있다"는 보장이 아니라 참고용
    기준가 차이일 뿐이다 - notice 필드에 이 사실을 항상 명시한다.
    """
    if not pool_address and not token_address:
        raise ValueError("pool_address 또는 token_address 중 하나는 반드시 필요합니다")

    symbol_upper = symbol.upper().strip()

    try:
        cex_price_usd = await ds.get_binance_price_usdt(f"{symbol_upper}USDT")
    except Exception as e:
        return {
            "generated_at": _timestamp_now(),
            "symbol": symbol_upper,
            "network": network,
            "pool_address": pool_address,
            "status_message": f"Could not fetch CEX-side price for {symbol_upper}: {e}",
            "is_profitable": False,
            "trade_size_usd": trade_size_usd,
            "assumed_gas_cost_usd": _ASSUMED_GAS_COST_USD.get(network, _DEFAULT_GAS_COST_USD),
            "pool_fee_pct": None,
            "min_spread_threshold_pct": min_spread_threshold_pct,
            "data_source": "none",
            "notice": _ARB_SPREAD_NOTICE,
        }

    resolved_pool_address = pool_address
    if not pool_address:
        pools = await ds.get_geckoterminal_pools_for_token(network, token_address)
        best_pool = _pick_most_liquid_pool(pools)
        if not best_pool:
            return {
                "generated_at": _timestamp_now(),
                "symbol": symbol_upper,
                "network": network,
                "pool_address": None,
                "status_message": f"No DEX pool linked to token {token_address} on {network} was found on GeckoTerminal.",
                "is_profitable": False,
                "trade_size_usd": trade_size_usd,
                "assumed_gas_cost_usd": _ASSUMED_GAS_COST_USD.get(network, _DEFAULT_GAS_COST_USD),
                "pool_fee_pct": None,
                "min_spread_threshold_pct": min_spread_threshold_pct,
                "data_source": "none",
                "notice": _ARB_SPREAD_NOTICE,
            }
        pool_data = best_pool
        resolved_pool_address = (pool_data.get("attributes") or {}).get("address")
    else:
        pool_data = await ds.get_geckoterminal_pool(network, pool_address)

    dex_price_usd = _extract_dex_token_price_usd(pool_data, token_address)
    gas_cost_usd = _ASSUMED_GAS_COST_USD.get(network, _DEFAULT_GAS_COST_USD)
    pool_name = (pool_data.get("attributes") or {}).get("name")
    pool_fee_pct = _pool_fee_pct_from_pool_name(pool_name)

    if not dex_price_usd or not cex_price_usd or cex_price_usd <= 0:
        return {
            "generated_at": _timestamp_now(),
            "symbol": symbol_upper,
            "network": network,
            "pool_address": resolved_pool_address,
            "status_message": "Could not compute spread - DEX pool price data is unavailable.",
            "is_profitable": False,
            "cex_price_usd": cex_price_usd or None,
            "dex_price_usd": dex_price_usd,
            "trade_size_usd": trade_size_usd,
            "assumed_gas_cost_usd": gas_cost_usd,
            "pool_fee_pct": pool_fee_pct,
            "min_spread_threshold_pct": min_spread_threshold_pct,
            "data_source": "geckoterminal" if dex_price_usd is None else "coinbase+geckoterminal",
            "notice": _ARB_SPREAD_NOTICE,
        }

    gross_spread_pct = ((cex_price_usd - dex_price_usd) / dex_price_usd) * 100
    direction = "DEX_TO_CEX" if gross_spread_pct >= 0 else "CEX_TO_DEX"
    gas_cost_pct = (gas_cost_usd / trade_size_usd) * 100 if trade_size_usd > 0 else 0.0
    net_spread_pct = abs(gross_spread_pct) - gas_cost_pct
    is_profitable = net_spread_pct >= min_spread_threshold_pct

    status_message = (
        f"Spread is {net_spread_pct:.2f}%, "
        f"{'meets' if is_profitable else 'below'} {min_spread_threshold_pct}% threshold "
        f"({'Profitable' if is_profitable else 'Unprofitable'})."
    )

    return {
        "generated_at": _timestamp_now(),
        "symbol": symbol_upper,
        "network": network,
        "pool_address": resolved_pool_address,
        "status_message": status_message,
        "is_profitable": is_profitable,
        "gross_spread_pct": round(gross_spread_pct, 4),
        "net_spread_pct": round(net_spread_pct, 4),
        "direction": direction,
        "cex_price_usd": round(cex_price_usd, 8),
        "dex_price_usd": round(dex_price_usd, 8),
        "trade_size_usd": trade_size_usd,
        "assumed_gas_cost_usd": gas_cost_usd,
        "pool_fee_pct": pool_fee_pct,
        "min_spread_threshold_pct": min_spread_threshold_pct,
        "data_source": "coinbase+geckoterminal",
        "notice": _ARB_SPREAD_NOTICE,
    }


# 2026년 FOMC(연준 금리 결정) / CPI(미국 소비자물가지수) /
# NFP(미국 고용지표, Employment Situation) 정적 일정표.
# 출처: federalreserve.gov/monetarypolicy/fomccalendars.htm (FOMC),
#       bls.gov/schedule/news_release/cpi.htm (CPI),
#       bls.gov/schedule/news_release/empsit.htm (NFP/Employment Situation).
# 발표 시각: FOMC 성명서는 회의 마지막날 미동부 시간 오후 2시(ET),
# CPI/NFP는 미동부 시간 오전 8시 30분(ET)이며, 아래 utc_iso는 2026년
# 미국 서머타임(DST, 3월 8일~11월 1일) 적용 여부를 이미 반영해 UTC로
# 미리 계산해둔 값이다 (정적 데이터라서 실행 시점에 DST를 다시 계산하지 않음).
_MACRO_EVENTS_2026 = [
    {"event_name": "FOMC 금리 결정 (1월)", "event_type": "FOMC", "utc_iso": "2026-01-28T19:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates"], "description": "Federal Reserve interest rate decision and policy statement."},
    {"event_name": "NFP (2025년 12월 기준)", "event_type": "NFP", "utc_iso": "2026-01-09T13:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2025년 12월 기준)", "event_type": "CPI", "utc_iso": "2026-01-13T13:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "NFP (2026년 1월 기준)", "event_type": "NFP", "utc_iso": "2026-02-11T13:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 1월 기준)", "event_type": "CPI", "utc_iso": "2026-02-13T13:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "NFP (2026년 2월 기준)", "event_type": "NFP", "utc_iso": "2026-03-06T13:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 2월 기준)", "event_type": "CPI", "utc_iso": "2026-03-11T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (3월, SEP 포함)", "event_type": "FOMC", "utc_iso": "2026-03-18T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates", "sep"], "description": "Federal Reserve interest rate decision, policy statement, and Summary of Economic Projections (dot plot)."},
    {"event_name": "NFP (2026년 3월 기준)", "event_type": "NFP", "utc_iso": "2026-04-03T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 3월 기준)", "event_type": "CPI", "utc_iso": "2026-04-10T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (4월)", "event_type": "FOMC", "utc_iso": "2026-04-29T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates"], "description": "Federal Reserve interest rate decision and policy statement."},
    {"event_name": "NFP (2026년 4월 기준)", "event_type": "NFP", "utc_iso": "2026-05-08T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 4월 기준)", "event_type": "CPI", "utc_iso": "2026-05-12T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "NFP (2026년 5월 기준)", "event_type": "NFP", "utc_iso": "2026-06-05T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 5월 기준)", "event_type": "CPI", "utc_iso": "2026-06-10T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (6월, SEP 포함)", "event_type": "FOMC", "utc_iso": "2026-06-17T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates", "sep"], "description": "Federal Reserve interest rate decision, policy statement, and Summary of Economic Projections (dot plot)."},
    {"event_name": "NFP (2026년 6월 기준)", "event_type": "NFP", "utc_iso": "2026-07-02T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 6월 기준)", "event_type": "CPI", "utc_iso": "2026-07-14T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (7월)", "event_type": "FOMC", "utc_iso": "2026-07-29T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates"], "description": "Federal Reserve interest rate decision and policy statement."},
    {"event_name": "NFP (2026년 7월 기준)", "event_type": "NFP", "utc_iso": "2026-08-07T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 7월 기준)", "event_type": "CPI", "utc_iso": "2026-08-12T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "NFP (2026년 8월 기준)", "event_type": "NFP", "utc_iso": "2026-09-04T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 8월 기준)", "event_type": "CPI", "utc_iso": "2026-09-11T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (9월, SEP 포함)", "event_type": "FOMC", "utc_iso": "2026-09-16T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates", "sep"], "description": "Federal Reserve interest rate decision, policy statement, and Summary of Economic Projections (dot plot)."},
    {"event_name": "NFP (2026년 9월 기준)", "event_type": "NFP", "utc_iso": "2026-10-02T12:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 9월 기준)", "event_type": "CPI", "utc_iso": "2026-10-14T12:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "FOMC 금리 결정 (10월)", "event_type": "FOMC", "utc_iso": "2026-10-28T18:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates"], "description": "Federal Reserve interest rate decision and policy statement."},
    {"event_name": "NFP (2026년 10월 기준)", "event_type": "NFP", "utc_iso": "2026-11-06T13:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "CPI (2026년 10월 기준)", "event_type": "CPI", "utc_iso": "2026-11-10T13:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
    {"event_name": "NFP (2026년 11월 기준)", "event_type": "NFP", "utc_iso": "2026-12-04T13:30:00Z", "impact_level": "HIGH", "tags": ["employment", "nfp", "jobs-report"], "description": "US Employment Situation report (nonfarm payrolls, unemployment rate)."},
    {"event_name": "FOMC 금리 결정 (12월, SEP 포함)", "event_type": "FOMC", "utc_iso": "2026-12-09T19:00:00Z", "impact_level": "HIGH", "tags": ["rate-decision", "fomc", "interest-rates", "sep"], "description": "Federal Reserve interest rate decision, policy statement, and Summary of Economic Projections (dot plot)."},
    {"event_name": "CPI (2026년 11월 기준)", "event_type": "CPI", "utc_iso": "2026-12-10T13:30:00Z", "impact_level": "HIGH", "tags": ["inflation", "cpi", "cpi-report"], "description": "US Consumer Price Index (CPI) inflation report release."},
]

_MACRO_CALENDAR_NOTICE = (
    "This calendar statically embeds the 2026 FOMC rate-decision, US CPI, and US "
    "employment (NFP) schedule based on official Fed/BLS releases - it makes no "
    "live external API calls. The Fed/BLS may still change these dates, and 2027 "
    "dates are not yet included, so re-verify with the official sources "
    "(federalreserve.gov, bls.gov) before any important decision."
)


def _utc_iso_to_timestamp_pair(utc_iso: str) -> dict:
    '"...Z" 형식의 UTC ISO 문자열을 {utc, kst} 쌍으로 변환한다.'
    from datetime import datetime, timedelta, timezone

    dt_utc = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
    kst_tz = timezone(timedelta(hours=9))
    dt_kst = dt_utc.astimezone(kst_tz)
    return {
        "utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kst": dt_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
    }


async def get_macro_calendar_dday() -> dict:
    """
    2026년 FOMC/CPI/NFP 일정을 정적으로 내장해 가장 가까운
    이벤트까지의 D-Day를 계산한다. 외부 API 호출 없음.
    GET /v1/calendar/macro-dday가 사용한다 (main.py 참고).
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    parsed = [
        (datetime.fromisoformat(ev["utc_iso"].replace("Z", "+00:00")), ev)
        for ev in _MACRO_EVENTS_2026
    ]
    upcoming_all = sorted((item for item in parsed if item[0] >= now), key=lambda x: x[0])

    if not upcoming_all:
        return {
            "generated_at": _timestamp_now(),
            "event_name": None,
            "event_type": None,
            "event_datetime": None,
            "d_day": None,
            "time_remaining": None,
            "impact_level": None,
            "tags": [],
            "description": None,
            "upcoming_events": [],
            "data_source": "static_2026_macro_calendar",
            "notice": _MACRO_CALENDAR_NOTICE
            + " All embedded 2026 events have passed - this calendar needs to be "
            "updated with next year's schedule.",
        }

    nearest_dt, nearest_ev = upcoming_all[0]
    total_seconds = max((nearest_dt - now).total_seconds(), 0)
    days_remaining = int(total_seconds // 86400)
    hours_remaining = int((total_seconds % 86400) // 3600)
    minutes_remaining = int((total_seconds % 3600) // 60)
    d_day = (nearest_dt.date() - now.date()).days

    upcoming_brief = [
        {
            "event_name": ev["event_name"],
            "event_type": ev["event_type"],
            "event_datetime": _utc_iso_to_timestamp_pair(ev["utc_iso"]),
            "impact_level": ev["impact_level"],
            "tags": ev["tags"],
        }
        for _, ev in upcoming_all[1:4]
    ]

    return {
        "generated_at": _timestamp_now(),
        "event_name": nearest_ev["event_name"],
        "event_type": nearest_ev["event_type"],
        "event_datetime": _utc_iso_to_timestamp_pair(nearest_ev["utc_iso"]),
        "d_day": d_day,
        "time_remaining": {
            "days": days_remaining,
            "hours": hours_remaining,
            "minutes": minutes_remaining,
        },
        "impact_level": nearest_ev["impact_level"],
        "tags": nearest_ev["tags"],
        "description": nearest_ev["description"],
        "upcoming_events": upcoming_brief,
        "data_source": "static_2026_macro_calendar",
        "notice": _MACRO_CALENDAR_NOTICE,
    }


# ============================================================================
# prediction.neg_risk_arbitrage / prediction.exit_capacity_audit (2026-09) -
# 예측시장(Polymarket) 확장 Wave 1. 상세 기획/리스크 검토는 프로젝트 노트
# 업데이트 32/33/34 참고. Kalshi는 Data ToS 위반 리스크로 완전히 배제했고,
# Polymarket 온체인 neg-risk 어댑터 메커니즘(YES 바스켓 합이 항상 $1로
# 정산)에 기반한 결정론적 계산만 한다 - LLM 판단/경험적 추정 없음.
#
# 2026-09 배포 전 외부 리뷰에서 지적받아 반영한 것 (v1 -> v2):
#   - 단순 top-of-book 가격 합만 보면 실제로는 못 사는 "가짜 차익"이 나올 수
#     있어서, 각 레그 오더북을 max_slippage_pct 이내로 걸어 실제 체결 가능한
#     최소 공통 수량(basket capacity)까지 계산한다.
#   - 비용 차감을 레그당 고정 $ 대신 get_funding_apr_matrix와 같은 방식의
#     퍼센트 파라미터(assumed_round_trip_cost_pct)로 통일했다.
#   - 오더북 조회를 asyncio.gather로 병렬화하고 짧은 TTL 캐시를 적용해
#     레이트리밋/지연 위험을 줄였다(app/data_sources.py 참고).
# ============================================================================

_NEG_RISK_ARBITRAGE_NOTICE = (
    "*_capacity_shares is how many full baskets (1 share of every outcome) you "
    "could execute right now within max_slippage_pct of each leg's best price - "
    "arbitrage_viable=false with a positive edge usually means the edge is real "
    "but too thin to size meaningfully. *_capacity_notional_usd prices that "
    "capacity at each leg's top-of-book price, which is optimistic for any size "
    "beyond the first price level - *_capacity_vwap_notional_usd instead prices "
    "it by walking the same depth used to compute capacity_shares, so it reflects "
    "the actual average cost of filling that size (null if depth data was "
    "insufficient). oldest_book_snapshot_time is the staleness bottleneck across "
    "all legs - the oldest of each leg's own order-book snapshot timestamp, since "
    "the whole basket calculation is only as fresh as its stalest leg (null if no "
    "leg reported a timestamp). Cross-check the specific leg you intend to trade with "
    "prediction.exit_capacity_audit before sizing a real position."
)

_EXIT_CAPACITY_AUDIT_NOTICE = (
    "executable=false means the current book cannot fully fill this size - "
    "max_executable_shares is how much you could get out of (or into) right now "
    "at the prices already walked through above. This is a live, point-in-time "
    "snapshot, not an average or historical liquidity figure - book_snapshot_time is "
    "the order book's own reported snapshot timestamp, so you can judge how fresh this "
    "read is. tick_size and min_order_size are Polymarket's own reported order-sizing "
    "constraints for this market (null if the book response didn't include them)."
)


def _market_token_id_for_outcome(market: dict, outcome: str) -> str | None:
    """
    Polymarket Gamma API 마켓 객체에서 outcome 이름(예: 'yes')에 해당하는
    CLOB token_id를 찾는다.

    실제 Gamma API는 `tokens: [{outcome, token_id}]` 같은 구조가 아니라,
    `outcomes`(예: '["Yes", "No"]')와 `clobTokenIds`(예: '["1133...", "4805..."]')
    둘 다 JSON 텍스트가 그대로 문자열로 인코딩된 "병렬 배열"이라서, 두 배열을
    json.loads로 각각 파싱한 뒤 같은 인덱스끼리 짝지어야 한다 (2026-09 실제 배포
    테스트에서 확인 - CLOB API 자체 스키마와 착각해서 최초 구현이 틀렸었음).
    """
    try:
        outcomes = json.loads(market.get("outcomes") or "[]")
        token_ids = json.loads(market.get("clobTokenIds") or "[]")
    except (TypeError, ValueError):
        return None
    for name, tid in zip(outcomes, token_ids):
        if str(name).strip().lower() == outcome.strip().lower() and tid:
            return str(tid)
    return None


def _parse_book_levels(raw_levels: list[dict], reverse: bool) -> list[dict]:
    """CLOB 오더북의 bids/asks 배열(price/size가 문자열)을 정렬된 float 리스트로."""
    return sorted(
        ({"price": float(l["price"]), "size": float(l["size"])} for l in raw_levels),
        key=lambda l: l["price"],
        reverse=reverse,
    )


def _leg_capacity_shares(levels: list[dict], best_price: float, max_slippage_pct: float, side: str) -> float:
    """
    한 레그(outcome)의 오더북에서, best_price로부터 max_slippage_pct 이내인
    구간에 걸려있는 수량 합계 - 이 레그를 실제로 얼마나 살(팔) 수 있는지.
    """
    if not levels or best_price is None:
        return 0.0
    if side == "ask":
        cutoff = best_price * (1 + max_slippage_pct / 100)
        return sum(l["size"] for l in levels if l["price"] <= cutoff)
    cutoff = best_price * (1 - max_slippage_pct / 100)
    return sum(l["size"] for l in levels if l["price"] >= cutoff)


def _leg_vwap_price_for_shares(levels: list[dict], shares: float) -> float | None:
    """
    한 레그 오더북에서 shares 수량을 실제로 체결한다고 가정했을 때의
    수량가중평균가(VWAP)를 계산한다. levels는 이미 유리한 순서로 정렬돼
    있다고 가정한다(ask=오름차순, bid=내림차순 - _parse_book_levels 참고).

    top-of-book 가격 하나로 capacity_notional_usd를 계산하면(기존 방식) 실제로
    그 수량을 체결할 때의 진짜 비용보다 낙관적인 값이 나온다 - capacity_shares
    자체는 슬리피지 한도 내 depth를 정확히 걷어 계산하지만, notional은 top 가격만
    쓰기 때문. 이 함수로 같은 depth를 다시 걸어서 실제 체결 비용을 구한다.
    """
    if not levels or shares <= 0:
        return None
    remaining = shares
    cost = 0.0
    filled = 0.0
    for level in levels:
        take = min(remaining, level["size"])
        if take <= 0:
            continue
        cost += take * level["price"]
        filled += take
        remaining -= take
        if remaining <= 1e-9:
            break
    if filled <= 0:
        return None
    return cost / filled


async def get_neg_risk_arbitrage(
    event_slug: str,
    assumed_round_trip_cost_pct: float = 1.5,
    max_slippage_pct: float = 1.0,
    min_net_edge_pct: float = 1.0,
) -> dict:
    """
    Polymarket "neg-risk"(상호배타적 다중 결과) 이벤트의 바스켓 차익을 계산한다.
    neg-risk 그룹은 YES 바스켓 합이 항상 $1로 정산되는 온체인 어댑터 메커니즘을
    갖고 있어서, best-ask 합이 $1 미만(혹은 best-bid 합이 $1 초과)이면 그 차이가
    거의 무위험 차익이다 - 단, 각 레그의 실제 체결 가능 수량(유동성 병목)까지
    함께 계산해서 top-of-book만 보고 못 사는 "가짜 차익"을 걸러낸다.
    GET /v1/prediction/neg-risk-arbitrage가 사용한다 (main.py 참고).
    """
    if not event_slug or not event_slug.strip():
        raise ValueError("event_slug는 필수입니다 (예: 'presidential-election-winner-2028')")
    event_slug = event_slug.strip()

    event = await ds.get_polymarket_event(event_slug)
    markets = [m for m in event.get("markets", []) if m.get("negRisk")]
    if len(markets) < 2:
        raise ValueError(
            f"이벤트 '{event_slug}'에는 neg-risk 상호배타 그룹이 없습니다 "
            "(바스켓 차익 계산에는 2개 이상의 상호배타 마켓이 필요합니다)"
        )

    yes_token_ids: list[str] = []
    for m in markets:
        tid = _market_token_id_for_outcome(m, "yes")
        if tid:
            yes_token_ids.append(tid)
    if len(yes_token_ids) < 2:
        raise ValueError(f"이벤트 '{event_slug}'의 YES 토큰 ID를 찾지 못했습니다")

    books = await asyncio.gather(*(ds.get_polymarket_order_book(tid) for tid in yes_token_ids))

    n = len(yes_token_ids)
    ask_levels_per_leg: list[list[dict]] = []
    bid_levels_per_leg: list[list[dict]] = []
    best_asks: list[float] = []
    best_bids: list[float] = []
    book_timestamps_ms: list[int] = []
    for book in books:
        asks = _parse_book_levels(book.get("asks") or [], reverse=False)
        bids = _parse_book_levels(book.get("bids") or [], reverse=True)
        ask_levels_per_leg.append(asks)
        bid_levels_per_leg.append(bids)
        if asks:
            best_asks.append(asks[0]["price"])
        if bids:
            best_bids.append(bids[0]["price"])
        try:
            book_timestamps_ms.append(int(book.get("timestamp")))
        except (TypeError, ValueError):
            pass

    oldest_book_snapshot_time = (
        _ms_epoch_to_timestamp_pair(min(book_timestamps_ms)) if book_timestamps_ms else None
    )

    basket_ask_sum = sum(best_asks) if len(best_asks) == n else None
    basket_bid_sum = sum(best_bids) if len(best_bids) == n else None

    buy_gross_edge = (1.0 - basket_ask_sum) if basket_ask_sum is not None else None
    sell_gross_edge = (basket_bid_sum - 1.0) if basket_bid_sum is not None else None

    cost_frac = assumed_round_trip_cost_pct / 100
    buy_net_edge = (buy_gross_edge - cost_frac) if buy_gross_edge is not None else None
    sell_net_edge = (sell_gross_edge - cost_frac) if sell_gross_edge is not None else None

    buy_basket_capacity_shares = 0.0
    buy_basket_capacity_vwap_sum: float | None = None
    if len(best_asks) == n:
        leg_caps = [
            _leg_capacity_shares(levels, best, max_slippage_pct, "ask")
            for levels, best in zip(ask_levels_per_leg, best_asks)
        ]
        buy_basket_capacity_shares = min(leg_caps) if leg_caps else 0.0
        if buy_basket_capacity_shares > 0:
            leg_vwaps = [
                _leg_vwap_price_for_shares(levels, buy_basket_capacity_shares)
                for levels in ask_levels_per_leg
            ]
            if all(v is not None for v in leg_vwaps):
                buy_basket_capacity_vwap_sum = sum(leg_vwaps)

    sell_basket_capacity_shares = 0.0
    sell_basket_capacity_vwap_sum: float | None = None
    if len(best_bids) == n:
        leg_caps = [
            _leg_capacity_shares(levels, best, max_slippage_pct, "bid")
            for levels, best in zip(bid_levels_per_leg, best_bids)
        ]
        sell_basket_capacity_shares = min(leg_caps) if leg_caps else 0.0
        if sell_basket_capacity_shares > 0:
            leg_vwaps = [
                _leg_vwap_price_for_shares(levels, sell_basket_capacity_shares)
                for levels in bid_levels_per_leg
            ]
            if all(v is not None for v in leg_vwaps):
                sell_basket_capacity_vwap_sum = sum(leg_vwaps)

    opportunity = "none"
    arbitrage_viable = False
    if (
        buy_net_edge is not None
        and buy_net_edge * 100 >= min_net_edge_pct
        and buy_basket_capacity_shares > 0
        and (sell_net_edge is None or buy_net_edge >= sell_net_edge)
    ):
        opportunity = "buy_basket"
        arbitrage_viable = True
    elif (
        sell_net_edge is not None
        and sell_net_edge * 100 >= min_net_edge_pct
        and sell_basket_capacity_shares > 0
    ):
        opportunity = "sell_basket"
        arbitrage_viable = True

    return {
        "generated_at": _timestamp_now(),
        "event_slug": event_slug,
        "num_outcomes": n,
        "basket_ask_sum": round(basket_ask_sum, 4) if basket_ask_sum is not None else None,
        "basket_bid_sum": round(basket_bid_sum, 4) if basket_bid_sum is not None else None,
        "buy_basket_gross_edge_usd": round(buy_gross_edge, 4) if buy_gross_edge is not None else None,
        "sell_basket_gross_edge_usd": round(sell_gross_edge, 4) if sell_gross_edge is not None else None,
        "assumed_round_trip_cost_pct": assumed_round_trip_cost_pct,
        "buy_basket_net_edge_usd": round(buy_net_edge, 4) if buy_net_edge is not None else None,
        "sell_basket_net_edge_usd": round(sell_net_edge, 4) if sell_net_edge is not None else None,
        "buy_basket_capacity_shares": round(buy_basket_capacity_shares, 4),
        "sell_basket_capacity_shares": round(sell_basket_capacity_shares, 4),
        "buy_basket_capacity_notional_usd": (
            round(buy_basket_capacity_shares * basket_ask_sum, 2) if basket_ask_sum is not None else None
        ),
        "sell_basket_capacity_notional_usd": (
            round(sell_basket_capacity_shares * basket_bid_sum, 2) if basket_bid_sum is not None else None
        ),
        "buy_basket_capacity_vwap_notional_usd": (
            round(buy_basket_capacity_shares * buy_basket_capacity_vwap_sum, 2)
            if buy_basket_capacity_vwap_sum is not None else None
        ),
        "sell_basket_capacity_vwap_notional_usd": (
            round(sell_basket_capacity_shares * sell_basket_capacity_vwap_sum, 2)
            if sell_basket_capacity_vwap_sum is not None else None
        ),
        "opportunity": opportunity,
        "arbitrage_viable": arbitrage_viable,
        "oldest_book_snapshot_time": oldest_book_snapshot_time,
        "data_source": "polymarket-gamma+clob",
        "notice": _NEG_RISK_ARBITRAGE_NOTICE,
    }


async def get_exit_capacity_audit(
    position_size_shares: float,
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
    side: str = "sell",
) -> dict:
    """
    Polymarket 특정 outcome의 실시간 오더북을 걷어서, 지정한 수량을 지금 당장
    실제로 체결할 수 있는지, 평균 체결가/가격충격은 얼마인지 계산한다.
    token_id를 몰라도 market_slug(+outcome)만 주면 Gamma API로 자동 해석한다 -
    단 정확한 slug만 지원하고 keyword 검색은 하지 않는다(애매한 매칭으로 엉뚱한
    마켓을 조용히 골라버리는 게 에러보다 나쁘다고 판단, 2026-09 배포 전 리뷰 반영).
    GET /v1/prediction/exit-capacity-audit가 사용한다 (main.py 참고).
    """
    if position_size_shares is None or position_size_shares <= 0:
        raise ValueError("position_size_shares는 0보다 큰 값이어야 합니다")
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    book = await ds.get_polymarket_order_book(resolved_token_id)
    levels_raw = (book.get("bids") if side == "sell" else book.get("asks")) or []
    levels = _parse_book_levels(levels_raw, reverse=(side == "sell"))

    try:
        book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
    except (TypeError, ValueError):
        book_snapshot_time = None
    try:
        tick_size = float(book["tick_size"]) if book.get("tick_size") is not None else None
    except (TypeError, ValueError):
        tick_size = None
    try:
        min_order_size = (
            float(book["min_order_size"]) if book.get("min_order_size") is not None else None
        )
    except (TypeError, ValueError):
        min_order_size = None

    if not levels:
        return {
            "generated_at": _timestamp_now(),
            "token_id": resolved_token_id,
            "market_slug": market_slug,
            "side": side,
            "position_size_shares": position_size_shares,
            "executable": False,
            "best_quote": None,
            "avg_exit_price": None,
            "price_impact_pct": None,
            "max_executable_shares": 0.0,
            "book_snapshot_time": book_snapshot_time,
            "tick_size": tick_size,
            "min_order_size": min_order_size,
            "data_source": "polymarket-clob",
            "notice": _EXIT_CAPACITY_AUDIT_NOTICE
            + f" No {'bids' if side == 'sell' else 'asks'} on the book right now - position is currently stuck.",
        }

    best_quote = levels[0]["price"]
    remaining = position_size_shares
    filled_notional = 0.0
    filled_shares = 0.0
    for level in levels:
        if remaining <= 0:
            break
        take = min(remaining, level["size"])
        filled_notional += take * level["price"]
        filled_shares += take
        remaining -= take

    executable = remaining <= 0
    avg_price = (filled_notional / filled_shares) if filled_shares > 0 else None
    impact_pct = (
        ((best_quote - avg_price) / best_quote * 100) if side == "sell" and avg_price is not None
        else ((avg_price - best_quote) / best_quote * 100) if avg_price is not None
        else None
    )

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "side": side,
        "position_size_shares": position_size_shares,
        "executable": executable,
        "best_quote": round(best_quote, 4),
        "avg_exit_price": round(avg_price, 4) if avg_price is not None else None,
        "price_impact_pct": round(impact_pct, 3) if impact_pct is not None else None,
        "max_executable_shares": round(filled_shares, 4),
        "book_snapshot_time": book_snapshot_time,
        "tick_size": tick_size,
        "min_order_size": min_order_size,
        "data_source": "polymarket-clob",
        "notice": _EXIT_CAPACITY_AUDIT_NOTICE,
    }


# ============================================================================
# prediction.order_split_guide (2026-10-18) - Phase 2 두 번째 항목(TWAP/VWAP
# 분할 가이드), Wave 2 동결 해제 후 두 번째 신규 유료 엔드포인트.
# architecture-roadmap.md: "대형 포지션 진입 시 예상되는 호가 충격 분산용
# 통계 파라미터(추천 분할 단위 수치) 제공. 순수 읽기 전용, 정성적 판단 없음."
#
# exit_capacity_audit()와 완전히 같은 오더북 호출/파싱 헬퍼(_parse_book_levels,
# _market_token_id_for_outcome)를 재사용한다 - 신규 업스트림 연동 없음. 차이는
# "이 수량이 지금 체결 가능한가"가 아니라 "한 클립당 가격충격을 임계값 이하로
# 유지하려면 몇 클립으로 쪼개야 하는가"를 묻는 것.
#
# 중요한 정직성 caveat: 이건 단일 스냅샷 오더북 계산이라, 클립 사이에 호가창이
# 다시 채워질지는 전혀 모른다(시계열 폴러 인프라가 없다는 이 프로젝트의 기존
# 원칙과 동일한 이유로 측정하지 않음). max_single_clip_shares는 "지금 이
# 스냅샷을 그대로 다시 본다면" 기준의 상한선일 뿐, 실제 체결 시점에는 호가가
# 바뀌어 있을 수 있다 - notice에 항상 명시한다.
# ============================================================================

_ORDER_SPLIT_GUIDE_NOTICE = (
    "Single-snapshot order-book calculation - it has no idea whether the book "
    "refills between clips in real trading, so max_single_clip_shares and the "
    "recommended slice count are only valid 'if you replayed this exact "
    "snapshot repeatedly', not a guarantee about live execution. executable_now "
    "mirrors exit_capacity_audit's definition for the full position_size_shares "
    "on this same book. Not investment advice - no confidence or go/no-go field "
    "is returned, only the raw numbers."
)


async def get_order_split_guide(
    position_size_shares: float,
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
    side: str = "sell",
    max_price_impact_pct_per_slice: float = 1.0,
) -> dict:
    """
    Polymarket 오더북을 걸어서, 지정한 포지션을 한 클립당 가격충격
    max_price_impact_pct_per_slice % 이하로 유지하며 체결하려면 몇 클립으로
    나눠야 하는지 계산한다. exit_capacity_audit()와 같은 오더북 조회/해석
    헬퍼를 재사용 - 신규 업스트림 호출 없음. GET /v1/prediction/order-split-guide
    가 사용한다 (main.py 참고).
    """
    if position_size_shares is None or position_size_shares <= 0:
        raise ValueError("position_size_shares는 0보다 큰 값이어야 합니다")
    if max_price_impact_pct_per_slice is None or max_price_impact_pct_per_slice <= 0:
        raise ValueError("max_price_impact_pct_per_slice는 0보다 큰 값이어야 합니다")
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    book = await ds.get_polymarket_order_book(resolved_token_id)
    levels_raw = (book.get("bids") if side == "sell" else book.get("asks")) or []
    levels = _parse_book_levels(levels_raw, reverse=(side == "sell"))

    try:
        book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
    except (TypeError, ValueError):
        book_snapshot_time = None

    if not levels:
        return {
            "generated_at": _timestamp_now(),
            "token_id": resolved_token_id,
            "market_slug": market_slug,
            "side": side,
            "position_size_shares": position_size_shares,
            "max_price_impact_pct_per_slice": max_price_impact_pct_per_slice,
            "executable_now": False,
            "full_size_price_impact_pct": None,
            "max_single_clip_shares": 0.0,
            "recommended_slice_count": None,
            "recommended_slice_size_shares": None,
            "book_snapshot_time": book_snapshot_time,
            "data_source": "polymarket-clob",
            "notice": _ORDER_SPLIT_GUIDE_NOTICE
            + f" No {'bids' if side == 'sell' else 'asks'} on the book right now - position is currently stuck.",
        }

    best_quote = levels[0]["price"]
    target_avg_price = (
        best_quote * (1 - max_price_impact_pct_per_slice / 100)
        if side == "sell"
        else best_quote * (1 + max_price_impact_pct_per_slice / 100)
    )

    cum_shares = 0.0
    cum_notional = 0.0
    clip_shares = 0.0
    crossed = False
    for level in levels:
        price, size = level["price"], level["size"]
        new_cum_shares = cum_shares + size
        new_cum_notional = cum_notional + size * price
        new_avg = new_cum_notional / new_cum_shares
        # sell: avg should stay >= target_avg_price; buy: avg should stay <= target_avg_price.
        within_threshold = new_avg >= target_avg_price if side == "sell" else new_avg <= target_avg_price
        if within_threshold:
            cum_shares, cum_notional = new_cum_shares, new_cum_notional
            continue
        # Threshold crosses inside this level - solve for the exact share count x
        # (cum_notional + x*price) / (cum_shares + x) = target_avg_price
        denom = target_avg_price - price
        if denom == 0:
            x = 0.0
        else:
            x = (cum_notional - target_avg_price * cum_shares) / denom
        x = max(0.0, min(x, size))
        cum_shares += x
        cum_notional += x * price
        crossed = True
        break

    max_single_clip_shares = min(cum_shares, position_size_shares)

    # Full-size fill on this same book, for the "why split at all" baseline -
    # same walk-and-average logic as exit_capacity_audit().
    remaining = position_size_shares
    full_filled_notional = 0.0
    full_filled_shares = 0.0
    for level in levels:
        if remaining <= 0:
            break
        take = min(remaining, level["size"])
        full_filled_notional += take * level["price"]
        full_filled_shares += take
        remaining -= take
    executable_now = remaining <= 0
    full_avg_price = (full_filled_notional / full_filled_shares) if full_filled_shares > 0 else None
    full_impact_pct = (
        ((best_quote - full_avg_price) / best_quote * 100) if side == "sell" and full_avg_price is not None
        else ((full_avg_price - best_quote) / best_quote * 100) if full_avg_price is not None
        else None
    )

    if max_single_clip_shares <= 0:
        recommended_slice_count = None
        recommended_slice_size_shares = None
    elif max_single_clip_shares >= position_size_shares:
        recommended_slice_count = 1
        recommended_slice_size_shares = round(position_size_shares, 4)
    else:
        import math

        recommended_slice_count = math.ceil(position_size_shares / max_single_clip_shares)
        recommended_slice_size_shares = round(position_size_shares / recommended_slice_count, 4)

    notice = _ORDER_SPLIT_GUIDE_NOTICE
    if not crossed and max_single_clip_shares < position_size_shares:
        notice += (
            " The visible book doesn't have enough depth to ever cross the impact "
            "threshold - max_single_clip_shares is capped by total visible depth, "
            "not by the threshold itself."
        )

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "side": side,
        "position_size_shares": position_size_shares,
        "max_price_impact_pct_per_slice": max_price_impact_pct_per_slice,
        "executable_now": executable_now,
        "full_size_price_impact_pct": round(full_impact_pct, 3) if full_impact_pct is not None else None,
        "max_single_clip_shares": round(max_single_clip_shares, 4),
        "recommended_slice_count": recommended_slice_count,
        "recommended_slice_size_shares": recommended_slice_size_shares,
        "book_snapshot_time": book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": notice,
    }


# ============================================================================
# Phase 3 "Pre-Flight Quantitative Risk Metrics" (2026-10-18) - Wave 2 동결
# 해제 후 세 번째 신규 유료 엔드포인트 묶음. architecture-roadmap.md: 정성적
# 판정(`safe_to_execute`, 종합 스코어링) 배제, 순수 통계 지표만 제공.
# 실시간 호가 조작(Spoofing) "감지"는 스코프 밖 - 아래 세 엔드포인트 중
# 어느 것도 "이건 스푸핑이다"라고 판정하지 않는다. 전부 exit_capacity_audit과
# 같은 오더북 조회/파싱 헬퍼(_parse_book_levels, _market_token_id_for_outcome,
# _ms_epoch_to_timestamp_pair)를 재사용 - 신규 업스트림 호출 없음.
# ============================================================================

_BID_ASK_SPREAD_PCT_NOTICE = (
    "Single-snapshot top-of-book spread - spread_pct is (best_ask - best_bid) "
    "/ mid_price * 100. Not a liquidity or executability measure (use "
    "exit_capacity_audit/order_split_guide for that) - a tight spread with a "
    "thin book can still be expensive to trade in size."
)


async def get_bid_ask_spread_pct(
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
) -> dict:
    """
    Polymarket 특정 outcome의 실시간 최우선 매수/매도 호가 스프레드를
    mid_price 기준 퍼센트로 계산한다. exit_capacity_audit과 같은 오더북
    조회 헬퍼를 재사용 - 신규 업스트림 호출 없음.
    GET /v1/prediction/bid-ask-spread-pct가 사용한다 (main.py 참고).
    """
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    book = await ds.get_polymarket_order_book(resolved_token_id)
    bids = _parse_book_levels(book.get("bids") or [], reverse=True)
    asks = _parse_book_levels(book.get("asks") or [], reverse=False)

    try:
        book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
    except (TypeError, ValueError):
        book_snapshot_time = None

    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None

    mid_price = None
    spread_abs = None
    spread_pct = None
    notice = _BID_ASK_SPREAD_PCT_NOTICE
    if best_bid is not None and best_ask is not None:
        mid_price = (best_bid + best_ask) / 2
        spread_abs = best_ask - best_bid
        spread_pct = (spread_abs / mid_price * 100) if mid_price > 0 else None
    else:
        notice += " One side of the book is empty right now - spread cannot be computed."

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "best_bid": round(best_bid, 4) if best_bid is not None else None,
        "best_ask": round(best_ask, 4) if best_ask is not None else None,
        "mid_price": round(mid_price, 4) if mid_price is not None else None,
        "spread_abs": round(spread_abs, 4) if spread_abs is not None else None,
        "spread_pct": round(spread_pct, 3) if spread_pct is not None else None,
        "book_snapshot_time": book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": notice,
    }


_ORDERBOOK_IMBALANCE_RATIO_NOTICE = (
    "Depth is summed within depth_band_pct of each side's own best quote (bids "
    "within depth_band_pct below best_bid, asks within depth_band_pct above "
    "best_ask) - not a fixed number of levels, so depth_band_pct controls how "
    "far into the book this looks. imbalance_ratio is a descriptive statistic "
    "only (bid_depth_shares / total depth, 0.5 = balanced) - it is not a "
    "prediction of price direction and no confidence or verdict field is "
    "returned."
)


async def get_orderbook_imbalance_ratio(
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
    depth_band_pct: float = 5.0,
) -> dict:
    """
    Polymarket 특정 outcome의 매수/매도 양쪽 호가 잔량을 각자의 best price
    기준 depth_band_pct% 범위 내에서 합산해 비율을 계산한다 (0.5 = 균형,
    1.0에 가까울수록 매수 쪽 유동성 우세, 0.0에 가까울수록 매도 쪽 우세).
    exit_capacity_audit과 같은 오더북 조회 헬퍼를 재사용 - 신규 업스트림
    호출 없음. GET /v1/prediction/orderbook-imbalance-ratio가 사용한다
    (main.py 참고).
    """
    if depth_band_pct is None or depth_band_pct <= 0:
        raise ValueError("depth_band_pct는 0보다 커야 합니다")
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    book = await ds.get_polymarket_order_book(resolved_token_id)
    bids = _parse_book_levels(book.get("bids") or [], reverse=True)
    asks = _parse_book_levels(book.get("asks") or [], reverse=False)

    try:
        book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
    except (TypeError, ValueError):
        book_snapshot_time = None

    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None

    bid_depth_shares = 0.0
    if best_bid is not None:
        cutoff = best_bid * (1 - depth_band_pct / 100)
        bid_depth_shares = sum(l["size"] for l in bids if l["price"] >= cutoff)

    ask_depth_shares = 0.0
    if best_ask is not None:
        cutoff = best_ask * (1 + depth_band_pct / 100)
        ask_depth_shares = sum(l["size"] for l in asks if l["price"] <= cutoff)

    total_depth = bid_depth_shares + ask_depth_shares
    imbalance_ratio = (bid_depth_shares / total_depth) if total_depth > 0 else None

    notice = _ORDERBOOK_IMBALANCE_RATIO_NOTICE
    if not bids or not asks:
        notice += " One side of the book is empty right now - ratio reflects only the side with depth."

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "depth_band_pct": depth_band_pct,
        "best_bid": round(best_bid, 4) if best_bid is not None else None,
        "best_ask": round(best_ask, 4) if best_ask is not None else None,
        "bid_depth_shares": round(bid_depth_shares, 4),
        "ask_depth_shares": round(ask_depth_shares, 4),
        "imbalance_ratio": round(imbalance_ratio, 4) if imbalance_ratio is not None else None,
        "book_snapshot_time": book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": notice,
    }


_LIQUIDITY_DEPTH_AFTER_HAIRCUT_NOTICE = (
    "Single-snapshot order-book calculation. The haircut models the risk that "
    "a resting order at the very best price gets cancelled before you can "
    "trade against it - it discounts only the top-of-book level's size by "
    "haircut_pct, it does not detect or flag actual spoofing (out of scope, "
    "see architecture-roadmap.md Phase 3). depth_shares_after_haircut is the "
    "total size executable within max_price_impact_pct of the (un-haircut) "
    "best quote, walked against the haircut-adjusted book. Not investment "
    "advice - no confidence or go/no-go field is returned, only the raw "
    "numbers."
)


def _cumulative_shares_within_avg_price(
    levels: list[dict], target_avg_price: float, side: str
) -> tuple[float, float]:
    """
    order_split_guide()와 동일한 선형보간 교차점 계산 - levels를 누적 체결하며
    평균 체결가가 target_avg_price를 넘지 않는 한도 내 체결 가능 수량/notional을
    정확히 구한다. get_liquidity_depth_after_haircut() 전용 헬퍼로 분리 -
    이미 검증/배포된 order_split_guide()의 인라인 루프는 그대로 둔다.
    """
    cum_shares = 0.0
    cum_notional = 0.0
    for level in levels:
        price, size = level["price"], level["size"]
        new_cum_shares = cum_shares + size
        new_cum_notional = cum_notional + size * price
        new_avg = new_cum_notional / new_cum_shares
        within = new_avg >= target_avg_price if side == "sell" else new_avg <= target_avg_price
        if within:
            cum_shares, cum_notional = new_cum_shares, new_cum_notional
            continue
        denom = target_avg_price - price
        x = 0.0 if denom == 0 else (cum_notional - target_avg_price * cum_shares) / denom
        x = max(0.0, min(x, size))
        cum_shares += x
        cum_notional += x * price
        break
    return cum_shares, cum_notional


async def get_liquidity_depth_after_haircut(
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
    side: str = "sell",
    haircut_pct: float = 10.0,
    max_price_impact_pct: float = 5.0,
) -> dict:
    """
    Polymarket 오더북의 최상단 호가(best quote)가 체결 직전 취소될 위험을
    감안해, 최상단 레벨의 수량만 haircut_pct% 할인한 뒤, best_quote 기준
    max_price_impact_pct% 가격충격 한도 내에서 실제 체결 가능한 유동성이
    할인 전/후로 각각 얼마인지 계산한다. exit_capacity_audit/
    order_split_guide와 같은 오더북 조회 헬퍼를 재사용 - 신규 업스트림
    호출 없음. GET /v1/prediction/liquidity-depth-after-haircut가 사용한다
    (main.py 참고).
    """
    if haircut_pct is None or not (0 <= haircut_pct <= 100):
        raise ValueError("haircut_pct는 0 이상 100 이하여야 합니다")
    if max_price_impact_pct is None or max_price_impact_pct <= 0:
        raise ValueError("max_price_impact_pct는 0보다 커야 합니다")
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    book = await ds.get_polymarket_order_book(resolved_token_id)
    levels_raw = (book.get("bids") if side == "sell" else book.get("asks")) or []
    levels = _parse_book_levels(levels_raw, reverse=(side == "sell"))

    try:
        book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
    except (TypeError, ValueError):
        book_snapshot_time = None

    if not levels:
        return {
            "generated_at": _timestamp_now(),
            "token_id": resolved_token_id,
            "market_slug": market_slug,
            "side": side,
            "haircut_pct": haircut_pct,
            "max_price_impact_pct": max_price_impact_pct,
            "best_quote": None,
            "depth_shares_before_haircut": 0.0,
            "depth_shares_after_haircut": 0.0,
            "book_snapshot_time": book_snapshot_time,
            "data_source": "polymarket-clob",
            "notice": _LIQUIDITY_DEPTH_AFTER_HAIRCUT_NOTICE
            + f" No {'bids' if side == 'sell' else 'asks'} on the book right now.",
        }

    best_quote = levels[0]["price"]
    target_avg_price = (
        best_quote * (1 - max_price_impact_pct / 100)
        if side == "sell"
        else best_quote * (1 + max_price_impact_pct / 100)
    )

    depth_before, _ = _cumulative_shares_within_avg_price(levels, target_avg_price, side)

    haircut_levels = [dict(l) for l in levels]
    haircut_levels[0]["size"] = haircut_levels[0]["size"] * (1 - haircut_pct / 100)
    depth_after, _ = _cumulative_shares_within_avg_price(haircut_levels, target_avg_price, side)

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "side": side,
        "haircut_pct": haircut_pct,
        "max_price_impact_pct": max_price_impact_pct,
        "best_quote": round(best_quote, 4),
        "depth_shares_before_haircut": round(depth_before, 4),
        "depth_shares_after_haircut": round(depth_after, 4),
        "book_snapshot_time": book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": _LIQUIDITY_DEPTH_AFTER_HAIRCUT_NOTICE,
    }


# ============================================================================
# prediction.polymarket_fee_estimate (2026-10-18) - Engineering Precision
# Backlog 3 "Polymarket 동적 수수료율". 구현 전 docs.polymarket.com/trading/fees
# 와 공식 API 레퍼런스를 직접 조사해서 검증:
#   - 공식 수수료 공식은 fee = shares * feeRate * price * (1 - price)다
#     (p*(1-p) 종형곡선 - min(p,1-p) 아님). 외부(제미나이) 제안과 형태는 일치.
#   - 단, 카테고리별 feeRate 숫자는 공식 문서와 제3자 기사(2026-04)가 서로 다른
#     값을 보고했고("여러 차례 바뀐 적 있다"는 문구까지 공식 레퍼런스에 있음) -
#     그래서 카테고리 테이블을 하드코딩하지 않고, 공식 GET /fee-rate 엔드포인트
#     (token_id별 base_fee, basis point)에서 마켓마다 직접 실측값을 받는다.
#   - Maker는 모든 카테고리에서 0 - taker만 이 수수료를 낸다(메이커 리베이트는
#     이 엔드포인트의 스코프 밖, 반환하지 않음).
# ============================================================================

_POLYMARKET_FEE_ESTIMATE_NOTICE = (
    "Taker fee only - Polymarket makers pay 0 across every category (see "
    "docs.polymarket.com/trading/fees). fee_rate is read live from "
    "Polymarket's own GET /fee-rate endpoint for this exact token_id "
    "(base_fee, basis points) - never hardcoded, since per-category rates "
    "have changed more than once according to Polymarket's own reference "
    "docs. fee_usd = shares * fee_rate * price * (1 - price), the official "
    "bell-curve formula (peaks at a $0.50 price, falls toward zero near "
    "$0/$1) - verified against docs.polymarket.com/trading/fees on "
    "2026-10-18, not an unverified third-party claim. Rounded to 5 decimals "
    "with a 0.00001 USDC floor on any nonzero fee, per Polymarket's own "
    "stated rounding rule. This is Polymarket's exchange fee only - it does "
    "not include gas, slippage, or AlphaPipeline's own charge for this call."
)


async def get_polymarket_fee_estimate(
    shares: float,
    token_id: str | None = None,
    market_slug: str | None = None,
    outcome: str = "yes",
    side: str = "sell",
    price: float | None = None,
) -> dict:
    """
    지정한 Polymarket outcome에서 shares 수량을 price(0~1)에 체결한다고 가정할
    때 Polymarket 자체 taker 수수료가 얼마인지 계산한다. price를 안 주면 실시간
    오더북에서 side 기준 best quote를 가져와 대신 쓴다(exit_capacity_audit과
    같은 오더북 조회 헬퍼 재사용). fee_rate는 하드코딩 없이 Polymarket 공식
    GET /fee-rate에서 매번 실측 - app/data_sources.py의 get_polymarket_fee_rate
    참고. GET /v1/prediction/polymarket-fee-estimate가 사용한다 (main.py 참고).
    """
    if shares is None or shares <= 0:
        raise ValueError("shares는 0보다 큰 값이어야 합니다")
    if price is not None and not (0 < price < 1):
        raise ValueError("price는 0과 1 사이 값이어야 합니다")
    if not token_id and not market_slug:
        raise ValueError("token_id 또는 market_slug(정확한 Polymarket 마켓 slug) 중 하나는 필요합니다")

    resolved_token_id = str(token_id).strip() if token_id else None
    if not resolved_token_id:
        market = await ds.get_polymarket_market(market_slug.strip())
        tid = _market_token_id_for_outcome(market, outcome)
        if not tid:
            raise ValueError(f"마켓 slug '{market_slug}'에서 '{outcome}' 토큰을 찾지 못했습니다")
        resolved_token_id = tid

    resolved_price = price
    price_source = "explicit"
    book_snapshot_time = None
    if resolved_price is None:
        book = await ds.get_polymarket_order_book(resolved_token_id)
        levels_raw = (book.get("bids") if side == "sell" else book.get("asks")) or []
        levels = _parse_book_levels(levels_raw, reverse=(side == "sell"))
        if not levels:
            raise ValueError(
                f"price를 직접 안 주면 오더북에서 가져오는데, 지금 "
                f"{'bids' if side == 'sell' else 'asks'}가 비어있습니다 - price를 직접 지정하세요"
            )
        resolved_price = levels[0]["price"]
        price_source = f"book_best_{side}"
        try:
            book_snapshot_time = _ms_epoch_to_timestamp_pair(int(book.get("timestamp")))
        except (TypeError, ValueError):
            book_snapshot_time = None

    fee_rate_resp = await ds.get_polymarket_fee_rate(resolved_token_id)
    try:
        base_fee_bp = float(fee_rate_resp.get("base_fee"))
    except (TypeError, ValueError):
        raise ValueError("Polymarket fee-rate 응답에서 base_fee를 읽지 못했습니다")
    fee_rate = base_fee_bp / 10_000

    raw_fee_usd = shares * fee_rate * resolved_price * (1 - resolved_price)
    fee_usd = round(raw_fee_usd, 5)
    if raw_fee_usd > 0 and fee_usd < 0.00001:
        fee_usd = 0.00001  # Polymarket 공식 문서의 최소 과금 단위 반영

    return {
        "generated_at": _timestamp_now(),
        "token_id": resolved_token_id,
        "market_slug": market_slug,
        "shares": shares,
        "price": round(resolved_price, 4),
        "price_source": price_source,
        "base_fee_bp": base_fee_bp,
        "fee_rate": fee_rate,
        "fee_usd": fee_usd,
        "book_snapshot_time": book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": _POLYMARKET_FEE_ESTIMATE_NOTICE,
    }


# ============================================================================
# prediction.polymarket_mispricing (2026-10-18) - Engineering Precision
# Backlog 4 "Polymarket용 internal_mispricing 확장". 구현 전 Polymarket 공식
# 문서(docs.polymarket.com/concepts/markets-events)를 조사한 결과: HIP-4처럼
# 서버가 strike로 미리 정렬된 사다리를 직접 묶어서 내려주는 구조가 Polymarket
# 에는 없다. conditionId/questionId는 마켓마다 고유해서 비교 불가, negRisk
# 그룹도 "상호배타(둘 중 하나만 Yes)" 전용이라 strike 사다리와는 다른 개념 -
# "이 마켓들이 같은 기초자산/같은 만기를 공유하는지"를 서버가 안전하게 자동
# 판별할 Gamma API 필드가 없다고 결론.
#
# 그래서 hip4_mispricing과 달리 "정산조건 동일성"을 서버가 추론하지 않고,
# 호출자가 이미 확인한 뒤 명시적으로 넘기는 구조로 설계했다 - 호출자가 임의의
# 마켓을 잘못 섞어 넘기면 가짜 차익거래 신호가 나올 수 있다는 점을 notice에
# 항상 명시(pending-backlog-2026-09-10.md 항목 8/architecture-roadmap.md
# 백로그 4가 우려했던 바로 그 위험 - 자동 추론을 포기하는 쪽으로 회피).
# ============================================================================

_POLYMARKET_MISPRICING_NOTICE = (
    "IMPORTANT: this endpoint does NOT verify or infer settlement-condition "
    "equivalence between the rungs you supply - Polymarket's Gamma API has "
    "no reliable field for that (conditionId/questionId are unique per "
    "market, and negRisk groups are mutually-exclusive-outcome groups, not "
    "strike ladders - see architecture-roadmap.md backlog item 4). You are "
    "asserting that every token_id/market_slug you pass already shares the "
    "same underlying asset and the same expiry/resolution date; passing "
    "unrelated markets will produce a meaningless or false arbitrage "
    "signal. Only a pure monotonicity check runs here - higher strike must "
    "not be priced above a lower strike. max_riskless_profit_per_usd is a "
    "textbook upper bound (the violation size itself): it ignores trading "
    "fees (see prediction.polymarket_fee_estimate), slippage, position "
    "limits, and the risk that one leg fails to fill. Not investment advice."
)


async def get_polymarket_mispricing(
    strikes: list[float],
    token_ids: list[str] | None = None,
    market_slugs: list[str] | None = None,
    outcomes: list[str] | None = None,
) -> dict:
    """
    호출자가 "이 마켓들은 전부 같은 기초자산·같은 만기(정산조건)를 공유한다"고
    이미 확인한 뒤 넘겨준 Polymarket 마켓 묶음(rung) 안에서, strike가 높을수록
    yes_price가 낮거나 같아야 하는 단조성 위반을 찾는다. 정산조건 동일성 자체는
    전혀 검증/추론하지 않음 - 위 _POLYMARKET_MISPRICING_NOTICE 참고.
    token_ids를 직접 주거나, market_slugs(+ 선택적 outcomes, 기본 "yes")로
    토큰을 자동 해석한다 - 둘을 섞어 쓰지 않음(하나를 고르면 그걸로 전부 해석).
    GET /v1/prediction/polymarket-mispricing이 사용한다 (main.py 참고).
    """
    if not strikes or len(strikes) < 2:
        raise ValueError("strikes는 최소 2개 이상이어야 합니다 (비교할 rung이 2개는 있어야 단조성을 체크할 수 있음)")
    n = len(strikes)

    if token_ids:
        if len(token_ids) != n:
            raise ValueError("token_ids와 strikes는 길이가 같아야 합니다")
        resolved_ids = [str(t).strip() for t in token_ids]
    elif market_slugs:
        if len(market_slugs) != n:
            raise ValueError("market_slugs와 strikes는 길이가 같아야 합니다")
        resolved_outcomes = outcomes if outcomes else ["yes"] * n
        if len(resolved_outcomes) != n:
            raise ValueError("outcomes를 주려면 market_slugs/strikes와 길이가 같아야 합니다")
        resolved_ids = []
        for slug, oc in zip(market_slugs, resolved_outcomes):
            market = await ds.get_polymarket_market(slug.strip())
            tid = _market_token_id_for_outcome(market, oc)
            if not tid:
                raise ValueError(f"마켓 slug '{slug}'에서 '{oc}' 토큰을 찾지 못했습니다")
            resolved_ids.append(tid)
    else:
        raise ValueError("token_ids 또는 market_slugs(+ 선택적 outcomes) 중 하나는 필요합니다")

    books = await asyncio.gather(*(ds.get_polymarket_order_book(tid) for tid in resolved_ids))

    rungs = []
    book_timestamps_ms: list[int] = []
    for tid, strike, book in zip(resolved_ids, strikes, books):
        bids = _parse_book_levels(book.get("bids") or [], reverse=True)
        asks = _parse_book_levels(book.get("asks") or [], reverse=False)
        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        if best_bid is not None and best_ask is not None:
            yes_price = (best_bid + best_ask) / 2
        else:
            yes_price = best_bid if best_bid is not None else best_ask
        try:
            book_timestamps_ms.append(int(book.get("timestamp")))
        except (TypeError, ValueError):
            pass
        rungs.append({"token_id": tid, "strike": strike, "yes_price": yes_price})

    rungs_with_price = sorted(
        (r for r in rungs if r["yes_price"] is not None), key=lambda r: r["strike"]
    )

    violations = []
    for lower, higher in zip(rungs_with_price, rungs_with_price[1:]):
        if lower["strike"] == higher["strike"]:
            continue
        lower_yes = lower["yes_price"]
        higher_yes = higher["yes_price"]
        if higher_yes > lower_yes:
            violations.append(
                {
                    "lower_strike": lower["strike"],
                    "lower_token_id": lower["token_id"],
                    "lower_strike_yes_price": round(lower_yes, 4),
                    "higher_strike": higher["strike"],
                    "higher_token_id": higher["token_id"],
                    "higher_strike_yes_price": round(higher_yes, 4),
                    "violation_bp": round((higher_yes - lower_yes) * 10_000, 2),
                    "max_riskless_profit_per_usd": round(higher_yes - lower_yes, 6),
                }
            )

    oldest_book_snapshot_time = (
        _ms_epoch_to_timestamp_pair(min(book_timestamps_ms)) if book_timestamps_ms else None
    )

    return {
        "generated_at": _timestamp_now(),
        "rungs_checked": len(rungs_with_price),
        "rungs_skipped_empty_book": len(rungs) - len(rungs_with_price),
        "violation_count": len(violations),
        "violations": violations,
        "oldest_book_snapshot_time": oldest_book_snapshot_time,
        "data_source": "polymarket-clob",
        "notice": _POLYMARKET_MISPRICING_NOTICE,
    }


_POLYMARKET_SEARCH_MAX_EVENTS = 20
_POLYMARKET_SEARCH_MARKETS_PER_EVENT = 5
_POLYMARKET_SEARCH_NOTICE = (
    "Only active, unresolved markets are included (an event can stay 'active' while "
    "individual markets inside it have already resolved - filtered here). Use "
    "market_slug + outcome ('yes'/'no') with prediction.exit_capacity_audit, "
    "prediction.order_split_guide, prediction.bid_ask_spread_pct, "
    "prediction.orderbook_imbalance_ratio, prediction.liquidity_depth_after_haircut or "
    "prediction.polymarket_fee_estimate - or event_slug with prediction.neg_risk_arbitrage "
    "for multi-outcome baskets. Gamma API search is approximate full-text matching over "
    "titles/descriptions, not exact - verify the question text matches your intent before "
    "trading on it."
)


def _safe_float(v) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


async def get_polymarket_search(query: str, limit: int = 5) -> dict:
    """
    키워드로 Polymarket 이벤트/마켓을 찾아 market_slug/event_slug/token_id를
    돌려준다 - 다른 prediction.* Polymarket 툴(전부 slug나 token_id를 호출자가
    이미 안다고 가정)의 "애초에 어떤 슬러그를 써야 할지 모른다"는 디스커버리
    공백을 메운다. Gamma API의 /public-search(전문 검색)를 쓰고
    (get_polymarket_public_search 참고), 마켓 레벨에서 다시 한번 active/closed를
    걸러낸 뒤 거래량 내림차순으로 이벤트당 상위 N개만 남긴다. 새 업스트림
    엔드포인트라 기존 캐시 재사용 없음.
    GET /v1/prediction/polymarket-search가 사용한다 (main.py 참고).
    """
    if not query or not query.strip():
        raise ValueError("query는 비어 있을 수 없습니다")
    query = query.strip()
    limit = max(1, min(int(limit), _POLYMARKET_SEARCH_MAX_EVENTS))

    raw = await ds.get_polymarket_public_search(query, limit_per_type=max(limit * 3, 10))
    pagination = raw.get("pagination") or {}

    events_out = []
    for ev in raw.get("events") or []:
        markets_out = []
        for m in ev.get("markets") or []:
            if not m.get("active") or m.get("closed"):
                continue
            try:
                outcomes = json.loads(m.get("outcomes") or "[]")
            except (TypeError, ValueError):
                outcomes = []
            try:
                token_ids = json.loads(m.get("clobTokenIds") or "[]")
            except (TypeError, ValueError):
                token_ids = []
            outcome_prices = None
            try:
                raw_prices = json.loads(m.get("outcomePrices") or "null")
                if raw_prices:
                    outcome_prices = [_safe_float(p) for p in raw_prices]
            except (TypeError, ValueError):
                outcome_prices = None
            markets_out.append(
                {
                    "market_slug": m.get("slug"),
                    "question": m.get("question"),
                    "condition_id": m.get("conditionId"),
                    "outcomes": outcomes or None,
                    "outcome_prices": outcome_prices,
                    "token_ids": token_ids or None,
                    "volume_usd": _safe_float(m.get("volume")),
                    "liquidity_usd": _safe_float(m.get("liquidity")),
                    "best_bid": _safe_float(m.get("bestBid")),
                    "best_ask": _safe_float(m.get("bestAsk")),
                    "end_date_utc": m.get("endDate"),
                }
            )
        markets_out.sort(key=lambda row: row["volume_usd"] or 0, reverse=True)
        markets_out = markets_out[:_POLYMARKET_SEARCH_MARKETS_PER_EVENT]
        if not markets_out:
            continue
        events_out.append(
            {
                "event_slug": ev.get("slug"),
                "title": ev.get("title"),
                "volume_usd": _safe_float(ev.get("volume")),
                "end_date_utc": ev.get("endDate"),
                "market_count": len(markets_out),
                "markets": markets_out,
            }
        )
        if len(events_out) >= limit:
            break

    return {
        "success": True,
        "generated_at": _timestamp_now(),
        "query": query,
        "event_count": len(events_out),
        "total_matches_available": pagination.get("totalResults"),
        "events": events_out,
        "notice": _POLYMARKET_SEARCH_NOTICE,
    }


_GECKOTERMINAL_NETWORK_TO_CHAIN_ID = {
    v: k for k, v in _CHAIN_ID_TO_GECKOTERMINAL_NETWORK.items()
}

_TOKEN_SEARCH_MAX_RESULTS = 20

_TOKEN_SEARCH_NOTICE = (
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
)


async def get_token_search(query: str, network: str | None = None, limit: int = 5) -> dict:
    """
    심볼/이름 키워드로 DEX 풀을 검색해 토큰/풀 컨트랙트 주소를 찾는다. slug나
    컨트랙트 주소를 이미 알아야 하는 다른 모든 security.*/dex.* 툴과 달리, 그
    주소 자체를 모를 때 찾는 용도 (dex.token_search가 사용).

    GeckoTerminal의 공개 /search/pools (무료, 키 불필요)를 그대로 쓴다 -
    include=base_token,quote_token,dex로 토큰 심볼/이름/주소와 dex 이름까지
    한 번에 받는다 (2026-12-20 실측 확인). 기본 응답 정렬은 검색 관련도이지
    유동성 순이 아니라서, liquidity_usd 내림차순으로 재정렬해 반환한다 -
    같은 티커를 쓰는 가짜/스팸 토큰이 흔하기 때문에 진짜 풀을 먼저 보여주기
    위함이다 (그래도 base_token.address 확인은 호출자 책임 - notice 참고).
    """
    if not query or not query.strip():
        raise ValueError("query는 비어 있을 수 없습니다")
    query = query.strip()
    limit = max(1, min(int(limit), _TOKEN_SEARCH_MAX_RESULTS))

    raw = await ds.get_geckoterminal_pool_search(query, network, page=1)
    data = raw.get("data") or []
    included = raw.get("included") or []
    included_by_key = {(item.get("type"), item.get("id")): item for item in included}

    def _related(pool: dict, rel_name: str) -> dict | None:
        rel = ((pool.get("relationships") or {}).get(rel_name) or {}).get("data")
        if not rel:
            return None
        return included_by_key.get((rel.get("type"), rel.get("id")))

    results = []
    for pool in data:
        attrs = pool.get("attributes") or {}
        pool_address = attrs.get("address")
        pool_id = pool.get("id") or ""
        if pool_address and pool_id.endswith(f"_{pool_address}"):
            pool_network = pool_id[: -(len(pool_address) + 1)]
        else:
            pool_network = network

        base_token_obj = _related(pool, "base_token")
        quote_token_obj = _related(pool, "quote_token")
        if not base_token_obj:
            continue
        base_attrs = base_token_obj.get("attributes") or {}
        quote_attrs = (quote_token_obj or {}).get("attributes") or {}

        dex_obj = _related(pool, "dex")
        dex_rel_data = ((pool.get("relationships") or {}).get("dex") or {}).get("data") or {}
        dex_name = ((dex_obj or {}).get("attributes") or {}).get("name") or dex_rel_data.get("id")

        volume_24h = _safe_float((attrs.get("volume_usd") or {}).get("h24"))

        results.append({
            "network": pool_network,
            "chain_id": _GECKOTERMINAL_NETWORK_TO_CHAIN_ID.get(pool_network),
            "dex": dex_name,
            "pool_address": pool_address,
            "pool_name": attrs.get("name"),
            "base_token": {
                "address": base_attrs.get("address"),
                "symbol": base_attrs.get("symbol"),
                "name": base_attrs.get("name"),
                "decimals": base_attrs.get("decimals"),
            },
            "quote_token": (
                {
                    "address": quote_attrs.get("address"),
                    "symbol": quote_attrs.get("symbol"),
                    "name": quote_attrs.get("name"),
                    "decimals": quote_attrs.get("decimals"),
                }
                if quote_token_obj
                else None
            ),
            "price_usd": _safe_float(attrs.get("base_token_price_usd")),
            "liquidity_usd": _safe_float(attrs.get("reserve_in_usd")),
            "volume_24h_usd": volume_24h,
            "fdv_usd": _safe_float(attrs.get("fdv_usd")),
            "market_cap_usd": _safe_float(attrs.get("market_cap_usd")),
            "pool_created_at": attrs.get("pool_created_at"),
        })

    results.sort(key=lambda row: row["liquidity_usd"] or 0, reverse=True)
    results = results[:limit]

    return {
        "success": True,
        "generated_at": _timestamp_now(),
        "query": query,
        "network_filter": network,
        "result_count": len(results),
        "results": results,
        "notice": _TOKEN_SEARCH_NOTICE,
    }



# ============================================================================
# prediction.hip4_snapshot (2026-09-28) - 예측시장 확장 Wave 2. Hyperliquid
# 공식 HIP-4(outcome/prediction market) 무료 info API만 쓴다(인증/지갑 불필요).
# 상세 조사/데이터 검증 기록은 프로젝트 노트
# claude/session-log-2026-09-28-hip4-and-bazaar-followup.md 참고.
#
# 왜 하드코딩된 마켓 목록이 없는가: 이 프로젝트의 "완전 자동화, 유지보수 0분"
# 원칙(dump-risk/kimchi-alert와 동일)을 그대로 따른다 - HIP-4의 outcome
# description은 "key:value|key2:value2" 형태로 이미 구조화돼 있어서, 이걸
# 그대로 파싱해 돌려주는 범용 어댑터로 만들면 Hyperliquid가 새 마켓 타입
# (신규 스포츠 리그, 신규 자산 등)을 추가해도 이 코드는 손댈 필요가 없다.
#
# allMids 키 매핑("#<outcome_id*10 + side_index>")은 Hyperliquid 공식 문서에
# 명시돼 있지 않다 - 2026-09-28에 실제 라이브 응답 여러 건(EPL/FOMC/NFL/일간
# 암호화폐 이진마켓)을 교차검증해서 역추적한 규칙이다. Hyperliquid가 이 내부
# 규칙을 공지 없이 바꿀 가능성은 남아있으므로, 이 사실을 notice에 항상 명시한다.
# ============================================================================

_HIP4_SNAPSHOT_NOTICE = (
    "Every field under `fields` is parsed verbatim from Hyperliquid's own "
    "'key:value|key2:value2'-structured description string for that outcome/"
    "question - there is no curated market list here, so new HIP-4 market types "
    "show up automatically without any code change on our side. `price` is the "
    "live mid-price for that specific side (0.0-1.0, i.e. an implied "
    "probability) - for `standalone_markets`, `sides` covers every side "
    "Hyperliquid defined for that outcome (usually Yes/No, sometimes two named "
    "competitors); for `grouped_questions`, each entry in `outcomes` is one "
    "named possibility in a mutually-exclusive group (e.g. one team winning a "
    "league) and `fallback` is the residual 'none of the named outcomes' price. "
    "The mapping used to join Hyperliquid's outcomeMeta (market metadata) to "
    "its allMids (live prices) is not documented by Hyperliquid - it was "
    "reverse-engineered from live data on 2026-09-28 and could silently change "
    "upstream. Thinly-traded outcomes can show stale or non-consensus prices "
    "(e.g. a lone policy-rate market showing an implausibly high probability) - "
    "treat any single price as a signal to cross-check, not a certainty."
)


def _parse_hip4_description(description: str | None) -> dict:
    """
    HIP-4 outcome/question의 description은 'key:value|key2:value2' 형태의
    파이프 구분 key-value 문자열이다(값이 없는 'other', 완전히 빈 문자열도
    있음). 하드코딩된 마켓 타입 파서 없이 그대로 파싱해서, 새 템플릿이
    추가돼도 이 함수는 손댈 필요가 없게 한다.
    """
    if not description:
        return {}
    fields: dict[str, str] = {}
    for token in description.split("|"):
        if ":" not in token:
            continue
        key, _, value = token.partition(":")
        key = key.strip()
        if key:
            fields[key] = value.strip()
    return fields


def _hip4_side_name(raw_name: str, fields: dict) -> str:
    """
    sideSpecs의 name은 'template:Yes' 같은 리터럴이거나, 'template:{shortNameA}'
    처럼 description 필드값을 그대로 꽂아 넣으라는 플레이스홀더다(예: NFL 경기의
    두 팀 이름). 후자는 fields에서 실제 값을 찾아 치환한다.
    """
    name = (raw_name or "").removeprefix("template:")
    if name.startswith("{") and name.endswith("}"):
        return fields.get(name[1:-1], name)
    return name or "unknown"


def _hip4_outcome_label(outcome: dict, fields: dict) -> str:
    """
    그룹 질문(questions[]) 안의 named outcome 하나를 사람이 읽을 라벨로.
    participant 필드(예: 'Arsenal')가 있으면 그걸 쓰고, 없으면(예: FOMC의
    NoChange/Decrease/Increase처럼 값이 이름 자체에 있는 경우) 그 outcome
    자신의 template 이름에서 'template:' 접두어만 벗겨서 쓴다.
    """
    if fields.get("participant"):
        return fields["participant"]
    name = (outcome.get("name") or "").removeprefix("template:")
    return name or f"outcome-{outcome.get('outcome')}"


def _hip4_price(all_mids: dict, outcome_id: int, side_index: int) -> float | None:
    raw = all_mids.get(f"#{outcome_id * 10 + side_index}")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


async def get_hip4_snapshot(
    template: str | None = None,
    underlying: str | None = None,
    limit: int = 100,
) -> dict:
    """
    Hyperliquid HIP-4 예측시장(outcome market) 전체의 실시간 확률 스냅샷.
    GET /v1/prediction/hip4-snapshot이 사용한다 (main.py 참고).

    outcomeMeta(정적 메타데이터)와 allMids(실시간 중간가) 두 무료 API를
    조합한다 - 인증/지갑 불필요. 하드코딩된 마켓 목록이 없는 범용 어댑터라서
    Hyperliquid가 새 마켓 타입을 추가해도 코드 수정이 필요 없다 (위 모듈
    docstring 참고).

    questions[]에 속한(namedOutcomes/fallbackOutcome로 묶인) outcome들은
    standalone_markets에서 빠지고 grouped_questions에서만 나온다 - 같은
    outcome이 두 군데 중복 노출되지 않도록.
    """
    meta, all_mids = await asyncio.gather(
        ds.get_hyperliquid_outcome_meta(),
        ds.get_hyperliquid_all_mids(),
    )
    outcomes_by_id = {o["outcome"]: o for o in meta.get("outcomes", [])}
    questions = meta.get("questions", [])

    grouped_outcome_ids: set[int] = set()
    for q in questions:
        if q.get("fallbackOutcome") is not None:
            grouped_outcome_ids.add(q["fallbackOutcome"])
        grouped_outcome_ids.update(q.get("namedOutcomes") or [])

    template_filter = template.strip().lower() if template else None
    underlying_filter = underlying.strip().upper() if underlying else None

    def _passes_filters(name: str, fields: dict) -> bool:
        if template_filter and template_filter not in (name or "").lower():
            return False
        if underlying_filter:
            asset = (fields.get("underlying") or fields.get("perp") or "").upper()
            if asset != underlying_filter:
                return False
        return True

    limit = max(1, min(limit or 100, 500))

    standalone_markets = []
    for outcome_id in sorted(outcomes_by_id):
        if outcome_id in grouped_outcome_ids:
            continue
        o = outcomes_by_id[outcome_id]
        name = o.get("name", "")
        fields = _parse_hip4_description(o.get("description"))
        if not _passes_filters(name, fields):
            continue
        sides = [
            {
                "name": _hip4_side_name(spec.get("name", ""), fields),
                "price": _hip4_price(all_mids, outcome_id, idx),
            }
            for idx, spec in enumerate(o.get("sideSpecs") or [])
        ]
        standalone_markets.append(
            {
                "outcome_id": outcome_id,
                "template": name,
                "fields": fields,
                "sides": sides,
            }
        )
        if len(standalone_markets) >= limit:
            break

    grouped_questions = []
    for q in questions:
        name = q.get("name", "")
        fields = _parse_hip4_description(q.get("description"))
        if not _passes_filters(name, fields):
            continue

        fallback_id = q.get("fallbackOutcome")
        fallback = None
        if fallback_id is not None and fallback_id in outcomes_by_id:
            fallback = {
                "outcome_id": fallback_id,
                "label": "none_of_the_above",
                "price": _hip4_price(all_mids, fallback_id, 0),
            }

        named_outcomes = []
        for oid in q.get("namedOutcomes") or []:
            o = outcomes_by_id.get(oid)
            if o is None:
                continue
            o_fields = _parse_hip4_description(o.get("description"))
            named_outcomes.append(
                {
                    "outcome_id": oid,
                    "label": _hip4_outcome_label(o, o_fields),
                    "price": _hip4_price(all_mids, oid, 0),
                }
            )

        grouped_questions.append(
            {
                "question_id": q.get("question"),
                "template": name,
                "fields": fields,
                "fallback": fallback,
                "outcomes": named_outcomes,
            }
        )
        if len(grouped_questions) >= limit:
            break

    return {
        "generated_at": _timestamp_now(),
        "template_filter": template,
        "underlying_filter": underlying,
        "standalone_count": len(standalone_markets),
        "grouped_question_count": len(grouped_questions),
        "standalone_markets": standalone_markets,
        "grouped_questions": grouped_questions,
        "data_source": "hyperliquid_info_api",
        "notice": _HIP4_SNAPSHOT_NOTICE,
    }


# ============================================================================
# prediction.hip4_price_ladder (2026-10-01) - Daily Alpha 아티팩트 2026-09-29
# 브리핑("HIP-4 확률 데이터, 이렇게 쓴다") 활용법 1 구현. hip4_snapshot이 이미
# 가져오는 두 무료 API(outcomeMeta/allMids, 둘 다 hip4_cache로 캐시됨)를
# 그대로 재사용해서 재구조화만 한다 - 신규 업스트림 호출이 없다.
#
# 같은 브리핑의 활용법 2("매크로 리스크 점수")는 의도적으로 구현하지 않았다:
# 연준/CPI 확률을 하나의 점수로 합치려면 임의의 가중치/정성적 판단이
# 들어가는데, 이 프로젝트는 "safe_to_execute"/"confidence": "medium" 같은
# 합성 정성 필드를 이미 두 번 반려한 전례가 있다(claude/pending-backlog-
# 2026-09-10.md 참고) - 원시 확률 숫자만 제공하고 해석은 호출자에게 맡긴다.
# ============================================================================

_HIP4_PRICE_LADDER_NOTICE = (
    "Derived from the same hip4_snapshot data (outcomeMeta + allMids, both "
    "cached) - no separate upstream call. Only standalone 'priceBinary' "
    "outcomes for the given underlying are included; grouped/mutually-"
    "exclusive questions are not a price ladder and are excluded. strike is "
    "the outcome's own targetPrice field, parsed as a number - rungs whose "
    "targetPrice wasn't a parseable number are skipped (see "
    "skipped_unparsable_count). Hyperliquid's public API does not expose "
    "per-outcome trading volume for HIP-4 markets, so this ladder has no "
    "volume field - never assume liquidity from a rung's presence here. The "
    "outcome_id -> allMids price mapping is reverse-engineered, not "
    "documented by Hyperliquid (see hip4_snapshot's notice) - treat any "
    "single rung as a signal to cross-check, not a certainty."
)


def _hip4_target_price(fields: dict) -> float | None:
    raw = fields.get("targetPrice")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


async def get_hip4_price_ladder(underlying: str, limit: int = 100) -> dict:
    """
    Hyperliquid HIP-4의 'X가 특정 가격 이상/구간'형 priceBinary 마켓들을 같은
    underlying(BTC/ETH/SOL/HYPE 등) 기준으로 모아, strike(targetPrice) 오름차순
    사다리로 정렬해 돌려준다. GET /v1/prediction/hip4-price-ladder가 사용한다.

    get_hip4_snapshot()과 같은 두 캐시된 무료 API(outcomeMeta/allMids)를
    재사용하는 순수 재구조화 엔드포인트라 신규 의존성이 없다 - 모듈 docstring
    참고(왜 "매크로 리스크 점수"는 의도적으로 안 만들었는지 포함).
    """
    meta, all_mids = await asyncio.gather(
        ds.get_hyperliquid_outcome_meta(),
        ds.get_hyperliquid_all_mids(),
    )
    outcomes_by_id = {o["outcome"]: o for o in meta.get("outcomes", [])}
    questions = meta.get("questions", [])

    grouped_outcome_ids: set[int] = set()
    for q in questions:
        if q.get("fallbackOutcome") is not None:
            grouped_outcome_ids.add(q["fallbackOutcome"])
        grouped_outcome_ids.update(q.get("namedOutcomes") or [])

    underlying_filter = (underlying or "").strip().upper()
    limit = max(1, min(limit or 100, 500))

    rungs = []
    skipped_unparsable = 0
    for outcome_id in sorted(outcomes_by_id):
        if outcome_id in grouped_outcome_ids:
            continue
        o = outcomes_by_id[outcome_id]
        fields = _parse_hip4_description(o.get("description"))
        if fields.get("class") != "priceBinary":
            continue
        asset = (fields.get("underlying") or fields.get("perp") or "").upper()
        if asset != underlying_filter:
            continue
        strike = _hip4_target_price(fields)
        if strike is None:
            skipped_unparsable += 1
            continue
        sides = {
            _hip4_side_name(spec.get("name", ""), fields): _hip4_price(all_mids, outcome_id, idx)
            for idx, spec in enumerate(o.get("sideSpecs") or [])
        }
        rungs.append(
            {
                "outcome_id": outcome_id,
                "strike": strike,
                "expiry": fields.get("expiry"),
                "period": fields.get("period"),
                "yes_price": sides.get("Yes"),
            }
        )

    rungs.sort(key=lambda r: r["strike"])
    rungs = rungs[:limit]

    return {
        "generated_at": _timestamp_now(),
        "underlying": underlying_filter,
        "rung_count": len(rungs),
        "skipped_unparsable_count": skipped_unparsable,
        "rungs": rungs,
        "data_source": "hyperliquid_info_api",
        "notice": _HIP4_PRICE_LADDER_NOTICE,
    }


# ============================================================================
# 2026-10-18 저가 티어 실험 (cheap single-number endpoints) - 데일리 알파
# 10/15-10/16 카드 근거(Bazaar 30일 데이터: 지불자 10명+ 엔드포인트 420개가
# 거의 전부 $0.001~0.005짜리 "숫자 하나" 조회형)로 추가. app/config.py의
# 2026-10-18 섹션 주석에 전체 배경이 있다. 아래 3개는 전부 기존 함수가 이미
# 캐시해둔 데이터를 그대로 재사용하는 얇은 wrapper - 신규 업스트림 호출이
# 없다. 기존 리치 엔드포인트(funding_rate/oracle_gap/hip4_price_ladder)는
# 그대로 둔다.
# ============================================================================

_FUNDING_RATE_VALUE_NOTICE = (
    "Thin wrapper around derivatives.funding_rate - same underlying call, just "
    "the rate number without mark/index price or open interest. See "
    "funding-rate for the fuller response and the predicted_rate caveat "
    "(neither Bybit nor Binance exposes a separate forecast field)."
)


async def get_funding_rate_value(symbol: str) -> dict:
    """
    GET /v1/derivatives/funding-rate-value가 사용하는 얇은 단일 숫자
    엔드포인트. get_funding_rate()를 그대로 호출해서 funding_rate/
    funding_rate_percentage만 남기고 mark/index price, open_interest_usd는
    뺀다 - 신규 업스트림 호출 없음.
    """
    full = await get_funding_rate(symbol)
    if full.get("data_source") == "none":
        # 둘 다 실패한 경우 - get_funding_rate()가 이미 최소 필드(generated_at/
        # symbol/data_source/notice=에러메시지)만 돌려주므로 그대로 반환한다.
        return full
    return {
        "generated_at": full.get("generated_at"),
        "symbol": full.get("symbol"),
        "funding_rate": full.get("funding_rate"),
        "funding_rate_percentage": full.get("funding_rate_percentage"),
        "data_source": full.get("data_source"),
        "notice": _FUNDING_RATE_VALUE_NOTICE,
    }


_ORACLE_GAP_BP_NOTICE = (
    "Thin wrapper around market.oracle_gap - same underlying call, just the "
    "two bp gap numbers and the elevated flag, without the absolute mid/mark/"
    "oracle prices. See oracle-gap for the fuller response and why elevated "
    "is a fixed-threshold flag, not a manipulation determination."
)


async def get_oracle_gap_bp(coin: str) -> dict:
    """
    GET /v1/market/oracle-gap-bp가 사용하는 얇은 단일 숫자 엔드포인트.
    get_oracle_gap()을 그대로 호출해서 bp 괴리값/elevated만 남기고 절대가
    (mid/mark/oracle_price)는 뺀다 - 신규 업스트림 호출 없음. 존재하지 않는
    coin이면 get_oracle_gap()과 동일하게 ValueError를 낸다.
    """
    full = await get_oracle_gap(coin)
    return {
        "generated_at": full.get("generated_at"),
        "coin": full.get("coin"),
        "mid_oracle_gap_bp": full.get("mid_oracle_gap_bp"),
        "mark_oracle_gap_bp": full.get("mark_oracle_gap_bp"),
        "elevated": full.get("elevated"),
        "alert_threshold_bp": full.get("alert_threshold_bp"),
        "data_source": full.get("data_source"),
        "notice": _ORACLE_GAP_BP_NOTICE,
    }


_HIP4_PRICE_NOTICE = (
    "Thin wrapper around prediction.hip4_price_ladder - same cached data "
    "(outcomeMeta + allMids), no separate upstream call. Returns the single "
    "rung whose strike is closest to the requested strike, NOT an exact "
    "match - compare matched_strike against your requested strike before "
    "relying on yes_price; a large gap between the two means no rung exists "
    "near your target. If you need the full ladder (all rungs for an "
    "underlying), use hip4_price_ladder instead."
)


async def get_hip4_price(underlying: str, strike: float) -> dict:
    """
    GET /v1/prediction/hip4-price가 사용하는 얇은 단일 숫자 엔드포인트.
    get_hip4_price_ladder()와 완전히 같은 캐시 데이터를 재사용해서, 요청한
    strike에 가장 가까운 rung 하나만 골라 Yes 확률만 돌려준다 - 전체 사다리가
    필요 없는 호출자를 위한 저가 실험.
    """
    ladder = await get_hip4_price_ladder(underlying)
    rungs = ladder.get("rungs") or []
    underlying_norm = ladder.get("underlying")

    if not rungs:
        return {
            "generated_at": _timestamp_now(),
            "underlying": underlying_norm,
            "requested_strike": strike,
            "matched_strike": None,
            "yes_price": None,
            "expiry": None,
            "data_source": "hyperliquid_info_api",
            "notice": f"No priceBinary rungs found for underlying={underlying_norm}.",
        }

    closest = min(rungs, key=lambda r: abs(r["strike"] - strike))
    return {
        "generated_at": _timestamp_now(),
        "underlying": underlying_norm,
        "requested_strike": strike,
        "matched_strike": closest["strike"],
        "yes_price": closest.get("yes_price"),
        "expiry": closest.get("expiry"),
        "data_source": "hyperliquid_info_api",
        "notice": _HIP4_PRICE_NOTICE,
    }


_HIP4_MISPRICING_NOTICE = (
    "Pure monotonicity check within get_hip4_price_ladder's cache - no new "
    "upstream call. 'above $X' priceBinary markets must have yes_price "
    "non-increasing as strike rises (a higher bar can never be more likely "
    "than a lower one); any rung pair with a higher strike priced higher "
    "is a logical inconsistency, not just noise. Only rungs sharing the "
    "exact same (expiry, period) are compared - see settlement_condition_note. "
    "max_riskless_profit_per_usd is a textbook upper bound (violation size "
    "itself): it ignores trading fees, slippage, position limits, and the "
    "risk that one leg fails to fill. This is not investment advice."
)

_HIP4_MISPRICING_SETTLEMENT_NOTE = (
    "Rungs are grouped by (expiry, period) before comparing, so a violation "
    "only fires between markets that settle on the same date under the same "
    "period framing - never across markets with different settlement terms."
)


async def get_hip4_mispricing(underlying: str) -> dict:
    """
    GET /v1/prediction/hip4-mispricing가 사용. get_hip4_price_ladder()와 완전히
    같은 캐시 데이터를 재사용해서(신규 업스트림 호출 없음), 같은 만기/기간을
    공유하는 rung들 사이에서 strike-yes_price 단조성 역전을 찾는다.
    architecture-roadmap.md Phase 2 "internal_mispricing" 구현체.
    """
    ladder = await get_hip4_price_ladder(underlying)
    rungs = ladder.get("rungs") or []
    underlying_norm = ladder.get("underlying")

    groups: dict[tuple, list[dict]] = {}
    for r in rungs:
        if r.get("yes_price") is None:
            continue
        key = (r.get("expiry"), r.get("period"))
        groups.setdefault(key, []).append(r)

    violations = []
    for (expiry, period), group_rungs in groups.items():
        group_rungs = sorted(group_rungs, key=lambda r: r["strike"])
        for lower, higher in zip(group_rungs, group_rungs[1:]):
            if lower["strike"] == higher["strike"]:
                continue
            lower_yes = lower["yes_price"]
            higher_yes = higher["yes_price"]
            if higher_yes > lower_yes:
                violations.append(
                    {
                        "expiry": expiry,
                        "period": period,
                        "lower_strike": lower["strike"],
                        "lower_strike_yes_price": lower_yes,
                        "higher_strike": higher["strike"],
                        "higher_strike_yes_price": higher_yes,
                        "violation_bp": round((higher_yes - lower_yes) * 10000, 2),
                        "max_riskless_profit_per_usd": round(higher_yes - lower_yes, 6),
                    }
                )

    return {
        "generated_at": _timestamp_now(),
        "underlying": underlying_norm,
        "expiry_groups_checked": len(groups),
        "total_rungs_checked": len(rungs),
        "violation_count": len(violations),
        "violations": violations,
        "settlement_condition_note": _HIP4_MISPRICING_SETTLEMENT_NOTE,
        "data_source": "hyperliquid_info_api",
        "notice": _HIP4_MISPRICING_NOTICE,
    }


# ============================================================================
# market.cycle_compare (2026-10-10) - scoped-down version of a pitched "BTC
# halving-cycle dominance comparison" idea. True historical dominance needs
# paid data everywhere checked (see PRICE_CYCLE_COMPARE_USDC's comment in
# app/config.py and scripts/collect_btc_cycle_metrics.py's module docstring
# for the full trail: CoinGecko's historical global market-cap chart is
# Analyst-plan ($103/mo) and up, CoinMetrics Community 401s even on its
# catalog endpoint, CoinGecko's free Demo plan caps ALL historical data at
# 365 days, Kraken's free public OHLC caps at ~2 years with no way to page
# further back). So this compares BTC/ETH's own USD PRICE against the same
# day-offset in the 2016 and 2020 halving cycles instead, plus today's real
# (non-historical) BTC dominance.
#
# Pure re-serve of a daily-refreshed cache file - no upstream call at
# request time, same "derived view, no new dependency" shape as
# get_hip4_price_ladder() above. scripts/collect_btc_cycle_metrics.py (run
# daily via .github/workflows/btc-cycle-metrics-collect.yml) does the
# actual fetching/computing from Yahoo Finance (BTC-USD/ETH-USD, range=max)
# + CoinGecko (/global, today's dominance only) and writes
# data-public/btc_cycle_metrics_cache.json; this function just reads that
# back and recomputes days_since_halving live (pure calendar math, correct
# even if the cache itself is up to a day stale).
# ============================================================================

_CYCLE_COMPARE_CACHE_PATH = Path(__file__).resolve().parent.parent / "data-public" / "btc_cycle_metrics_cache.json"

_CYCLE_HALVING_DATES = {
    "2016_cycle": date(2016, 7, 9),
    "2020_cycle": date(2020, 5, 11),
    "current_cycle": date(2024, 4, 20),
}

_CYCLE_COMPARE_NOTICE = (
    "Price fields compare BTC/ETH's own USD price (Yahoo Finance) today vs the "
    "same day-offset from each cycle's halving date - NOT total-market dominance "
    "compared across cycles (that needs paid data everywhere checked: CoinGecko's "
    "historical global market-cap chart is Analyst-plan and up, CoinMetrics "
    "Community 401s, CoinGecko's free Demo plan caps history at 365 days, Kraken's "
    "free OHLC caps at ~2 years). btc_dominance_pct_today is real but is TODAY's "
    "value only, with no historical comparison. A null return_since_halving_pct_"
    "2016_cycle_same_day for eth means Yahoo's ETH-USD history doesn't reach back "
    "that far - btc and the 2020-cycle fields are unaffected. Pure re-serve of a "
    "cache file refreshed once daily - prices can be up to ~24h stale."
)


async def get_btc_cycle_compare() -> dict:
    """
    반감기 이후 경과일수 기준 BTC/ETH 가격이 2016/2020 사이클의 같은 시점 대비
    몇 % 위/아래인지, 오늘자 실제 BTC 도미넌스, DXY/US10Y를 묶어서 돌려준다.
    GET /v1/market/cycle-compare가 사용한다.

    신규 업스트림 호출 없음 - scripts/collect_btc_cycle_metrics.py가 매일 1회
    채워두는 data-public/btc_cycle_metrics_cache.json을 그대로 읽기만 한다
    (hip4_price_ladder와 같은 "파생 재사용, 신규 의존성 없음" 패턴). 모듈 위
    주석 참고 - 원래 의도였던 "과거 도미넌스 비교"가 왜 가격 비교로 축소됐는지.
    """
    if not _CYCLE_COMPARE_CACHE_PATH.exists():
        raise ValueError(
            "btc_cycle_metrics 캐시 파일이 없습니다 - "
            "scripts/collect_btc_cycle_metrics.py가 아직 한 번도 안 돌았거나 "
            "GitHub Actions 크론(btc-cycle-metrics-collect.yml)이 실패했습니다"
        )

    try:
        cached = json.loads(_CYCLE_COMPARE_CACHE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"btc_cycle_metrics 캐시 파일을 읽지 못했습니다: {exc}") from exc

    today = date.today()
    days_since_halving = (today - _CYCLE_HALVING_DATES["current_cycle"]).days

    return {
        "generated_at": _timestamp_now(),
        "cache_generated_at_utc": cached.get("generated_at_utc"),
        "current_cycle_halving_date": str(_CYCLE_HALVING_DATES["current_cycle"]),
        "days_since_halving": days_since_halving,
        "btc": cached.get("btc"),
        "eth": cached.get("eth"),
        "btc_dominance_pct_today": cached.get("btc_dominance_pct_today"),
        "dxy_level": cached.get("dxy_level"),
        "us10y_yield_pct": cached.get("us10y_yield_pct"),
        "data_source": "yahoo_finance+coingecko_global",
        "notice": _CYCLE_COMPARE_NOTICE,
    }


# ============================================================================
# risk.btc_range (2026-12-20, revised same day) - BTC 30d/90d 가격 범위
# (변동성 기반). 다른 프로젝트("크립토 일일 분석" 대시보드)의
# collect.py/analyze.py/backtest.py를 포팅 - 2014년 이후 주간 워크포워드
# 백테스트(no look-ahead)로 실제 커버리지를 검증한 뒤 180일은 제외했다(커버리지
# 69.3% < 목표 80% - claude/design-spec-2026-12-15-risk-btc-range-endpoint.md,
# claude/session-log-2026-12-17-risk-btc-range-pipeline-ported-and-validated.md
# 참고).
#
# REVISION (같은 날): 원래 상태벡터(drawdown, log(mvrv), 30일 수익률, RSI14,
# 30일 변동성)와 MVRV 버킷 조건부 90일 하방 리스크는 CoinMetrics Community
# API의 CapMVRVCur를 썼는데, 그 API 자체 문서가 무료 데이터를 CC BY-NC
# 4.0(비상업적 전용) 라이선스라고 명시하고 있어 유료 API에 쓰기 부적절하다고
# 판단 - MVRV 의존 필드를 전부 제거하고 Yahoo Finance 가격만으로 재검증했다
# (claude/compliance-2026-12-20-coinmetrics-commercial-use.md 참고). 상태벡터는
# 이제 4차원(drawdown, 30일 수익률, RSI14, 30일 변동성). MVRV 없이는 같은 폭
# 공식(mu +/- 1.2816*sigma, 이론상 80% 정규구간)의 실측 커버리지가 76.8%/70.1%로
# 떨어져서, 폭 배수를 1.6으로 보정(85.3%/80.8%로 양쪽 다 80% 이상) -
# scripts/collect_risk_btc_range.py의 Z_MULT 주석 참고.
#
# cycle_compare와 같은 "파생 캐시 재서빙" 패턴: 신규 업스트림 호출 없음, 매일
# 1회 GitHub Actions 크론(risk-btc-range-collect.yml)이 채워두는
# data-public/risk_btc_range_cache.json을 그대로 읽기만 한다. pandas/numpy는
# 그 수집 스크립트에서만 쓰고(워크포워드 분석 매칭에 필요) 배포되는 FastAPI
# 앱 자체(requirements.txt)에는 추가하지 않았다.
# ============================================================================

_BTC_RANGE_CACHE_PATH = Path(__file__).resolve().parent.parent / "data-public" / "risk_btc_range_cache.json"

_BTC_RANGE_NOTICE = (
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
)


async def get_btc_risk_range() -> dict:
    """
    BTC 30일/90일 변동성 기반 가격 범위(각 수평선 실제 백테스트 적중률 포함)를
    돌려준다. GET /v1/risk/btc-range가 사용한다.

    신규 업스트림 호출 없음 - scripts/collect_risk_btc_range.py가 매일 1회
    채워두는 data-public/risk_btc_range_cache.json을 그대로 읽기만 한다
    (cycle_compare와 같은 "파생 재사용, 신규 의존성 없음" 패턴).
    """
    if not _BTC_RANGE_CACHE_PATH.exists():
        raise ValueError(
            "risk_btc_range 캐시 파일이 없습니다 - "
            "scripts/collect_risk_btc_range.py가 아직 한 번도 안 돌았거나 "
            "GitHub Actions 크론(risk-btc-range-collect.yml)이 실패했습니다"
        )

    try:
        cached = json.loads(_BTC_RANGE_CACHE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"risk_btc_range 캐시 파일을 읽지 못했습니다: {exc}") from exc

    spot = cached.get("spot_price_usd")

    def _price(pct):
        if spot is None or pct is None:
            return None
        return round(spot * (1 + pct), 2)

    horizons = []
    for h_str, h in sorted(cached.get("horizons", {}).items(), key=lambda kv: int(kv[0])):
        horizons.append({
            "horizon_days": int(h_str),
            "range_low_price": _price(h.get("range_low_pct")),
            "range_high_price": _price(h.get("range_high_pct")),
            "range_low_pct": h.get("range_low_pct"),
            "range_high_pct": h.get("range_high_pct"),
            "backtest_hit_rate_pct": h.get("hit_rate_pct"),
            "backtest_sample_count": h.get("sample_count"),
        })

    return {
        "generated_at": _timestamp_now(),
        "cache_generated_at_utc": cached.get("generated_at_utc"),
        "spot_price_usd": spot,
        "horizons": horizons,
        "backtest_asof": cached.get("asof_date"),
        "data_source": cached.get(
            "data_source", "Yahoo Finance (BTC-USD daily close, full history); weekly walk-forward backtest since 2014"
        ),
        "notice": _BTC_RANGE_NOTICE,
    }

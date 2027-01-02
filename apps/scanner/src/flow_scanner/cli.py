from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, timedelta

from flow_scanner.data.providers.factory import build_provider_chain
from flow_scanner.data.repository import SupabaseRepository
from flow_scanner.news import attach_headline_news, build_news_payload, fetch_fireant_news, fetch_market_news
from flow_scanner.persistence import build_scan_result_payload, build_stock_signal_payload, build_early_result_payload
from flow_scanner.foreign_flow import fetch_foreign_flow
from flow_scanner.pipeline import PipelineError, run_eod_pipeline
from flow_scanner.data.history_cache import CachedPriceProvider
from flow_scanner.flow.early_discovery import EFFECTIVE_DATE
from flow_scanner.market_calendar import VIETNAM, eligible_symbols, session_status

MIN_SYMBOLS_FOR_MARKET_SCAN = 0


def _env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def _load_symbols(repo: SupabaseRepository, allow_empty: bool = False, market_date: date | None = None) -> tuple[list[str], dict[str, int]]:
    active_symbols = repo.list_active_symbols()
    symbol_ids = {
        str(item["symbol"]).upper(): int(item["id"])
        for item in active_symbols
        if item.get("symbol") and item.get("id") is not None
    }
    if not symbol_ids and not allow_empty:
        raise SystemExit("No active stock symbols found in Supabase.")
    eligible, _ = eligible_symbols(active_symbols, market_date)
    return [s for s in eligible if s in symbol_ids], symbol_ids


def _refresh_symbol_universe(repo: SupabaseRepository, providers: list[object]) -> int:
    for provider in providers:
        list_symbols = getattr(provider, "list_symbols", None)
        if list_symbols is None:
            continue
        rows = list_symbols()
        if rows:
            repo.upsert_symbols(rows)
            return len(rows)
    return 0


def _run_with_fallback(
    requested_date: date,
    symbols: list[str],
    providers: list[object],
    max_lookback_days: int,
    retry_sleep_seconds: float,
    max_rate_limit_retries: int,
) -> dict:
    last_error: Exception | None = None
    for offset in range(max_lookback_days + 1):
        market_date = requested_date - timedelta(days=offset)
        try:
            result = run_eod_pipeline(
                market_date,
                symbols,
                providers,
                retry_sleep_seconds=retry_sleep_seconds,
                max_rate_limit_retries=max_rate_limit_retries,
                primary_only=True,
                required_source='fireant',
                min_coverage_ratio=0.9,
                history_workers=4 if isinstance(providers[0], CachedPriceProvider) else 1,
            )
        except PipelineError as exc:
            last_error = exc
            continue
        if result.get("status") == "OK" and result.get("rows"):
            return result
    if last_error:
        raise last_error
    raise PipelineError(f"No validated EOD rows found within {max_lookback_days} days of {requested_date.isoformat()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run FLOW EOD scanner and upsert Supabase results.")
    parser.add_argument("--date", default=datetime.now(VIETNAM).date().isoformat(), help="Requested market date in YYYY-MM-DD format.")
    parser.add_argument("--limit", type=int, default=10, help="Maximum ranked rows to publish.")
    parser.add_argument("--max-lookback-days", type=int, default=0, help="Exact date by default; legacy argument retained for compatibility.")
    parser.add_argument("--retry-sleep-seconds", type=float, default=65.0, help="Seconds to wait before retrying a provider rate limit.")
    parser.add_argument("--max-rate-limit-retries", type=int, default=2, help="Provider rate-limit retries per symbol/date.")
    parser.add_argument("--min-symbols", type=int, default=MIN_SYMBOLS_FOR_MARKET_SCAN, help="Refresh the market universe when Supabase has fewer active symbols. Default keeps the configured Supabase universe to avoid free-provider rate limits.")
    parser.add_argument("--experimental-history", action="store_true", help="Explicitly enable durable history and the current experimental screen for an authorized historical session.")
    args = parser.parse_args()
    requested_date = date.fromisoformat(args.date)
    readiness = session_status(requested_date)
    if readiness != "READY":
        print(json.dumps({"status": readiness, "requested_date": args.date}))
        if readiness == "NOT_READY":
            raise SystemExit(3)
        return

    repo = SupabaseRepository(_env("SUPABASE_URL"), _env("SUPABASE_SERVICE_ROLE_KEY"))
    providers = build_provider_chain()
    symbols, symbol_ids = _load_symbols(repo, allow_empty=True, market_date=requested_date)
    refreshed_symbols = 0
    if len(symbols) < args.min_symbols:
        refreshed_symbols = _refresh_symbol_universe(repo, providers)
        if refreshed_symbols:
            symbols, symbol_ids = _load_symbols(repo, market_date=requested_date)
    if not symbols:
        raise SystemExit("No active stock symbols found after attempting universe refresh.")
    cache = None
    feature_active = args.experimental_history or args.date >= EFFECTIVE_DATE
    if feature_active:
        if not repo.url.startswith("https://cyyffkziqiefrxmbdmyr.supabase.co"):
            raise SystemExit("Wrong Supabase project: this runtime belongs to VNSUPERSTOCK Vercel")
        # VNINDEX is normally already in symbols; ensure its cache has a stable FK.
        repo._upsert("symbols", [{"symbol": "VNINDEX", "exchange": "INDEX", "asset_type": "index", "is_active": True}], "symbol")
        cache_ids = {**symbol_ids, **repo.history_symbol_ids()}
        cache = CachedPriceProvider(providers[0], repo, cache_ids)
        providers = [cache, *providers[1:]]
    result = _run_with_fallback(
        date.fromisoformat(args.date),
        symbols,
        providers,
        0,  # never publish another date as the requested EOD session
        args.retry_sleep_seconds,
        args.max_rate_limit_retries,
    )
    if cache and cache.errors:
        raise SystemExit("History cache did not complete; refusing publication")
    market_date = str(result["market_date"])
    rows = list(result["rows"])
    if market_date != args.date:
        raise SystemExit("Refusing to publish a different market date")
    if feature_active:
        repo.start_early_run(market_date)
    if result.get("market_regime"):
        note = f" FireAnt: {result['scanned']}/{len(symbols)} mã đủ lịch sử (>=90% kiểm tra độ phủ)."
        suspended_count = len(symbol_ids) - len(symbols)
        if suspended_count:
            note += f" Tạm ngừng chuyển sàn HNX: {suspended_count} mã theo VNX."
        if result.get("conflicts"):
            note += " Cách ly dữ liệu: " + ", ".join(x['symbol'] for x in result['conflicts']) + "."
        result["market_regime"]["exclusion_notes"] += note

    news_items: list[dict] = []
    news_status = "NO_NEWS"
    news_error = None
    news_source = "NONE"
    try:
        try:
            articles = fetch_market_news(market_date)
            news_source = "Vietstock"
        except Exception as primary_error:
            # v1.2 permits documented provider fallback, but prohibits proxy
            # transport workarounds. FireAnt posts are the bounded fallback.
            candidate_symbols = [
                str(row.get("symbol") or "").upper()
                for row in rows
                if row.get("symbol")
            ]
            articles = fetch_fireant_news(market_date, candidate_symbols)
            news_source = "FireAnt posts"
            news_error = f"Primary news source unavailable; used FireAnt fallback: {primary_error}"
        news_items = build_news_payload(articles, symbol_ids, market_date)
        rows = attach_headline_news(rows, news_items, symbol_ids)
        news_status = "PUBLISHED" if news_items else "NO_NEWS"
    except Exception as exc:
        news_status = "ERROR"
        news_error = str(exc)

    foreign_flow_status = "ERROR"
    foreign_flow_error = None
    try:
        foreign_flow = fetch_foreign_flow(date.fromisoformat(market_date), providers[0])
        repo.upsert_foreign_flow(foreign_flow)
        foreign_flow_status = "PUBLISHED"
    except Exception as exc:
        foreign_flow_error = str(exc)

    scan_rows = build_scan_result_payload(rows, symbol_ids, market_date, limit=args.limit)
    signal_rows = build_stock_signal_payload(rows, symbol_ids, market_date)
    repo.upsert_stock_signal_rows(signal_rows)
    if result.get("market_regime"):
        repo.upsert_market_regime(dict(result["market_regime"]))
    repo.delete_scan_rows_for_date(market_date)
    repo.upsert_scan_rows(scan_rows)
    if news_items:
        repo.replace_news_items_for_date(market_date, news_items)
    early_rows = []
    if feature_active and market_date == args.date:
        early_rows = build_early_result_payload(result.get("early_rows", []), rows, symbol_ids, market_date)
        repo.publish_early_rows(market_date, early_rows, {**cache.stats, "valid_histories": result["scanned"], "eligible_symbols": len(symbols), "quarantined": cache.quarantined, "source": "FireAnt"})

    print(json.dumps({
        "status": "OK",
        "requested_date": args.date,
        "market_date": market_date,
        "scanned": result.get("scanned", 0),
        "active_symbols": len(symbols),
        "configured_active_symbols": len(symbol_ids),
        "temporarily_suspended_symbols": len(symbol_ids)-len(symbols),
        "refreshed_symbols": refreshed_symbols,
        "published": len(scan_rows),
        "early_published": len(early_rows),
        "history_cache": cache.stats if cache else None,
        "conflicts": result.get("conflicts", []),
        "primary_source": result.get("primary_source"),
        "fallback_sources_actually_used": result.get("fallback_sources_actually_used", []),
        "pipeline_status": "VERIFIED" if not result.get("fallback_sources_actually_used") else "VERIFIED_FALLBACK",
        "publish_status": "PUBLISHED",
        "foreign_flow_status": foreign_flow_status,
        "foreign_flow_error": foreign_flow_error,
        "news_status": news_status,
        "news_published": len(news_items),
        "news_source": news_source,
        "news_error": news_error,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()

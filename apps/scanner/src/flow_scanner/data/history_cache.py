"""Durable raw history with a small correction overlap and explicit provenance."""
from datetime import date, timedelta
from math import isfinite
from copy import copy
from threading import local, Lock
import requests
from flow_scanner.data.validator import validate_price_record
from flow_scanner.market_calendar import HNX_TRANSFER_COHORT, HNX_TRANSFER_SUSPENSION


class HistoryCacheError(RuntimeError):
    pass


class InvalidHistoryError(HistoryCacheError):
    """Source row failed validation; quarantine this entire stock, never repair by guessing."""
    pass


def fingerprint(row):
    return (row.open, row.high, row.low, row.close, row.reference, row.volume, row.adj_ratio)


class CachedPriceProvider:
    def __init__(self, provider, repo, symbol_ids):
        self.provider = provider
        self.repo = repo
        self.symbol_ids = symbol_ids
        self.states = repo.list_history_states()
        self.stats = {'bootstrap_symbols': 0, 'incremental_symbols': 0, 'saved_bars': 0, 'revised_bars': 0}
        self.errors = []
        self.quarantined = []
        self._local = local()
        self._lock = Lock()

    def __getattr__(self, key):
        return getattr(self.provider, key)

    def _resources(self):
        if not hasattr(self._local, "resources"):
            resources = []
            for original in (self.provider, self.repo):
                if hasattr(original, "session"):
                    clone = copy(original)
                    clone.session = requests.Session()
                    clone.session.headers.update(original.session.headers)
                    resources.append(clone)
                else:
                    resources.append(original)
            self._local.resources = tuple(resources)
        return self._local.resources

    def fetch_daily_prices(self, symbol, start_date, end_date):
        symbol_id = self.symbol_ids.get(symbol)
        if symbol_id is None:
            raise HistoryCacheError(f'No symbol id for history cache: {symbol}')
        try:
            provider, repo = self._resources()
            state = self.states.get(symbol_id)
            cache_start = min(start_date, date.fromisoformat(state["range_start"])) if state else start_date
            cached = repo.read_price_history(symbol_id, cache_start, end_date) if state else []
            # Historic non-trading placeholders could already have been cached.
            # The official suspension cohort is stable even after exchange mapping changes.
            if symbol in HNX_TRANSFER_COHORT:
                cached = [r for r in cached if r.market_date not in HNX_TRANSFER_SUSPENSION]
            reusable = (
                state is not None and state['range_start'] <= start_date.isoformat()
                and state['checked_through'] <= end_date.isoformat()
                and bool(cached) and len(cached) == int(state['bar_count'])
            )
            fetch_start = max(start_date, date.fromisoformat(state['checked_through']) - timedelta(days=7)) if reusable else start_date
            fresh = self._fetch(provider, symbol, fetch_start, end_date)
            old_by_date = {r.market_date: r for r in cached}
            # Corrections, rights and adjustments can change older data too.
            corrected = any(r.market_date in old_by_date and fingerprint(r) != fingerprint(old_by_date[r.market_date]) for r in fresh)
            periodic = reusable and (end_date - date.fromisoformat(state['full_refresh_date'])).days >= 30
            if reusable and (corrected or periodic):
                fresh = self._fetch(provider, symbol, start_date, end_date)
                fetch_start = start_date
            revisions = [old_by_date[r.market_date] for r in fresh
                         if r.market_date in old_by_date and fingerprint(r) != fingerprint(old_by_date[r.market_date])]
            merged = dict(old_by_date)
            merged.update({r.market_date: r for r in fresh})
            combined = sorted((r for r in merged.values() if start_date <= r.market_date <= end_date), key=lambda r: r.market_date)
            if not combined:
                return []
            # Only changed or newly fetched bars need a write, not the entire history.
            changed = [r for r in fresh if r.market_date not in old_by_date or fingerprint(r) != fingerprint(old_by_date[r.market_date])]
            next_state = {
                'symbol_id': symbol_id, 'range_start': start_date.isoformat(),
                'checked_through': end_date.isoformat(), 'bar_count': len(combined),
                'full_refresh_date': end_date.isoformat() if fetch_start == start_date else state['full_refresh_date'],
            }
            repo.save_price_history(symbol_id, changed, next_state, revisions)
            self.states[symbol_id] = next_state
            with self._lock:
                self.stats['incremental_symbols' if reusable else 'bootstrap_symbols'] += 1
                self.stats['saved_bars'] += len(changed)
                self.stats['revised_bars'] += len(revisions)
            # A previously cached intraday bar is not proof that the target date
            # was present in the current provider response. Retain raw history but
            # do not return the absent target bar to the scoring engine.
            if not any(r.market_date == end_date for r in fresh):
                return [r for r in combined if r.market_date != end_date]
            return combined
        except InvalidHistoryError as exc:
            with self._lock:
                self.quarantined.append({'symbol': symbol, 'reason': str(exc)})
            raise
        except Exception as exc:
            self.errors.append({'symbol': symbol, 'error': type(exc).__name__})
            raise HistoryCacheError(f'History cache failed for {symbol}: {type(exc).__name__}') from exc

    def _fetch(self, provider, symbol, start, end):
        rows = provider.fetch_daily_prices(symbol, start, end)
        return validate_fireant_history(symbol, start, end, rows)


def validate_fireant_history(symbol, start, end, rows):
    """No invalid bars are coerced, dropped silently, or written to the cache."""
    dates = set()
    validated = []
    for row in rows:
        numeric = (row.open, row.high, row.low, row.close, row.volume, row.adj_ratio)
        reason = None
        if row.symbol != symbol or row.source.lower() != 'fireant':
            reason = 'symbol/source mismatch'
        elif not start <= row.market_date <= end or row.market_date in dates:
            reason = 'out-of-range/duplicate date'
        elif symbol in HNX_TRANSFER_COHORT and row.market_date in HNX_TRANSFER_SUSPENSION:
            if row.volume == 0:
                dates.add(row.market_date)
                continue  # published zero-volume quote on an official non-trading day
            reason = 'unexpected nonzero volume on official HNX suspension date'
        elif not all(isfinite(v) for v in numeric) or row.adj_ratio <= 0:
            reason = 'nonfinite numeric value or invalid adjustment'
        else:
            valid, reason = validate_price_record(row)
            if valid:
                reason = None
        if reason:
            raise InvalidHistoryError(f'Invalid FireAnt history for {symbol}, {row.market_date}: {reason}')
        dates.add(row.market_date)
        validated.append(row)
    return validated

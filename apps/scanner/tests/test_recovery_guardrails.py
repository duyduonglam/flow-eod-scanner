from datetime import date, datetime, timedelta
from dataclasses import replace
from zoneinfo import ZoneInfo
import pytest, requests
from flow_scanner.domain.models import OHLCVRecord
from flow_scanner.data.history_cache import CachedPriceProvider, HistoryCacheError
from flow_scanner.pipeline import run_eod_pipeline, PipelineError
from test_history_cache import MemoryRepo

def stock_rows(symbol, end):
    return [OHLCVRecord(symbol,end-timedelta(days=299-i),10,11,9,10,10,1000000,'fireant') for i in range(300)]

class Provider:
    def __init__(self, invalid='VSG', index_invalid=False):
        self.invalid=invalid;self.index_invalid=index_invalid
    def fetch_daily_prices(self,symbol,start,end):
        rows=stock_rows(symbol,end)
        if symbol==self.invalid or (symbol=='VNINDEX' and self.index_invalid):
            rows[-2]=replace(rows[-2],open=1.5,high=1.5,low=1.5,close=1.3,volume=0)
        return [r for r in rows if start<=r.market_date<=end]

def test_quarantine_invalid_stock_without_weakening_coverage():
    end=date(2026,12,15);names=['VSG']+['S'+str(i) for i in range(10)]
    repo=MemoryRepo();p=CachedPriceProvider(Provider(),repo,{s:i for i,s in enumerate(['VNINDEX']+names)})
    got=run_eod_pipeline(end,names,[p],primary_only=True,required_source='fireant',min_coverage_ratio=.9)
    assert got['scanned']==10 and 'VSG' not in [r['symbol'] for r in got['rows']]
    assert p.errors==[]
    assert len(got['conflicts'])==1 and got['conflicts'][0]['symbol']=='VSG'
    assert 'close outside daily range' in got['conflicts'][0]['reason']
    assert 1 not in repo.rows

def test_quarantined_stock_still_counts_against_coverage_and_index_is_fatal():
    end=date(2026,12,15);repo=MemoryRepo()
    p=CachedPriceProvider(Provider(),repo,{'VNINDEX':0,'VSG':1,'AAA':2})
    with pytest.raises(PipelineError,match='coverage'):
        run_eod_pipeline(end,['VSG','AAA'],[p],primary_only=True,required_source='fireant',min_coverage_ratio=.9)
    p=CachedPriceProvider(Provider(index_invalid=True),MemoryRepo(),{'VNINDEX':0,'AAA':1})
    with pytest.raises(HistoryCacheError):
        run_eod_pipeline(end,['AAA'],[p],primary_only=True,required_source='fireant',min_coverage_ratio=.9)

def test_same_day_cache_cannot_substitute_for_missing_fresh_target():
    end=date(2026,12,11);start=end-timedelta(days=299)
    class Missing:
        stopped=False
        def fetch_daily_prices(self,symbol,start,end):
            return [r for r in stock_rows(symbol,end) if start<=r.market_date<=end and (not self.stopped or r.market_date!=end)]
    p=Missing();repo=MemoryRepo()
    CachedPriceProvider(p,repo,{'AAA':1}).fetch_daily_prices('AAA',start,end)
    p.stopped=True
    rows=CachedPriceProvider(p,repo,{'AAA':1}).fetch_daily_prices('AAA',start,end)
    assert rows[-1].market_date<end
    assert repo.rows[1][-1].market_date==end # preserve old evidence, never erase raw history

def test_eod_calendar_preclose_and_holiday_are_not_publishable():
    from flow_scanner.market_calendar import session_status
    tz=ZoneInfo('Asia/Ho_Chi_Minh');d=date(2026,12,31)
    assert session_status(d,datetime(2026,12,31,9,30,tzinfo=tz))=='NOT_READY'
    assert session_status(d,datetime(2026,12,31,16,0,tzinfo=tz))=='READY'
    assert session_status(date(2027,1,1),datetime(2027,1,2,17,0,tzinfo=tz))=='NO_NEW_TRADING_SESSION'
    assert session_status(date(2026,12,24),datetime(2027,1,2,17,0,tzinfo=tz))=='READY'

def test_exact_hnx_suspension_only_on_two_days():
    from flow_scanner.market_calendar import eligible_symbols
    rows=[{'symbol':'AAA','exchange':'HOSE'},{'symbol':'BBB','exchange':'HNX'},{'symbol':'CCC','exchange':'UPCOM'}]
    for d in [date(2026,12,24),date(2026,12,25)]:assert eligible_symbols(rows,d)==(['AAA','CCC'],['BBB'])
    for d in [date(2026,12,23),date(2026,12,28)]:assert eligible_symbols(rows,d)==(['AAA','BBB','CCC'],[])

def test_fireant_connection_reset_retries_same_vendor_endpoint(monkeypatch):
    from flow_scanner.data.providers.fireant import FireAntProvider
    class Resp:
        content=b'{}'
        def __init__(self,obj):self.obj=obj
        def json(self):return self.obj
        def raise_for_status(self):pass
    class Fake:
        headers={}
        calls=[]
        def post(self,url,timeout):
            self.calls.append(url)
            if len(self.calls)==1:raise requests.ConnectionError('connection reset')
            return Resp({'accessToken':'opaque'})
        def get(self,url,params,timeout):
            return Resp([{'date':'2026-12-31T00:00:00','priceOpen':10,'priceHigh':11,'priceLow':9,'priceClose':10,'totalVolume':1}])
    f=Fake();p=FireAntProvider(session=f)
    out=p.fetch_daily_prices('AAA',date(2026,12,31),date(2026,12,31))
    assert out[0].source=='fireant'
    assert f.calls==['https://api.fireant.vn/authentication/anonymous-login','https://restv2.fireant.vn/authentication/anonymous-login']

def test_hnx_historical_cohort_survives_exchange_reassignment():
    from flow_scanner.market_calendar import eligible_symbols, HNX_TRANSFER_COHORT
    assert len(HNX_TRANSFER_COHORT)==299
    sym=next(iter(HNX_TRANSFER_COHORT))
    rows=[{'symbol':sym,'id':1,'exchange':'HOSE'}]
    assert eligible_symbols(rows,date(2026,12,24))==([],[sym])
    assert eligible_symbols(rows,date(2026,12,28))==([sym],[])

def test_hnx_suspended_placeholder_bars_never_enter_post_transfer_history():
    from flow_scanner.market_calendar import HNX_TRANSFER_COHORT
    from flow_scanner.data.history_cache import validate_fireant_history, InvalidHistoryError
    symbol=next(iter(HNX_TRANSFER_COHORT));start=date(2026,12,23);end=date(2026,12,28)
    rows=[OHLCVRecord(symbol,date(2026,12,d),10,10,10,10,10,0 if d in (24,25) else 1000,'fireant') for d in (23,24,25,28)]
    assert [r.market_date.day for r in validate_fireant_history(symbol,start,end,rows)]==[23,28]
    with pytest.raises(InvalidHistoryError):
        validate_fireant_history(symbol,start,end,[replace(r,volume=1) if r.market_date.day==24 else r for r in rows])

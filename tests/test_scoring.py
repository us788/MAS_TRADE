"""시그널 채점 검증. 네트워크를 타지 않는다.

여기서 지킬 핵심은 둘이다.

- **"올랐으니 맞혔다"로 새지 않는 것.** 적중은 지수 대비 초과로 판정한다(기획서 9.1).
- **못 잰 것을 틀린 것으로 세지 않는 것.** pending과 stale을 0점으로 세면 성적이
  조용히 왜곡된다.
"""
import math
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.data.price_sources import BENCHMARKS
from src.data.prices import Bar, PriceStore
from src.eval.scoring import (COSTS, HorizonScore, Scorer, ScoredSignal,
                              overlap_corrected, summarize)

KST = ZoneInfo("Asia/Seoul")
# 벤치마크 심볼을 테스트에 박지 않는다 — 벤더 장애로 바뀔 수 있다 (2026-10-01 실제로 바꿨다).
KR_INDEX = BENCHMARKS["KR"][0]


@dataclass
class Sig:
    """채점기가 실제로 읽는 필드만 가진 최소 시그널."""
    symbol: str
    market: str
    as_of: datetime
    direction: str
    confidence: float = 0.5


def _days(n, start=date(2026, 1, 5)):
    """주말을 건너뛴 거래일 n개."""
    out, cur = [], start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _fill(store, symbol, dates, prices, market="KR"):
    store.upsert([Bar(symbol, market, d, close_px=p, close_tr=p, source="t")
                  for d, p in zip(dates, prices)])


def _setup(tmp, sym_prices, idx_prices, n=None, today=date(2026, 3, 1)):
    store = PriceStore(db_path=Path(tmp) / "s.sqlite3")
    dates = _days(n or len(sym_prices))
    _fill(store, "005930", dates, sym_prices)
    _fill(store, KR_INDEX, dates, idx_prices, market="INDEX")
    return store, dates, Scorer(store, horizons=(5,), today=today)


# ------------------------------------------------- 적중은 초과수익으로 판정한다

def test_올랐어도_지수보다_못하면_buy는_틀린_것이다():
    """이게 깨지면 저울이 고장 난 것이다."""
    with tempfile.TemporaryDirectory() as tmp:
        sym = [100, 100, 100, 100, 100, 103]     # +3%
        idx = [100, 100, 100, 100, 100, 105]     # +5%
        store, dates, scorer = _setup(tmp, sym, idx)
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        h = r.horizons[5]
        assert h.status == "scored"
        assert math.isclose(h.symbol_return, 0.03)
        assert math.isclose(h.index_return, 0.05)
        assert math.isclose(h.excess, -0.02)
        assert h.hit is False          # 올랐지만 틀렸다


def test_떨어졌어도_지수보다_덜_떨어지면_buy는_맞힌_것이다():
    with tempfile.TemporaryDirectory() as tmp:
        sym = [100, 100, 100, 100, 100, 98]      # -2%
        idx = [100, 100, 100, 100, 100, 95]      # -5%
        store, dates, scorer = _setup(tmp, sym, idx)
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].hit is True


def test_sell은_덜_오르면_맞힌_것이다():
    with tempfile.TemporaryDirectory() as tmp:
        sym = [100, 100, 100, 100, 100, 103]
        idx = [100, 100, 100, 100, 100, 105]
        store, dates, scorer = _setup(tmp, sym, idx)
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "sell"))
        h = r.horizons[5]
        assert math.isclose(h.directional, 0.02)     # 부호가 뒤집힌다
        assert h.hit is True


def test_hold은_적중_판정에서_빠진다():
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100] * 5 + [110], [100] * 5 + [100])
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "hold"))
        h = r.horizons[5]
        assert h.status == "scored"
        assert h.excess is not None      # 초과수익 자체는 기록한다
        assert h.directional is None and h.hit is None


# -------------------------------------------------------------- 비용

def test_비용은_왕복_1회분을_뺀다():
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100] * 5 + [110], [100] * 5 + [100])
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        h = r.horizons[5]
        assert math.isclose(h.directional - h.directional_after_cost,
                            COSTS["KR"].roundtrip)


def test_kr_왕복비용은_수수료와_슬리피지_양방향에_거래세_한번이다():
    c = COSTS["KR"]
    assert math.isclose(c.roundtrip, (2 * 1.5 + 2 * 5.0 + 20.0) / 10_000)
    assert math.isclose(COSTS["US"].roundtrip, (2 * 5.0 + 2 * 5.0) / 10_000)


# ------------------------------------------------ 못 잰 것은 틀린 것이 아니다

def test_아직_안_지난_구간은_pending이다():
    """실패가 아니다. 0점으로 세면 성적이 왜곡된다."""
    today = date(2026, 1, 9)       # 데이터 끝(01-07) 이틀 뒤
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100, 101, 102], [100, 100, 100], today=today)
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].status == "pending"


def test_적재가_밀린_것은_stale로_구분한다():
    """pending과 섞이면 '아직 안 왔다'와 '안 받았다'를 구분 못 한다."""
    today = date(2026, 3, 1)       # 데이터 끝에서 한참 뒤 -> 전체가 밀렸다
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100, 101, 102], [100, 100, 100], today=today)
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].status == "stale"


def test_종목만_지수보다_뒤처지면_연휴와_무관하게_stale이다():
    """달력만 보면 연휴 뭉치에서 오탐한다. 지수가 그 시장의 거래일을 알고 있다."""
    with tempfile.TemporaryDirectory() as tmp:
        store = PriceStore(db_path=Path(tmp) / "s.sqlite3")
        dates = _days(10)
        _fill(store, "005930", dates[:3], [100, 101, 102])        # 3일치만
        _fill(store, KR_INDEX, dates, [100] * 10, market="INDEX")  # 지수는 최신
        scorer = Scorer(store, horizons=(5,), today=dates[-1])
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].status == "stale"


def test_기준봉이_없으면_no_base다():
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100] * 6, [100] * 6)
        r = scorer.score(Sig("000660", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].status == "no_base"


def test_종목과_지수의_날짜가_어긋나면_계산하지_않는다():
    """하루치 어긋난 초과수익을 조용히 만들어내지 않는다."""
    with tempfile.TemporaryDirectory() as tmp:
        store = PriceStore(db_path=Path(tmp) / "s.sqlite3")
        dates = _days(8)
        _fill(store, "005930", dates, [100] * 8)
        # 기준일은 같고 중간 하루(dates[3])만 비었다 -> 5거래일 뒤가 서로 달라진다
        idx_dates = [d for i, d in enumerate(dates) if i != 3]
        _fill(store, KR_INDEX, idx_dates, [100] * len(idx_dates), market="INDEX")
        scorer = Scorer(store, horizons=(5,), today=dates[-1])
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        assert r.horizons[5].status == "misaligned"


# -------------------------------------------------------------- 집계

def test_집계는_채점된_것만_분모에_넣는다():
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100] * 5 + [110], [100] * 5 + [100])
        as_of = datetime(2026, 1, 5, 16, 0, tzinfo=KST)
        scored = scorer.score_many([
            Sig("005930", "KR", as_of, "buy", 0.9),
            Sig("000660", "KR", as_of, "buy", 0.8),     # 데이터 없음 -> no_base
        ])
        s = summarize(scored, 5)
        assert s["signals"] == 2 and s["scored"] == 1
        assert s["by_status"] == {"scored": 1, "no_base": 1}
        assert s["hit_rate"] == 1.0                     # 분모는 1


def test_집계에_레짐_분해가_들어간다():
    with tempfile.TemporaryDirectory() as tmp:
        store, dates, scorer = _setup(tmp, [100] * 5 + [110], [100] * 5 + [100])
        r = scorer.score(Sig("005930", "KR", datetime(2026, 1, 5, 16, 0, tzinfo=KST), "buy"))
        s = summarize([r], 5)
        assert "by_regime" in s and "confidence_correlation" in s


# -------------------------------------------------------------- 겹침 보정

def _scored(day: int, symbol: str, excess: float, n: int = 5):
    """날짜·종목·초과수익만 가진 최소 채점 결과."""
    return ScoredSignal(
        symbol=symbol, market="KR",
        as_of=datetime(2026, 1, day, 7, 0, tzinfo=KST),
        direction="buy", confidence=0.5,
        base_date=date(2026, 1, day), base_price=100.0,
        horizons={n: HorizonScore(n, "scored", directional=excess)},
    )


def test_같은_날_여러_종목은_관측_한_건으로_묶인다():
    """같은 시장 같은 날 15종목은 서로 상관된다. 15건으로 세면 t가 부풀려진다."""
    rows = [_scored(7, "005930", 0.02), _scored(7, "000660", 0.04),
            _scored(14, "005930", 0.01), _scored(14, "000660", 0.03)]
    c = overlap_corrected(rows, 5)
    assert c["observations"] == 2                       # 4건이 아니라 2건
    assert math.isclose(c["date_mean"], (0.03 + 0.02) / 2)


def test_20거래일은_4주_간격으로_솎는다():
    """주 1회 시그널을 20거래일로 채점하면 인접 주가 4배 겹친다."""
    rows = [_scored(d, "005930", 0.01, n=20) for d in (5, 12, 19, 26)]
    c = overlap_corrected(rows, 20)
    assert c["thin"] == 4 and c["observations"] == 1
    assert overlap_corrected(rows, 20, thin=1)["observations"] == 4


def test_채점되지_않은_것은_들어가지_않는다():
    rows = [_scored(7, "005930", 0.02),
            ScoredSignal("000660", "KR", datetime(2026, 1, 14, 7, 0, tzinfo=KST),
                         "buy", 0.5, None, None,
                         {5: HorizonScore(5, "pending")})]
    assert overlap_corrected(rows, 5)["observations"] == 1


def test_분산이_0이면_t를_내지_않는다():
    """stdev([0.1,0.1,0.1])은 0이 아니라 1.7e-17이다 (2026-09-28)."""
    rows = [_scored(d, "005930", 0.1) for d in (7, 14, 21)]
    assert overlap_corrected(rows, 5)["t"] is None


# ---- --detail 표시 (2026-12-02) ----
#
# 이 뷰는 **한 번도 뜬 적이 없었다.** hold에서 `directional`이 None인데 곱셈을 했다.
# 베이스라인 hold 비율이 47%라 사실상 항상 터지는 상태였는데, 아무도 안 불러서
# 두 달 반을 몰랐다. 채점 숫자 자체는 멀쩡했다 — 표시 경로만 죽어 있었다.

def _h(**kw):
    from src.eval.scoring import HorizonScore
    base = {"trading_days": 5, "status": "scored"}
    return HorizonScore(**{**base, **kw})


def test_hold은_초과수익을_그대로_보여준다():
    """방향이 없으니 적중/빗나감이 없다. 지수 대비 값을 그냥 보여준다."""
    import sys
    sys.path.insert(0, "scripts")
    from score_signals import format_horizon

    out = format_horizon(_h(excess=0.058, directional=None, hit=None))
    assert "+5.80%" in out and "hold" in out
    assert "적중" not in out and "빗나감" not in out


def test_방향이_있으면_적중_판정을_붙인다():
    import sys
    sys.path.insert(0, "scripts")
    from score_signals import format_horizon

    assert "적중" in format_horizon(_h(excess=0.01, directional=0.01, hit=True))
    assert "빗나감" in format_horizon(_h(excess=-0.01, directional=-0.01, hit=False))


def test_채점_안_된_구간은_상태만_보여준다():
    import sys
    sys.path.insert(0, "scripts")
    from score_signals import format_horizon

    assert "pending" in format_horizon(_h(status="pending"))
    assert format_horizon(None).strip() == "-"


def test_값이_없어도_터지지_않는다():
    """`excess`까지 None인 경우. **곱셈 전에 걸러야 한다** — 이게 원래 버그다."""
    import sys
    sys.path.insert(0, "scripts")
    from score_signals import format_horizon

    assert "—" in format_horizon(_h(excess=None, directional=None, hit=None))

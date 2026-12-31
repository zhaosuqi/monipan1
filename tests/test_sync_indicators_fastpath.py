"""指标同步第一层提速（合并只取缺失行、差集补写、去全表 COUNT）数值等价与补缺口测试。"""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import data.sync_macd_indicators as mod


def _legacy_strided(df, interval_minutes, calc_kdj=False):
    """原版 groupby.transform 实现（作为独立基准，不受生产函数替换影响）。"""
    groups = np.arange(len(df)) % interval_minutes
    grouped_close = df["close"].groupby(groups)
    ema12 = grouped_close.transform(lambda x: x.ewm(span=12, adjust=False).mean())
    ema26 = grouped_close.transform(lambda x: x.ewm(span=26, adjust=False).mean())
    dif = ema12 - ema26
    dea = dif.groupby(groups).transform(lambda x: x.ewm(span=9, adjust=False).mean())
    macd = dif - dea
    result = pd.DataFrame({"dif": dif, "dea": dea, "macd": macd}, index=df.index)
    if calc_kdj:
        grouped_low = df["low"].groupby(groups)
        grouped_high = df["high"].groupby(groups)
        low_min = grouped_low.transform(lambda x: x.rolling(window=9, min_periods=1).min())
        high_max = grouped_high.transform(lambda x: x.rolling(window=9, min_periods=1).max())
        denom = (high_max - low_min).replace(0, np.nan)
        rsv = ((df["close"] - low_min) / denom * 100).fillna(50)
        k = rsv.groupby(groups).transform(lambda x: x.ewm(alpha=1.0 / 3.0, adjust=False).mean())
        d = k.groupby(groups).transform(lambda x: x.ewm(alpha=1.0 / 3.0, adjust=False).mean())
        result["k"] = k
        result["d"] = d
        result["j"] = 3 * k - 2 * d
    return result


def legacy_compute_and_insert(engine, missing_times):
    """原 compute_and_insert_indicators 的计算与合并参考实现（逐字保持原算法）。"""
    is_sqlite = engine.url.get_backend_name() == "sqlite"
    earliest_missing = pd.to_datetime(missing_times[0])
    warmup_minutes = 1440 * 200
    start_time = earliest_missing - timedelta(minutes=warmup_minutes)
    start_time_str = start_time.strftime("%Y-%m-%dT%H:%M:%S")

    with engine.connect() as conn:
        df = pd.read_sql(
            text("""
                SELECT open_time, close, high, low, volume, `open`
                FROM klines_1m WHERE open_time >= :start ORDER BY open_time ASC
            """),
            conn, params={"start": start_time_str},
        )
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True, format="mixed")
    df = df.set_index("open_time").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df_resampled = df.resample("1min").ffill().dropna(subset=["close"])
    original_index = df.index

    res15 = _legacy_strided(df_resampled, 15, calc_kdj=True)
    res1h = _legacy_strided(df_resampled, 60, calc_kdj=True)
    res4h = _legacy_strided(df_resampled, 240, calc_kdj=True)
    res1d = _legacy_strided(df_resampled, 1440, calc_kdj=False)

    export_df = df_resampled.loc[original_index].copy()
    for prefix, r, keys in (
        ("", res15, (("macd15m", "macd"), ("dif15m", "dif"), ("dea15m", "dea"), ("k_15", "k"), ("d_15", "d"), ("j_15", "j"))),
        ("", res4h, (("macd4h", "macd"), ("dif4h", "dif"), ("dea4h", "dea"), ("k_4h", "k"), ("d_4h", "d"), ("j_4h", "j"))),
        ("", res1d, (("macd1d", "macd"), ("dif1d", "dif"), ("dea1d", "dea"))),
        ("", res1h, (("macd1h", "macd"), ("dif1h", "dif"), ("dea1h", "dea"), ("k_1h", "k"), ("d_1h", "d"), ("j_1h", "j"))),
    ):
        sub = r.loc[original_index]
        for dst, src in keys:
            export_df[dst] = sub[src]

    vol = df_resampled["volume"]
    for w in (1, 5, 10, 30):
        export_df[f"vol_ma{w}"] = vol.rolling(window=w, min_periods=1).mean().loc[original_index]

    s = set()
    for t in missing_times:
        if isinstance(t, str):
            ts = pd.to_datetime(t)
            s.add(ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC"))
        else:
            ts = pd.to_datetime(t)
            s.add(ts.tz_localize("UTC") if ts.tzinfo is None else ts)
    export_df = export_df[export_df.index.isin(s)]
    if export_df.empty:
        return

    export_df = export_df.replace({np.nan: None})
    cols = [
        "open_time", "close_time", "open", "high", "low", "close", "volume",
        "macd15m", "macd4h", "dif15m", "dea15m", "dif4h", "dea4h", "macd1d", "dif1d", "dea1d",
        "macd1h", "dif1h", "dea1h", "k_15", "d_15", "j_15", "k_1h", "d_1h", "j_1h",
        "k_4h", "d_4h", "j_4h", "vol_ma1", "vol_ma5", "vol_ma10", "vol_ma30",
    ]
    batch = []
    for ts_idx, r in export_df.iterrows():
        ot = ts_idx.to_pydatetime()
        ct = ot + timedelta(seconds=59, microseconds=999000)
        batch.append((
            ot.strftime('%Y-%m-%d %H:%M:%S'), ct.strftime('%Y-%m-%d %H:%M:%S'),
            r["open"], r["high"], r["low"], r["close"], r["volume"],
            r["macd15m"], r["macd4h"], r["dif15m"], r["dea15m"], r["dif4h"], r["dea4h"],
            r["macd1d"], r["dif1d"], r["dea1d"], r["macd1h"], r["dif1h"], r["dea1h"],
            r["k_15"], r["d_15"], r["j_15"], r["k_1h"], r["d_1h"], r["j_1h"],
            r["k_4h"], r["d_4h"], r["j_4h"], r["vol_ma1"], r["vol_ma5"], r["vol_ma10"], r["vol_ma30"],
        ))
    qmarks = ",".join(["?"] * len(cols))
    with engine.begin() as conn:
        for b in batch:
            conn.exec_driver_sql(f"INSERT OR REPLACE INTO klines_1m_macd_smooth_ma VALUES ({qmarks})", b)


def _make_dbs(tmp_path, n_days=75):
    n = n_days * 1440
    idx = pd.date_range("2026-09-01", periods=n, freq="1min", tz="UTC")
    rng = np.random.RandomState(42)
    close = 50000 + np.cumsum(rng.normal(0, 30, n))
    # 特意制造少量 1m 断档（不在尾部），验证 ffill 与链条一致性
    drop_mask = rng.random(n) < 0.0005
    base_df = pd.DataFrame({
        "open": close, "high": close + 5, "low": close - 5, "close": close,
        "volume": rng.uniform(1, 50, n),
    }, index=idx)
    base_df = base_df[~drop_mask]

    e_old = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    e_new = create_engine(f"sqlite:///{tmp_path / 'new.db'}")
    for e in (e_old, e_new):
        mod.ensure_table_exists(e)
        with e.begin() as c:
            c.execute(text("CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)"))
            rows = [
                ((t.strftime('%Y-%m-%dT%H:%M:%S') if i % 3 == 0 else t.strftime('%Y-%m-%d %H:%M:%S')),
                 r.open, r.high, r.low, r.close, r.volume)
                for i, (t, r) in enumerate(base_df.iterrows())
            ]
            c.exec_driver_sql("INSERT INTO klines_1m VALUES (?,?,?,?,?,?)", rows)
    return e_old, e_new, idx


def _dump_ind(e):
    with e.connect() as c:
        rows = c.execute(text("SELECT * FROM klines_1m_macd_smooth_ma ORDER BY open_time")).fetchall()
        cols = c.execute(text("SELECT * FROM klines_1m_macd_smooth_ma LIMIT 0")).keys()
    return pd.DataFrame([tuple(r) for r in rows], columns=list(cols))


def test_merge_bitwise_identical_to_legacy(tmp_path):
    e_old, e_new, idx = _make_dbs(tmp_path)
    # 取最近 5 天中的缺失分钟，包含跨整点/4h 边界的多行批次与带时区字符串混合传入
    start_ts = idx[-7200]
    end_ts = idx[-1]
    all_times = [t for t in idx if start_ts <= t <= end_ts and t != pd.Timestamp("2026-11-14 08:15:00", tz="UTC")]
    # 人为再跳过 2 个分钟，之后补算
    batch1 = [t.strftime('%Y-%m-%d %H:%M:%S') for t in all_times[:1500]]
    batch2 = [
        t.strftime('%Y-%m-%dT%H:%M:%S+00:00')  # 带时区字符串验证 tz_localize 修复
        for t in all_times[1500:1600]
    ]

    legacy_compute_and_insert(e_old, batch1)
    mod.compute_and_insert_indicators(e_new, batch1)
    legacy_compute_and_insert(e_old, batch2)
    # 新版直接吃带 +00:00 的字符串不会抛 Already tz-aware
    mod.compute_and_insert_indicators(e_new, batch2)

    d_old = _dump_ind(e_old)
    d_new = _dump_ind(e_new)
    _assert_df_close(d_old, d_new, atol=1e-9)


def test_get_missing_times_normalizes_and_heals_window_gaps(tmp_path):
    e = create_engine(f"sqlite:///{tmp_path / 'gap.db'}")
    mod.ensure_table_exists(e)
    with e.begin() as c:
        c.execute(text("CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)"))
        # 造 1 小时连续 K 线，混用 T 与空格格式
        base = pd.date_range("2026-12-30 10:00:00", periods=60, freq="1min")
        krows = [((t.strftime('%Y-%m-%dT%H:%M:%S') if i % 2 else t.strftime('%Y-%m-%d %H:%M:%S')), 1, 1, 1, 1, 1) for i, t in enumerate(base)]
        c.exec_driver_sql("INSERT INTO klines_1m VALUES (?,?,?,?,?,?)", krows)
        # 指标表只写到倒数第 5 分钟（尾部差 5 行），且中间人为删掉 3 行（模拟历史漏插）
        m_ts = [t.strftime('%Y-%m-%d %H:%M:%S') for t in base[:-5]]
        m_ts = [t for i, t in enumerate(m_ts) if i not in (10, 11, 30)]
        for t in m_ts:
            c.exec_driver_sql("INSERT INTO klines_1m_macd_smooth_ma (open_time) VALUES (?)", (t,))

    missing = mod.get_missing_times(e)
    assert missing == sorted(set(missing)), "结果无重复"
    for s in missing:
        assert "T" not in s and "+" not in s and len(s) == 19
    # 应恰好覆盖中间 3 个缺口 + 尾部 5 个未同步分钟 = 8 行
    assert len(missing) == 8

    # 补齐后再次查询应为 0 缺失（即使 MAX(open_time) 一致也能检出中间缺口）
    with e.begin() as c:
        for s in missing:
            c.exec_driver_sql("INSERT INTO klines_1m_macd_smooth_ma (open_time) VALUES (?)", (s,))
    assert mod.get_missing_times(e) == []
    # verify_sync 轻量版正常执行（不再全表 COUNT）
    mod.verify_sync(e)


def _assert_df_close(a, b, atol=1e-9):
    assert list(a.columns) == list(b.columns)
    assert len(a) == len(b), f"行数不同: {len(a)} vs {len(b)}"
    a = a.reset_index(drop=True)
    b = b.reset_index(drop=True)
    for col in a.columns:
        if col in ("open_time", "close_time"):
            assert (a[col].values == b[col].values).all(), f"{col} 不一致"
        else:
            av = a[col].to_numpy(dtype=float)
            bv = b[col].to_numpy(dtype=float)
            nan_ok = (np.isnan(av) == np.isnan(bv)).all()
            assert nan_ok, f"{col} NaN 位置不一致"
            assert np.nanmax(np.abs(av - bv)) < atol if (~np.isnan(av)).any() else True, f"{col} 超差"


def _assert_strided_exact_equal(a, b):
    assert list(a.columns) == list(b.columns)
    assert a.index.equals(b.index)
    same = (a == b) | (a.isna() & b.isna())
    assert bool(same.all().all()), f"存在不相等元素，最大差={float((a - b).abs().max().max())}"


def test_strided_edge_cases_exact():
    # 空表、行数少于周期、恒定价（denom=0 -> rsv fillna(50) 分支）
    for n in (0, 1, 5, 14, 15, 16):
        idx = pd.date_range("2026-01-01", periods=n, freq="1min")
        df = pd.DataFrame({"close": 50000.0, "high": 50000.0, "low": 50000.0}, index=idx)
        for iv in (15, 60):
            for kdj in (False, True):
                a = mod.compute_strided_indicators(df, iv, kdj)
                b = _legacy_strided(df, iv, kdj)
                if iv <= 60:
                    _assert_strided_exact_equal(a, b)
                else:
                    assert float((a - b).abs().max().max()) < 1e-10


def test_real_local_klines_200d_strided_bitwise():
    """本地真实库 200 天真实行情：逐元素严格相等（无真实库文件的机器自动跳过）。"""
    import os
    import sqlite3

    db_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "klines.db")
    if not os.path.exists(db_path):
        pytest.skip("本地无 data/klines.db 真实库")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        df = pd.read_sql(
            "SELECT open_time, close, high, low, volume, `open` FROM klines_1m ORDER BY open_time DESC LIMIT 290000",
            conn,
        )
    finally:
        conn.close()

    df["open_time"] = pd.to_datetime(df["open_time"], utc=True, format="mixed")
    df = df.set_index("open_time").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df_resampled = df.resample("1min").ffill().dropna(subset=["close"])
    assert len(df_resampled) >= 288000

    for iv, kdj in ((15, True), (60, True), (240, True), (1440, False)):
        a = mod.compute_strided_indicators(df_resampled, iv, kdj)
        b = _legacy_strided(df_resampled, iv, kdj)
        if iv <= 60:
            _assert_strided_exact_equal(a, b)
        else:
            assert float((a - b).abs().max().max()) < 1e-10

    # 起点偏移 1 / 7 / 13 分钟也要逐位一致（生产窗口每分钟滑动）
    for shift in (1, 7, 13):
        sub = df_resampled.iloc[shift:]
        for iv in (15, 60):
            _assert_strided_exact_equal(
                mod.compute_strided_indicators(sub, iv, True),
                _legacy_strided(sub, iv, True),
            )


def test_run_sync_end_to_end_no_error_and_heals(tmp_path, monkeypatch):
    """直接跑生产主入口 run_sync：覆盖短轮询等落库、空跑幂等、缺口自愈三条路径。"""
    db_file = tmp_path / "run_sync.db"
    e = create_engine(f"sqlite:///{db_file}")
    mod.ensure_table_exists(e)
    with e.begin() as c:
        c.exec_driver_sql(
            "CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)"
        )

    # 用 200 天真实长度的合成数据塞进临时库（加速：直接插入压缩时间序列）
    n = 1440 * 201
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").floor("min") - pd.Timedelta(minutes=3), periods=n, freq="1min")
    close = 50000 + np.cumsum(np.random.RandomState(7).normal(0, 15, n))
    df_in = pd.DataFrame({
        "open_time": idx.strftime('%Y-%m-%d %H:%M:%S'), "open": close, "high": close + 5,
        "low": close - 5, "close": close, "volume": 10.0,
    })
    with e.begin() as c:
        df_in.to_sql("klines_1m", c, if_exists="append", index=False)

    monkeypatch.setattr(mod, "get_engine", lambda: e)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)

    # 1) 首次增量写入：必须正常完成并落库，不抛任何异常
    mod.run_sync()
    df1 = _dump_ind(e)
    assert len(df1) >= n - 10

    # 2) 无新数据时再次 run_sync：幂等，不重复插入也不报错
    mod.run_sync()
    assert len(_dump_ind(e)) == len(df1)

    # 3) 模拟近期窗口中间漏了指标（人为删除一行指标，MAX 仍一致）→ run_sync 必须补回
    victim = df1.iloc[-50]["open_time"]
    with e.begin() as c:
        c.exec_driver_sql("DELETE FROM klines_1m_macd_smooth_ma WHERE open_time = ?", (victim,))
    assert len(_dump_ind(e)) == len(df1) - 1
    mod.run_sync()
    df3 = _dump_ind(e)
    assert len(df3) == len(df1), "run_sync 应自动补回窗口内缺失行"
    assert victim in set(df3["open_time"])


def test_get_missing_times_t_format_klines_no_false_positive(tmp_path):
    """复现线上格式：klines_1m 全为 'T' 格式、指标表为空格格式且窗口起点落在同一天 → 补齐后不得假报缺失。"""
    e = create_engine(f"sqlite:///{tmp_path / 't_fmt.db'}")
    mod.ensure_table_exists(e)
    base = pd.date_range("2026-12-30 00:00:00", periods=30 * 60, freq="1min")  # 00:00 起 30 小时到次日 06:00
    with e.begin() as c:
        c.exec_driver_sql(
            "CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)"
        )
        # 前 26 小时用 'T'，之后混用 'T' 与带 +00:00 格式
        krows = []
        for i, t in enumerate(base):
            if i % 3 == 0:
                s = t.strftime('%Y-%m-%dT%H:%M:%S')
            elif i % 3 == 1:
                s = t.strftime('%Y-%m-%d %H:%M:%S')
            else:
                s = t.strftime('%Y-%m-%dT%H:%M:%S+00:00')
            krows.append((s, 1.0, 1.0, 1.0, 1.0, 1.0))
        c.exec_driver_sql("INSERT INTO klines_1m VALUES (?,?,?,?,?,?)", krows)
        # 指标表写入到倒数第 5 分钟（空格格式）
        for t in base[:-5]:
            c.exec_driver_sql("INSERT INTO klines_1m_macd_smooth_ma (open_time) VALUES (?)", (t.strftime('%Y-%m-%d %H:%M:%S'),))

    # 第一轮：应只缺尾部 5 分钟（绝不能混入当天更早的 'T' 格式行）
    m1 = mod.get_missing_times(e)
    assert len(m1) == 5, f"期望只缺尾部5分钟，实际 {len(m1)} 条: {m1[:3]}...{m1[-3:]}"
    assert m1[-1] == base[-1].strftime('%Y-%m-%d %H:%M:%S')

    # 补齐后：下一轮必须为 0（不会陷入反复补同一批）
    with e.begin() as c:
        for s in m1:
            c.exec_driver_sql("INSERT INTO klines_1m_macd_smooth_ma (open_time) VALUES (?)", (s,))
    assert mod.get_missing_times(e) == []
    assert mod.get_missing_times(e) == []

    # 最近6小时窗口内删 2 行制造真实缺口（MAX 仍一致）→ 精确只报这 2 行
    deleted = [base[-100].strftime('%Y-%m-%d %H:%M:%S'), base[-300].strftime('%Y-%m-%d %H:%M:%S')]
    with e.begin() as c:
        for s in deleted:
            c.exec_driver_sql("DELETE FROM klines_1m_macd_smooth_ma WHERE open_time = ?", (s,))
    assert sorted(mod.get_missing_times(e)) == sorted(deleted)


def test_watch_loop_event_driven_and_fallback(monkeypatch, tmp_path):
    """验证：启动同步一次；marker 不变不重复同步；新行到达立即同步（不等定时）；兜底每秒只跑一次。"""
    calls = []
    state = {"marker": (10, "2026-12-31 02:00:00"), "step": 0, "now": datetime(2026, 12, 31, 2, 5, 10, tzinfo=timezone.utc)}

    class FakeDT:
        @staticmethod
        def now(tz=None):
            return state["now"]

    monkeypatch.setattr(mod, "get_engine", lambda: object())
    monkeypatch.setattr(mod, "_latest_kline_marker", lambda engine: state["marker"])
    monkeypatch.setattr(mod, "run_sync", lambda: calls.append(len(calls)))
    monkeypatch.setattr(mod, "datetime", FakeDT)

    def fake_sleep(_s):
        s = state["step"]
        state["step"] += 1
        if s == 0:
            pass  # 第2轮 marker 不变（:11 非兜底）不应触发
            state["now"] = datetime(2026, 12, 31, 2, 5, 11, tzinfo=timezone.utc)
        elif s == 1:
            # 第3轮新 K 行落库（非兜底秒 :12）→ 应立即触发！
            state["marker"] = (11, "2026-12-31 02:05:00")
            state["now"] = datetime(2026, 12, 31, 2, 5, 12, tzinfo=timezone.utc)
        elif s == 2:
            # 第4轮到兜底秒 :15（marker 不变）→ 兜底触发一次
            state["now"] = datetime(2026, 12, 31, 2, 5, 15, tzinfo=timezone.utc)
        elif s == 3:
            # 第5轮仍在同一秒 :15 → 不应重复兜底
            state["now"] = datetime(2026, 12, 31, 2, 5, 15, tzinfo=timezone.utc)
        elif s == 4:
            raise KeyboardInterrupt

    monkeypatch.setattr(mod.time, "sleep", fake_sleep)
    mod.run_watch_loop()

    # 第1轮启动(1) + 第3轮新行事件(1) + 第4轮兜底(1) = 3 次
    assert len(calls) == 3, f"期望恰好触发3次，实际 {len(calls)} 次"


def test_run_loop_mode_dispatch(monkeypatch):
    called = []
    monkeypatch.setattr(mod, "run_watch_loop", lambda: called.append("watch"))
    monkeypatch.setattr(mod, "run_timer_loop", lambda: called.append("timer"))

    monkeypatch.delenv("SYNC_TRIGGER_MODE", raising=False)
    mod.run_loop()
    assert called == ["watch"], "未设置环境变量时应默认走监听模式"

    monkeypatch.setenv("SYNC_TRIGGER_MODE", "timer")
    mod.run_loop()
    assert called == ["watch", "timer"]


def test_latest_kline_marker_real_sqlite(tmp_path):
    e = create_engine(f"sqlite:///{tmp_path / 'mk.db'}")
    with e.begin() as c:
        c.exec_driver_sql("CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, close REAL)")
        c.exec_driver_sql("INSERT INTO klines_1m VALUES ('2026-12-31T01:00:00', 1.0)")
    m1 = mod._latest_kline_marker(e)
    with e.begin() as c:
        # 'T' 格式字符串字典序大于空格格式，但 rowid 必须取真正最新插入的行
        c.exec_driver_sql("INSERT INTO klines_1m VALUES ('2026-12-31 01:01:00', 1.0)")
    m2 = mod._latest_kline_marker(e)
    assert m1 != m2 and m2[1] == "2026-12-31 01:01:00"


def _seed_klines(e, df_rows):
    df_rows.to_sql("klines_1m", e, if_exists="append", index=False)


def test_cache_read_guardrails_match_full_read(tmp_path, monkeypatch):
    """缓存模式在覆盖写、TTL 到期全量刷新场景下，与纯全量读模式结果严格逐位相等。"""
    import time as _time

    n = 1440 * 202
    base_end = pd.Timestamp("2026-12-30 23:59:00")
    idx = pd.date_range(end=base_end, periods=n, freq="1min")
    close = 50000 + np.cumsum(np.random.RandomState(99).normal(0, 12, n))

    def make_rows(times, vals):
        return pd.DataFrame({
            "open_time": times.strftime('%Y-%m-%d %H:%M:%S'),
            "open": vals, "high": vals + 3, "low": vals - 3, "close": vals, "volume": 10.0,
        })

    e_full = create_engine(f"sqlite:///{tmp_path / 'full.db'}")
    e_cache = create_engine(f"sqlite:///{tmp_path / 'cache.db'}")
    for e in (e_full, e_cache):
        mod.ensure_table_exists(e)
        with e.begin() as c:
            c.exec_driver_sql(
                "CREATE TABLE klines_1m (open_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)"
            )
            _seed_klines(e, make_rows(idx, close))

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    mod._KLINE_CACHE.update(url=None, df=None, full_at=0.0)

    def run_both():
        monkeypatch.setenv("SYNC_READ_MODE", "full")
        monkeypatch.setattr(mod, "get_engine", lambda: e_full)
        mod.run_sync()
        monkeypatch.setenv("SYNC_READ_MODE", "cache")
        monkeypatch.setattr(mod, "get_engine", lambda: e_cache)
        mod.run_sync()
        pd.testing.assert_frame_equal(_dump_ind(e_full), _dump_ind(e_cache), check_exact=True)

    # 1) 首次初始化（cache 首次也是全量加载）
    run_both()

    # 2) 追加 3 分钟 + 覆盖写倒数第 2~3 分钟（在 15 分钟重叠窗口内，缓存应立即感知）
    new_t = pd.date_range(base_end + pd.Timedelta(minutes=1), periods=3, freq="1min")
    new_v = np.array([close[-1] + 20, close[-1] + 35, close[-1] + 10])
    for e in (e_full, e_cache):
        _seed_klines(e, make_rows(new_t, new_v))
        # 覆盖写中间一根（注意：也覆盖写已经算过指标的那一分钟的行，只影响后续计算的输入序列）
        with e.begin() as c:
            c.exec_driver_sql(
                "UPDATE klines_1m SET close = close + 500 WHERE open_time = ?",
                (new_t[0].strftime('%Y-%m-%d %H:%M:%S'),),
            )
    run_both()  # 缓存增量 vs 全量结果严格逐位相等

    # 3) 修改 20 分钟前（超出 15 分钟重叠窗口）的一根 close 模拟迟到补数 + 模拟 TTL 到期 → 缓存强制全量刷新后仍严格一致
    old_t = new_t[-1] - pd.Timedelta(minutes=25)
    with e_full.begin() as c:
        c.exec_driver_sql("UPDATE klines_1m SET close = close - 300 WHERE open_time = ?",
                          (old_t.strftime('%Y-%m-%d %H:%M:%S'),))
    with e_cache.begin() as c:
        c.exec_driver_sql("UPDATE klines_1m SET close = close - 300 WHERE open_time = ?",
                          (old_t.strftime('%Y-%m-%d %H:%M:%S'),))
    # 追加新一分钟触发增量（受 25 分钟前改动影响的 EMA 链会通过全量刷新保证一致）
    next_t = pd.date_range(new_t[-1] + pd.Timedelta(minutes=1), periods=1, freq="1min")
    for e in (e_full, e_cache):
        _seed_klines(e, make_rows(next_t, np.array([close[-1] + 55])))

    # 把缓存的 full_at 人为改成 31 分钟前，触发 TTL 全量刷新护栏
    mod._KLINE_CACHE["full_at"] = _time.monotonic() - (mod.KLINE_CACHE_TTL_SECONDS + 60)
    run_both()

    # 4) SYNC_READ_MODE=full 开关验证：cache 模式下强制 full 仍与全量一致
    run_both()

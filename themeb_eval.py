"""株探テーマ新案B — 損益計算（フォワードテスト）

判定そのものは別PCが毎日行い、daily_leverage_history.csv（1日1行）に残している。
このスクリプトはその判定どおりに売買したと仮定して、口座の推移と売買記録を計算する。

口座の考え方（元のバックテスト daily_leverage_model.py の sim() と同じ）:
  口座 = 担保の S&P500（円建て）100% ＋ 信用で持つ日本株（口座 × 倍率、選定銘柄を等金額）
  毎日: 口座 += 口座×S&P500円建て騰落 ＋ 信用建玉×銘柄バスケット騰落 − 建玉×年2.8%/245
  判定日の夕方に決め、翌営業日の寄り付きで執行。入替・倍率変更の日に建玉を「口座×倍率」に合わせ直す。

使い方: python themeb_eval.py <daily_leverage_history.csv> <出力フォルダ>
  出力: <出力フォルダ>/ledger/equity.csv, trades.csv（ダッシュボード共通形式）
環境変数: JQUANTS_API_KEY（必須）
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

FIN_DAILY = 0.028 / 245.0     # 信用金利（買い方）年2.8%


# ---------------------------------------------------------------- 判定（CSV）
def load_decisions(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path, encoding="utf-8-sig", dtype={"selected_stocks": str})
    d["date"] = pd.to_datetime(d["date"].astype(str))
    d = d.drop_duplicates("date", keep="last").sort_values("date").set_index("date")
    d["stocks"] = d["selected_stocks"].fillna("").map(lambda s: [c for c in str(s).split("|") if c])
    return d


def order_from(row) -> dict | None:
    """action 列から、翌朝の注文（倍率・銘柄）を作る。None = 何もしない。"""
    a = str(row["action"])
    lev = float(row["target_leverage"])
    if "撤退" in a:
        return {"lev": 0.0, "stocks": []}
    if "新規建て" in a or "定期" in a:          # 新規建て / 定期リバランス / 倍率変更＋定期入替
        return {"lev": lev, "stocks": list(row["stocks"])}
    if "倍率変更" in a:                          # 倍率だけ変更（銘柄は据え置き）
        return {"lev": lev, "stocks": None}
    return None                                   # 待機・キープ


# ---------------------------------------------------------------- 価格
def yahoo_close(symbol: str, start: pd.Timestamp) -> pd.Series:
    p1 = int((start - pd.Timedelta(days=15)).timestamp())
    p2 = int((pd.Timestamp.today() + pd.Timedelta(days=2)).timestamp())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={p1}&period2={p2}&interval=1d&events=div,splits"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts = pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert("America/New_York").normalize().tz_localize(None)
    q = res["indicators"]["quote"][0]
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose", q["close"])
    s = pd.Series(adj, index=ts, dtype=float).dropna()
    return s[~s.index.duplicated(keep="last")].sort_index()


def jp_bars(cli, codes: set[str], start: pd.Timestamp) -> tuple[pd.DataFrame, pd.DataFrame, list[pd.Timestamp], dict]:
    """J-Quants から対象銘柄の調整後 始値・終値（行=日付、列=4桁コード）と営業日一覧を返す。"""
    df = cli.get_eq_bars_daily_range(start_dt=(start - timedelta(days=10)).strftime("%Y%m%d"),
                                     end_dt=date.today().strftime("%Y%m%d"))
    df["Date"] = pd.to_datetime(df["Date"])
    days = sorted(df["Date"].unique())
    df["Code4"] = df["Code"].astype(str).str[:4]
    df = df[df["Code4"].isin(codes) & (df["Code"].astype(str).str.len().isin([4, 5]))].copy()
    df = df.sort_values(["Code4", "Date"])
    logf = np.log(df["AdjFactor"].fillna(1.0).astype(float))
    m = np.exp(logf.groupby(df["Code4"]).transform("sum") - logf.groupby(df["Code4"]).cumsum())
    df["AO"], df["AC"] = df["O"] * m, df["C"] * m
    o = df.pivot_table(index="Date", columns="Code4", values="AO")
    c = df.pivot_table(index="Date", columns="Code4", values="AC")
    names = {}
    try:
        ms = cli.get_eq_master(date=pd.Timestamp(days[-1]).strftime("%Y%m%d"))
        names = {str(k)[:4]: v for k, v in zip(ms["Code"], ms["CoName"])}
    except Exception as e:
        print(f"[warn] 銘柄名の取得失敗: {e}", file=sys.stderr)
    return o, c, [pd.Timestamp(d) for d in days], names


# ---------------------------------------------------------------- 計算
def simulate(dec: pd.DataFrame, o: pd.DataFrame, c: pd.DataFrame, days: list, spy_jpy: pd.Series, names: dict):
    first = dec.index.min()
    days = [d for d in days if d >= first]
    nav, lev, held = 100.0, 0.0, []
    entry_val = pos_val = 0.0
    pending = None
    open_lots: dict[str, dict] = {}
    trades, curve = [], []

    def px(tbl, d, code):
        v = tbl.at[d, code] if (d in tbl.index and code in tbl.columns) else np.nan
        return float(v) if v == v else np.nan

    def basket(ret_fn, codes):
        rs = [ret_fn(cd) for cd in codes]
        rs = [r for r in rs if r == r]
        return float(np.mean(rs)) if rs else 0.0

    for i, d in enumerate(days):
        prev = days[i - 1] if i > 0 else None
        r_sp = float(spy_jpy.get(d, np.nan) / spy_jpy.get(prev, np.nan) - 1) if prev is not None else 0.0
        r_sp = 0.0 if r_sp != r_sp else r_sp
        nav0 = nav
        credit = 0.0
        if pending is not None and prev is not None:
            # 寄りまで（前日終値→今日の始値）は古い建玉、寄りで入替、寄り→引けは新しい建玉
            r_on = basket(lambda cd: px(o, d, cd) / px(c, prev, cd) - 1, held)
            credit += pos_val * r_on
            new_held = held if pending["stocks"] is None else pending["stocks"]
            for cd in [x for x in held if x not in new_held]:           # 外れた銘柄は寄りで決済
                lot = open_lots.pop(cd)
                pl = px(o, d, cd) / lot["ep"] - 1
                trades.append({**lot["row"], "exit_date": d.strftime("%Y-%m-%d"), "pl_pct": round(pl * 100, 2),
                               "contrib_pct": round(lot["w"] * pl * 100, 2), "reason": "入替・撤退(寄り)"})
            lev, held = pending["lev"], new_held
            nav_now = nav0 + credit                                     # 寄り時点の口座（担保の動きは引けで反映）
            entry_val = nav_now * lev
            pos_val = entry_val
            w = lev / len(held) if held else 0.0
            for cd in held:
                if cd not in open_lots and lev > 0:
                    open_lots[cd] = {"ep": px(o, d, cd), "w": w, "row": {
                        "code": cd, "name": names.get(cd, ""), "side": "買い", "engine": f"{lev:.2f}倍",
                        "entry_date": d.strftime("%Y-%m-%d")}}
                elif cd in open_lots:
                    open_lots[cd]["w"] = w
            if lev == 0:
                for cd in list(open_lots):
                    lot = open_lots.pop(cd)
                    pl = px(o, d, cd) / lot["ep"] - 1
                    trades.append({**lot["row"], "exit_date": d.strftime("%Y-%m-%d"), "pl_pct": round(pl * 100, 2),
                                   "contrib_pct": round(lot["w"] * pl * 100, 2), "reason": "撤退(寄り)"})
                held = []
            r_id = basket(lambda cd: px(c, d, cd) / px(o, d, cd) - 1, held)
            credit += pos_val * r_id
            pos_val *= 1 + r_id
            pending = None
        elif prev is not None:
            r_cc = basket(lambda cd: px(c, d, cd) / px(c, prev, cd) - 1, held)
            credit += pos_val * r_cc
            pos_val *= 1 + r_cc
        nav = nav0 + nav0 * r_sp + credit - entry_val * FIN_DAILY
        curve.append({"date": d.strftime("%Y-%m-%d"), "value": round(nav, 3)})
        if d in dec.index:                                   # 夕方の判定 → 翌朝の注文
            pending = order_from(dec.loc[d])

    last = days[-1] if days else None
    for cd, lot in open_lots.items():
        pl = px(c, last, cd) / lot["ep"] - 1
        trades.append({**lot["row"], "exit_date": "", "pl_pct": round(pl * 100, 2),
                       "contrib_pct": round(lot["w"] * pl * 100, 2), "reason": "保有中"})
    return curve, trades


def write_csv(path: Path, rows, cols):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def fetch_source(src: str, dest: Path) -> Path:
    """Google Drive の共有リンクなら CSV をダウンロードする。ローカルパスならそのまま使う。"""
    if not src.startswith("http"):
        return Path(src)
    import re

    m = re.search(r"/d/([\w-]+)", src) or re.search(r"[?&]id=([\w-]+)", src)
    url = f"https://drive.google.com/uc?export=download&id={m.group(1)}" if m else src
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    if not r.content.lstrip(b"\xef\xbb\xbf").startswith(b"date,"):
        raise RuntimeError("共有リンクからCSVを取得できませんでした（共有設定が「リンクを知っている全員」か確認）")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    return dest


def main():
    out = Path(sys.argv[2])
    src = fetch_source(sys.argv[1], out / "daily_leverage_history.csv")
    key = os.environ.get("JQUANTS_API_KEY")
    if not key:
        sys.exit("JQUANTS_API_KEY が設定されていません")
    import jquantsapi as jq

    dec = load_decisions(src)
    start = dec.index.min()
    codes = {cd for lst in dec["stocks"] for cd in lst}
    o, c, days, names = jp_bars(jq.ClientV2(api_key=key), codes, start)
    spy, fx = yahoo_close("SPY", start), yahoo_close("JPY=X", start)
    idx = spy.index.union(fx.index).union(pd.DatetimeIndex(days))
    spy_jpy = (spy.reindex(idx).ffill() * fx.reindex(idx).ffill()).reindex(pd.DatetimeIndex(days))
    curve, trades = simulate(dec, o, c, days, spy_jpy, names)
    write_csv(out / "ledger" / "equity.csv", curve, ["date", "value"])
    write_csv(out / "ledger" / "trades.csv", trades,
              ["code", "name", "side", "engine", "entry_date", "exit_date", "pl_pct", "contrib_pct", "reason"])
    levs = ", ".join(f"{d:%m/%d}={r['target_leverage']}x" for d, r in dec.iterrows())
    print(f"判定 {len(dec)}日分（{levs}） → 口座 {curve[-1]['value'] if curve else '—'} / 売買 {len(trades)}件")


if __name__ == "__main__":
    main()

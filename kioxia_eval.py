"""あばね式 キオクシアブレイク — 損益計算（フォワードテスト）

キオクシアHD(285A) の1分足で、3つの日計りルールを毎日機械的に売買したと仮定する。
  ORB15 : 寄り付きから15分間の高値を上抜けたら買い／安値を下抜けたら売り
  後場  : 前場の高値を後場に上抜けたら買い／安値を下抜けたら売り
  前場  : ORB15 と同じ建て方で前場引け(11:30)に決済。朝2%以上の窓と同じ向きに抜けた日は見送る
  共通  : 損切りはレンジの反対側。届かなければ大引けで決済。各ルール1日1回（先に抜けた方だけ）。

約定の仮定: 抜けた価格（窓を開けて抜けた分はその足の始値）で建て、損切りも同じ考え方。
同じ1分足の中で建値と損切りの両方に触れたときは、損切りになったとみなす（不利な側に倒す）。
資金配分: 各ルールは別々の口座とみなし、それぞれ口座の100%で建てる（レバレッジなし）。売買コストは往復0.1%を控除。

使い方: python kioxia_eval.py <開始日 YYYY-MM-DD> <出力フォルダ>
  設定日より前の検証結果は history/kioxia.csv（日ごとの損益%のみ）に保存してあり、ledger/history.csv でつなげて出す。
  出力: <出力フォルダ>/kioxia_orb / kioxia_pm / kioxia_am の下の ledger/equity.csv, trades.csv（ダッシュボード共通形式）
環境変数: JQUANTS_API_KEY（必須）
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

CODE, NAME = "285A", "キオクシアHD"
WEIGHT = 1.0            # 口座に対する建玉の比率
RULES = {"kioxia_orb": "ORB15", "kioxia_pm": "後場", "kioxia_am": "前場"}   # ダッシュボードID → ルール名
HISTORY = Path(__file__).resolve().parent / "history" / "kioxia.csv"   # 設定日より前の検証結果
STARTS = {"kioxia_am": "2027-01-04"}   # 引数の開始日と違う設定日のルール（strategies.json とそろえる）
GAP_SKIP = 0.02         # 前場: 朝の窓がこれ以上で、同じ向きに抜けた日は見送る
GAP_MAX = 0.35          # これを超える窓は株式分割などとみなし、前場は見送る
COST = 0.001            # 往復の売買コスト
LAST_ENTRY = 15 * 60 + 25   # これ以降は新規に建てない（引けの板寄せを除く）


def minutes(t: str) -> int:
    return int(t[:2]) * 60 + int(t[3:5])


def breakout(bars: list[tuple], hi: float, lo: float, long_only: bool = False) -> dict | None:
    """bars = [(分, 始, 高, 安, 終)]。先に抜けた方向に1回だけ建て、損切りか大引けで決済する。
    long_only=True なら下抜けは無視し、上抜けの買いだけを行う。"""
    side = entry = None
    for m, o, h, l, _ in bars:
        if side is None:
            if m >= LAST_ENTRY:
                return None
            up, down = h > hi, l < lo and not long_only
            if not (up or down):
                continue
            if up and down:             # 1本で両側を抜けた → 始値に近い側から抜けたとみなす
                up = hi - o <= o - lo
            side = 1 if up else -1
            entry = max(o, hi) if side == 1 else min(o, lo)
            if (l < lo) if side == 1 else (h > hi):
                return result(side, entry, lo if side == 1 else hi, "損切り(レンジ反対側)")
            continue
        if side == 1 and l < lo:
            return result(side, entry, min(o, lo), "損切り(レンジ反対側)")
        if side == -1 and h > hi:
            return result(side, entry, max(o, hi), "損切り(レンジ反対側)")
    return result(side, entry, bars[-1][4], "大引け") if side else None


def result(side: int, entry: float, exit_: float, reason: str) -> dict:
    return {"side": "買い" if side == 1 else "空売り", "reason": reason,
            "ret": side * (exit_ / entry - 1) - COST}


def prev_closes(df: pd.DataFrame) -> dict[str, float]:
    """日付 → 前営業日の最後の値。df には Day 列が必要。"""
    last = df.sort_values(["Day", "Time"]).groupby("Day")["C"].last()
    return last.shift(1).dropna().to_dict()


def day_trades(g: pd.DataFrame, long_only: bool = False, prev_close: float | None = None) -> list[tuple[str, dict]]:
    """1日分の1分足から、(ルール名, 結果) を返す。"""
    g = g.sort_values("Time")
    bars = [(minutes(t), o, h, l, c) for t, o, h, l, c in zip(g["Time"], g["O"], g["H"], g["L"], g["C"])]
    out = []
    first = bars[0][0]
    am = [b for b in bars if b[0] <= 11 * 60 + 30]
    pm = [b for b in bars if b[0] >= 12 * 60 + 30]
    for name, box, rest in (("ORB15", [b for b in bars if b[0] < first + 15],
                             [b for b in bars if b[0] >= first + 15]),
                            ("後場", am, pm)):
        if box and rest:
            t = breakout(rest, max(b[2] for b in box), min(b[3] for b in box), long_only)
            if t:
                out.append((name, t))
    # 前場: 窓が分からない日は建てない
    box, rest = [b for b in am if b[0] < first + 15], [b for b in am if b[0] >= first + 15]
    if prev_close and box and rest:
        gap = bars[0][1] / prev_close - 1
        t = breakout(rest, max(b[2] for b in box), min(b[3] for b in box), long_only)
        if t and abs(gap) <= GAP_MAX and gap * (1 if t["side"] == "買い" else -1) < GAP_SKIP:
            out.append(("前場", {**t, "reason": t["reason"].replace("大引け", "前場引け")}))
    return out


def simulate(df: pd.DataFrame, start: str, rule: str) -> tuple[list[dict], list[dict]]:
    df = df.dropna(subset=["O", "H", "L", "C"]).copy()
    df["Day"] = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d")
    nav, trades, pc = 100.0, [], prev_closes(df)
    # 設定日の前営業日 = 100 の行を先頭に置く（これがないと、初日の損益が基準に吸収されて消える）
    curve = [{"date": d, "value": nav} for d in sorted(df.loc[df["Day"] < start, "Day"].unique())[-1:]]
    for day, g in df[df["Day"] >= start].groupby("Day"):
        if g["Time"].max() < "15:30":       # 大引けまで揃っていない日は、揃ってから計算する
            print(f"[warn] {day} は大引けの足がないため飛ばします", file=sys.stderr)
            continue
        res = [(name, t) for name, t in day_trades(g, prev_close=pc.get(day)) if name == rule]
        nav *= 1 + sum(WEIGHT * t["ret"] for _, t in res)
        for name, t in res:
            trades.append({"code": CODE, "name": NAME, "side": t["side"], "engine": name,
                           "entry_date": day, "exit_date": day, "pl_pct": round(t["ret"] * 100, 2),
                           "contrib_pct": round(WEIGHT * t["ret"] * 100, 2), "reason": t["reason"]})
        curve.append({"date": day, "value": round(nav, 3)})
    return curve, trades


def daily_returns(df: pd.DataFrame) -> list[dict]:
    """日ごとの損益(%)。売買がない日は空欄。both=上下両方、long=上抜けの買いだけ。"""
    df = df.dropna(subset=["O", "H", "L", "C"]).copy()
    df["Day"] = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d")
    rows, pc = [], prev_closes(df)
    for day, g in df.groupby("Day"):
        if g["Time"].max() < "15:30":
            continue
        row = {"date": day}
        for key, long_only in (("both", False), ("long", True)):
            res = dict(day_trades(g, long_only, pc.get(day)))
            for sid, rule in RULES.items():
                row[f"{sid}_{key}"] = round(res[rule]["ret"] * 100, 4) if rule in res else ""
        rows.append(row)
    return rows


def merged_history(df: pd.DataFrame, start: str) -> list[dict]:
    """設定日より前は保存済みの検証結果(history/kioxia.csv)、設定日以降は今回の計算をつなぐ。"""
    with open(HISTORY, encoding="utf-8") as f:
        past = [r for r in csv.DictReader(f) if r["date"] < start]
    return past + [r for r in daily_returns(df) if r["date"] >= start]


def write_csv(path: Path, rows: list[dict], cols: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    start, out = sys.argv[1], Path(sys.argv[2])
    key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not key:
        sys.exit("JQUANTS_API_KEY が設定されていません")
    import jquantsapi as jq

    frm = (date.fromisoformat(start) - timedelta(days=10)).strftime("%Y%m%d")
    df = jq.ClientV2(api_key=key).get_eq_bars_minute(
        code=CODE + "0", from_yyyymmdd=frm, to_yyyymmdd=date.today().strftime("%Y%m%d"))
    for sid, rule in RULES.items():
        begin = STARTS.get(sid, start)
        hist = merged_history(df, begin)
        write_csv(out / sid / "ledger" / "history.csv",
                  [{"date": r["date"], "both": r[f"{sid}_both"], "long": r[f"{sid}_long"]} for r in hist],
                  ["date", "both", "long"])
        curve, trades = simulate(df, begin, rule)
        if not curve or (curve[-1]["date"] < begin and begin <= hist[-1]["date"]):
            sys.exit("1分足が1日分も取れませんでした")
        write_csv(out / sid / "ledger" / "equity.csv", curve, ["date", "value"])
        write_csv(out / sid / "ledger" / "trades.csv", trades,
                  ["code", "name", "side", "engine", "entry_date", "exit_date", "pl_pct", "contrib_pct", "reason"])
        print(f"キオクシア {rule} {curve[-1]['date']} まで → 口座 {curve[-1]['value']} / 売買 {len(trades)}件")


if __name__ == "__main__":
    main()

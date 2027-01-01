"""戦略リターン・ダッシュボード生成スクリプト

毎日 GitHub Actions で実行し、docs/index.html と docs/data.json を作る。

1. 戦略の一覧と設定日を読む（Notion「株」DB → 読めなければ strategies.json）
2. 各戦略の仮想売買の記録を読む（各戦略リポジトリを sources/<id>/ にチェックアウトしておく）
3. J-Quants で TOPIX を取り、設定日=100 の比較線を作る
4. HTML を書き出す（金額・株数は出さず、%のみ）
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
SOURCES = BASE / "sources"
DOCS = BASE / "docs"
JST = timezone(timedelta(hours=9))

NOTION_DB_ID = "4f8015db-d721-8370-8fe2-8183e0999e28"  # Notion「株」データベース
NOTION_ID_PROP = "ダッシュボードID"
NOTION_DATE_PROP = "日付"


# ---------------------------------------------------------------- 戦略一覧
def load_strategies() -> list[dict]:
    """strategies.json を土台に、Notion の設定日・名前で上書きする。"""
    base = json.loads((BASE / "strategies.json").read_text(encoding="utf-8"))
    token = os.environ.get("NOTION_TOKEN", "").strip()
    if not token:
        print("[info] NOTION_TOKEN なし → strategies.json の設定日を使います", file=sys.stderr)
        return base
    try:
        rows = notion_query(token)
    except Exception as e:  # Notion が読めなくてもダッシュボードは更新する
        print(f"[warn] Notion 読み込み失敗: {e} → strategies.json を使います", file=sys.stderr)
        return base

    by_id = {s["id"]: s for s in base}
    for page in rows:
        props = page.get("properties", {})
        sid = prop_text(props.get(NOTION_ID_PROP))
        if sid not in by_id:
            continue
        s = by_id[sid]
        d = (props.get(NOTION_DATE_PROP) or {}).get("date") or {}
        if d.get("start"):
            s["start_date"] = d["start"][:10]
        s["notion_title"] = prop_text(next((p for p in props.values() if p.get("type") == "title"), None))
    return base


def notion_query(token: str) -> list[dict]:
    out, cursor = [], None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        req = urllib.request.Request(
            f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": "2022-06-28",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
        out += res.get("results", [])
        if not res.get("has_more"):
            return out
        cursor = res.get("next_cursor")


def prop_text(p: dict | None) -> str:
    if not p:
        return ""
    t = p.get("type")
    if t == "select":
        return ((p.get("select") or {}).get("name") or "").strip()
    if t in ("rich_text", "title"):
        return "".join(x.get("plain_text", "") for x in p.get(t, [])).strip()
    return ""


# ---------------------------------------------------------------- 5エンジン（reports/*.json を読む）
def elite_series(src: Path, start: str) -> dict:
    """5エンジンの日次レポートから、設定日=100 の資産推移と売買履歴を作る。

    資金配分は戦略ルールどおり「1枠 = 口座 × レバレッジ ÷ 枠数」。
    決済のたびに損益を口座に反映（複利）、保有中は含み損益を上乗せして表示する。
    """
    reports = []
    for f in sorted((src / "reports").glob("*.json")):
        try:
            reports.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[warn] {f.name} 読めず: {e}", file=sys.stderr)
    reports = sorted({r["data_date"]: r for r in reports}.values(), key=lambda r: r["data_date"])

    equity = 100.0
    curve, trades, opens = [], [], []
    for r in reports:
        d = r["data_date"]
        if d < start:
            continue
        w = float(r.get("leverage", 1.0)) / max(int(r.get("slots", 1)), 1)
        for t in r.get("closed_today", []):
            if t.get("entry_date", "") < start:
                continue
            equity *= 1 + w * float(t["pl_pct"]) / 100
            trades.append(trade_row(t, w, closed=True))
        opens = [p for p in r.get("open_positions", []) if p.get("entry_date", "") >= start]
        unreal = sum(w * float(p.get("pl_pct", 0)) / 100 for p in opens)
        curve.append({"date": d, "value": round(equity * (1 + unreal), 3)})
        last_w = w
    open_rows = [trade_row(p, last_w, closed=False) for p in opens] if curve else []
    return {"curve": curve, "trades": trades, "open": open_rows}


def trade_row(t: dict, w: float, closed: bool) -> dict:
    return {
        "code": t.get("code", ""),
        "name": t.get("name", ""),
        "side": t.get("side", ""),
        "engine": t.get("engine", ""),
        "entry_date": t.get("entry_date", ""),
        "exit_date": t.get("exit_date", "") if closed else "",
        "pl_pct": round(float(t.get("pl_pct", 0)), 2),
        "contrib_pct": round(w * float(t.get("pl_pct", 0)), 2),
        "reason": t.get("exit_reason", "") if closed else "保有中",
    }


# ---------------------------------------------------------------- 共通形式（ledger/equity.csv・trades.csv）
def ledger_series(src: Path, start: str) -> dict:
    """戦略リポジトリが書き出した共通形式の記録を読む（嵐待ち・株探テーマなど）。

    equity.csv は戦略側の設定日=100 で計算済み。ダッシュボードの設定日が後ろなら、その日=100 に掛け直す。
    """
    import csv

    with open(src / "ledger" / "equity.csv", encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))
    rows = [r for r in all_rows if r["date"] >= start]
    before = [r for r in all_rows if r["date"] < start]
    # 基準 = 設定日の直前の営業日の値（TOPIX と同じ）。それがなければ設定日以降の最初の値
    base_row = before[-1] if before else (rows[0] if rows else None)
    base = float(base_row["value"]) / 100 if base_row else 1.0
    curve = [{"date": r["date"], "value": round(float(r["value"]) / base, 3)} for r in rows]
    with open(src / "ledger" / "trades.csv", encoding="utf-8") as f:
        all_t = [r for r in csv.DictReader(f) if r["entry_date"] >= start]
    for t in all_t:
        t["pl_pct"] = float(t["pl_pct"])
        t["contrib_pct"] = float(t["contrib_pct"])
    return {"curve": curve, "history": read_history(src / "ledger" / "history.csv"),
            "trades": [t for t in all_t if t["exit_date"]],
            "open": [t for t in all_t if not t["exit_date"]]}


def read_history(path: Path) -> list[dict]:
    """過去の検証も含む日ごとの損益(%)。ファイルがない戦略は空。"""
    import csv

    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [{"date": r["date"], "both": float(r["both"]) if r["both"] else None,
                 "long": float(r["long"]) if r["long"] else None} for r in csv.DictReader(f)]


ADAPTERS = {"elite_reports": elite_series, "ledger": ledger_series}


# ---------------------------------------------------------------- TOPIX
def topix_closes(start: str) -> dict[str, float]:
    key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not key:
        print("[info] JQUANTS_API_KEY なし → TOPIX 比較なし", file=sys.stderr)
        return {}
    try:
        import jquantsapi as jq

        cli = jq.ClientV2(api_key=key)
        frm = (date.fromisoformat(start) - timedelta(days=10)).strftime("%Y%m%d")
        to = datetime.now(JST).strftime("%Y%m%d")
        df = cli.get_idx_bars_daily_topix(from_yyyymmdd=frm, to_yyyymmdd=to)
        return {str(d)[:10]: float(c) for d, c in zip(df["Date"], df["C"])}
    except Exception as e:
        print(f"[warn] TOPIX 取得失敗: {e}", file=sys.stderr)
        return {}


def topix_on(closes: dict[str, float], start: str, dates: list[str]) -> list[dict]:
    """設定日の前営業日終値 = 100 として、各日付の TOPIX 値を返す。"""
    if not closes or not dates:
        return []
    days = sorted(closes)
    base_day = max((d for d in days if d < start), default=days[0])
    base = closes[base_day]
    return [{"date": d, "value": round(closes[d] / base * 100, 3)} for d in dates if d in closes]


# ---------------------------------------------------------------- まとめ
def with_topix(hist: list[dict], closes: dict[str, float]) -> list[dict]:
    """過去の検証に TOPIX を添える（生の値は出さず、初日=100 に直す）。"""
    base = next((closes[h["date"]] for h in hist if h["date"] in closes), None)
    return [{**h, "topix": round(closes[h["date"]] / base * 100, 3) if h["date"] in closes else None} for h in hist]


def summarize(s: dict, series: dict, tpx: list[dict], closes: dict[str, float]) -> dict:
    curve = series["curve"]
    trades = series["trades"]
    ret = round(curve[-1]["value"] - 100, 2) if curve else None
    tpx_ret = round(tpx[-1]["value"] - 100, 2) if tpx else None
    wins = sum(1 for t in trades if t["pl_pct"] > 0)
    return {
        **{k: s.get(k) for k in ("id", "name", "description", "start_date", "notion_title", "rule_note")},
        "status": "active",
        "as_of": curve[-1]["date"] if curve else None,
        "return_pct": ret,
        "topix_pct": tpx_ret,
        "excess_pct": round(ret - tpx_ret, 2) if ret is not None and tpx_ret is not None else None,
        "n_trades": len(trades),
        "win_rate": round(wins / len(trades) * 100, 1) if trades else None,
        "avg_trade_pct": round(sum(t["pl_pct"] for t in trades) / len(trades), 2) if trades else None,
        "n_open": len(series["open"]),
        "history": with_topix(series.get("history", []), closes),
        "curve": curve,
        "topix": tpx,
        "trades": sorted(trades, key=lambda t: t["exit_date"], reverse=True),
        "open": series["open"],
    }


def main() -> None:
    strategies = load_strategies()
    starts = [s["start_date"] for s in strategies if s.get("start_date")]
    for s in strategies:      # 過去の検証がある戦略は、その初日から TOPIX を取る
        h = read_history(SOURCES / s["id"] / "ledger" / "history.csv")
        if h:
            starts.append(h[0]["date"])
    closes = topix_closes(min(starts)) if starts else {}

    out = []
    for s in strategies:
        adapter = ADAPTERS.get(s.get("adapter", ""))
        src = SOURCES / s["id"]
        if not adapter or not s.get("start_date") or not src.exists():
            out.append({**{k: s.get(k) for k in ("id", "name", "description", "start_date", "notion_title")},
                        "status": "pending"})
            continue
        try:
            series = adapter(src, s["start_date"])
        except Exception as e:  # 1戦略が読めなくても、他の戦略は更新する
            print(f"[warn] {s['id']} の記録を読めず: {e}", file=sys.stderr)
            out.append({**{k: s.get(k) for k in ("id", "name", "description", "start_date", "notion_title")},
                        "status": "pending"})
            continue
        tpx = topix_on(closes, s["start_date"], [p["date"] for p in series["curve"]])
        out.append(summarize(s, series, tpx, closes))

    data = {"generated_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M"), "strategies": out}
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tpl = (BASE / "templates" / "index.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False))
    (DOCS / "index.html").write_text(html, encoding="utf-8")
    (DOCS / ".nojekyll").write_text("")
    for s in out:
        print(f"{s['id']:8s} {s['status']:8s} 設定日={s.get('start_date')} リターン={s.get('return_pct')}% TOPIX={s.get('topix_pct')}%")


if __name__ == "__main__":
    main()

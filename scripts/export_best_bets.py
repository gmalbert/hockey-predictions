"""Publish the NHL Sports Picks Grid contract from a fresh pre-match snapshot."""
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SPORT = "NHL"
MODEL_VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data_files" / "best_bets_today.json"
SRC_PATH = ROOT / "data_files" / "nhl_grid_recommendations.json"
ET = ZoneInfo("America/New_York")
MAX_AGE = timedelta(hours=1)
MIN_EDGE = 0.03

NOTES = {
    "source_unavailable": "No readable fresh NHL recommendation snapshot",
    "feed_unavailable": "ESPN NHL scoreboard unavailable",
    "no_scheduled_games": "No remaining scheduled NHL games today",
    "no_verified_prices": "Scheduled NHL games have no verified two-sided prices",
    "model_unavailable": "NHL team data or model unavailable for priced games",
    "no_qualifying_picks": "No NHL picks met the edge threshold",
    "no_current_recommendations": "NHL recommendations were invalid, expired, or for started games",
}


def _timestamp(raw):
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else None
    except (ValueError, TypeError):
        return None


def _valid(rec, today, now):
    if not isinstance(rec, dict):
        return False
    start = _timestamp(rec.get("game_time"))
    captured = _timestamp(rec.get("quote_captured_at"))
    sportsbook = rec.get("bookmaker")
    odds, edge, prob = (rec.get(key) for key in ("odds", "edge", "confidence"))
    if not (
        start and captured and now - MAX_AGE <= captured <= now < start
        and start.astimezone(ET).date() == today
        and rec.get("game_date") == today.isoformat()
        and rec.get("bet_type") == "Moneyline"
        and isinstance(sportsbook, str) and sportsbook.strip() and sportsbook != "Unknown"
        and rec.get("event_id") and rec.get("game") and rec.get("pick")
        and rec.get("pick") in (rec.get("home_team"), rec.get("away_team"))
        and type(odds) is int and abs(odds) >= 100
        and type(edge) in (int, float) and MIN_EDGE <= edge <= 1
        and type(prob) in (int, float) and 0 <= prob <= 1
    ):
        return False
    implied = (100 if odds > 0 else abs(odds)) / (abs(odds) + 100)
    return math.isclose(edge, prob - implied, rel_tol=0, abs_tol=1e-6)


def export(source, now):
    today = now.astimezone(ET).date()
    if not isinstance(source, dict) or source.get("game_date") != today.isoformat():
        source = {}
    status = source.get("status")
    if not isinstance(status, str) or status not in (NOTES.keys() | {"ok"}):
        status = "source_unavailable"
    bets = []
    seen = set()
    if status == "ok":
        rows = source.get("recommendations")
        for rec in rows if isinstance(rows, list) else []:
            if not _valid(rec, today, now):
                continue
            pair = rec["event_id"], rec["pick"]
            if pair in seen:
                continue
            seen.add(pair)
            bets.append(dict(rec, tier="Elite" if rec["edge"] >= 0.08 else "Strong", line=None))
        if not bets:
            status = "no_current_recommendations"
    meta = dict(sport=SPORT, generated_at=now.isoformat(), model_version=MODEL_VERSION,
                season=str(today.year), status=status, total_bets=len(bets))
    for key in ("upcoming_games", "priced_games", "modeled_games"):
        if type(source.get(key)) is int:
            meta[key] = source[key]
    if status in NOTES:
        meta["notes"] = NOTES[status]
    return {"meta": meta, "bets": bets}


def main():
    try:
        source = json.loads(SRC_PATH.read_text())
    except (OSError, ValueError):
        source = None
    payload = export(source, datetime.now(timezone.utc))
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = OUT_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))
    temp_path.replace(OUT_PATH)
    print(f"[{SPORT}] {payload['meta']['status']}: wrote {len(payload['bets'])} bets -> {OUT_PATH}")


if __name__ == "__main__":
    main()

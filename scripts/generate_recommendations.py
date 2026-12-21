"""Build a fresh, same-day NHL moneyline recommendation snapshot."""
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.api.nhl_client import NHLClient
from src.models.expected_goals import (
    TeamMetrics,
    calculate_expected_goals,
    calculate_expected_goals_with_analytics,
)
from src.models.win_probability import calculate_win_probability

OUT_PATH = ROOT / "data_files" / "nhl_grid_recommendations.json"
ET = ZoneInfo("America/New_York")
MIN_EDGE = 0.03
ESPN_TEAM_ALIASES = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "WAS": "WSH", "UTAH": "UTA"}


def american_odds(raw):
    """ESPN sends signed strings; reject unknown and invalid prices."""
    if type(raw) is int:
        odds = raw
    elif isinstance(raw, str) and re.fullmatch(r"[+-]?\d{3,5}", raw.strip()):
        odds = int(raw)
    else:
        return None
    return odds if abs(odds) >= 100 else None


def implied_probability(odds):
    return (100 if odds > 0 else abs(odds)) / (abs(odds) + 100)


def probability_pair(value):
    return all(isinstance(x, (float, int)) and math.isfinite(x) and 0 <= x <= 1
               for x in value) and math.isclose(sum(value), 1, abs_tol=2e-4)


def _start(value):
    try:
        start = datetime.fromisoformat(value)
        return start if start.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _team_metrics(stats):
    required = (stats.get("goals_for_pg"), stats.get("goals_against_pg")) if stats else ()
    if (not stats or not stats.get("games_played", 0) or not required
            or not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in required)):
        return None
    return TeamMetrics.from_api_response(stats)


def _standings_metrics(payload, today, season, observed_at):
    """Use dated, same-season, regular-season NHL standings for the legacy xG model."""
    stamped = _start(payload.get("standingsDateTimeUtc"))
    if not stamped or stamped > observed_at or stamped.astimezone(ET).date() != today:
        return {}
    result = {}
    for row in payload.get("standings", []):
        if (str(row.get("seasonId")) != season or row.get("gameTypeId") != 2
                or row.get("date") != today.isoformat()):
            continue
        team = (row.get("teamAbbrev") or {}).get("default")
        games, gf, ga = (row.get(k) for k in ("gamesPlayed", "goalFor", "goalAgainst"))
        if not team or any(type(x) is not int or x <= 0 for x in (games, gf, ga)):
            continue
        result[team] = TeamMetrics(team, gf / games, ga / games, 0, 0, 0, 0)
    return result


def generate(client, clock=lambda: datetime.now(timezone.utc)):
    """Return a diagnostic envelope, even when no recommendation is safe."""
    requested_at = clock()
    today = requested_at.astimezone(ET).date()
    result = dict(game_date=today.isoformat(), status="no_scheduled_games",
                  upcoming_games=0, priced_games=0, modeled_games=0, recommendations=[])
    try:
        games = client.get_espn_odds_for_day(today)
    except Exception as exc:
        print(f"[NHL] ESPN scoreboard unavailable: {exc}", file=sys.stderr)
        return result | {"status": "feed_unavailable"}
    captured_at = clock()

    seen = set()
    candidates = []
    for game in games:
        start = _start(game.get("date"))
        home, away = game.get("home_team"), game.get("away_team")
        home = ESPN_TEAM_ALIASES.get(home, home)
        away = ESPN_TEAM_ALIASES.get(away, away)
        event_id = game.get("game_id")
        if (not start or start <= captured_at or start.astimezone(ET).date() != today
                or game.get("status_code") != "STATUS_SCHEDULED"
                or not event_id or event_id in seen or not home or not away or home == away):
            continue
        seen.add(event_id)
        result["upcoming_games"] += 1
        for provider in sorted(game.get("odds", []), key=lambda item: item.get("provider") not in
                               ("DraftKings", "DraftKings Sportsbook")):
            book = provider.get("provider")
            if not isinstance(book, str) or not book.strip() or book == "Unknown":
                continue
            moneyline = provider.get("moneyline") or {}
            prices = [american_odds(moneyline.get(side)) for side in ("home", "away")]
            if None in prices:
                continue
            candidates.append((event_id, start, home, away, book, prices))
            break

    if not seen:
        return result
    result["priced_games"] = len(candidates)
    if not candidates:
        return result | {"status": "no_verified_prices"}

    season_start = today.year if today.month >= 7 else today.year - 1
    season = f"{season_start}{season_start + 1}"
    try:
        analytics = client.get_team_analytics(season=season)
    except Exception as exc:
        print(f"[NHL] Analytics unavailable; using legacy model: {exc}", file=sys.stderr)
        analytics = {}
    standings = None
    summary_unavailable = False
    for event_id, start, home, away, book, prices in candidates:
        try:
            h_metrics = a_metrics = None
            if not summary_unavailable:
                try:
                    h_metrics = _team_metrics(client.get_team_summary(home, season=season))
                    a_metrics = _team_metrics(client.get_team_summary(away, season=season))
                except Exception as exc:
                    print(f"[NHL] Season team summary unavailable: {exc}", file=sys.stderr)
                    summary_unavailable = True
            use_standings = h_metrics is None or a_metrics is None
            if use_standings:
                if standings is None:
                    standings = {}
                    try:
                        data = client.get_standings_for_day(today)
                        standings = _standings_metrics(data, today, season, clock())
                    except Exception as exc:
                        print(f"[NHL] Dated standings unavailable: {exc}", file=sys.stderr)
                h_metrics, a_metrics = standings.get(home), standings.get(away)
                if h_metrics is None or a_metrics is None:
                    raise ValueError("team stats missing")
            if not use_standings and analytics.get(home) and analytics.get(away):
                try:
                    xg = calculate_expected_goals_with_analytics(
                        h_metrics, a_metrics, home_analytics=analytics[home],
                        away_analytics=analytics[away], analytics_weight=0.5)
                    source = "Analytics blend"
                except Exception:
                    xg = calculate_expected_goals(h_metrics, a_metrics)
                    source = "Legacy"
            else:
                xg = calculate_expected_goals(h_metrics, a_metrics)
                source = "Legacy (NHL standings)" if use_standings else "Legacy"
            probs = calculate_win_probability(*xg, max_goals=30)
            pair = probs.home_win, probs.away_win
            if not probability_pair(pair):
                raise ValueError("invalid model probability pair")
        except Exception as exc:
            print(f"[NHL] Withheld {away} @ {home}: {exc}", file=sys.stderr)
            continue
        result["modeled_games"] += 1
        for team, odds, prob in zip((home, away), prices, pair):
            edge = prob - implied_probability(odds)
            if edge < MIN_EDGE:
                continue
            result["recommendations"].append(dict(
                event_id=str(event_id), game_date=today.isoformat(),
                game_time=start.isoformat(), game=f"{away} @ {home}",
                home_team=home, away_team=away, bet_type="Moneyline", pick=team,
                confidence=round(prob, 6), edge=round(edge, 6),
                odds=odds, bookmaker=book, quote_captured_at=captured_at.isoformat(),
                notes=f"{source}; ESPN pre-match observation",
            ))
    status = ("ok" if result["recommendations"] else
              "no_qualifying_picks" if result["modeled_games"] else "model_unavailable")
    return result | {"status": status}


def main():
    result = generate(NHLClient(cache_ttl_minutes=0))
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = OUT_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(result, indent=2, allow_nan=False))
    temp_path.replace(OUT_PATH)
    print(f"[NHL] Recommendation status: {result['status']} "
          f"({result['priced_games']}/{result['upcoming_games']} upcoming games priced)")


if __name__ == "__main__":
    main()

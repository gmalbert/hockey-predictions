"""NHL daily job regression tests. Fixtures do not fetch live data."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import export_best_bets as exporter, generate_recommendations as producer
from src.api.nhl_client import NHLClient

NOW = datetime(2026, 12, 21, 14, tzinfo=timezone.utc)


def event(event_id="one", start="2026-12-22T00:00:00Z",
          status="STATUS_SCHEDULED", home="+124", away="-148"):
    return dict(id=event_id, date=start, status=dict(type=dict(name=status)),
                competitions=[dict(competitors=[
                    dict(homeAway="home", team=dict(abbreviation="TOR")),
                    dict(homeAway="away", team=dict(abbreviation="WSH")),
                ], odds=[dict(provider=dict(name="DraftKings"),
                              moneyline=dict(home={"close": {"odds": home}},
                                             away={"close": {"odds": away}}))])])


class RegressionTest(unittest.TestCase):
    def setup_client(self, *events):
        client = NHLClient.__new__(NHLClient)
        self.addCleanup(patch.stopall)
        fetch = patch.object(client, "_fetch_sync", return_value={"events": events}).start()
        # Match the ESPN collection shape (list).
        fetch.return_value["events"] = list(events)
        summary = patch.object(client, "get_team_summary", return_value=dict(games_played=25, goals_for_pg=3, goals_against_pg=3)).start()
        patch.object(client, "get_team_analytics", return_value={}).start()
        patch.object(producer, "calculate_win_probability", return_value=
                     type("Probabilities", (), {"home_win": .55, "away_win": .45})()).start()
        return client, fetch, summary

    def test_fresh_espn_strings_through_daily_entrypoints(self):
        client, fetch, summary = self.setup_client(event())
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / "input.json", Path(tmp) / "output.json"
            with patch.object(producer, "NHLClient", return_value=client), \
                 patch.object(producer, "generate", side_effect=lambda c:
                              self.generate(c, clock=lambda: NOW)), \
                 patch.object(producer, "OUT_PATH", source):
                producer.main()
            with patch.object(exporter, "SRC_PATH", source), \
                 patch.object(exporter, "OUT_PATH", output), \
                 patch.object(exporter, "datetime", wraps=datetime) as fake_datetime:
                fake_datetime.now.return_value = NOW
                fake_datetime.fromisoformat.side_effect = datetime.fromisoformat
                exporter.main()
            result = json.loads(output.read_text())
        self.assertEqual(result["meta"]["status"], "ok")
        self.assertEqual(result["bets"][0]["odds"], 124)
        self.assertEqual(result["bets"][0]["game_date"], "2026-12-21")
        self.assertEqual(result["bets"][0]["bookmaker"], "DraftKings")
        self.assertEqual(result["bets"][0]["quote_captured_at"], NOW.isoformat())
        self.assertEqual(result["bets"][0]["tier"], "Elite")
        self.assertEqual(summary.call_args.kwargs["season"], "20262027")
        self.assertTrue(fetch.call_args.args[0].endswith("dates=20261221"))
        self.assertEqual(fetch.call_args.kwargs["ttl"].total_seconds(), 0)

    def setUp(self):
        self.generate = producer.generate

    def test_unknown_or_partial_prices_do_not_publish(self):
        client, _, _ = self.setup_client(event(home="OFF"), event(event_id="two", away=None))
        result = producer.generate(client, clock=lambda: NOW)
        self.assertEqual((result["status"], result["upcoming_games"], result["priced_games"]),
                         ("no_verified_prices", 2, 0))
        self.assertEqual(exporter.export(result, NOW)["bets"], [])

    def test_started_unscheduled_and_wrong_eastern_date_are_ignored(self):
        client, _, _ = self.setup_client(
            event(start="2026-12-21T13:59Z"),
            event(event_id="two", status="STATUS_IN_PROGRESS"),
            event(event_id="three", status="STATUS_POSTPONED"),
            event(event_id="four", start="2026-12-22T05:01Z"),
        )
        result = producer.generate(client, clock=lambda: NOW)
        self.assertEqual(result["status"], "no_scheduled_games")

    def test_outage_has_distinct_status(self):
        client, fetch, _ = self.setup_client()
        fetch.side_effect = ConnectionError("fixture outage")
        result = producer.generate(client, clock=lambda: NOW)
        self.assertEqual(exporter.export(result, NOW)["meta"]["status"], "feed_unavailable")

    def test_filters_legacy_expired_or_inconsistent_rows(self):
        client, _, _ = self.setup_client(event())
        result = producer.generate(client, clock=lambda: NOW)
        row = result["recommendations"][0]
        self.assertEqual(exporter.export([row], NOW)["meta"]["status"], "source_unavailable")
        for changed in (
            {"quote_captured_at": "2026-12-21T12:00:00Z"},
            {"quote_captured_at": "2026-12-21T14:00:01Z"},
            {"game_time": "2026-12-21T13:00:00Z"},
            {"odds": True}, {"bookmaker": ""}, {"edge": 0.01}, {"edge": 0.99},
        ):
            with self.subTest(changed=changed):
                out = exporter.export(result | {"recommendations": [row | changed]}, NOW)
                self.assertEqual(out["meta"]["status"], "no_current_recommendations")
                self.assertEqual(out["bets"], [])

    def test_live_standings_fallback_preserves_legacy_model(self):
        client, _, summary = self.setup_client(event())
        summary.side_effect = ConnectionError("Unsupported request (SEASON)")
        def row(team, **updates):
            return dict(teamAbbrev={"default": team}, date="2026-12-21", gameTypeId=2,
                        seasonId=20262027, gamesPlayed=25, goalFor=75, goalAgainst=60) | updates

        standings = dict(standingsDateTimeUtc=NOW.isoformat(),
                         standings=[row("TOR"), row("WSH")])
        with patch.object(client, "get_standings_for_day", return_value=standings):
            result = producer.generate(client, clock=lambda: NOW)
        self.assertEqual(result["status"], "ok")
        self.assertIn("NHL standings", result["recommendations"][0]["notes"])
        for invalid in (standings | {"standingsDateTimeUtc": "2026-12-20T14:00Z"},
                        standings | {"standingsDateTimeUtc": "2026-12-21T14:01Z"},
                        standings | {"standings": [row("TOR"), row("WSH", seasonId=20252026)]}):
            with patch.object(client, "get_standings_for_day", return_value=invalid):
                result = producer.generate(client, clock=lambda: NOW)
            self.assertEqual(result["status"], "model_unavailable")
            self.assertEqual(result["recommendations"], [])

    def test_distinguishes_available_prices_below_threshold(self):
        client, _, _ = self.setup_client(event(home="+105", away="-130"))
        with patch.object(producer, "calculate_win_probability", return_value=
                          type("Probabilities", (), {"home_win": .50, "away_win": .50})()):
            result = producer.generate(client, clock=lambda: NOW)
        self.assertEqual(exporter.export(result, NOW)["meta"]["status"], "no_qualifying_picks")


if __name__ == "__main__":
    unittest.main()

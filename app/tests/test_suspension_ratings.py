import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from constants import ADULT, BLACK, LIGHT, MALE
from extensions import db
from models import Athlete, Division, Event, Match, MatchParticipant, Suspension, Team
from normalize import normalize
from ratings import recompute_all_ratings
from test_db import TestDbMixin


class SuspensionRecomputeTestCase(TestDbMixin, unittest.TestCase):
    @classmethod
    def _seed_data(cls):
        pass

    def test_recompute_preserves_both_suspension_periods_and_rates_gap(self):
        with self.app_module.app.app_context():
            pedro = Athlete(
                name="Pedro Alex dos Santos Pimenta",
                normalized_name=normalize("Pedro Alex dos Santos Pimenta"),
                slug="pedro-pimenta",
            )
            opponent = Athlete(
                name="Opponent", normalized_name="opponent", slug="opponent"
            )
            event = Event(
                name="Suspensions", normalized_name="suspensions", slug="suspensions"
            )
            division = Division(
                gi=False, gender=MALE, age=ADULT, belt=BLACK, weight=LIGHT
            )
            team = Team(name="Team", normalized_name="team")
            db.session.add_all([pedro, opponent, event, division, team])
            db.session.flush()
            for start, end in (
                (datetime(2024, 6, 1), datetime(2025, 7, 12, 23, 59, 59)),
                (datetime(2026, 11, 20), datetime(2027, 1, 19, 23, 59, 59)),
            ):
                db.session.add(
                    Suspension(
                        athlete_name=pedro.name,
                        start_date=start,
                        end_date=end,
                        reason="Anti-doping violation",
                        suspending_org="USADA",
                    )
                )
            matches = []
            for date in (
                datetime(2025, 7, 11),
                datetime(2026, 11, 19, 23, 59, 59),
                datetime(2026, 11, 20),
                datetime(2027, 1, 19, 23, 59, 59),
                datetime(2027, 1, 20),
            ):
                match = Match(
                    event_id=event.id,
                    division_id=division.id,
                    happened_at=date,
                    rated=True,
                    rated_winner_only=False,
                )
                db.session.add(match)
                db.session.flush()
                # Exercise suspension checks on both participant sides.
                competitors = (
                    [pedro, opponent] if len(matches) % 2 == 0 else [opponent, pedro]
                )
                for i, athlete in enumerate(competitors):
                    db.session.add(
                        MatchParticipant(
                            match_id=match.id,
                            athlete_id=athlete.id,
                            team_id=team.id,
                            seed=i + 1,
                            red=i == 0,
                            winner=athlete == pedro,
                            start_rating=2000,
                            end_rating=2010,
                            start_match_count=0,
                            end_match_count=1,
                        )
                    )
                matches.append(match)
            db.session.flush()
            for target in (None, str(pedro.id)):
                recompute_all_ratings(db, gi=False, rerank=False, athlete_id=target)
                self.assertEqual(
                    [match.rated for match in matches],
                    [False, True, False, False, True],
                )
                for match in (matches[0], matches[2], matches[3]):
                    for participant in match.participants:
                        self.assertEqual(
                            participant.start_rating, participant.end_rating
                        )
                        self.assertEqual(
                            participant.start_match_count, participant.end_match_count
                        )
                        self.assertIn("athlete suspended", participant.rating_note)

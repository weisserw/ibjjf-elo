import os
import sys
import unittest
import uuid
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(
    0,
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "scripts")),
)

from extensions import db
from models import (
    Athlete,
    ResultMedal,
    ResultRenameObservation,
    ResultSnapshot,
)
from test_db import TestDbMixin

import get_medals


NEW_FORMAT_HTML = """
<html>
  <body>
    <h4 class="subtitle">BLACK / Adult / Male / Feather</h4>
    <div class="list">
      <div class="athlete-item">
        <div class="position-athlete">1</div>
        <div class="name"><p>Athlete One <span>Team One</span></p></div>
      </div>
    </div>
  </body>
</html>
"""


class ResultMedalScraperTestCase(unittest.TestCase):
    def test_category_tables_accept_current_and_historical_headings(self):
        for heading in ("div", "h3"):
            for url in (
                "https://ibjjf.com/events/3328/results",
                "https://www.ibjjfdb.com/ChampionshipResults/3328/PublicResults",
            ):
                with self.subTest(heading=heading, url=url):
                    html = f"""
                    <div class="academies">
                      <{heading} class="category">Master Male</{heading}>
                      <table><tr><td class="place">1</td>
                        <td class="name">Academy winner</td></tr></table>
                    </div>
                    <div class="col-sm-12 athletes">
                      <{heading} class="category mt-4 mb-3">
                        Male / Master 1 / White / Light Feather (64.00kg)
                      </{heading}>
                      <table class="table">
                        <caption><span class="sr-only">Division</span></caption>
                        <thead><tr><th>Place</th><th>Athlete and academy</th></tr></thead>
                        <tbody>
                          <tr><td class="place">1</td><td class="athlete-academy">
                            <div class="athlete-name">Athlete One</div>
                            <div class="academy-name">Team One</div>
                          </td></tr>
                          <tr><td class="place">3</td><td class="athlete-academy">
                            <div class="athlete-name">Athlete Two</div>
                            <div class="academy-name">Team Two</div>
                          </td></tr>
                          <tr><td class="place">3</td><td class="athlete-academy">
                            <div class="athlete-name">Athlete Three</div>
                            <div class="academy-name">Team Three</div>
                          </td></tr>
                        </tbody>
                      </table>
                    </div>
                    """
                    self.assertEqual(
                        get_medals.parse_result_page(url, html),
                        [
                            (
                                "WHITE / Master 1 / Male / Light Feather",
                                "Athlete One",
                                "Team One",
                                "1",
                            ),
                            (
                                "WHITE / Master 1 / Male / Light Feather",
                                "Athlete Two",
                                "Team Two",
                                "3",
                            ),
                            (
                                "WHITE / Master 1 / Male / Light Feather",
                                "Athlete Three",
                                "Team Three",
                                "3",
                            ),
                        ],
                    )

    def test_unrecognized_markup_remains_a_parse_failure(self):
        with self.assertRaisesRegex(ValueError, "Unrecognized result page markup"):
            get_medals.parse_result_page(
                "https://ibjjf.com/events/1/results", "<html></html>"
            )

    def test_build_result_links_skips_bad_juiz_de_fora_kids_link(self):
        index_html = """
        <a class="event-year-result"
           data-n="Juiz de Fora International Open IBJJF Jiu-Jitsu No-Gi Championship"
           data-y="2026" href="/ChampionshipResults/3342/PublicResults"></a>
        <a class="event-year-result"
           data-n="Juiz de Fora Kids International Open IBJJF Jiu-Jitsu Championship"
           data-y="2026" href="/ChampionshipResults/3342/PublicResults"></a>
        """

        with mock.patch("get_medals.fetch", return_value=index_html):
            links = get_medals.build_result_links(
                source="ibjjf",
                session=mock.Mock(),
                log=lambda _msg: None,
            )

        links_3342 = [
            link
            for link in links
            if get_medals.extract_championship_id(link["url"]) == "3342"
        ]
        self.assertEqual(len(links_3342), 1)
        self.assertEqual(
            links_3342[0]["tournament"],
            "Juiz de Fora International Open IBJJF Jiu-Jitsu No-Gi Championship",
        )

    def test_build_result_links_skips_known_bad_2026_links_to_3328(self):
        index_html = """
        <a class="event-year-result"
           data-n="Jiu-Jitsu CON International" data-y="2026"
           href="/ChampionshipResults/3328/PublicResults"></a>
        <a class="event-year-result"
           data-n="Los Angeles Summer International Open IBJJF Jiu-Jitsu Championship"
           data-y="2026" href="/ChampionshipResults/3328/PublicResults"></a>
        <a class="event-year-result"
           data-n="Masters International IBJJF Jiu-Jitsu Championship - South America"
           data-y="2026" href="/ChampionshipResults/3328/PublicResults"></a>
        """

        with mock.patch("get_medals.fetch", return_value=index_html):
            links = get_medals.build_result_links(
                source="ibjjf",
                session=mock.Mock(),
                log=lambda _msg: None,
            )

        links_3328 = [
            link
            for link in links
            if get_medals.extract_championship_id(link["url"]) == "3328"
        ]
        self.assertEqual(len(links_3328), 1)
        self.assertEqual(
            links_3328[0]["tournament"],
            "Masters International IBJJF Jiu-Jitsu Championship - South America",
        )

    def test_build_result_links_can_target_one_exact_championship(self):
        with mock.patch("get_medals.fetch", return_value="<html></html>"):
            links = get_medals.build_result_links(
                source="ibjjf",
                year="2023",
                championship_id="2354",
                session=mock.Mock(),
                log=lambda _msg: None,
            )

        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["tournament"], "Nacional Open Portugal")
        self.assertEqual(get_medals.extract_championship_id(links[0]["url"]), "2354")

    def test_iter_result_medal_rows_uses_link_metadata_and_stable_id(self):
        links = [
            {
                "tournament": "Test Championship",
                "year": "2026",
                "url": "https://www.ibjjfdb.com/ChampionshipResults/123/PublicResults?lang=en-US",
                "source": "ibjjf",
            }
        ]
        stats = {}

        with mock.patch("get_medals.fetch", return_value=NEW_FORMAT_HTML):
            rows = list(
                get_medals.iter_result_medal_rows(
                    links,
                    session=mock.Mock(),
                    scraped_at="2026-05-27T12:00:00",
                    stats=stats,
                    delay_seconds=0,
                    log=lambda _msg: None,
                )
            )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["event_name"], "Test Championship 2026")
        self.assertEqual(row["event_ibjjf_id"], "123")
        self.assertEqual(row["division"], "BLACK / Adult / Male / Feather")
        self.assertEqual(row["athlete_name"], "Athlete One")
        self.assertEqual(row["team_name"], "Team One")
        self.assertEqual(row["place"], "1")
        self.assertEqual(stats["total_rows"], 1)
        self.assertEqual(str(get_medals.deterministic_id(row)), row["id"])


class ResultMedalUpdateTestCase(TestDbMixin, unittest.TestCase):
    @classmethod
    def _seed_data(cls):
        pass

    def test_insert_new_rows_is_insert_only_and_idempotent(self):
        import update_result_medals

        row_id = uuid.uuid4()
        row = {
            "id": str(row_id),
            "event_name": "Test Championship 2026",
            "event_ibjjf_id": "insert-only-123",
            "division": "black / adult / male / feather",
            "athlete_name": "Athlete One",
            "team_name": "Team One",
            "place": "1",
            "source": "ibjjf",
            "event_url": "https://example.com/results",
            "scraped_at": "2026-05-27T12:00:00",
        }

        with self.app_module.app.app_context():
            inserted, existing = update_result_medals.insert_new_rows(db.session, [row])
            self.assertEqual((inserted, existing), (1, 0))

            inserted, existing = update_result_medals.insert_new_rows(
                db.session, [dict(row, scraped_at="2026-05-28T12:00:00")]
            )
            self.assertEqual((inserted, existing), (0, 1))

            medal = db.session.get(ResultMedal, row_id)
            self.assertIsNotNone(medal)
            self.assertEqual(medal.scraped_at, datetime(2026, 5, 27, 12, 0, 0))

    def test_reconcile_unique_rename_updates_in_place_and_records_evidence(self):
        import update_result_medals

        row_id = uuid.uuid4()
        shared = {
            "event_name": "Test Championship 2026",
            "event_ibjjf_id": "snapshot-rename-123",
            "division": "BLACK / Adult / Male / Feather",
            "team_name": "Team One",
            "place": 1,
            "source": "ibjjf",
            "event_url": "https://example.com/results",
        }
        with self.app_module.app.app_context():
            athlete = Athlete(
                name="Old Name",
                normalized_name="old name",
                slug=f"old-name-{uuid.uuid4().hex[:8]}",
            )
            db.session.add(athlete)
            db.session.add(
                ResultMedal(
                    id=row_id,
                    athlete_name="Old Name",
                    scraped_at=datetime(2026, 5, 27, 12),
                    **shared,
                )
            )
            snapshot = ResultSnapshot(status="candidate", stats={})
            db.session.add(snapshot)
            db.session.commit()
            candidate = {
                **shared,
                "id": str(uuid.uuid4()),
                "athlete_name": "New Name",
                "place": "1",
                "scraped_at": "2026-05-28T12:00:00",
            }

            counts = update_result_medals.reconcile_event(
                db.session, [candidate], snapshot
            )
            db.session.commit()

            self.assertEqual(counts, {"renamed": 1})
            self.assertEqual(
                db.session.get(ResultMedal, row_id).athlete_name, "New Name"
            )
            observation = (
                db.session.query(ResultRenameObservation)
                .filter_by(snapshot_id=snapshot.id)
                .one()
            )
            self.assertEqual(
                (observation.old_name, observation.new_name, observation.status),
                ("Old Name", "New Name", "pending"),
            )
            self.assertEqual(observation.athlete_id, athlete.id)

    def test_dismissed_changes_stay_dismissed_across_snapshots(self):
        import update_result_medals

        with self.app_module.app.app_context():
            for old_names, new_names in [
                (["Q. Teruel"], ["Quentin Joseph Linay Teruel"]),
                (["Old A", "Old B"], ["New A", "New B"]),
            ]:
                with self.subTest(old_names=old_names):
                    shared = {
                        "event_name": "Dismissal Test",
                        "event_ibjjf_id": uuid.uuid4().hex,
                        "division": "BLACK / Adult / Male / Feather",
                        "team_name": "Team",
                        "place": 3,
                        "source": "ibjjf",
                        "event_url": "https://example.com",
                    }
                    medals = [
                        ResultMedal(
                            id=uuid.uuid4(),
                            athlete_name=name,
                            scraped_at=datetime(2026, 5, 27, 12),
                            **shared,
                        )
                        for name in old_names
                    ]
                    db.session.add_all(medals)
                    snapshot = ResultSnapshot(status="candidate", stats={})
                    db.session.add(snapshot)
                    db.session.commit()
                    rows = [
                        {
                            **shared,
                            "id": str(uuid.uuid4()),
                            "athlete_name": name,
                            "scraped_at": "2026-05-28T12:00:00",
                        }
                        for name in new_names
                    ]
                    update_result_medals.reconcile_event(db.session, rows, snapshot)
                    observation = ResultRenameObservation.query.filter_by(
                        snapshot_id=snapshot.id
                    ).one()
                    observation.status = "dismissed"
                    # Replay the old source state, including a unique-slot rename.
                    for medal, name in zip(medals, old_names):
                        medal.athlete_name = name
                    next_snapshot = ResultSnapshot(status="candidate", stats={})
                    db.session.add(next_snapshot)
                    db.session.commit()
                    update_result_medals.reconcile_event(
                        db.session, rows, next_snapshot
                    )
                    self.assertEqual(
                        ResultRenameObservation.query.filter_by(
                            snapshot_id=next_snapshot.id
                        ).count(),
                        0,
                    )
                    self.assertEqual(observation.status, "dismissed")
                    # A different change in the same slot must still be reviewed.
                    rows[0]["athlete_name"] = "Different Athlete"
                    update_result_medals.reconcile_event(
                        db.session, rows, next_snapshot
                    )
                    self.assertEqual(
                        ResultRenameObservation.query.filter_by(
                            snapshot_id=next_snapshot.id, status="pending"
                        ).count(),
                        1,
                    )
                    db.session.commit()

    def test_reconcile_minor_abbreviation_does_not_create_rename_observation(self):
        import update_result_medals

        shared = {
            "event_name": "Minor Privacy Championship 2026",
            "event_ibjjf_id": "snapshot-minor-123",
            "division": "BLUE / Juvenile 1 / Male / Feather",
            "team_name": "Team",
            "place": 1,
            "source": "ibjjf",
            "event_url": "https://example.com",
        }
        with self.app_module.app.app_context():
            row_id = uuid.uuid4()
            db.session.add(
                ResultMedal(
                    id=row_id,
                    athlete_name="Eduardo Cancela Cruz",
                    scraped_at=datetime(2026, 5, 27, 12),
                    **shared,
                )
            )
            snapshot = ResultSnapshot(status="candidate", stats={})
            db.session.add(snapshot)
            db.session.commit()
            candidate = {
                **shared,
                "id": str(uuid.uuid4()),
                "athlete_name": "E. Cruz",
                "place": "1",
                "scraped_at": "2026-05-28T12:00:00",
            }

            counts = update_result_medals.reconcile_event(
                db.session, [candidate], snapshot
            )
            db.session.commit()

            self.assertEqual(counts, {"renamed": 1})
            self.assertEqual(
                db.session.get(ResultMedal, row_id).athlete_name, "E. Cruz"
            )
            self.assertEqual(
                ResultRenameObservation.query.filter_by(
                    snapshot_id=snapshot.id
                ).count(),
                0,
            )

    def test_reconcile_two_bronzes_queues_review_without_mutating_rows(self):
        import update_result_medals

        shared = {
            "event_name": "Bronze Test Championship 2026",
            "event_ibjjf_id": "snapshot-bronze-123",
            "division": "BLACK / Adult / Male / Feather",
            "team_name": "Team",
            "place": 3,
            "source": "ibjjf",
            "event_url": "https://example.com",
        }
        with self.app_module.app.app_context():
            db.session.add_all(
                [
                    ResultMedal(
                        id=uuid.uuid4(),
                        athlete_name=name,
                        scraped_at=datetime(2026, 5, 27, 12),
                        **shared,
                    )
                    for name in ("Old A", "Old B")
                ]
            )
            snapshot = ResultSnapshot(status="candidate", stats={})
            db.session.add(snapshot)
            db.session.commit()
            rows = [
                {
                    **shared,
                    "id": str(uuid.uuid4()),
                    "athlete_name": name,
                    "place": "3",
                    "scraped_at": "2026-05-28T12:00:00",
                }
                for name in ("New A", "New B")
            ]
            counts = update_result_medals.reconcile_event(db.session, rows, snapshot)
            db.session.commit()

            self.assertEqual(counts, {"uncertain": 1})
            self.assertEqual(
                {
                    r.athlete_name
                    for r in db.session.query(ResultMedal).filter_by(
                        event_ibjjf_id="snapshot-bronze-123"
                    )
                },
                {"Old A", "Old B"},
            )
            self.assertEqual(
                db.session.query(ResultRenameObservation)
                .filter_by(snapshot_id=snapshot.id)
                .one()
                .change_type,
                "uncertain",
            )

    def test_reconcile_crowded_slot_with_one_minor_abbreviation_does_not_queue_review(
        self,
    ):
        import update_result_medals

        shared = {
            "event_name": "Crowded Minor Championship 2026",
            "event_ibjjf_id": "snapshot-crowded-minor-123",
            "division": "BLUE / Juvenile 1 / Male / Feather",
            "team_name": "Team",
            "place": 3,
            "source": "ibjjf",
            "event_url": "https://example.com",
        }
        with self.app_module.app.app_context():
            db.session.add_all(
                [
                    ResultMedal(
                        id=uuid.uuid4(),
                        athlete_name=name,
                        scraped_at=datetime(2026, 5, 27, 12),
                        **shared,
                    )
                    for name in (
                        "Bruno Luccas Nefe Carvalho",
                        "João Gabriel da Silva",
                    )
                ]
            )
            snapshot = ResultSnapshot(status="candidate", stats={})
            db.session.add(snapshot)
            db.session.commit()
            rows = [
                {
                    **shared,
                    "id": str(uuid.uuid4()),
                    "athlete_name": name,
                    "place": "3",
                    "scraped_at": "2026-05-28T12:00:00",
                }
                for name in ("Bruno Luccas Nefe Carvalho", "J. Silva")
            ]

            counts = update_result_medals.reconcile_event(db.session, rows, snapshot)
            db.session.commit()

            self.assertEqual(counts, {"unchanged": 1, "renamed": 1})
            self.assertEqual(
                ResultRenameObservation.query.filter_by(
                    snapshot_id=snapshot.id
                ).count(),
                0,
            )

    def test_historical_match_scope_filters_exact_event_id(self):
        import match_historical_medals

        shared = {
            "event_name": "Nacional Open Portugal 2023",
            "division": "BLACK / Adult / Male / Feather",
            "athlete_name": "Scoped Athlete",
            "team_name": "Scoped Team",
            "place": 1,
            "source": "ibjjf",
            "scraped_at": datetime(2026, 9, 2, 12, 0, 0),
        }
        with self.app_module.app.app_context():
            db.session.add_all(
                [
                    ResultMedal(id=uuid.uuid4(), event_ibjjf_id="2354", **shared),
                    ResultMedal(id=uuid.uuid4(), event_ibjjf_id="other", **shared),
                ]
            )
            db.session.flush()

            rows = match_historical_medals.scope_result_medals_query(
                db.session.query(ResultMedal),
                event_name="Nacional Open Portugal 2023",
                event_ibjjf_id="2354",
            ).all()

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].event_ibjjf_id, "2354")

    def test_historical_match_athlete_scan_is_not_identity_mapped(self):
        import match_historical_medals

        athlete_id = uuid.uuid4()
        with self.app_module.app.app_context():
            db.session.add(
                Athlete(
                    id=athlete_id,
                    name="Lightweight Query Athlete",
                    normalized_name="lightweight query athlete",
                    slug=f"lightweight-query-athlete-{athlete_id}",
                )
            )
            db.session.commit()
            db.session.expunge_all()

            rows = (
                match_historical_medals.build_athlete_rows_query(db.session)
                .filter(Athlete.id == athlete_id)
                .all()
            )

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].id, athlete_id)
            self.assertFalse(
                any(
                    isinstance(obj, Athlete) for obj in db.session.identity_map.values()
                )
            )

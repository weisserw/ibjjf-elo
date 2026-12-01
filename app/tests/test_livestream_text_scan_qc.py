import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from livestream_frame_text_scan import TextEventData
from livestream_text_scan_qc import check_match_events


class TextScanQCTestCase(unittest.TestCase):
    def event(self, second, **values):
        return TextEventData(frame_second=second, **values)

    def score(self, **values):
        fields = dict(
            top_points=0,
            top_advantages=0,
            top_penalties=0,
            bottom_points=0,
            bottom_advantages=0,
            bottom_penalties=0,
        )
        fields.update(values)
        return fields

    def participants(self, winner="bottom"):
        return [
            SimpleNamespace(scoreboard_position=side, winner=side == winner)
            for side in ("top", "bottom")
        ]

    def test_winner_tiebreaks_and_timer_requirement(self):
        for score in [
            self.score(top_points=2),
            self.score(top_advantages=1),
            self.score(bottom_penalties=1),
        ]:
            for timer, fails in [("0:00", True), ("1:00", False), (None, False)]:
                events = [
                    self.event(0, **score),
                    self.event(20, timer_state="stopped", timer_value=timer),
                ]
                findings = check_match_events(events, self.participants())
                self.assertEqual(bool(findings), fails)
                self.assertFalse(check_match_events(events, self.participants("top")))

    def test_tied_or_incomplete_scores_are_not_mismatches(self):
        for score in [self.score(), {"top_points": 2}]:
            events = [
                self.event(0, **score),
                self.event(10, timer_state="stopped", timer_value="0:00"),
            ]
            self.assertFalse(check_match_events(events, self.participants()))

    def test_repeated_reversals_but_not_single_correction_or_slow_changes(self):
        for values, step, fails in [
            ([0, 8, 0], 1, False),
            ([0, 8, 0, 8, 0], 1, True),
            ([0, 8, 0, 9, 0], 1, True),
            ([0, 8, 0, 8, 0], 40, False),
            ([0, 2, 4, 6, 8], 1, False),
        ]:
            events = [self.event(i * step, top_points=v) for i, v in enumerate(values)]
            findings = check_match_events(events, [])
            self.assertEqual(bool(findings), fails)
            if fails:
                self.assertEqual(set(findings), set(range(5)))

    def test_sparse_events_do_not_mean_blank(self):
        events = [
            self.event(0, **self.score(), timer_state="running", timer_value="5:00")
        ]
        events += [self.event(i, top_athlete_name="Name") for i in range(1, 10)]
        self.assertFalse(check_match_events(events, []))

    def test_impossible_penalties(self):
        for side in ("top", "bottom"):
            field = side + "_penalties"
            for value in (4, 5, 9):
                with self.subTest(field=field, value=value):
                    events = [self.event(0, **{field: value}), self.event(1)]
                    findings = check_match_events(events, [])
                    self.assertEqual(set(findings), {0} if value > 4 else set())
                    if findings:
                        self.assertIn("Impossible penalties", findings[0][0])

    def test_score_jump_thresholds_in_both_directions(self):
        for side in ("top", "bottom"):
            for kind, threshold in (("points", 10), ("advantages", 4)):
                field = f"{side}_{kind}"
                for delta in (threshold - 1, threshold, threshold + 1):
                    for before, after in ((0, delta), (delta, 0)):
                        with self.subTest(field=field, before=before, after=after):
                            events = [
                                self.event(0, **{field: before}),
                                self.event(
                                    1, timer_state="running", timer_value="4:00"
                                ),
                                self.event(2, **{field: after}),
                                self.event(3),
                            ]
                            findings = check_match_events(events, [])
                            self.assertEqual(
                                set(findings), {2} if delta >= threshold else set()
                            )
                            if findings:
                                self.assertIn("Suspicious score jump", findings[2][0])

    def test_score_jumps_require_a_baseline_and_are_per_athlete(self):
        events = [
            self.event(0, top_points=20, bottom_advantages=8),
            self.event(1, scoreboard_state="blank"),
            self.event(2, top_points=0, bottom_advantages=0),
            self.event(3, top_points=6, bottom_points=6),
            self.event(4, top_advantages=2, bottom_advantages=2),
        ]
        self.assertFalse(check_match_events(events, []))

    def test_repeated_dropouts_and_trailing_blanks(self):
        for kind in ("scoreboard", "timer"):
            visible = "visible" if kind == "scoreboard" else "running"
            events = [
                self.event(
                    0,
                    scoreboard_state="visible",
                    timer_state="running",
                    timer_value="5:00",
                )
            ]
            for i, value in enumerate(["blank", visible, "blank", visible], 1):
                events.append(
                    self.event(
                        i,
                        **{kind + "_state": value},
                        **(
                            {"timer_value": "4:59"}
                            if kind == "timer" and value == visible
                            else {}
                        ),
                    )
                )
            self.assertFalse(check_match_events(events[:3], []))
            self.assertEqual(set(check_match_events(events, [])), {1, 2, 3, 4})
            self.assertFalse(check_match_events(events[:2], []))

    def test_zero_timer_survives_terminal_blanks_and_nonzero_reset_cancels_it(self):
        events = [
            self.event(0, **self.score(top_points=2)),
            self.event(10, timer_state="stopped", timer_value="0:00"),
            self.event(11, scoreboard_state="blank", timer_state="blank"),
        ]
        self.assertTrue(check_match_events(events, self.participants()))
        events.append(self.event(12, timer_state="running", timer_value="5:00"))
        self.assertFalse(check_match_events(events, self.participants()))


if __name__ == "__main__":
    unittest.main()

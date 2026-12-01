"""Quality checks on sparse OCR events, after match associations are final."""

from collections import defaultdict

from livestream_frame_text_scan import SCORE_FIELDS, TextState, apply_event_to_state


FLICKER_WINDOW_SECONDS = 30


def _timer_seconds(value):
    try:
        minutes, seconds = value.split(":")
        return int(minutes) * 60 + int(seconds)
    except (AttributeError, TypeError, ValueError):
        return None


def check_match_events(events, participants):
    """Return event-indexed reasons; small corrections/dropouts are allowed.

    Two complete A/B/A reversals in the same digit within 30 seconds each
    count as flicker. Two visible/blank/visible cycles count as dropouts.
    Missing fields in sparse events are carried forward, never treated as blank.
    """
    reasons = defaultdict(list)
    state = TextState()
    digit_history = {field: [] for field in SCORE_FIELDS}
    reversals = defaultdict(list)
    blank_starts = {}
    recoveries = defaultdict(list)
    final_score = None
    final_timer = None

    def flag(indices, reason):
        for index in indices:
            if reason not in reasons[index]:
                reasons[index].append(reason)

    for index, event in enumerate(events):
        previous = state
        state = apply_event_to_state(state, event)
        timer = _timer_seconds(getattr(event, "timer_value", None))
        if timer is not None:
            final_timer = timer
        if state.scoreboard_state != "blank" and all(
            getattr(state, field) is not None for field in SCORE_FIELDS
        ):
            final_score = (index, state.copy())

        for field in SCORE_FIELDS:
            value = getattr(state, field)
            observed = getattr(event, field, None)
            before = getattr(previous, field)
            if observed is not None:
                label = field.replace("_", " ")
                if field.endswith("_penalties") and observed > 4:
                    flag([index], f"Impossible penalties: {label} is {observed} (> 4).")
                threshold = (
                    10
                    if field.endswith("_points")
                    else 4 if field.endswith("_advantages") else None
                )
                if (
                    threshold is not None
                    and before is not None
                    and getattr(event, "scoreboard_state", None) != "blank"
                    and abs(observed - before) >= threshold
                ):
                    flag(
                        [index],
                        f"Suspicious score jump: {label} changed from {before} to "
                        f"{observed} (difference >= {threshold} in one update).",
                    )
            history = digit_history[field]
            if value is None:
                history.clear()
                continue
            if history and history[-1][0] == value:
                continue
            history.append((value, event.frame_second, index))
            if len(history) >= 3:
                a, b, c = history[-3:]
                if a[0] == c[0] and c[1] - a[1] <= FLICKER_WINDOW_SECONDS:
                    reversals[field].append((a[2], b[2], c[2]))

        for kind in ("scoreboard", "timer"):
            before = getattr(previous, kind + "_state")
            after = getattr(state, kind + "_state")
            # A trailing blank at the end of a match is not a dropout.
            if after == "blank" and before not in (None, "blank"):
                if final_timer != 0:
                    blank_starts[kind] = index
            elif after not in (None, "blank") and before == "blank":
                start = blank_starts.pop(kind, None)
                if start is not None:
                    recoveries[kind].append((start, index))

    for field, cycles in reversals.items():
        # A/B/A/B/A is two returns, while one correction is only one.
        returns = []
        for cycle in cycles:
            if not returns or cycle[0] >= returns[-1][-1]:
                returns.append(cycle)
        if len(returns) >= 2:
            flag(
                [index for cycle in cycles for index in cycle],
                f"Repeated score digit reversals: {field.replace('_', ' ')} "
                f"({len(returns)} returns within {FLICKER_WINDOW_SECONDS}s each).",
            )
    for kind, cycles in recoveries.items():
        if len(cycles) >= 2:
            flag(
                [index for cycle in cycles for index in cycle],
                f"{kind.capitalize()} went blank and returned {len(cycles)} times during the match.",
            )

    if final_timer == 0 and final_score is not None:
        index, score = final_score
        top = (score.top_points, score.top_advantages, -score.top_penalties)
        bottom = (score.bottom_points, score.bottom_advantages, -score.bottom_penalties)
        winners = [p for p in participants if p.winner]
        positions = {p.scoreboard_position for p in participants}
        if top != bottom and len(winners) == 1 and positions == {"top", "bottom"}:
            expected = "top" if top > bottom else "bottom"
            if winners[0].scoreboard_position != expected:
                flag(
                    [index],
                    f"Winner disagrees with the {expected} scoreboard leader at 0:00 (points, advantages, then fewer penalties).",
                )
    return dict(reasons)


def run_text_scan_qc(session, scan_id, events=None):
    """Replace findings, including stale results from previous associations."""
    from models import LivestreamFrameTextEvent, MatchParticipant

    if events is None:
        events = (
            session.query(LivestreamFrameTextEvent)
            .filter_by(scan_id=scan_id)
            .order_by(
                LivestreamFrameTextEvent.frame_second, LivestreamFrameTextEvent.id
            )
            .all()
        )
    groups = defaultdict(list)
    for event in events:
        event.qc_reasons = None
        if event.match_id is not None:
            groups[event.match_id].append(event)
    participants = defaultdict(list)
    if groups:
        for participant in session.query(MatchParticipant).filter(
            MatchParticipant.match_id.in_(groups)
        ):
            participants[participant.match_id].append(participant)
    failed = 0
    for match_id, match_events in groups.items():
        findings = check_match_events(match_events, participants[match_id])
        failed += bool(findings)
        for index, reasons in findings.items():
            match_events[index].qc_reasons = reasons
    return failed

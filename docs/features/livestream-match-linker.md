# Livestream Match Linker

## User-Facing Behavior

The livestream match linker connects completed OCR text-scan events to `Match`
rows. It groups sparse `LivestreamFrameTextEvent` rows into logical match
windows, chooses the most likely scheduled match for each window, and stores:

- `LivestreamFrameTextEvent.match_id` on every linked event in the window.
- `Match.video_start_offset_seconds`.
- `Match.final_match_time_seconds`.
- `Match.final_top_*` and `Match.final_bottom_*` score fields.
- `Match.has_retraction`, set to true when the match-detail score algorithm
  identifies a delayed score, advantage, or penalty retraction, and false when
  no such retraction is present.
- `MatchParticipant.scoreboard_position` as `top` or `bottom`.

Participant positions are inferred from the consensus of sufficiently
confident name pairs OCR observes while the timer is running. If no running
observation is confident enough, the linker falls back to all post-start name
pairs. Pre-start name history remains available for identifying the scheduled
match, but it cannot override a scoreboard-side correction made before the
clock begins. A single stale pair carried across the timer transition also
cannot outweigh repeated running-clock observations; chronological order
breaks a tied vote. Once the initial window stores the positions, continuation
windows do not rewrite them from later OCR noise.

A sparse single-field zero-score misread does not start a new window when the
previous clock was running and the score is restored within five seconds with
consistent names on both sides (at least 70 similarity on each, 90 on one).
This handles the Filip Vukovic / Esentur Arstanbekov regression where a stale
inherited `6:00` timer made a mid-fight zero look like a new start. Explicit
timer or scoreboard transitions, full score resets, different opponents, and
later corrections retain the normal boundary behavior. Match identification
and continuation name thresholds are unchanged.

The Filip / Esentur regression tests use a self-contained synthetic timeline
in `_transient_zero_events()` in `app/tests/test_livestream_match_linking.py`.
The original OCR export was never committed. The reconstruction checks both
complete match linking and the timer, blank, opponent, late-correction, and
full-reset cases that must still split windows.

For older tournaments whose matches contain no parseable mat numbers, candidate
loading automatically switches to mat-less mode for that event. The linker
considers all two-participant, fight-eligible matches covered by the archive's
event and day, then uses OCR names and the expected video time offset to choose
among the wider pool. If any match in the event has a mat number, normal
mat-aware loading remains in effect and individual mat-less rows are excluded.
Mat-less choices require evidence for both scoreboard names because mat order is
not available as supporting evidence. Their candidate gate ignores both the
global match-order cursor and the configured livestream start time. Before a
time calibration exists, the first strong two-name match can link using names
alone. That link establishes the difference between scheduled time-of-day and
video time. Later candidates use their relative scheduled times with a
30-minute tolerance around a rolling median of the five most recent confident
links. This absorbs an inaccurate stream start and gradual schedule drift while
still narrowing the event-wide candidate pool after the first link. The
ordinary mat-aware path keeps its configured stream offset, 20-minute window,
and mat-order cursor. The linker never infers or writes
`Match.match_location` or `Match.fight_number`, so relinking cannot pollute a
later run with backfilled scheduling data.

It can run automatically as the final step of the livestream archive pipeline,
or manually through the admin detail page or CLI.

## Main Code Paths

- `app/livestream_match_linking.py` owns the linking logic.
  - `extract_match_windows()` converts sparse OCR events into `MatchWindow`
    objects.
  - `load_candidates_for_archive()` loads candidate `Match` rows from
    `LiveStream` usages that point at the archive's YouTube video.
  - `choose_match_for_window()`, `choose_active_continuation_for_window()`,
    and `choose_continuation_for_window()` score candidates and handle windows
    that split or continue across OCR resets.
  - `link_completed_text_scan()` is the main write path.
    After final associations are stored it runs `run_text_scan_qc()` from
    `app/livestream_text_scan_qc.py`, replacing per-event quality findings.
    See the [scanner guide](livestream-frame-text-scanner.md) for checks and UI.
  - `clear_livestream_match_links()` removes links and livestream-derived
    match/participant fields for one archive.
  - `analyze_text_scan_links()`, `analyze_candidate_loading()`, and
    `livestream_rows_for_archive()` support CLI diagnostics.
- `app/livestream_frame_text_scan.py`
  - `mark_text_scan_segment_success()` calls `link_completed_text_scan()` by
    default when the whole scan reaches `success`; the admin completion endpoint
    disables that synchronous call before queueing its thread.
  - `replace_segment_events()` clears existing links before replacing events
    for a segment.
- `scripts/link_livestream_matches.py` is the standalone diagnostic and write
  script.
- `docs/workflows/LIVESTREAM_MATCH_LINKING_REGRESSIONS.md` describes how to
  export production OCR spans into regression fixtures.
- `app/tests/test_livestream_match_linking.py` contains the focused unit and
  regression coverage.

## Flow

Automatic pipeline flow:

1. Frame archiver captures cropped scoreboard/timer images.
2. Text scanner OCR creates sparse `LivestreamFrameTextEvent` rows.
3. When the last scan segment completes and scan status becomes `success`,
   the admin worker API commits the OCR result and starts
   `link_completed_text_scan()` in a daemon thread with a fresh application
   context and database session. Direct scanner-library callers retain the
   synchronous behavior by default.

`link_completed_text_scan()`:

1. Resolves either a scan ID, archive ID, or scan object through
   `_scan_from_id()`.
2. Skips unless the text scan status is `success`.
3. Loads events ordered by `frame_second`.
4. Extracts match windows from zero-score starts, running timers, blank
   scoreboards, victory screens, stopped timers, and score changes.
5. Clears prior links for the archive unless running in dry-run mode.
6. Loads candidate matches for the archive's livestream rows. Events with no
   match mat numbers automatically use the broader event/day candidate pool.
7. Scores name history and time alignment to identify the match, rejects a
   new-match choice when a long pre-clock name load is contradicted by repeated
   coherent post-start pairs, locks athlete orientation from confident
   post-start name pairs, tracks used/closed matches, and applies continuation
   fallback for split windows.
8. Writes event links and match summary fields, then returns a summary with
   `linked`, `windows`, `candidates`, and optional `skipped`.

After all windows are linked, the linker evaluates each linked match's complete
event sequence with the match-detail score algorithm and always stores a
non-null `has_retraction` value. Clearing an archive's links resets the field to
null. Existing linked rows can be filled or resumed in committed batches with:

```bash
python3 scripts/backfill_match_has_retraction.py --batch-size 500
```

Successful automatic and manual admin linking does not refresh the homepage
covered-match count. The standalone CLI also leaves that cached count unchanged
when `--commit` is used. Operators refresh it explicitly from either livestream
list page. The count follows linked OCR events to the archive's visible YouTube
URL, so mat-less links contribute without a stored mat number.
Database rows and archive brackets use the same association to expose a timed
YouTube link; this makes their video icon and score-detail control available
without backfilling the mat. Archive visibility is resolved per configured
stream segment using the event schedule and linked source-video offset; a
`hide_all` range remains hidden even when another range of the same YouTube
upload is visible, including for events without match mat numbers.

Full tournament CSV imports also relink every successful text scan whose
archived YouTube video is used by that tournament. This runs after replacement
matches and participants have been flushed and before the import transaction is
committed, so replacing match rows does not require manual relink actions for
every mat and day. Partial-tournament imports do not trigger this relink.

## Admin Pages And APIs

There is no React frontend call path for this feature in `app/frontend`.
The UI is server-rendered Flask admin pages and worker JSON endpoints.

Admin/browser routes:

- `GET/POST /livestream_frame_text_scans`
  - `clear_selected` calls scanner cleanup (`clear_text_scan_events()`), which
    deletes text events, clears match links, and resets eligible scan segments.
- `GET/POST /livestream_frame_text_scans/<archive_id>`
  - `GET` displays scan segments and OCR events.
  - `POST` manually relinks a completed scan with `link_completed_text_scan()`.
  - Linked event rows have a `Swap` action beside the capture links. It flips
    the linked match participants' top/bottom scoreboard positions for the whole
    match, leaving OCR events and final scoreboard values unchanged. Recreating
    match links recalculates positions and can overwrite this manual correction.

Worker/API route involved in automatic linking:

- `POST /api/livestream_frame_archives/worker/text_scan_segments/<segment_id>/complete`
  - Marks a scan segment successful through `mark_text_scan_segment_success()`.
  - If this completes the scan, it commits and returns the OCR result before a
    daemon thread runs linking outside the request path. Linker failures are
    logged and do not make the worker retry an already-stored OCR payload.

Related scan management APIs are documented in
`docs/features/livestream-frame-text-scanner.md`.

## CLI

Run from the repository root:

```bash
python scripts/link_livestream_matches.py <scan_or_archive_id>
```

By default the script is diagnostic only. Use `--commit` to persist links.

Useful flags:

- `--verbose`: print top candidates for each OCR window.
- `--limit`: limit printed windows.
- `--match-id`: focus diagnostics on one match.
- `--around-second`: show windows near a stream second.
- `--candidate-coverage`: print all loaded candidates.
- `--candidate-load-debug`: show include/exclude diagnostics for match loading.
- `--livestream-rows`: show `live_streams` rows for the archive YouTube ID.
- `--skip-choice-debug`: explain why skipped windows did not link.

## Key Data Items

`LivestreamFrameTextEvent` is the OCR event stream:

- Identity/position: `scan_id`, `archive_id`, `scan_segment_id`,
  `capture_segment_id`, `frame_second`.
- Link: nullable `match_id`.
- Score: `top_points`, `top_advantages`, `top_penalties`, `bottom_points`,
  `bottom_advantages`, `bottom_penalties`.
- State: `scoreboard_state`, `timer_state`, `timer_value`.
- Names: top/bottom athlete and team names.

`MatchWindow` is an in-memory group of events:

- `start_second`, `end_second`, and `video_start_offset_seconds`.
- `events`.
- Deduped `top_names` and `bottom_names`.
- Chronological `position_name_pairs` from name-bearing OCR events observed
  after the timer starts, plus the subset observed while the timer is running.
  Running-clock pairs choose the consensus confident orientation, with all
  post-start pairs as a fallback, and chronological order breaks a tied vote.
  The full list also detects repeated contradictory pairs.
- `final_state`, `final_timer_seconds`, and `has_running_timer`.

Final timer selection follows timer transitions rather than carried state. A
stopped event becomes the candidate final clock, but a later running event
clears it. This excludes the pre-match stopped starting value and ordinary
pauses that resume. A final uninterrupted direct or motion-inferred stopped
event supplies the submission clock, while starting/reset clock values remain
excluded.

`Candidate` is an in-memory scheduled match:

- `match`.
- `participants`.
- `stream`.
- `order_index`.
- `expected_start_second`: expected video offset in mat-aware mode, or the
  match's schedule time-of-day coordinate in mat-less mode.
- `matless_mode`, indicating that event/day coverage replaced mat filtering.

`MatchChoice` is an in-memory scoring result:

- `candidate`.
- `top_participant` and `bottom_participant`.
- `score`, `raw_score`, and `time_delta_seconds`.

New matches normally require an adjusted name score of at least `78`. A
candidate exactly at the cursor may use the guarded sequential threshold of
`75` when its immediately preceding candidate was already linked
non-speculatively, both scoreboard sides independently score at least `60`,
and its expected start is within three minutes. The usual eight-point margin
over the next candidate still applies. This lets mat order contribute evidence
without allowing a speculative forward match or one-sided OCR hit to cascade.

Mat-less candidates do not use this sequential exception or speculative
forward-link rollback because their global event order interleaves matches from
different unknown mats. The initial uncalibrated choice and every later choice
must meet the ordinary name threshold and margin and independently support both
scoreboard names. After calibration, choices must also fall within the mat-less
relative-time window.

Pre-start names remain part of the aggregate identity score because they are
often the clearest observations. For new-match selection only, a candidate is
rejected when its names lead the first running clock by at least three minutes,
no complete post-start pair supports both candidate athletes at the existing
side threshold, and at least two coherent complete post-start pairs identify a
different bout. A long delay with confirming names remains valid, and one
contradictory pair is treated as OCR noise. Active-continuation and
continuation-fallback choices do not use this stale-evidence guard.

When this guard rejects the candidate exactly at the schedule cursor, later
windows may recover beyond the normal eight-match lookahead. Recovery remains
active until a new match links and only admits distant candidates whose
post-start name pairs independently support both athletes at the normal name
threshold. This prevents one malformed multi-bout OCR window from starving the
cursor while keeping ordinary forward searches bounded.

Persistent match outputs live on `Match` and `MatchParticipant`:

- `Match.video_start_offset_seconds`.
- `Match.final_match_time_seconds`.
- `Match.final_top_points`, `final_top_advantages`, `final_top_penalties`.
- `Match.final_bottom_points`, `final_bottom_advantages`,
  `final_bottom_penalties`.
- `MatchParticipant.scoreboard_position`.

## Tests To Run

For ordinary linker changes:

```bash
make test
```

Focused iteration target:

```bash
cd app/tests && python3 -m unittest test_livestream_match_linking
```

Use `make test-ocr` only when OCR/parser/image behavior changes. Linker-only
changes should not need OCR tests.

When adding a production regression, follow
`docs/workflows/LIVESTREAM_MATCH_LINKING_REGRESSIONS.md`. The current fixture
directory is:

```text
app/tests/fixtures/livestream_match_linking/
```

Existing real-world fixtures cover stopped score updates, linking until blank
windows, and repeated athlete names split by blank resets. A production
decision-stream reconstruction also covers a stale Millene / Amanda broadcast
graphic followed by repeated Gustavo / Hyago observations. Synthetic
regressions cover a pre-start top/bottom correction, prefer repeated running-
clock position observations over stale timer-transition and stopped-clock
pairs, reject later
continuation-window OCR swaps after positions have been locked, allow a
slightly degraded exact-next match only after a confirmed predecessor, retain
long pre-start delays with confirming or swapped names, and require more than
one coherent contradictory post-start pair before rejecting pre-start names.
They also cover recovery beyond the normal lookahead after a stale rejection
blocks the exact cursor candidate. Mat-less regressions cover automatic mode
selection, no scheduling-field backfill across reruns, mixed-data events staying
mat-aware, initial name-only linking despite a bad configured stream time, and
relative-time calibration that distinguishes otherwise identical rematches.

## Previously Surfaced Issues From Git History

History for `app/livestream_match_linking.py`,
`app/tests/test_livestream_match_linking.py`, and
`scripts/link_livestream_matches.py` is dense with regression fixes. Before
changing heuristics, scan these commits and nearby tests:

- `32c90cc fix matches linking to blank window`
  - Non-cursor matches needed stronger top and bottom name evidence before a
    skipped or blank-ish window could link forward.
- `4f25948 fix more match linking problems`
  - Stopped zero timers, closed matches, cursor rollback, and continuation
    fallback could resurrect or misassign matches.
- `a0fe3fd dont link events after 0:00 timer`
  - Events after a terminal zero timer should not keep attaching to the match.
- `d3b15df fix another linking error`
  - Active continuations should beat duplicate-name rematches when the same
    names reappear before a true boundary.
- `603fad9 add new link window regressions and fix bugs`
  - Added coverage around continuation name matching and window boundary edge
    cases.
- `71958a8 fix another submission / no-submission mistake`
  - Submission/no-submission timer interpretation has affected final window
    extraction.
- `0cc7a34 fix some matches ending link events early`
  - Link windows previously ended too soon around timer/score transitions.
- `8b18599 tweak scoreboard-reset fix`, `432e81c update "zerod-scoreboard"
  fix to actually stop matching events`, and `6bbb685 small fix to maintain
  final score when scoreboard resets`
  - Zeroed scoreboard resets can wrongly erase final scores or keep matching
    events after a match has ended.
- `cdae3b2 fix video start times and tournament start days`
  - Candidate timing depends on event day calculation and livestream start
    times, not just OCR names.
- `892514b better match linking` and `0f822c5 add match linking prototype`
  - Baseline implementation and CLI/debug surface.

Current regression tests show the main risk areas:

- Real OCR fixtures:
  - `test_real_joao_maycon_fixture_links_stopped_score_update`
  - `test_real_atlanta_jasmine_kendra_fixture_links_until_blank`
  - `test_real_nashville_repeated_athletes_split_after_blank_reset`
- Window extraction and final state:
  - `test_extract_match_windows_tracks_final_score_and_submission_timer`
  - `test_zero_score_reset_after_blank_does_not_overwrite_nonzero_final_score`
  - `test_zero_score_correction_without_stopped_timer_does_not_end_window`
  - `test_prestart_names_survive_noisy_early_timer_events`
    - A stopped pre-start row and the first running row with the same opening
      timer stay in one window, preserving stronger names loaded before the
      clock starts even when the running row's OCR is noisy.
- Candidate choice:
  - `test_ambiguous_repeated_athlete_without_bottom_name_is_not_linked`
  - `test_forward_match_with_weak_opponent_side_waits_for_both_names`
  - `test_ambiguous_window_prefers_next_match_in_mat_order`
- Continuations and cursor behavior:
  - `test_over_split_same_match_window_links_as_continuation`
  - `test_duplicate_name_rematch_does_not_steal_active_continuation`
  - `test_closed_match_is_not_resurrected_by_continuation_fallback`
  - `test_time_aligned_match_can_link_beyond_cursor_lookahead`
  - `test_time_aligned_unused_match_can_link_after_cursor_passed_it`
  - `test_out_of_order_forward_link_can_be_reused_when_turn_arrives`

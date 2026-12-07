# Livestream Frame Text Scanner

## User-Facing Behavior

The livestream frame text scanner is the second stage in the livestream video pipeline:

1. The livestream frame archiver captures scoreboard and timer crops from YouTube livestream frames and stores compressed frame batches in S3.
2. The text scanner runs OCR over those archived crops, parses sparse scoreboard/timer/name changes, and stores scan status plus text events in the database.
3. The match linker consumes completed text events to link video windows back to matches.
4. Post-link quality checks flag suspect linked events. The scan list counts distinct
   matches with findings; detail rows are highlighted and show every failure reason.

QC findings are stored in `LivestreamFrameTextEvent.qc_reasons` by
`app/livestream_text_scan_qc.py`. Checks reconstruct sparse state per linked match:

- A decisive scoreboard at an observed final 0:00 must agree with the linked winner:
  points, then advantages, then fewer penalties. Ties and incomplete scores are skipped.
- Two complete A/B/A reversals of the same score digit, each within 30 seconds,
  flag repeated flicker. One correction and ordinary increasing scores are allowed.
- Two blank-and-return cycles of the scoreboard or timer within a match flag
  dropouts. Missing sparse fields and trailing blanks do not count as dropouts.
- A penalty reading above 4 for either athlete flags impossible penalties.
- A single update changing either athlete's points by at least 10 or advantages
  by at least 4 flags a suspicious score jump, including decreases. Comparisons
  use the previous known value; initial readings and readings after a blank
  scoreboard do not have a baseline. Findings highlight the offending update.

Checks run after automatic/manual linking and after swapping linked athletes.
Relinking replaces findings; clearing associations removes them. Existing completed
scans need a relink to populate QC after applying migration `b4c6d8e0f2a3`.
These are review flags and do not reject links or modify OCR readings.

Admins can queue, retry, cancel, clear, inspect, and rescan text-scanning work from the admin app. OCR fixture tests are split from the normal test target because they are slow.

## Main Code Paths

- `app/livestream_frame_text_scan.py` is the scanner state machine. It owns scan queueing, segment claiming, S3 frame-batch reads, sparse event generation, state reconstruction, rescan/reset helpers, status recomputation, and success/error marking.
- `app/livestream_frame_text_ocr.py` is the image parser. It contains fixed-digit scoreboard/timer readers, name OCR support, parser profile selection, OCR engine validation, and `build_parser()`.
- `scripts/scan_livestream_frame_text.py` is the worker CLI. It can claim the next segment from the admin API, rescan a segment, reset an archive from the start, run OCR, and submit events/errors back to the admin API.
- `scripts/livestream_admin_api.py` provides the shared, replay-safe HTTP retry loop used in admin API mode.
- `admin/app.py` contains the admin pages and JSON endpoints for queueing scans and for worker coordination.
- `admin/templates/livestream_frame_text_scans.html` is the scan list/action page.
- `admin/templates/livestream_frame_text_scan_detail.html` shows one archive's scan status, segments, events, livestream usages, and frame-crop download links.
- `.github/workflows/livestream-frame-text-scanner-image.yml` builds and pushes `ghcr.io/weisserw/ibjjf-elo-livestream-frame-text-scanner` from `Dockerfile.livestream-frame-text-scanner`.
- `app/migrations/versions/b2a4d8c9f103_add_livestream_frame_text_scan_tables.py`, `d9a7e4f3c2b1_add_livestream_scoreboard_state.py`, `8c7f2a91e4b3_add_ocr_match_links.py`, and `1c2d3e4f5a6b_move_text_events_to_matches.py` are the relevant schema history.

## Flow

`queue_text_scan()` creates one `LivestreamFrameTextScan` per successful archive and creates scan segments that correspond to archive capture segments. Each queue request records its position, so admin bulk queue actions preserve the dashboard's current sort order (and selected rows preserve their submitted order). `claim_next_text_scan_segment()` uses that recorded queue order before marking the next queued segment as running and incrementing attempts. Pending segments are inert until an explicit queue action changes them to queued, so clearing a scan does not cause the worker to claim its first segment. The worker then:

Queueing, clearing, or resetting an existing text scan also creates scanner segments
for any successful archive capture segments added since the scan was first created.
This keeps the scanner synchronized after an incomplete archive is re-fetched.

Archives marked `is_bad` for having no scoreboard data are excluded from this
dashboard and rejected by queue, retry, reset, rescan, and worker claim paths.
Toggling an archive to bad from the frame archive dashboard clears its match links
and deletes its text scan, including text scan segments and events.

1. Builds a parser with `build_parser(parser_profile, score_engine, name_engine)`.
2. Builds an `S3FrameBatchProvider` for the archive's capture segments.
3. Gets the previous sparse state from `reconstruct_text_state()` when needed.
4. Calls `scan_frame_text_segment()` over the segment's second range.
5. Persists sparse `LivestreamFrameTextEvent` rows with `mark_text_scan_segment_success()` or records `mark_text_scan_segment_error()`.

The scanner emits sparse events, not one row per frame. Score/name/timer changes are compared against the reconstructed state. Running timer tickdown and OCR jitter are intentionally filtered so the database mostly captures meaningful score, state, timer-stop/blank, and name events.

## Admin Pages And APIs

The admin UI for this feature is server-rendered Flask. The templates submit normal forms; there is no React frontend call path for these pages.

Browser/admin routes:

- `GET/POST /livestream_frame_text_scans`
  - The list is paged at 50 rows and has text search for event name/event ID or
    YouTube ID. Status links group pending/cancelled scans and scan-ready archives
    as ready, while archives that have not completed capture are grouped as
    waiting for archive. Capture segments, text scan segment counts, and text
    event counts are loaded only for the current page.
  - Event-date sorting uses descending maximum day number and then descending
    maximum mat number within each event date.
  - `Update Front Page Video Counter` creates a tracked background task and
    redirects to `/tasks/<id>`; scan mutations do not update the count
    automatically.
  - `queue_ready`: queue successful archives that do not already have text scans.
  - `queue_selected`: queue checked archives.
  - `retry_failed`: requeue failed scan segments.
  - `retry_cancelled`: requeue cancelled scan segments.
  - `cancel_queued`: cancel pending/queued scan segments.
  - `clear_selected`: delete text events, clear downstream match links, and leave
    the selected scans' segments pending until they are explicitly queued again.
  - Queue-ready and unselected retry/cancel actions continue to act globally;
    selected actions apply only to checked rows on the current page.
- `GET/POST /livestream_frame_text_scans/<archive_id>`
  - shows archive metadata, scan status/progress, segment status counts, events, livestream usages, and frame-crop links.
  - supports segment/archive rescan actions from the detail page.
- `GET /livestream_frame_text_scans/<archive_id>/events/<event_id>/<crop_variant>`
  - returns the archived scoreboard or timer crop for a text event.

JSON admin routes:

- `POST /api/livestream_frame_text_scans/queue`
  - body: `archive_ids`, optional `parser_profile`, `score_engine`, `name_engine`.
  - queues scans and returns queued scan payloads/counts.
- `POST /api/livestream_frame_text_scans/retry`
  - body: optional `scan_ids`.
  - retries failed segments globally or for selected scans.
- `POST /api/livestream_frame_text_scans/cancel`
  - body: optional `scan_ids`.
  - cancels pending/queued segments globally or for selected scans.

Worker API routes share `WORKER_API_PREFIX = /api/livestream_frame_archives/worker/` and skip normal admin login when authorized with the worker password:

- `POST /api/livestream_frame_archives/worker/text_scan_segments/claim`
- `POST /api/livestream_frame_archives/worker/text_scan_segments/<segment_id>/rescan`
- `POST /api/livestream_frame_archives/worker/archives/<archive_id>/text_scan/reset`
- `POST /api/livestream_frame_archives/worker/text_scan_segments/<segment_id>/complete`
- `GET /api/livestream_frame_archives/worker/text_scan_segments/<segment_id>/initial_state`
- `POST /api/livestream_frame_archives/worker/text_scan_segments/<segment_id>/error`

The remote client retries connection/timeouts and transient HTTP responses
(`429`, `500`, `502`, `503`, `504`) with exponential backoff for the
replay-safe initial-state, completion, and error calls. Claim, rescan, and reset
remain single-attempt because replaying them can assign work, increment attempt
counts, or clear scan state after the first request already succeeded.

When a completion makes the whole scan successful, the endpoint commits the OCR
events and returns before match linking runs. It starts the linker in a daemon
thread with a fresh Flask application context and database session, preventing a
large archive's linking pass from exhausting the synchronous web-worker timeout.
Linker failures are logged without changing the already-persisted OCR completion.

## Key Data Items

- `LivestreamFrameTextScan`
  - One row per archive, unique on `archive_id`.
  - Important fields: `status`, `parser_profile`, `score_engine`, `name_engine`, `total_segment_count`, `processed_segment_count`, `last_processed_second`, `background_task_id`, `last_error`, `started_at`, `completed_at`.
  - Statuses: `pending`, `queued`, `running`, `partial`, `success`, `error`, `cancelled`.
- `LivestreamFrameTextScanSegment`
  - One row per text-scan work unit, tied to a capture segment.
  - Important fields: `scan_id`, `archive_id`, `capture_segment_id`, `start_second`, `end_second`, `status`, `attempt_count`, `event_count`, `last_processed_second`, `background_task_id`, `last_error`, `started_at`, `finished_at`.
  - Statuses: `pending`, `queued`, `running`, `success`, `error`, `cancelled`, `skipped`.
- `LivestreamFrameTextEvent`
  - Sparse OCR event rows for scoreboard/timer/name changes.
  - Score fields: `top_points`, `top_advantages`, `top_penalties`, `bottom_points`, `bottom_advantages`, `bottom_penalties`.
  - State fields: `scoreboard_state`, `timer_state`, `timer_value`, `frame_second`.
  - Name fields: `top_athlete_name`, `top_team_name`, `bottom_athlete_name`, `bottom_team_name`.
  - Provenance fields: `profile_id`, `score_engine`, `name_engine`, `confidence`, `evidence_json`.
  - Timer events inferred from digit motion record their method and source-frame
    details under `evidence_json.timer_state_inference`.
  - Downstream linking uses `match_id`; clearing text events must also clear match links.
- In-memory scan dataclasses in `app/livestream_frame_text_scan.py`
  - `FrameReading`: raw parser output for one frame.
  - `TextState`: reconstructed state before a frame/segment.
  - `TextEventData`: sparse event payload before database persistence.

Default parser settings are `parser_profile="auto"`, `score_engine="fixed_digit"`, and `name_engine="paddle"`. Supported score engines are `none` and `fixed_digit`; supported name engines are `none`, `tesseract`, and `paddle`.

Running countdown ticks remain intentionally sparse: the scanner reads every
archived second but does not persist an event for each decrement. Below one
minute, it uses those per-second readings to compensate for warm/yellow timer
styles that do not visually distinguish running from stopped. Three consecutive
identical readings emit an inferred `stopped` event; a later decrement emits a
`running` event so an ordinary pause is not treated as the match finish. If the
scoreboard becomes blank before three stationary readings are available, a
boundary no more than three seconds after the last valid under-one-minute value
emits a lower-confidence extrapolated stop. Direct stopped readings, including
`0:00`, always take precedence.

Scoreboard digit parsing localizes the rendered two-row, three-column colored grid
before reading its cells. It does not use image-ratio layouts; a crop without a
structurally valid grid is treated as not containing a readable scoreboard. This
keeps scoreboard reading invariant to padding, scaling, and horizontal placement
within an archived crop and prevents background pixels from being interpreted as
digits through a misplaced fallback crop.

Role segmentation compares every pixel to both known bright/muted green, yellow,
and red palettes and assigns a qualifying pixel to exactly one closest role.
Small pieces separated by a short vertical JPEG seam are rejoined
only when they overlap substantially relative to both pieces and the combined
component retains the aspect ratio of a rendered score cell relative to the
width shared by both substantial pieces. Single-scanline horizontal fringes are
trimmed from final cell bounds. Together these checks prevent stray JPEG pixels
at a cell edge from making two stacked rows look like one wider cell. The bounded
three-piece pattern formed by a zero spanning nearly the full width of an
unusually narrow cell is also rejoined: two aligned outer pieces around a thin
same-color counter sliver, with gaps bounded by 50% of the narrower outer piece's
width (at least three pixels) to tolerate compression of the counter. Thin side
fringes may overlap the counter's vertical bounds along its full height, provided
the counter stays between the outer pieces' vertical midpoints. Opposite-side
fringes may also overlap each other's vertical bounds: `score_bad_010_030.jpg`
previously failed this check despite the colored pieces remaining separate.
The counter is identified by its narrow width, so a lower side fringe starting
above it cannot change which piece is treated as the counter.
This repair also includes `score_bad_000_000_2.jpg` and
`score_bad_000_000_3.jpg`, whose bottom penalty cells previously remained split
and caused the whole scoreboard to be classified as blank. A fixed two-scanline
overlap allowance handled the former but failed on the latter. The combined
height limit keeps this repair from crossing the gap between scoreboard rows.
The outer pieces must also have comparable heights, and any overlap must stay
beside the counter's horizontal span. These checks prevent joining a complete
cell to another row or to a short background fragment below the scoreboard.
Diagonal digits such as `2` can instead leave two overlapping background pieces.
Those pieces use the counter repair's 3:1 height-to-width limit; vertically
separated pieces retain the stricter 7:3 limit that rejects stacked rows.
Fragments above the absolute noise threshold can also rejoin when their area is
at most 40% of their neighbor's and they share a substantial horizontal span.
Together these checks recover both penalty digits in `score_bad_012_212.jpg`,
including JPEG recompressions where a diagonal breaks into additional pieces.
Green, yellow, and red components are then detected
independently: no cell edge is inferred from a neighbor and cell widths do not
have to match. A layout is accepted only when the components form one unambiguous
pair of non-overlapping `green, yellow, red` row triples with compatible spans,
gaps, scale, and placement.

Each accepted `ScoreCellRegion` keeps its measured bounds, median background
color, and a filled convex contour mask of the colored cell. Filling the contour
includes white digit holes while excluding rounded exterior corners and gaps.
Digit extraction has one path for both single- and double-digit values: estimate
the pixel's position on the cell-background-to-white line, require a conservative
foreground-side threshold and bounded residual from that line, force every pixel
outside the region mask to background, and classify one or two contained
components. The reader returns no layout, a visible-but-unreadable layout, or six
complete values as distinct public states; it never repairs a cell with exterior
pixels or a second crop.

Timer parsing similarly locates structurally coherent three- or four-digit runs
across the complete timer crop. Candidate digits must have compatible height,
baseline, width, spacing, local display background, and template confidence. The
combined height and baseline confidence must also clear a minimum threshold so
diagonal building-window edges cannot be interpreted as stopped timer digits. The
running/stopped interpretation comes from the foreground and background colors
inside the located display rather than color ratios across the archive crop. The
selected digit boxes are normalized before template classification, so padding,
translation, and moderate scaling do not change the logical timer reading. Crops
without a sufficiently confident timer candidate fail closed as blank.

Warm/yellow digits accept dark red as a local display background, as well
as black and dark blue. `new_timer_0000_4.jpg` previously located all four zeros
but rejected their red background, making recognition depend on dark pixels in
the surrounding video. It now reads as stopped `0:00`; geometry and template
confidence checks still apply. The paired `new_score_1800_200.jpg` already reads
as `18,0,0 / 2,0,0`. At reduced scale,
red compression bridges attach a penalty cell to the display border; a gentler
2x2 opening is tried if the existing 3x3 cleanup cannot recover both rows.
Complementary erosion/dilation anchors preserve the cell's pixel coordinates.

Digit spacing is measured between character centers, with extra space for the
colon, so narrow `1` glyphs do not fail an ink-edge gap limit. Timer templates
include small native raster sizes rather than only larger glyphs resized after
rendering. Green foreground extraction uses connected strong/weak color masks:
dim, less-saturated pixels can complete a stroke only when its component contains
at least six strong green pixels and at least 25% strong pixels. This preserves
compressed strokes without accepting weak green regions by themselves. Existing
layout, background, and reading-confidence checks still apply.

Ordinary athlete-name OCR reuses that exact detected grid. The name column ends at
the left edge of the green score cells, and its top, bottom, row boundary, narrow
line crops, and expanded retry crops are derived from the two detected cell rows.
Padding or offsets therefore move the coordinates without changing their logical
relationship to the scoreboard, while scaling changes retry selection according
to detected row height rather than the full archive crop size. A crop without a
structurally valid grid produces a blank scoreboard and no ordinary athlete or
team names. Victory screens are the narrow exception: one no-layout OCR pass is
accepted only when it contains the expected `Victory` or cropped `ictory` marker.
The retained `score_malformed.jpg` fixture is a malformed pre-match operator layout
and is the negative regression case for this fail-closed behavior.

## Worker CLI

Use `scripts/scan_livestream_frame_text.py` for local or containerized processing.

Common options:

- `--claim-next`: claim one or more queued segments.
- `--max-segments`: how many claimed segments to process, default `1`.
- `--archive-id`: restrict claiming/reset to one archive.
- `--youtube-id`: restrict claiming by YouTube video ID.
- `--segment-id`: rescan one segment.
- `--rescan-from-start --archive-id <uuid>`: reset an archive's text scan and process from the beginning.
- `--parser-profile`, `--score-engine`, `--name-engine`: parser controls.
- `--admin-url`, `--admin-password`: use the admin worker API instead of importing the app locally.
- `--background-task-id`: associate worker updates with an admin background task.

## Tests

Run from the repository root:

- `make test` for normal unit coverage outside the livestream frame text scanner suite.
- `make test-ocr` for livestream frame text scanner changes. The Makefile excludes `test_livestream_frame_text_scan.py` from `make test`; this target sets `RUN_OCR_TESTS=1` and runs the scanner suite, including the slow OCR fixture coverage.

Relevant tests live in `app/tests/test_livestream_frame_text_scan.py`:

- `LivestreamFrameTextScanAlgorithmTestCase`: sparse event generation, timer filtering, name/score change handling, and segment-boundary behavior.
- `LivestreamFrameTextScanDbTestCase`: queue/claim/reset/retry/cancel/clear behavior and S3 frame-batch reading.
- `ScanLivestreamFrameTextAdminApiStateTestCase`: replay-safe client retries and one-shot claim behavior.
- `ScanLivestreamFrameTextWorkerTestCase`: CLI worker behavior and parser/name OCR logic.
- `LivestreamFrameTextOcrFixtureTestCase`: expensive OCR fixture coverage under `app/tests/fixtures/livestream_ocr`.
  `scoreboard_cases.json` explicitly golden-tests all 102 scoreboard/name fixtures
  and is set-equal to the fixture globs. Its coverage includes reviewed cell
  annotations, layout/segmentation contracts, every decimal digit, the malformed
  fail-closed case, and corpus-wide padding, translation, scaling, and JPEG
  invariance. `cases.json` remains the combined parser integration manifest and is
  checked against the score-only manifest. `timer_cases.json` golden-tests every
  timer fixture and is checked against both the fixture filesystem and combined
  parser manifest. All 44 timer fixtures, including blank negatives, are checked
  at original size, with padding, at 0.75x/1.25x scale, and after JPEG compression
  at qualities 75 and 90 (264 readings). Timer coverage also includes a non-digit
  structural negative case.
- `LivestreamFrameTextScanAdminApiTestCase`: admin and worker JSON endpoint behavior.

## Known Historical Issues

Git history shows this area is sensitive to OCR edge cases and workflow/status handling. Before editing, check nearby commits and tests for regressions in these categories:

- Intermittent `8 -> 6` in `score_new_820200.jpg`: two enclosed counters
  above and below the waist resolve a six/nine match to eight when the eight
  template is within 0.05 similarity. The fixture is covered by both public
  parser paths and the full scoreboard transform corpus.
- Score digit ambiguity: historical fixes include `1 -> 3/7`, `3 -> 8`, `5 -> 6`,
  compressed `0 -> 6/9` loop-shape errors, damaged zeroes that resemble an `8`,
  edge-clipped digits, and small two-digit scores. Enclosed-counter and shape
  checks only override a six/nine template match when the zero template is within
  0.05 similarity: compression moves the counter in `new_score_000_930.jpg`
  toward the center, which previously changed its bottom `9` to `0`.
  Both this frame and `new_score_000_020.jpg` are covered by the corpus transforms,
  combined parser manifest, and both public parser paths. The latter reads as
  visible with `0,0,0 / 0,2,0` in the current implementation; its reported stored
  blank result has not been reproduced with the supplied fixture.
  Enclosed-counter and shape
  checks remain part of digit classification. Layout and foreground containment
  now resolve boundary failures structurally: `new_score_210_2200.jpg` retains
  the independently wider bottom green cell containing `22`, while
  `new_score_010_420.jpg` and `new_score_010_420_2.jpg` exclude blue exterior
  pixels at the rounded yellow-cell edge. These three cases are explicit golden
  regressions in `scoreboard_cases.json`.
  The new-scoreboard stopped state also draws a white outline around the red
  penalty cell. Edge-touching foreground components are treated as cell chrome
  so that outline cannot become a spurious leading `1`.
  Narrow penalty cells also use the digit's width-to-height ratio when identifying
  the stem shape of `1`: `score_bad_040_001.jpg` previously read its bottom penalty
  as `3` because the digit exceeded the cell-relative width limit. Its compressed
  top zero also requires the counter-gap allowance described above.
  Compressed narrow `1` glyphs also allow limited ink in the normalized left
  third when a continuous stem spans the lower middle of the glyph. The digit
  must still pass the narrow-width check. This keeps `new_score_1130_000.jpg`
  reading `11,3,0 / 0,0,0` rather than `31,3,0 / 0,0,0`, including scaled
  variants where the compressed `1` instead matched a `7` template.
  In `score_new_310_000.jpg`, the top advantage `1` occupies six columns
  across eleven rows and previously exceeded the narrow-digit aspect cutoff,
  falling through to a `9` template. The aspect allowance now includes that
  raster size while retaining the continuous-stem shape check. The fixture
  reads `3,1,0 / 0,0,0` in the golden transform corpus and parser integration.
  The paired `new_score_1000_000` fixtures retain `10` as well. In the second
  frame's reduced-scale variant, a zero narrowly matches an eight template;
  one centered counter and a near-equal zero template resolve that ambiguity
  before the missing-two-counters check would discard the reading.
- Timer interpretation: previous fixes covered running/stopped mis-detection, blank timers emitting `stopped`, font differences between systems, digit errors, and extra events from clock jitter. Timer geometry is now detected from aligned digit candidates and locally coherent display colors rather than image-ratio search windows or whole-crop color density. Green timer digits take precedence over adjacent white scoreboard text in mixed tight crops so active timers are not mistaken for stopped timers. Dense horizontal foreground rows from video artifacts or timer-frame edges are removed within connected components before digit grouping so crop padding cannot change whether the artifact is recognized.
  Full-height digit fragments separated by a one-pixel JPEG/color-threshold seam are merged before grouping and retained together during classification, preventing clipped zeroes in small timer crops from being interpreted as extra digits.
  Fragment merging requires non-overlapping horizontal bounds: an overlapping
  video component must not swallow the leading `1` in
  `new_timer_stopped_1000.jpg` and turn stopped `10:00` into `0:00`. The timer
  corpus covers this crop at original size, with padding, at two scales, and
  with JPEG recompression.
  Black stopped-timer candidates are clipped to broad red display bounds, preventing dark video outside a tightly cropped timer from joining the leading digit and turning `10:00` into a false `0:00`.
  White stopped-timer digits may appear over the newer dark-burgundy display as
  well as the older dark-blue display; both backgrounds are recognized locally.
  Low-confidence height/baseline alignments are rejected before digit classification, preventing diagonal building windows in `new_timer_blank.jpg` and `new_timer_blank_2.jpg` from becoming false stopped-clock readings.
  The structural-confidence cutoff still permits the small, naturally anti-aliased
  digit-height and baseline variation in `timer_004.jpg` and `timer_951.jpg`;
  those running timers previously fell just below an overly strict cutoff and
  were incorrectly returned as blank.
  Running-digit color segmentation tolerates JPEG chroma loss while requiring
  green to exceed both red and blue. The stricter former green/red threshold
  split low-saturation strokes in `timer_127.jpg`, `timer_312.jpg`, and
  `timer_427.jpg`, causing all three readable running timers to return blank.
  Lowering that threshold alone was insufficient: a scaled `timer_312.jpg` still
  lost a stroke, now recovered by connected weak-pixel support. `timer_111.jpg`
  exposed the ink-edge spacing assumption,
  and `timer_131.jpg` exposed poor small-glyph template confidence. These are
  independent rejection stages; relaxing color alone could not fix all of them.
  Smaller serif timers in `timer_new_0351.jpg` and `timer_new_0459.jpg`
  need a bounded repair for a detached lower stroke of `5`: a small fragment
  near the bottom of a taller digit is connected only when their bounds overlap
  and their ink pixels are close. This happens before
  artifact cleanup, which would otherwise erase the short fragment. Narrow
  glyphs with a continuous middle stem retain their native aspect ratio when
  identifying `1`, preventing normalization from turning them into `3` or `8`.
  Horizontal fragment merging also tolerates a two-pixel compression seam at
  typical digit heights. The structural confidence cutoff remains unchanged;
  both fixtures participate in the full timer transform corpus and parser
  integration cases.
  Adjacent serif fours in `timer_new_0144.jpg` and `timer_new_0344.jpg`
  touch at their crossbars, producing one component too wide for a digit.
  A component roughly two digits wide can be split at a thin central bridge
  confined to the lower-middle crossbar, with full-height ink on both sides.
  Normal layout and template checks still apply. Both fixtures read as running
  `1:44` and `3:44` throughout the timer transform corpus.
  The six additional small-serif fixtures cover warm `0:31`, `0:54`, `0:55`
  and stopped `2:12`, `2:27`, `3:09`. Warm masks now use connected weak-pixel
  support, just as green masks do, and reconnect nearby detached lower strokes
  even when a serif extends laterally. White masks similarly retain dim stroke
  edges connected to a substantial bright core, recovering a split `9` after
  scaling. Thin serif `7` components accept 22% foreground density; layout,
  local-background, and template-confidence checks still apply. All six fixtures are
  included in the transform corpus and combined parser integration manifest.
  `timer_new_0309.jpg` exposed the repair attaching a separate patch of video
  below a complete zero and making its height fail structural alignment. A
  repaired lower stroke must now overlap the main glyph vertically; fragments
  entirely below it cannot attach. Green strokes can extend laterally under
  the same bounded overlap/size/distance rules as warm strokes, recovering the
  detached lower serif of `3` after JPEG recompression. This keeps the earlier
  `timer_312.jpg` background-fragment regression rejected as well.
  `timer_new_stopped_0043.jpg` uses yellow digits over a bright red paused
  display. Warm candidates now accept that local background and classify it
  as stopped when bright red covers at least 12% of the located display box.
  Dark burgundy alone remains compatible with running warm timers. Both new
  fixtures are covered by the transform corpus and parser integration cases.
  The capture worker's default 480p preference dates to June 2026, so repository
  history does not establish a recent capture-resolution change as the cause of
  the October reports.
  Orange and yellow timer digits use one complete warm foreground mask, preventing bright yellow digit sections from being clipped into a low-confidence blank reading. Warm timers on dark displays are treated as running; the text scanner infers stops and resumes from stationary or changing under-one-minute digits. Bright red paused displays instead produce direct stopped readings. The existing direct `0:00` value override is still treated as stopped and takes precedence over inference.
- Name OCR: multiple commits fixed athlete/team line selection, multi-line names, Paddle result parsing, Paddle choosing team names, and clipped/trailing initials.
- Scoreboard visibility: blank scoreboard handling and scoreboard detection have had regressions.
- Worker/admin state: requeue/rescan buttons, clear behavior, missing OCR, Docker dependencies, automatic retry/backoff, error truncation, and livestream queue ordering have all been adjusted.
- Pipeline coupling: a previous change moved text events toward match linkage, and match-linking fixes mention blank windows; clearing or changing events can affect linked matches.

When making behavior changes, prefer adding or tightening focused tests in `app/tests/test_livestream_frame_text_scan.py` before changing OCR heuristics broadly.

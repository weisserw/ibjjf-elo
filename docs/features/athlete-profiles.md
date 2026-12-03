# Athlete Profiles

## User-Facing Behavior

Athlete profiles are end-user pages at `/athlete/:id`. The route parameter can
be either the athlete UUID or the unique `athletes.slug`; most frontend links use
the slug.

The profile page shows identity and biography data, Instagram and BJJ Heroes
links, a profile photo, country flag/note, current rating and belt, rank rows,
upcoming registrations, media coverage, medals, team history, suspension
warnings, rating history, and paginated matches for the selected Gi/No-Gi tab.
An empty match list shows "Loading matches..." while the profile or matches
are loading, then "No matches found" if the completed request has no rows.

Admins can search for athletes, edit per-athlete profile fields, upload profile
photos, manage media coverage links, edit medal places, find/import missing
historical medals, and update match video links. Instagram photo fetching is
implemented in shared photo helpers and the `scripts/get_all_photos.py` batch
script; the current admin edit form stores the Instagram handle and supports
manual photo upload.

## Main Code Paths

Frontend:

- `app/frontend/src/App.tsx` routes `/athlete/:id` to `Athlete`.
- `app/frontend/src/components/Athlete.tsx` owns the profile page. It fetches
  profile data, fetches paginated matches, renders header/profile-photo data,
  rank rows, upcoming registrations, media coverage, medal case, team history,
  suspensions, rating chart, and `DBTableRows` for matches.
- `app/frontend/src/components/Athlete.css` styles the profile header, photo,
  rank/registration blocks, media coverage list, medal case, and mobile layout.

Backend/end-user APIs:

- `app/routes/athletes.py`
  - `_resolve_athlete` accepts UUIDs and slugs.
  - `get_athlete_data` builds the large profile payload.
  - `GET /api/athlete/<id>` returns the profile payload.
  - `GET /api/athletes/ratings` and `POST /api/athletes/batch` expose related
    athlete rating/profile snippets to other screens.
- `app/routes/matches.py` serves `GET /api/matches`, which `Athlete.tsx` uses
  for the profile match table after the profile payload returns the canonical
  athlete UUID.
  The shared `matchesApi` frontend client handles anonymous Turnstile access;
  see [Match API Access](match-access.md) for session limits and configuration.
  Match history is fetched directly without a frontend response cache.
  The match effect waits for the selected profile and page
  reset, depends on canonical athlete identity rather than the profile object,
  and ignores obsolete responses after navigation or tab changes. Profile
  reloads and medal toggles therefore do not trigger duplicate match fetches.
- `app/photos.py` handles S3 clients, Instagram profile-photo scraping,
  profile-photo upload validation, and one-hour presigned public photo URLs.
- `app/models.py` defines `Athlete`, `AthleteMediaCoverage`, `Medal`,
  `AthleteRating`, and related data used by the profile.

Admin:

- `admin/app.py`
  - `/athletes` searches athletes by tokenized normalized name/personal name.
    Below the results, a name input and **Add New Athlete** button create a new
    athlete row with a trimmed name, normalized search fields, and unique slug,
    then redirect to its edit page. Blank names are rejected; athletes sharing
    a name can be created as separate records.
  - `/athlete_edit` updates Instagram handle, personal name, country fields,
    nickname translation, BJJ Heroes link, hidden-name flag, and uploaded
    profile photo.
  - `/athlete_media` adds/updates/deletes athlete media coverage links.
  - `/api/media_title` fetches page titles for media links.
  - `/athlete_matches` and `/update_all_video_links` manage per-match videos.
  - `/athlete_medals`, `/update_all_medals`,
    `/athlete_medals/find_missing`, and
    `/athlete_medals/import_candidates` support medal review/import workflows.
  - `/result_name_changes` lists pending, applied, and dismissed result-snapshot rename
    observations. Admins can bulk-select unambiguous rows and apply them to the
    canonical athlete name, or supply an athlete UUID to resolve an ambiguous
    identity manually; the POST route revalidates every selection.
    All pending rows, including crowded-slot review rows, can be selected for
    dismissal without changing athletes or medals (for example, disqualification
    reallocations or an abbreviated minor name becoming a full name at adulthood).
    Dismissed evidence remains in the Dismissed tab and suppresses the same
    old/new names and change type in the same result slot on future snapshots;
    unrelated slots and different changes remain eligible for review.
    Clear deselects all rows, including manually selected review rows.
- `admin/templates/athlete*.html` renders the athlete search/edit/matches/medals
  and media coverage admin pages.
- `scripts/get_all_photos.py` finds athletes with `instagram_profile` but no
  `profile_image_saved_at`, downloads Instagram profile photos, uploads them to
  S3, and logs failures to `get_all_photos_errors.log`.
- `scripts/get_medals.py`, `scripts/update_result_medals.py`, and
  `scripts/match_historical_medals.py` scrape medal source rows, reconcile
  non-empty events transactionally, and create high-confidence historical
  `medals`. Shared conservative event/slot diffs live in
  `scripts/result_snapshot_pipeline.py`; filesystem snapshots include hashes,
  parse status, scraper version, and a complete/incomplete manifest. For an
  isolated historical event, follow
  `docs/workflows/INCREMENTAL_SINGLE_TOURNAMENT_MEDALS.md`.
- `scripts/audit_result_name_backfill.py` compares the frozen 2013+ result
  table to a separately scraped snapshot and emits import candidates, rename
  evidence and review rows. `scripts/apply_result_name_backfill.py` rechecks
  reviewed candidates against an explicit migrated database target before
  inserting medals. See `docs/workflows/IBJJF_RESULT_BACKFILL_PLAN.md`.

## Frontend APIs

Athlete autocomplete endpoints use prefix full-text search in PostgreSQL and a
LIKE fallback in local SQLite tests. Personal names are always searchable, while
canonical names are searchable only when `hide_full_name` is not true. Searches
exclude athletes whose latest match is in a Teen 1, Teen 2, or Teen 3 division
unless `allow_teen=true`. The latest-match lookup is supported by the covering
`match_participants (athlete_id, match_id)` index.

`Athlete.tsx` calls:

```text
GET /api/athlete/<id>?gi=<true|false>&all_medals=<true|false>
```

- `id` is the route param from `/athlete/:id`; the backend accepts UUID or slug.
- `gi` follows the active Gi/No-Gi tab.
- `all_medals=false` returns earned/valid medals only. `all_medals=true` powers
  the medal-case toggle and includes filtered-out medals too.
- A missing athlete returns `404` with `{ "error": "Athlete not found" }`.

The server-rendered `/athlete/<id>` page also returns an HTTP `404` when the
identifier does not resolve while retaining the normal `index.html` body for
the React application. It returns that response directly rather than raising
Flask's 404 exception, because the application-level 404 handler otherwise
serves the React shell with a successful status.

The profile response shape is:

```ts
interface ResponseData {
  athlete: Athlete;
  eloHistory: Elo[];
  ranks: Rank[];
  registrations: Registration[];
  medals: Medal[];
  teamHistory: TeamHistoryEntry[];
  suspensions: Suspension[];
  mediaCoverage: MediaCoverage[];
}
```

After profile data loads, `Athlete.tsx` calls:

```text
GET /api/matches?gi=<true|false>&athlete_id=<uuid>&page=<page>
```

This returns the shared `DBResults` shape used by the Database view. The profile
match query intentionally uses `athlete_id`, not name, to avoid ambiguity.

Profile interactions can also navigate into other feature surfaces:

- Rank rows update app-context ranking filters.
- Upcoming registrations open bracket/registration context.
- Medal division links open archived brackets when the medal is not
  medals-only/historical and juvenile cutover rules allow it.
- Team history links navigate to `/team/<teamSlug>`.

Admin-only supporting API:

```text
POST /api/media_title
```

`admin/templates/athlete_media.html` calls this with `{ url }` to prefill media
coverage titles. The server limits title fetches with `MAX_MEDIA_TITLE_SCAN_BYTES`.

## Key Data Items

- `Athlete.id`: UUID primary key. Used for database joins, S3 photo keys, and
  profile match lookup.
- `Athlete.slug`: unique, non-null public identifier used in `/athlete/<slug>`
  links.
- `Athlete.name` / `normalized_name`: canonical imported/full name.
  The admin athlete edit form updates both fields in the same transaction, with
  `normalized_name` derived from `normalize(name)`; blank full names are rejected.
- `Athlete.normalized_initial_surname` is an indexed, accent-folded first-initial
  and final-surname-token lookup key. It is backfilled by migration
  `d7e12a6c4b09` and refreshed by ORM inserts and updates. Abbreviated IBJJF
  registration/result names resolve through `app/result_identity.py`; ambiguous
  identities stay unassigned. Profile registrations now include uniquely
  resolved abbreviated Juvenile rows.
- `Athlete.personal_name` / `normalized_personal_name`: display/search name
  usually sourced from Instagram or admin edits.
- `Athlete.pronouns`: optional free-text profile metadata, edited on the admin
  athlete page and returned in the profile API. Non-empty pronouns appear below
  the full-name row (or below the main identity rows when no full-name row is
  shown). Admin edits trim whitespace and store blank values as null.
- `Athlete.hide_full_name`: when true and `personal_name` exists, APIs expose
  the personal name as `name` and suppress `personal_name`.
- `Athlete.instagram_profile`: stored as a bare username. The admin edit route
  strips `https://www.instagram.com/`, trailing `/`, and leading `@`.
- `Athlete.profile_image_saved_at`: timestamp marker that a profile image exists
  in S3. Public URLs are generated per request by `get_public_photo_url`; the URL
  is not stored in the database.
- S3 photo key: `photos/<athlete.id>.jpg` in normal mode and
  `photos-dev/<athlete.id>.jpg` when `DEV=1`. Presigned URLs expire after one
  hour.
- `Athlete.country`, `country_note`, `country_note_pt`: country flag and tooltip
  metadata.
- `Athlete.nickname_translation` and `bjjheroes_link`: optional profile links
  and labels.
- `AthleteRating` / `AthleteRatingAverage`: rank rows and averages used for the
  profile rank table and percentile badges.
- `MatchParticipant`: source for profile Elo/rating history and latest-match
  fallback behavior.
- `RegistrationLinkCompetitor` plus `RegistrationLink`: upcoming event cards and
  provisional belt/team context. Juvenile rows are included when abbreviated
  names resolve uniquely to this profile.
- `ManualPromotions`: applied with registrations and latest match data to derive
  current belt/rating display.
- `Medal`: profile medal case rows. The default view excludes `default_gold`
  medals and only includes medals with a real won match or historical medals
  before December 1, 2024.
- `ResultSnapshot` records each ongoing result refresh and its completion
  status. `ResultMedal.occurrence_key` keeps an unambiguous result slot stable
  when IBJJF changes the displayed athlete or team name. Inactive rows are
  retained as provenance instead of deleted.
- `ResultRenameObservation` stores unique-slot renames and crowded-slot review
  evidence. Unique old-name matches retain their `athlete_id` when detected.
  The admin review page separates pending from applied observations and records
  `applied_at`. It records an already-completed manual rename as applied, but
  does not overwrite a different manual name. Name collisions and
  two-bronze/other crowded slots remain review-only.
  Full-name-to-minor-abbreviation transitions are excluded entirely because
  they are privacy display changes rather than athlete renames.
  For a multi-athlete result slot, unchanged occupants are removed before the
  observation is classified: one remaining old/new pair is a normal rename,
  one-sided differences are additions/removals, and only a many-to-many delta
  remains crowded review evidence.
  The missing-medal admin page also shows snapshot freshness and the pending
  review count.
- `AthleteMediaCoverage`: media list rows. `coverage_type` is constrained to the
  allowed media coverage types in admin code/migrations, and URLs are unique per
  athlete.
- `Suspension`: matched by `Suspension.athlete_name == athlete.name`; medals
  during suspension windows are styled as forfeited.

## Photo Handling

`app/photos.py` has two write paths:

- `save_instagram_profile_photo_to_s3` reads Instagram `og:image`, downloads the
  image if requested, accepts JPEG/PNG content types, uploads via
  `save_profile_photo_to_s3`, and only fills `personal_name` from Instagram when
  the optional `save_name` flag is enabled and the field is currently empty.
- `save_profile_photo_to_s3` validates non-empty bytes, accepts JPEG/PNG magic
  bytes for manual uploads, writes to S3, and updates
  `athlete.profile_image_saved_at`.

Admin manual uploads are capped at 1 MB by `MAX_PROFILE_PHOTO_BYTES`. The admin
template currently advertises JPEG uploads, while the shared helper accepts JPEG
or PNG; check both places if changing allowed formats.

## Tests

Run Python tests from the repository root:

```sh
make test
```

Useful focused test files while editing this feature:

- `app/tests/test_athlete_profile_api.py` for `/api/athlete/<slug>`, profile
  payload shape, medals, media coverage, and not-found behavior. Its rendered
  page 404 test supplies a minimal React shell in memory, so it does not require
  a local frontend build or `app/frontend/dist/index.html`.
- `app/tests/test_athlete_ratings_api.py` for `/api/athletes/ratings` profile
  rating snippets and slug behavior.
- `app/tests/test_athletes_search_api.py` for athlete search/autocomplete
  behavior.
- `app/tests/test_athletes_batch_api.py` for batch athlete lookups,
  hidden-name handling, Instagram profile exposure, and rating fallback logic.
- `app/tests/test_medal_import_lib.py` for the shared historical-medal import
  helpers, including accent-insensitive per-athlete result-name matching.

Do not run `make test-ocr` for athlete-profile-only changes. It is reserved for
OCR/livestream text scan changes.

Frontend/admin visual changes do not have an obvious targeted automated test in
this scan. For those, pair `make test` with manual checks of `/athlete/<slug>`,
the Gi/No-Gi tab, medal toggle, paginated matches, and the relevant admin page.
Do not run the frontend build routinely; `npm run build` in `app/frontend`
rewrites generated SEO snippet files.

## Regression History

Issues that have already surfaced in git history:

- Profile registration lookup must discard abbreviated registrations whose
  initial-and-surname key does not match the athlete before calling
  `resolve_identity`. Filtering only by first initial caused hundreds of
  unrelated registrations and thousands of history queries on some profiles.

- `45a4aac` added slugs to the frontend and backend resolver. Keep UUID fallback
  working, but prefer slug links.
- `ef79856` changed profile matches to use `athlete_id` instead of athlete name
  to avoid wrong match rows for duplicate names.
- `15a0654` added `hide_full_name`; display/search code must use
  `personal_name` carefully when full names are hidden.
- `a224b07` stopped Instagram fetches from automatically overwriting existing
  personal names.
- `291b50d` added manual profile-photo uploads with empty-file, size, format,
  and S3 error handling.
- `a408d45` fixed profile promotion rating bumps by making the bump
  age-aware and default-rating-aware.
- `52fceb7` changed team-name display so upcoming registration teams only
  override the current team in the intended stale/no-recent-competition cases.
- `adc3dfa` fixed registration list links going to the wrong athlete when two
  athletes with the same name had different belts; avoid name-only joins when an
  athlete id is available.
- `a1874db` fixed missing kids medals and an invalid "no matches" message by
  tightening earned-medal criteria around real won matches/no-show matches.
- `137cc19` changed earned medals to include older historical medals before the
  December 1, 2024 cutoff.
- `fb79580` added the all-medals toggle and `all_medals` API parameter.
- `255e873` fixed combined juvenile age divisions for medal bracket links.
- The per-athlete missing-medal search must normalize both the query and the
  distinct `result_medals.athlete_name` values before applying its first/last
  token guard. Filtering the original database column with normalized tokens
  drops accented names such as `Fredson Paixão`.
- Historical matcher event scoping must be applied to the initial distinct-name
  query and to both the alias and fuzzy row queries. Filtering only the name
  index can let a fuzzy candidate pull same-named rows from unrelated events.
- Juvenile result rows can enter automatic and admin medal matching. An
  abbreviated source name must resolve uniquely through the shared resolver;
  otherwise it remains unassigned.
- Missing-medal event scans batch abbreviated-name candidates and their four
  history sources through `result_identity.AbbreviatedIdentityResolver`.
  Previously each result row repeated candidate/history queries, making even
  short admin scan windows expensive. The resolver is read-only and scoped to
  one event date; candidates remain global, with unchanged gender, belt, age,
  and team disambiguation. Do not reuse it across dates or after identity writes.
  Query-count regressions live in `test_result_identity.py` and
  `test_medal_import_lib.py`.
- Result-page URLs on `ibjjfdb.com` can redirect to `ibjjf.com` category/table
  markup. `get_medals.parse_result_page()` must select the parser from returned
  HTML, not the requested URL host; unrecognized markup is a scrape failure.
  `app/tests/test_result_medal_update.py` covers the redirected layout.
- Result category headings can be historical `div.category` elements or current
  `h3.category` headings. Both page detection and row parsing must accept either;
  requiring `div` caused every current page to fail the missing-medals scan.
- Current IBJJF/CBJJ result indexes expose relative `/events/<id>/results`
  links. `get_medals.parse_index_page()` resolves them to absolute URLs, and
  `extract_championship_id()` accepts both that shape and the older
  `/ChampionshipResults/<id>/PublicResults` shape so source de-duplication and
  known-bad-link filtering keep working.
- The historical batch matcher must keep its full athlete scan out of the ORM
  identity map. It commits after athletes with imports; loading every `Athlete`
  ORM object causes each commit to expire the full population and makes a real
  run dramatically slower than its no-commit dry run. Keep the lightweight
  selected-column rows and the non-expiring static caches in place.
- `221a55b` added athlete media coverage, including admin title fetching and
  profile rendering.
- `07776ef` expanded media coverage types and added the Portuguese flag; keep
  frontend union types, admin constants, and migrations in sync.

## Editing Notes

Duplicate athlete maintenance uses `scripts/merge_athletes.py`. The merge moves
medals, match participants, manual promotions, and non-duplicate media coverage;
it clears derived athlete/live ratings and deliberately preserves non-empty
profile metadata. It rejects different IBJJF IDs, shared match rows, conflicting
medal places, and loss of the merge profile's only S3-backed photo. Result-name
duplicate batches are prepared, reviewed, fingerprint-preflighted, and rendered
through the scripts documented in
`docs/workflows/IBJJF_RESULT_DUPLICATE_MERGES_PLAN.md`. Coverage lives in
`app/tests/test_merge_athletes.py`.

Duplicate event maintenance uses `scripts/merge_events.py --keep <uuid>
--merge <uuid>`. It moves matches and medals to the canonical event, keeps the
better placing when the same athlete/division medal exists on both events,
preserves a non-empty IBJJF ID and the non-medals-only state, and deletes the
duplicate in the same transaction. It rejects two different non-empty IBJJF
IDs and supports `--dry-run`. Coverage lives in `app/tests/test_merge_events.py`.
When transferring an IBJJF ID, the merge clears and flushes the duplicate's ID
before assigning it to the canonical event, all within the same transaction.
This avoids a unique-key collision when ORM updates sort the canonical UUID
first and preserves rollback behavior for dry runs.

- Treat `app/routes/athletes.py:get_athlete_data` as the contract owner for the
  profile payload. Update `Athlete.tsx` interfaces and `test_athlete_profile_api`
  together when changing fields.
- Keep slug and UUID resolution compatible in `/api/athlete/<id>`.
- Prefer athlete UUIDs for backend lookups once the profile is resolved.
  Name-based joins are fragile with duplicate names, hidden names, and personal
  names.
- Profile photo display depends on `profile_image_saved_at`, not on S3 object
  discovery. If a photo upload/fetch succeeds, commit the DB session so the
  timestamp is persisted.
- Be careful with Gi/No-Gi state. The same profile component refetches profile
  payload, ratings, medals, and matches when `activeTab` changes.
- Medal display has product-specific filtering. Check earned medals,
  all-medals, historical medals, default-gold medals, no-show matches, juvenile
  archive link rules, and suspension styling when changing medal logic.
- The missing-medals scanner prefers athletes already connected to an event by
  a match or medal. If a full bracket replacement deleted a default-gold
  athlete's only event connection, an exact legal-name scan falls back to the
  global athlete table. A single plausible exact match is automatic; multiple
  plausible exact matches remain ambiguous for admin review.
- Because result sources are reconciled independently, an older source can keep
  an active medal row under a former athlete name. The scanner follows applied
  result-rename observations back to the canonical athlete so a medal already
  imported under the current name is classified as `already_imported`, not
  offered again under the stale name.
- Rating/belt display is shared conceptually with athlete rankings and bracket
  registration rows. Check `docs/features/athlete-rankings.md` before changing
  promotion/default-rating behavior.

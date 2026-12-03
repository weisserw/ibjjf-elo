import os
from datetime import datetime
from flask import Blueprint, request, jsonify
from uuid import UUID
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import aliased, contains_eager
from sqlalchemy.sql import exists
from extensions import db
from models import (
    Athlete,
    MatchParticipant,
    Match,
    Division,
    RegistrationLink,
    Team,
    AthleteRating,
    AthleteRatingAverage,
    ManualPromotions,
    RegistrationLinkCompetitor,
    Medal,
    Event,
    Suspension,
    AthleteMediaCoverage,
)
from normalize import normalize
from result_identity import abbreviated_name_key, initial_surname_key, resolve_identity
from team_name_mapping import load_team_name_mappings, resolve_dupe_team_name
from elo import (
    EloCompetitor,
    AGE_K_FACTOR_MODIFIERS,
    weight_handicaps,
    RATING_VERY_IMMATURE_COUNT,
    belt_order,
    BLACK_PROMOTION_RATING_BUMP,
    COLOR_PROMOTION_RATING_BUMP,
    DEFAULT_RATINGS,
    no_match_strings,
)


from constants import (
    OPEN_CLASS,
    OPEN_CLASS_HEAVY,
    OPEN_CLASS_LIGHT,
    ADULT,
    JUVENILE,
    JUVENILE_1,
    JUVENILE_2,
    MASTER_PREFIX,
    TEEN_1,
    TEEN_2,
    TEEN_3,
    BLACK,
    WHITE,
    BLUE,
)
from photos import get_s3_client, get_public_photo_url

athletes_route = Blueprint("athletes_route", __name__)

MAX_RESULTS = 50
NAVBAR_MAX_RESULTS = 12
YOUTH_AGE_DIVISIONS = {
    TEEN_1,
    TEEN_2,
    TEEN_3,
    JUVENILE,
    JUVENILE_1,
    JUVENILE_2,
}


def _serialize_athlete_suggestion(row):
    if row.hide_full_name and row.personal_name:
        return {
            "slug": row.slug,
            "name": row.personal_name,
            "personal_name": None,
        }
    return {
        "slug": row.slug,
        "name": row.name,
        "personal_name": row.personal_name,
    }


def _parse_gi_flag(raw_gi):
    if raw_gi is None:
        return True
    return raw_gi.lower() == "true"


def _resolve_athlete(identifier):
    try:
        id_uuid = UUID(identifier)
        athlete = Athlete.query.get(id_uuid)
        return athlete, id_uuid
    except ValueError:
        athlete = Athlete.query.filter_by(slug=identifier).first()
        return (athlete, athlete.id) if athlete else (None, None)


def _compute_highest_belt(base_belt, registration_belts, promotion_belts):
    highest_belt = base_belt
    for belt in registration_belts + promotion_belts:
        if highest_belt is None or belt_order.index(belt) > belt_order.index(
            highest_belt
        ):
            highest_belt = belt
    return highest_belt


def _clamp_legacy_team_history_date(happened_at):
    if happened_at is None:
        return None

    if happened_at < datetime(2025, 2, 1):
        return datetime(happened_at.year, 1, 1)

    return happened_at


def _get_athlete_team_history(athlete_id):
    team_events = []
    exact_mappings, glob_mappings = load_team_name_mappings()

    medal_rows = (
        db.session.query(
            Medal.happened_at.label("happened_at"),
            Team.name.label("team_name"),
        )
        .join(Team, Team.id == Medal.team_id)
        .filter(Medal.athlete_id == athlete_id, Team.name.isnot(None), Team.name != "")
        .all()
    )
    for row in medal_rows:
        team_name = (row.team_name or "").strip()
        if not team_name:
            continue
        team_name = resolve_dupe_team_name(team_name, exact_mappings, glob_mappings)
        team_events.append(
            {
                "date": _clamp_legacy_team_history_date(row.happened_at),
                "team_name": team_name,
            }
        )

    match_rows = (
        db.session.query(
            Match.happened_at.label("happened_at"),
            Team.name.label("team_name"),
        )
        .select_from(MatchParticipant)
        .join(Match, Match.id == MatchParticipant.match_id)
        .join(Team, Team.id == MatchParticipant.team_id)
        .filter(
            MatchParticipant.athlete_id == athlete_id,
            Team.name.isnot(None),
            Team.name != "",
        )
        .all()
    )
    for row in match_rows:
        team_name = (row.team_name or "").strip()
        if not team_name:
            continue
        team_name = resolve_dupe_team_name(team_name, exact_mappings, glob_mappings)
        team_events.append(
            {
                "date": _clamp_legacy_team_history_date(row.happened_at),
                "team_name": team_name,
            }
        )

    sorted_team_events = sorted(
        team_events,
        key=lambda row: row["date"],
    )

    # Group teams by clamped date, preserving first appearance order.
    teams_by_date = {}
    ordered_dates = []

    for row in sorted_team_events:
        event_date = row["date"]
        if event_date is None:
            continue
        date_key = event_date.strftime("%Y-%m-%d")
        if date_key not in teams_by_date:
            teams_by_date[date_key] = []
            ordered_dates.append(date_key)
        teams_by_date[date_key].append(row["team_name"])

    # Per date bucket, keep all unique teams in original order.
    unique_teams_by_date = {}
    for date_key in ordered_dates:
        seen = set()
        unique_teams = []
        for team_name in teams_by_date[date_key]:
            if team_name in seen:
                continue
            seen.add(team_name)
            unique_teams.append(team_name)
        unique_teams_by_date[date_key] = unique_teams

    team_set_by_date = {
        date_key: set(unique_teams_by_date[date_key]) for date_key in ordered_dates
    }

    def _team_priority(in_prev, in_next):
        if in_prev and not in_next:
            return 0
        if in_prev and in_next:
            return 0
        if not in_prev and not in_next:
            return 1
        return 2

    # Reorder each date bucket using neighboring date membership as signal.
    reordered_teams_by_date = {}
    for idx, date_key in enumerate(ordered_dates):
        prev_teams = team_set_by_date[ordered_dates[idx - 1]] if idx > 0 else set()
        next_teams = (
            team_set_by_date[ordered_dates[idx + 1]]
            if idx < len(ordered_dates) - 1
            else set()
        )
        unique_teams = unique_teams_by_date[date_key]
        indexed_teams = list(enumerate(unique_teams))
        ranked_teams = sorted(
            indexed_teams,
            key=lambda item: (
                _team_priority(
                    item[1] in prev_teams,
                    item[1] in next_teams,
                ),
                item[0],
            ),
        )
        reordered_teams_by_date[date_key] = [team_name for _, team_name in ranked_teams]

    flattened_history = []
    for date_key in ordered_dates:
        for team_name in reordered_teams_by_date[date_key]:
            flattened_history.append(
                {
                    "date": date_key,
                    "team_name": team_name,
                }
            )

    # Only remove adjacent duplicates across the flattened timeline.
    team_history = []
    last_team_name = None
    for row in flattened_history:
        current_team_name = row["team_name"]
        if current_team_name == last_team_name:
            continue
        team_history.append(row)
        last_team_name = current_team_name

    team_history.reverse()
    return team_history


def _apply_promotion_rating_bump(rating, from_belt, to_belt, age):
    if rating is None or not from_belt or not to_belt or from_belt == to_belt:
        return rating

    if from_belt == WHITE and to_belt == BLUE:
        belt_diff = 1  # special case to skip kids belts
    else:
        belt_diff = belt_order.index(to_belt) - belt_order.index(from_belt)
    if belt_diff == 1:
        if to_belt == BLACK:
            return rating + BLACK_PROMOTION_RATING_BUMP
        return rating + COLOR_PROMOTION_RATING_BUMP

    # return default rating for rank / age
    ret = DEFAULT_RATINGS.get(to_belt, {}).get(age, rating)
    return ret


def _won_real_match_exists():
    # Correlated EXISTS: athlete won a match in the medal's event/division
    # where neither participant was marked as a no-show / withdraw / overweight.
    mp_winner = aliased(MatchParticipant)
    mp_no_show = aliased(MatchParticipant)
    return (
        db.session.query(Match)
        .join(mp_winner, mp_winner.match_id == Match.id)
        .filter(
            Match.event_id == Medal.event_id,
            Match.division_id == Medal.division_id,
            mp_winner.athlete_id == Medal.athlete_id,
            mp_winner.winner == True,
            ~(
                db.session.query(mp_no_show)
                .filter(
                    mp_no_show.match_id == Match.id,
                    or_(*[mp_no_show.note.contains(s) for s in no_match_strings]),
                )
                .exists()
            ),
        )
        .exists()
    )


def get_athlete_data(
    identifier, gi_param=None, all_medals=False, include_photo_url=True
):
    athlete, id_uuid = _resolve_athlete(identifier)
    if not athlete:
        return None

    gi = _parse_gi_flag(gi_param)

    # load elo over time data
    elo_history = [
        {
            "date": mp.match.happened_at.strftime("%Y-%m-%d"),
            "team": mp.team.name,
            "belt": mp.match.division.belt,
            "age": mp.match.division.age,
            "Rating": round(mp.end_rating) if mp.end_rating is not None else None,
        }
        for mp in (
            db.session.query(MatchParticipant)
            .join(Match)
            .join(Division)
            .join(Team)
            .options(
                contains_eager(MatchParticipant.match).contains_eager(Match.division),
                contains_eager(MatchParticipant.team),
            )
            .filter(Division.gi == gi)
            .filter(MatchParticipant.athlete_id == athlete.id)
            .filter(MatchParticipant.end_rating != 0)
            .order_by(Match.happened_at)
            .all()
        )
    ]

    team_name = None
    if len(elo_history):
        team_name = elo_history[-1]["team"]

    # remove duplicates keeping the latest rating for each date
    unique_elo_history = []
    last_date = None
    for entry in elo_history:
        if entry["date"] != last_date:
            unique_elo_history.append(entry)
            last_date = entry["date"]
        else:
            unique_elo_history[-1]["Rating"] = entry["Rating"]

    # remove any dates where elo didn't change
    filtered_elo_history = []
    last_rating = None
    for entry in unique_elo_history:
        if entry["Rating"] != last_rating:
            filtered_elo_history.append(entry)
            last_rating = entry["Rating"]

    # load all ranks
    ranks = [
        {
            "rank": r.rank,
            "rating": round(r.rating),
            "percentile": r.percentile,
            "age": r.age,
            "belt": r.belt,
            "weight": r.weight,
            "gender": r.gender,
            "avg_rating": round(r.avg_rating),
        }
        for r in (
            db.session.query(
                AthleteRating.rank,
                AthleteRating.rating,
                AthleteRating.percentile,
                AthleteRating.age,
                AthleteRating.belt,
                AthleteRating.weight,
                AthleteRating.gender,
                AthleteRatingAverage.avg_rating,
            )
            .join(
                AthleteRatingAverage,
                and_(
                    AthleteRatingAverage.gender == AthleteRating.gender,
                    AthleteRatingAverage.gi == AthleteRating.gi,
                    AthleteRatingAverage.age == AthleteRating.age,
                    AthleteRatingAverage.belt == AthleteRating.belt,
                    AthleteRatingAverage.weight == AthleteRating.weight,
                    AthleteRatingAverage.gender == AthleteRating.gender,
                ),
            )
            .filter(AthleteRating.athlete_id == id_uuid)
            .filter(AthleteRating.gi == gi)
            .filter(AthleteRating.match_count > RATING_VERY_IMMATURE_COUNT)
            .filter(AthleteRating.rank.isnot(None))
        )
    ]

    athlete_has_adult_or_master_history = (
        db.session.query(MatchParticipant.id)
        .join(Match)
        .join(Division)
        .filter(MatchParticipant.athlete_id == athlete.id)
        .filter(or_(Division.age == ADULT, Division.age.like(f"{MASTER_PREFIX}%")))
        .first()
        is not None
    )

    # load registrations and manual promotions
    registrations_query = (
        db.session.query(
            RegistrationLinkCompetitor.athlete_name,
            RegistrationLinkCompetitor.team_name,
            RegistrationLink.name,
            RegistrationLink.event_start_date,
            RegistrationLink.event_end_date,
            RegistrationLink.link,
            RegistrationLink.event_id,
            Division.belt,
            Division.age,
            Division.gender,
            Division.weight,
        )
        .select_from(RegistrationLinkCompetitor)
        .join(
            RegistrationLink,
            RegistrationLinkCompetitor.registration_link_id == RegistrationLink.id,
        )
        .join(Division, RegistrationLinkCompetitor.division_id == Division.id)
        .filter(
            or_(
                RegistrationLinkCompetitor.athlete_name == athlete.name,
                RegistrationLinkCompetitor.athlete_name.like(
                    f"{normalize(athlete.name)[:1].upper()}.%"
                ),
            ),
            RegistrationLink.event_end_date >= datetime.now(),
        )
    )
    if athlete_has_adult_or_master_history:
        registrations_query = registrations_query.filter(
            ~Division.age.in_(YOUTH_AGE_DIVISIONS)
        )
    registrations = registrations_query.order_by(
        RegistrationLink.event_start_date,
        RegistrationLink.name,
    ).all()
    athlete_initial_surname = athlete.normalized_initial_surname or initial_surname_key(
        athlete.name
    )
    registrations = [
        row
        for row in registrations
        if row.athlete_name == athlete.name
        or abbreviated_name_key(row.athlete_name) == athlete_initial_surname
    ]
    matched_registrations = []
    resolution_cache = {}
    for row in registrations:
        resolution_key = (
            row.athlete_name,
            row.gender,
            row.belt,
            row.age,
            row.team_name,
            row.event_start_date,
        )
        resolution = resolution_cache.get(resolution_key)
        if resolution is None:
            resolution = resolve_identity(
                db.session,
                row.athlete_name,
                gender=row.gender,
                belt=row.belt,
                age=row.age,
                team=row.team_name,
                when=row.event_start_date,
            )
            resolution_cache[resolution_key] = resolution
        if resolution.status == "matched" and resolution.athlete.id == athlete.id:
            matched_registrations.append(row)
    registrations = matched_registrations
    promotions = (
        db.session.query(ManualPromotions)
        .filter(ManualPromotions.athlete_id == id_uuid)
        .all()
    )

    def filter_registrations(r, belt):
        if belt and belt in belt_order:
            current_belt_index = belt_order.index(belt)
            return [
                reg
                for reg in r
                if reg.belt in belt_order
                and belt_order.index(reg.belt) >= current_belt_index
            ]
        return r

    # if they have ranks, use the belt and rating from there
    if len(ranks):
        rating = ranks[0]["rating"]
        highest_belt = ranks[0]["belt"]

        filtered_registrations = filter_registrations(registrations, highest_belt)
    else:
        # determine highest belt from matches, registrations, and promotions
        highest_belt = None

        # need to query both gi and no-gi since belt is independent of gi
        mp = (
            db.session.query(Division.belt)
            .select_from(MatchParticipant)
            .join(Match)
            .join(Division)
            .join(Team)
            .filter(MatchParticipant.athlete_id == athlete.id)
            .order_by(Match.happened_at.desc())
            .first()
        )
        if mp:
            highest_belt = mp.belt
        registration_belts = [reg.belt for reg in registrations]
        promotion_belts = [promo.belt for promo in promotions]
        highest_belt = _compute_highest_belt(
            highest_belt, registration_belts, promotion_belts
        )

        # if there are no matches, rating is null
        if len(elo_history) == 0:
            rating = None
        elif highest_belt:
            rating = elo_history[-1]["Rating"]
            rating = _apply_promotion_rating_bump(
                rating, elo_history[-1]["belt"], highest_belt, elo_history[-1]["age"]
            )
            # _apply_promotion_rating_bump can return a non-integer if the rating is default for a belt/age
            rating = round(rating) if rating is not None else None

        filtered_registrations = filter_registrations(registrations, highest_belt)

        registration_team_name = next(
            (
                row.team_name
                for row in reversed(filtered_registrations)
                if row.team_name
            ),
            None,
        )
        if registration_team_name:
            team_name = registration_team_name

    medal_query = (
        db.session.query(
            Medal.place,
            Medal.happened_at,
            Event.id.label("event_id"),
            Event.name,
            Event.medals_only,
            Division.belt,
            Division.age,
            Division.gender,
            Division.weight,
        )
        .select_from(Medal)
        .join(Event)
        .join(Division)
        .filter(Medal.athlete_id == id_uuid)
        .filter(Division.gi == gi)
    )
    if not all_medals:
        medal_query = medal_query.filter(Medal.default_gold == False).filter(
            or_(  # OR conditions for valid medals
                _won_real_match_exists(),
                # Medal occurred before historical cutoff (December 1, 2024)
                Medal.happened_at < datetime(2024, 12, 1),
            )
        )

    medals = [
        {
            "place": r.place,
            "event_id": str(r.event_id),
            "event_name": r.name,
            "event_medals_only": r.medals_only,
            "division": f"{r.belt} / {r.age} / {r.gender} / {r.weight}",
            "happened_at": r.happened_at.strftime("%Y-%m-%d"),
        }
        for r in (medal_query.distinct().all())
    ]

    athlete_json = {
        "id": str(athlete.id),
        "name": athlete.name,
        "slug": athlete.slug,
        "instagram_profile": athlete.instagram_profile,
        "personal_name": athlete.personal_name,
        "pronouns": athlete.pronouns,
        "nickname_translation": athlete.nickname_translation,
        "bjjheroes_link": athlete.bjjheroes_link,
        "instagram_profile_photo_url": None,
        "country": athlete.country,
        "country_note": athlete.country_note,
        "country_note_pt": athlete.country_note_pt,
        "team_name": team_name,
        "belt": highest_belt,
        "rating": rating,
    }

    if athlete.hide_full_name and athlete.personal_name:
        athlete_json["name"] = athlete.personal_name
        athlete_json["personal_name"] = None

    if include_photo_url and athlete.profile_image_saved_at is not None:
        s3_client = get_s3_client()
        photo_url = get_public_photo_url(s3_client, athlete)
        athlete_json["instagram_profile_photo_url"] = photo_url

    registrations_list = []
    for row in filtered_registrations:
        registrations_list.append(
            {
                "event_name": row.name,
                "division": f"{row.belt} / {row.age} / {row.gender} / {row.weight}",
                "event_start_date": row.event_start_date.strftime("%Y-%m-%d"),
                "event_end_date": row.event_end_date.strftime("%Y-%m-%d"),
                "link": row.link,
                "event_id": row.event_id,
            }
        )

    suspensions = [
        {
            "start_date": s.start_date.strftime("%Y-%m-%d"),
            "end_date": s.end_date.strftime("%Y-%m-%d"),
            "reason": s.reason,
            "suspending_org": s.suspending_org,
        }
        for s in db.session.query(Suspension)
        .filter(Suspension.athlete_name == athlete.name)
        .all()
    ]
    team_history = _get_athlete_team_history(id_uuid)
    media_coverage = [
        {
            "id": str(row.id),
            "date": row.covered_at.strftime("%Y-%m-%d"),
            "type": row.coverage_type,
            "url": row.url,
            "title": row.title,
            "portuguese": row.portuguese,
        }
        for row in (
            db.session.query(AthleteMediaCoverage)
            .filter(AthleteMediaCoverage.athlete_id == id_uuid)
            .order_by(
                AthleteMediaCoverage.covered_at.desc(),
                AthleteMediaCoverage.created_at.desc(),
            )
            .all()
        )
    ]

    return {
        "athlete": athlete_json,
        "eloHistory": filtered_elo_history,
        "ranks": ranks,
        "registrations": registrations_list,
        "medals": medals,
        "teamHistory": team_history,
        "suspensions": suspensions,
        "mediaCoverage": media_coverage,
    }


@athletes_route.route("/api/athlete/<id>")
def get_athlete(id):
    all_medals = (request.args.get("all_medals") or "").lower() == "true"
    athlete_data = get_athlete_data(id, request.args.get("gi"), all_medals=all_medals)
    if athlete_data is None:
        return jsonify({"error": "Athlete not found"}), 404

    return jsonify(athlete_data), 200


@athletes_route.route("/api/athletes/predict")
def predict():
    rating1 = request.args.get("rating1")
    rating2 = request.args.get("rating2")
    weight1 = request.args.get("weight1")
    weight2 = request.args.get("weight2")
    belt = request.args.get("belt")
    age = request.args.get("age")

    if rating1 is None or rating2 is None or rating1 == "" or rating2 == "":
        return jsonify({"error": "Both ratings are required"}), 400
    if weight1 is None or weight2 is None:
        weight1 = weight2 = "Middle"
    if belt is None:
        belt = "BLACK"
    if age is None:
        age = "Adult"

    red_start_rating = float(rating1)
    blue_start_rating = float(rating2)
    red_k_factor = 32
    blue_k_factor = 32
    if age in AGE_K_FACTOR_MODIFIERS:
        red_k_factor *= AGE_K_FACTOR_MODIFIERS[age]
        blue_k_factor *= AGE_K_FACTOR_MODIFIERS[age]
    red_handicap = 0
    blue_handicap = 0
    if weight1 != weight2:
        red_handicap, blue_handicap = weight_handicaps(belt, weight1, weight2)

    red_elo_win = EloCompetitor(red_start_rating + red_handicap, red_k_factor)
    red_elo_loss = EloCompetitor(red_start_rating + red_handicap, red_k_factor)
    red_elo_tie = EloCompetitor(red_start_rating + red_handicap, red_k_factor)
    blue_elo_win = EloCompetitor(blue_start_rating + blue_handicap, blue_k_factor)
    blue_elo_loss = EloCompetitor(blue_start_rating + blue_handicap, blue_k_factor)
    blue_elo_tie = EloCompetitor(blue_start_rating + blue_handicap, blue_k_factor)

    red_expected = red_elo_win.expected_score(blue_elo_win)
    blue_expected = blue_elo_win.expected_score(red_elo_win)
    red_elo_win.beat(blue_elo_loss)
    blue_elo_win.beat(red_elo_loss)
    red_elo_tie.tied(blue_elo_tie)

    return jsonify(
        {
            "first_expected": red_expected,
            "second_expected": blue_expected,
            "first_win": red_elo_win.rating - red_start_rating - red_handicap,
            "second_win": blue_elo_win.rating - blue_start_rating - blue_handicap,
            "first_loss": red_elo_loss.rating - red_start_rating - red_handicap,
            "second_loss": blue_elo_loss.rating - blue_start_rating - blue_handicap,
            "first_tie": red_elo_tie.rating - red_start_rating - red_handicap,
            "second_tie": blue_elo_tie.rating - blue_start_rating - blue_handicap,
            "red_handicap": red_handicap,
            "blue_handicap": blue_handicap,
            "red_k_factor": red_k_factor,
            "blue_k_factor": blue_k_factor,
        }
    )


@athletes_route.route("/api/athletes/ratings")
def ratings():
    name = normalize(request.args.get("name", ""))
    gi = request.args.get("gi")

    if not name or not gi:
        return jsonify({"error": "Missing parameter"}), 400

    gi = gi.lower() == "true"

    query = (
        db.session.query(
            Athlete.slug,
            MatchParticipant.athlete_id,
            MatchParticipant.end_rating,
            Division.age,
            Division.belt,
        )
        .select_from(MatchParticipant)
        .join(Match)
        .join(Division)
        .join(Athlete)
        .filter(
            or_(
                and_(
                    Athlete.hide_full_name.is_(True),
                    Athlete.normalized_personal_name == name,
                ),
                and_(
                    Athlete.hide_full_name.isnot(True),
                    Athlete.normalized_name == name,
                ),
            )
        )
        .filter(Division.gi == gi)
        .filter(Division.age != TEEN_1)
        .filter(Division.age != TEEN_2)
        .filter(Division.age != TEEN_3)
    )

    weight_query = (
        db.session.query(
            Division.weight,
        )
        .select_from(MatchParticipant)
        .join(Match)
        .join(Division)
        .join(Athlete)
        .filter(
            or_(
                and_(
                    Athlete.hide_full_name.is_(True),
                    Athlete.normalized_personal_name == name,
                ),
                and_(
                    Athlete.hide_full_name.isnot(True),
                    Athlete.normalized_name == name,
                ),
            )
        )
        .filter(Division.gi == gi)
        .filter(Division.weight != OPEN_CLASS)
        .filter(Division.weight != OPEN_CLASS_HEAVY)
        .filter(Division.weight != OPEN_CLASS_LIGHT)
        .filter(Division.age != TEEN_1)
        .filter(Division.age != TEEN_2)
        .filter(Division.age != TEEN_3)
    )

    info = {
        "id": None,
        "slug": None,
        "rating": None,
        "age": None,
        "weight": None,
        "belt": None,
        "team_history": [],
    }
    last_match_belt = None
    last_match_age = None
    for rating in weight_query.order_by(Match.happened_at.desc()).limit(1).all():
        info["weight"] = rating.weight

    for rating in query.order_by(Match.happened_at.desc()).limit(1).all():
        info["rating"] = rating.end_rating
        info["age"] = rating.age
        info["belt"] = rating.belt
        info["id"] = rating.athlete_id
        info["slug"] = rating.slug
        last_match_belt = rating.belt
        last_match_age = rating.age

    if info["id"] and last_match_belt and last_match_age:
        athlete = db.session.get(Athlete, info["id"])
        if athlete:
            info["team_history"] = _get_athlete_team_history(info["id"])
            registrations = (
                db.session.query(
                    RegistrationLinkCompetitor.athlete_name,
                    RegistrationLinkCompetitor.team_name,
                    RegistrationLink.event_start_date,
                    Division.belt,
                    Division.age,
                    Division.gender,
                )
                .select_from(RegistrationLinkCompetitor)
                .join(
                    RegistrationLink,
                    RegistrationLinkCompetitor.registration_link_id
                    == RegistrationLink.id,
                )
                .join(Division, RegistrationLinkCompetitor.division_id == Division.id)
                .filter(
                    or_(
                        RegistrationLinkCompetitor.athlete_name == athlete.name,
                        RegistrationLinkCompetitor.athlete_name.like(
                            f"{normalize(athlete.name)[:1].upper()}.%"
                        ),
                    ),
                    RegistrationLink.event_end_date >= datetime.now(),
                )
                .all()
            )
            promotions = (
                db.session.query(ManualPromotions)
                .filter(ManualPromotions.athlete_id == info["id"])
                .all()
            )

            registration_belts = []
            for reg in registrations:
                resolution = resolve_identity(
                    db.session,
                    reg.athlete_name,
                    gender=reg.gender,
                    belt=reg.belt,
                    age=reg.age,
                    team=reg.team_name,
                    when=reg.event_start_date,
                )
                if (
                    resolution.status == "matched"
                    and resolution.athlete.id == athlete.id
                ):
                    registration_belts.append(reg.belt)
            promotion_belts = [promo.belt for promo in promotions]
            highest_belt = _compute_highest_belt(
                last_match_belt, registration_belts, promotion_belts
            )
            info["rating"] = _apply_promotion_rating_bump(
                info["rating"], last_match_belt, highest_belt, last_match_age
            )

            if highest_belt:
                info["belt"] = highest_belt

    elif info["id"]:
        info["team_history"] = _get_athlete_team_history(info["id"])

    return jsonify(info)


def _set_non_blank_field(payload, key, value):
    if value is None:
        return
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return
    payload[key] = value


def _event_is_no_gi(event_name):
    normalized_name = (event_name or "").lower()
    return (
        "no-gi" in normalized_name
        or "no gi" in normalized_name
        or "sem kimono" in normalized_name
    )


@athletes_route.route("/api/athletes/batch", methods=["POST"])
def athletes_batch():
    event_ibjjf_id = (request.args.get("event_id") or "").strip()
    event_is_gi = None
    if event_ibjjf_id:
        event_name_row = (
            db.session.query(RegistrationLink.name)
            .filter(RegistrationLink.event_id == event_ibjjf_id)
            .order_by(RegistrationLink.updated_at.desc())
            .first()
        )

        event_name = None
        if event_name_row and (event_name_row.name or "").strip():
            event_name = event_name_row.name
        else:
            event = Event.query.filter_by(ibjjf_id=event_ibjjf_id).first()
            if event is None:
                return jsonify({"error": "Event not found"}), 404
            event_name = event.name

        event_is_gi = not _event_is_no_gi(event_name)

    ibjjf_ids_payload = request.get_json(silent=True)
    if not isinstance(ibjjf_ids_payload, list):
        return jsonify({"error": "Expected a JSON array of ibjjf_id strings"}), 400
    if not all(isinstance(ibjjf_id, str) for ibjjf_id in ibjjf_ids_payload):
        return jsonify({"error": "Expected a JSON array of ibjjf_id strings"}), 400

    requested_ibjjf_ids = []
    seen_ids = set()
    for ibjjf_id in ibjjf_ids_payload:
        normalized_id = ibjjf_id.strip()
        if not normalized_id or normalized_id in seen_ids:
            continue
        seen_ids.add(normalized_id)
        requested_ibjjf_ids.append(normalized_id)

    if not requested_ibjjf_ids:
        return jsonify([]), 200

    athletes = Athlete.query.filter(Athlete.ibjjf_id.in_(requested_ibjjf_ids)).all()
    athletes_by_ibjjf_id = {athlete.ibjjf_id: athlete for athlete in athletes}

    def _latest_ratings_by_ibjjf_id(gi_value):
        latest_ratings_subquery = (
            db.session.query(
                AthleteRating.athlete_id.label("athlete_id"),
                AthleteRating.rating.label("rating"),
                AthleteRating.match_count.label("match_count"),
                func.row_number()
                .over(
                    partition_by=AthleteRating.athlete_id,
                    order_by=(AthleteRating.id.desc(),),
                )
                .label("row_num"),
            )
            .filter(AthleteRating.gi == gi_value)
            .subquery()
        )

        rows = (
            db.session.query(
                Athlete.ibjjf_id,
                latest_ratings_subquery.c.rating.label("current_rating"),
                latest_ratings_subquery.c.match_count.label("match_count"),
            )
            .join(
                latest_ratings_subquery,
                Athlete.id == latest_ratings_subquery.c.athlete_id,
            )
            .filter(
                Athlete.ibjjf_id.in_(requested_ibjjf_ids),
                latest_ratings_subquery.c.row_num == 1,
            )
            .all()
        )
        return {
            ibjjf_id: (current_rating, match_count)
            for ibjjf_id, current_rating, match_count in rows
        }

    def _fallback_latest_match_ratings_by_ibjjf_id(missing_ibjjf_ids, gi_value):
        if not missing_ibjjf_ids:
            return {}

        missing_athletes = [
            athletes_by_ibjjf_id[ibjjf_id]
            for ibjjf_id in missing_ibjjf_ids
            if ibjjf_id in athletes_by_ibjjf_id
        ]
        if not missing_athletes:
            return {}

        athlete_ids = [athlete.id for athlete in missing_athletes]
        now = datetime.now()

        registration_rows = (
            db.session.query(
                Athlete.id.label("athlete_id"),
                Division.belt.label("belt"),
            )
            .select_from(Athlete)
            .join(
                RegistrationLinkCompetitor,
                RegistrationLinkCompetitor.athlete_name == Athlete.name,
            )
            .join(
                RegistrationLink,
                RegistrationLinkCompetitor.registration_link_id == RegistrationLink.id,
            )
            .join(Division, RegistrationLinkCompetitor.division_id == Division.id)
            .filter(
                Athlete.id.in_(athlete_ids),
                RegistrationLink.event_end_date >= now,
            )
            .all()
        )
        registration_belts_by_athlete_id = {}
        for row in registration_rows:
            registration_belts_by_athlete_id.setdefault(row.athlete_id, []).append(
                row.belt
            )
        initial_keys = {
            athlete.normalized_initial_surname
            for athlete in missing_athletes
            if athlete.normalized_initial_surname
        }
        if initial_keys:
            abbreviated_rows = (
                db.session.query(
                    RegistrationLinkCompetitor.athlete_name,
                    RegistrationLinkCompetitor.team_name,
                    RegistrationLink.event_start_date,
                    Division.belt,
                    Division.age,
                    Division.gender,
                )
                .select_from(RegistrationLinkCompetitor)
                .join(
                    RegistrationLink,
                    RegistrationLinkCompetitor.registration_link_id
                    == RegistrationLink.id,
                )
                .join(Division, RegistrationLinkCompetitor.division_id == Division.id)
                .filter(
                    RegistrationLink.event_end_date >= now,
                    RegistrationLinkCompetitor.athlete_name.like("_.%"),
                )
                .all()
            )
            athlete_id_set = set(athlete_ids)
            for reg in abbreviated_rows:
                if abbreviated_name_key(reg.athlete_name) not in initial_keys:
                    continue
                resolution = resolve_identity(
                    db.session,
                    reg.athlete_name,
                    gender=reg.gender,
                    belt=reg.belt,
                    age=reg.age,
                    team=reg.team_name,
                    when=reg.event_start_date,
                )
                if (
                    resolution.status == "matched"
                    and resolution.athlete.id in athlete_id_set
                ):
                    registration_belts_by_athlete_id.setdefault(
                        resolution.athlete.id, []
                    ).append(reg.belt)

        promotion_rows = (
            db.session.query(
                ManualPromotions.athlete_id.label("athlete_id"),
                ManualPromotions.belt.label("belt"),
            )
            .filter(ManualPromotions.athlete_id.in_(athlete_ids))
            .all()
        )
        promotion_belts_by_athlete_id = {}
        for row in promotion_rows:
            promotion_belts_by_athlete_id.setdefault(row.athlete_id, []).append(
                row.belt
            )

        latest_matches_subquery = (
            db.session.query(
                MatchParticipant.athlete_id.label("athlete_id"),
                Athlete.ibjjf_id.label("ibjjf_id"),
                MatchParticipant.end_rating.label("end_rating"),
                MatchParticipant.end_match_count.label("end_match_count"),
                Division.belt.label("last_match_belt"),
                Division.age.label("last_match_age"),
                func.row_number()
                .over(
                    partition_by=MatchParticipant.athlete_id,
                    order_by=(Match.happened_at.desc(), MatchParticipant.id.desc()),
                )
                .label("row_num"),
            )
            .select_from(MatchParticipant)
            .join(Match, Match.id == MatchParticipant.match_id)
            .join(Division, Division.id == Match.division_id)
            .join(Athlete, Athlete.id == MatchParticipant.athlete_id)
            .filter(
                MatchParticipant.athlete_id.in_(athlete_ids),
                Division.gi == gi_value,
                Division.age != TEEN_1,
                Division.age != TEEN_2,
                Division.age != TEEN_3,
            )
            .subquery()
        )

        rows = (
            db.session.query(
                latest_matches_subquery.c.athlete_id,
                latest_matches_subquery.c.ibjjf_id,
                latest_matches_subquery.c.end_rating,
                latest_matches_subquery.c.end_match_count,
                latest_matches_subquery.c.last_match_belt,
                latest_matches_subquery.c.last_match_age,
            )
            .filter(latest_matches_subquery.c.row_num == 1)
            .all()
        )

        fallback_ratings_by_ibjjf_id = {}
        for row in rows:
            registration_belts = registration_belts_by_athlete_id.get(
                row.athlete_id, []
            )
            promotion_belts = promotion_belts_by_athlete_id.get(row.athlete_id, [])
            highest_belt = _compute_highest_belt(
                row.last_match_belt,
                registration_belts,
                promotion_belts,
            )
            bumped_rating = _apply_promotion_rating_bump(
                row.end_rating,
                row.last_match_belt,
                highest_belt,
                row.last_match_age,
            )
            fallback_ratings_by_ibjjf_id[row.ibjjf_id] = (
                bumped_rating,
                row.end_match_count,
            )

        return fallback_ratings_by_ibjjf_id

    selected_ratings_by_ibjjf_id = {}
    gi_ratings_by_ibjjf_id = {}
    nogi_ratings_by_ibjjf_id = {}
    if event_is_gi is None:
        gi_ratings_by_ibjjf_id = _latest_ratings_by_ibjjf_id(True)
        nogi_ratings_by_ibjjf_id = _latest_ratings_by_ibjjf_id(False)
        missing_gi_ids = [
            ibjjf_id
            for ibjjf_id in requested_ibjjf_ids
            if ibjjf_id in athletes_by_ibjjf_id
            and ibjjf_id not in gi_ratings_by_ibjjf_id
        ]
        missing_nogi_ids = [
            ibjjf_id
            for ibjjf_id in requested_ibjjf_ids
            if ibjjf_id in athletes_by_ibjjf_id
            and ibjjf_id not in nogi_ratings_by_ibjjf_id
        ]
        gi_ratings_by_ibjjf_id.update(
            _fallback_latest_match_ratings_by_ibjjf_id(missing_gi_ids, True)
        )
        nogi_ratings_by_ibjjf_id.update(
            _fallback_latest_match_ratings_by_ibjjf_id(missing_nogi_ids, False)
        )
    else:
        selected_ratings_by_ibjjf_id = _latest_ratings_by_ibjjf_id(event_is_gi)
        missing_selected_ids = [
            ibjjf_id
            for ibjjf_id in requested_ibjjf_ids
            if ibjjf_id in athletes_by_ibjjf_id
            and ibjjf_id not in selected_ratings_by_ibjjf_id
        ]
        selected_ratings_by_ibjjf_id.update(
            _fallback_latest_match_ratings_by_ibjjf_id(
                missing_selected_ids, event_is_gi
            )
        )

    response = []
    for ibjjf_id in requested_ibjjf_ids:
        athlete = athletes_by_ibjjf_id.get(ibjjf_id)
        if athlete is None:
            continue

        athlete_json = {}
        _set_non_blank_field(athlete_json, "ibjjf_id", athlete.ibjjf_id)

        personal_name = (athlete.personal_name or "").strip()
        if personal_name:
            athlete_json["name"] = personal_name
        elif athlete.hide_full_name is not True:
            _set_non_blank_field(athlete_json, "name", athlete.name)

        if event_is_gi is None:
            gi_rating = gi_ratings_by_ibjjf_id.get(ibjjf_id)
            nogi_rating = nogi_ratings_by_ibjjf_id.get(ibjjf_id)
            if gi_rating is None and nogi_rating is None:
                continue

            gi_current_rating = gi_rating[0] if gi_rating else None
            nogi_current_rating = nogi_rating[0] if nogi_rating else None
            athlete_json["rating"] = (
                int(round(gi_current_rating)) if gi_current_rating is not None else None
            )
            athlete_json["nogi-rating"] = (
                int(round(nogi_current_rating))
                if nogi_current_rating is not None
                else None
            )

            match_count = (
                gi_rating[1] if gi_rating else (nogi_rating[1] if nogi_rating else 0)
            )
            athlete_json["provisional"] = match_count <= RATING_VERY_IMMATURE_COUNT
        else:
            selected_rating = selected_ratings_by_ibjjf_id.get(ibjjf_id)
            if selected_rating is None:
                continue

            current_rating, match_count = selected_rating
            athlete_json["rating"] = int(round(current_rating))
            athlete_json["provisional"] = match_count <= RATING_VERY_IMMATURE_COUNT

        _set_non_blank_field(athlete_json, "slug", athlete.slug)
        _set_non_blank_field(
            athlete_json, "instagram_profile", athlete.instagram_profile
        )
        _set_non_blank_field(athlete_json, "country", athlete.country)
        response.append(athlete_json)

    return jsonify(response), 200


@athletes_route.route("/api/athletes")
def athletes():
    search = normalize(request.args.get("search", ""))
    gi = request.args.get("gi")
    gender = request.args.get("gender")
    allowteen = request.args.get("allow_teen", "")

    query = _build_athlete_search_query(
        search=search,
        gi=gi,
        gender=gender,
        allow_teen=allowteen.lower() == "true",
    )

    results = (
        query.order_by(Athlete.personal_name.isnot(None).desc(), Athlete.name)
        .limit(MAX_RESULTS)
        .all()
    )

    response = [_serialize_athlete_suggestion(result) for result in results]

    return jsonify(response)


def _team_slug_from_name(name):
    normalized = normalize(name)
    return normalized.replace(" ", "-")


def _build_team_search_suggestions(search, limit=MAX_RESULTS):
    team_query = db.session.query(Team.name).filter(
        Team.name.isnot(None), Team.name != ""
    )
    for name_part in search.split():
        team_query = team_query.filter(Team.normalized_name.like(f"%{name_part}%"))

    exact_mappings, glob_mappings = load_team_name_mappings()
    canonical_teams = {}
    for (team_name,) in team_query.order_by(Team.name).limit(limit).all():
        canonical_name = resolve_dupe_team_name(
            team_name, exact_mappings, glob_mappings
        )
        team_slug = _team_slug_from_name(canonical_name)
        if not canonical_name or not team_slug:
            continue
        canonical_teams[canonical_name] = team_slug

    return [{"name": name, "slug": slug} for name, slug in canonical_teams.items()]


def _build_athlete_search_query(search, gi=None, gender=None, allow_teen=False):
    if os.getenv("DATABASE_URL"):
        # Use full-text search
        search_terms = [term + ":*" for term in search.split()]
        ts_query = func.to_tsquery("simple", " & ".join(search_terms))
        query = db.session.query(Athlete).filter(
            or_(
                Athlete.normalized_personal_name_tsvector.op("@@")(ts_query),
                and_(
                    Athlete.hide_full_name.isnot(True),
                    Athlete.normalized_name_tsvector.op("@@")(ts_query),
                ),
            )
        )
    else:
        # Fallback to LIKE search
        query = db.session.query(Athlete)
        for name_part in search.split():
            query = query.filter(
                or_(
                    Athlete.normalized_personal_name.like(f"%{name_part}%"),
                    and_(
                        Athlete.hide_full_name.isnot(True),
                        Athlete.normalized_name.like(f"%{name_part}%"),
                    ),
                )
            )

    if gi:
        gi = gi.lower() == "true"
        subquery_gi = (
            db.session.query(MatchParticipant.athlete_id)
            .join(Match)
            .join(Division)
            .filter(
                Division.gi == gi,
            )
            .subquery()
        )

        query = query.filter(exists().where(Athlete.id == subquery_gi.c.athlete_id))

    if gender:
        subquery_gender = (
            db.session.query(MatchParticipant.athlete_id)
            .join(Match)
            .join(Division)
            .filter(
                Division.gender == gender,
            )
            .subquery()
        )

        query = query.filter(exists().where(Athlete.id == subquery_gender.c.athlete_id))

    if not allow_teen:
        # use subquery to remove athletes whose most recent match was in a teen division
        recent_match_subq = (
            db.session.query(Match.happened_at)
            .join(MatchParticipant, Match.id == MatchParticipant.match_id)
            .filter(MatchParticipant.athlete_id == Athlete.id)
            .order_by(Match.happened_at.desc())
            .limit(1)
            .correlate(Athlete)
            .scalar_subquery()
        )

        teen_recent_match_exists = (
            db.session.query(MatchParticipant.id)
            .join(Match)
            .join(Division)
            .filter(
                MatchParticipant.athlete_id == Athlete.id,
                Division.age.in_([TEEN_1, TEEN_2, TEEN_3]),
                Match.happened_at == recent_match_subq,
            )
            .exists()
        )

        query = query.filter(~teen_recent_match_exists)

    return query


@athletes_route.route("/api/navbar-search")
def navbar_search():
    search = normalize(request.args.get("search", ""))
    if not search:
        return jsonify([])

    athlete_rows = (
        _build_athlete_search_query(search=search)
        .order_by(Athlete.personal_name.isnot(None).desc(), Athlete.name)
        .limit(MAX_RESULTS)
        .all()
    )
    athlete_suggestions = [
        {
            "type": "athlete",
            **_serialize_athlete_suggestion(row),
        }
        for row in athlete_rows
    ]

    team_suggestions = [
        {"type": "team", "name": row["name"], "slug": row["slug"]}
        for row in _build_team_search_suggestions(search=search)
    ]

    response = athlete_suggestions[:NAVBAR_MAX_RESULTS]
    remaining_slots = NAVBAR_MAX_RESULTS - len(response)
    if remaining_slots > 0:
        response.extend(team_suggestions[:remaining_slots])

    return jsonify(response)

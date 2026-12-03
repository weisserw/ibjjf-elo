import uuid
import json
from datetime import datetime
from sqlalchemy import (
    Column,
    String,
    Boolean,
    Integer,
    DateTime,
    ForeignKey,
    Date,
    Text,
    Float,
    Index,
    UniqueConstraint,
    CheckConstraint,
    BigInteger,
    JSON,
    event,
)
from sqlalchemy.orm import relationship
from sqlalchemy.dialects.postgresql import UUID, TIMESTAMP, TSVECTOR
from sqlalchemy.types import TypeDecorator
from extensions import db


class JSONEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, uuid.UUID):
            return str(obj)
        return super().default(obj)


class Event(db.Model):
    __tablename__ = "events"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ibjjf_id = Column(String, unique=True, nullable=True)
    name = Column(String, nullable=False)
    normalized_name = Column(String, nullable=False)
    slug = Column(String, nullable=False)
    medals_only = Column(Boolean, nullable=True)

    __table_args__ = (
        Index("ix_events_ibjjf_id", "ibjjf_id"),
        Index("ix_events_normalized_name", "normalized_name"),
        UniqueConstraint(
            "slug",
            name="uq_event_slug",
        ),
    )


class Division(db.Model):
    __tablename__ = "divisions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    gi = Column(Boolean, nullable=False)
    gender = Column(String, nullable=False)
    age = Column(String, nullable=False)
    belt = Column(String, nullable=False)
    weight = Column(String, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "gi": self.gi,
            "gender": self.gender,
            "age": self.age,
            "belt": self.belt,
            "weight": self.weight,
        }

    def to_json(self):
        return json.dumps(self.to_dict(), cls=JSONEncoder)

    __table_args__ = (
        Index("ix_divisions_all", "gi", "gender", "age", "belt", "weight"),
        Index("ix_divisions_age_covering", "age", "id"),
    )

    def display_name(self):
        return f"{self.age} / {self.gender} / {self.belt} / {self.weight}"


class SqliteTSVECTOR(TypeDecorator):
    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(TSVECTOR())
        else:
            return dialect.type_descriptor(Text())


class Athlete(db.Model):
    __tablename__ = "athletes"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ibjjf_id = Column(String, unique=True, nullable=True)
    name = Column(String, nullable=False)
    normalized_name = Column(String, nullable=False)
    normalized_initial_surname = Column(String, nullable=True)
    instagram_profile = Column(String, nullable=True)
    country = Column(String, nullable=True)
    country_note = Column(String, nullable=True)
    country_note_pt = Column(String, nullable=True)
    profile_image_saved_at = Column(TIMESTAMP(timezone=True), nullable=True)
    personal_name = Column(String, nullable=True)
    pronouns = Column(String, nullable=True)
    normalized_personal_name = Column(String, nullable=True)
    slug = Column(String, nullable=False)
    normalized_name_tsvector = Column(SqliteTSVECTOR, nullable=True)
    normalized_personal_name_tsvector = Column(SqliteTSVECTOR, nullable=True)
    nickname_translation = Column(String, nullable=True)
    bjjheroes_link = Column(String, nullable=True)
    hide_full_name = Column(Boolean, nullable=True)

    __table_args__ = (
        Index("ix_athletes_ibjjf_id", "ibjjf_id"),
        Index("ix_athletes_name", "name"),
        Index("ix_athletes_normalized_name_covering", "normalized_name", "id"),
        Index("ix_athletes_initial_surname", "normalized_initial_surname", "id"),
        Index(
            "ix_athletes_normalized_personal_name_covering",
            "normalized_personal_name",
            "id",
        ),
        UniqueConstraint(
            "slug",
            name="uq_athlete_slug",
        ),
        Index(
            "ix_athletes_normalized_name_tsvector",
            "normalized_name_tsvector",
            postgresql_using="gin",
        ),
        Index(
            "ix_athletes_normalized_personal_name_tsvector",
            "normalized_personal_name_tsvector",
            postgresql_using="gin",
        ),
    )


@event.listens_for(Athlete, "before_insert")
@event.listens_for(Athlete, "before_update")
def sync_athlete_initial_surname(_mapper, _connection, athlete):
    from result_identity import initial_surname_key

    athlete.normalized_initial_surname = initial_surname_key(athlete.name)


class AthleteMediaCoverage(db.Model):
    __tablename__ = "athlete_media_coverage"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id = Column(
        UUID(as_uuid=True),
        ForeignKey("athletes.id", ondelete="CASCADE"),
        nullable=False,
    )
    covered_at = Column(Date, nullable=False)
    coverage_type = Column(String, nullable=False)
    url = Column(String, nullable=False)
    title = Column(String, nullable=False)
    portuguese = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    athlete = relationship("Athlete", lazy="select", viewonly=True)

    __table_args__ = (
        CheckConstraint(
            "coverage_type IN ("
            "'feature', 'news', 'video', 'podcast', "
            "'highlight', 'technique', 'interview', 'breakdown'"
            ")",
            name="ck_athlete_media_coverage_type",
        ),
        Index("ix_athlete_media_coverage_athlete_id", "athlete_id"),
        Index(
            "ix_athlete_media_coverage_athlete_date",
            "athlete_id",
            "covered_at",
        ),
        UniqueConstraint(
            "athlete_id",
            "url",
            name="uq_athlete_media_coverage_athlete_url",
        ),
    )


class Team(db.Model):
    __tablename__ = "teams"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    normalized_name = Column(String, nullable=False)

    __table_args__ = (Index("ix_teams_normalized_name", "normalized_name"),)


class Medal(db.Model):
    __tablename__ = "medals"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    happened_at = Column(DateTime, nullable=False)
    event_id = Column(UUID(as_uuid=True), ForeignKey("events.id"), nullable=False)
    division_id = Column(UUID(as_uuid=True), ForeignKey("divisions.id"), nullable=False)
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=False)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    place = Column(Integer, nullable=False)
    default_gold = Column(Boolean, nullable=False)
    imported_via = Column(String, nullable=True)
    imported_at = Column(DateTime, nullable=True)

    division = relationship("Division", lazy="select", viewonly=True)
    athlete = relationship("Athlete", lazy="select", viewonly=True)
    team = relationship("Team", lazy="select", viewonly=True)
    event = relationship("Event", lazy="select", viewonly=True)

    __table_args__ = (
        Index("ix_medals_event_id", "event_id"),
        Index("ix_medals_division_id", "division_id"),
        Index("ix_medals_athlete_id", "athlete_id"),
        Index("ix_medals_team_id", "team_id"),
        Index("ix_medals_happened_at", "happened_at"),
        UniqueConstraint(
            "event_id",
            "division_id",
            "athlete_id",
            name="uq_medals_event_division_athlete",
        ),
    )


class ResultMedal(db.Model):
    __tablename__ = "result_medals"
    id = Column(UUID(as_uuid=True), primary_key=True)
    event_name = Column(String, nullable=False)
    event_ibjjf_id = Column(String, nullable=True)
    division = Column(String, nullable=False)
    team_name = Column(String, nullable=False)
    athlete_name = Column(String, nullable=False)
    place = Column(Integer, nullable=False)
    source = Column(String, nullable=False)
    event_url = Column(String, nullable=True)
    scraped_at = Column(DateTime, nullable=False)
    occurrence_key = Column(String, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    snapshot_id = Column(
        UUID(as_uuid=True), ForeignKey("result_snapshots.id"), nullable=True
    )

    __table_args__ = (
        Index("ix_result_medals_event_name", "event_name"),
        Index("ix_result_medals_event_ibjjf_id", "event_ibjjf_id"),
        Index("ix_result_medals_athlete_name", "athlete_name"),
        Index("ix_result_medals_scraped_at", "scraped_at"),
        Index("ix_result_medals_occurrence_key", "occurrence_key", unique=True),
        Index("ix_result_medals_active", "active"),
    )


class ResultSnapshot(db.Model):
    """One immutable scraper run promoted (or rejected) as a unit of evidence."""

    __tablename__ = "result_snapshots"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    status = Column(String, nullable=False, default="candidate")
    manifest_path = Column(String, nullable=True)
    stats = Column(JSON, nullable=False, default=dict)

    __table_args__ = (Index("ix_result_snapshots_started_at", "started_at"),)


class ResultRenameObservation(db.Model):
    """Auditable result-page changes; ambiguous observations remain review-only."""

    __tablename__ = "result_rename_observations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id = Column(
        UUID(as_uuid=True), ForeignKey("result_snapshots.id"), nullable=False
    )
    result_medal_id = Column(
        UUID(as_uuid=True), ForeignKey("result_medals.id"), nullable=True
    )
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=True)
    slot_key = Column(String, nullable=False)
    old_name = Column(String, nullable=True)
    new_name = Column(String, nullable=True)
    old_team = Column(String, nullable=True)
    new_team = Column(String, nullable=True)
    change_type = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    evidence = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    applied_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_result_rename_observations_snapshot_id", "snapshot_id"),
        Index("ix_result_rename_observations_status", "status"),
        UniqueConstraint(
            "snapshot_id",
            "slot_key",
            "old_name",
            "new_name",
            name="uq_result_rename_observation",
        ),
    )


class YoutubeMatchVideo(db.Model):
    __tablename__ = "youtube_match_videos"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    youtube_video_id = Column(String, nullable=False)
    url = Column(String, nullable=False)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
    thumbnail_url = Column(String, nullable=True)
    scraped_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    ignored = Column(Boolean, nullable=False, default=False)
    imported_match_id = Column(
        UUID(as_uuid=True), ForeignKey("matches.id"), nullable=True
    )
    imported_at = Column(DateTime, nullable=True)

    imported_match = relationship("Match", lazy="select", viewonly=True)

    __table_args__ = (
        UniqueConstraint(
            "youtube_video_id",
            name="uq_youtube_match_videos_youtube_video_id",
        ),
        Index("ix_youtube_match_videos_published_at", "published_at"),
        Index("ix_youtube_match_videos_scraped_at", "scraped_at"),
        Index("ix_youtube_match_videos_ignored", "ignored"),
        Index("ix_youtube_match_videos_imported_match_id", "imported_match_id"),
    )


class Match(db.Model):
    __tablename__ = "matches"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    happened_at = Column(DateTime, nullable=False)
    event_id = Column(UUID(as_uuid=True), ForeignKey("events.id"), nullable=False)
    division_id = Column(UUID(as_uuid=True), ForeignKey("divisions.id"), nullable=False)
    rated = Column(Boolean, nullable=False)
    rated_winner_only = Column(Boolean, nullable=True)
    match_number = Column(Integer, nullable=True)
    division_size = Column(Integer, nullable=True)
    match_location = Column(String, nullable=True)
    fight_number = Column(Integer, nullable=True)
    video_link = Column(String, nullable=True)
    video_start_offset_seconds = Column(Integer, nullable=True)
    final_match_time_seconds = Column(Integer, nullable=True)
    final_top_points = Column(Integer, nullable=True)
    final_top_advantages = Column(Integer, nullable=True)
    final_top_penalties = Column(Integer, nullable=True)
    final_bottom_points = Column(Integer, nullable=True)
    final_bottom_advantages = Column(Integer, nullable=True)
    final_bottom_penalties = Column(Integer, nullable=True)
    has_retraction = Column(Boolean, nullable=True)

    participants = relationship("MatchParticipant", lazy="select", viewonly=True)
    division = relationship("Division", lazy="select", viewonly=True)
    event = relationship("Event", lazy="select", viewonly=True)

    __table_args__ = (
        Index("ix_matches_event_id", "event_id"),
        Index("ix_matches_division_id", "division_id"),
        Index("ix_matches_event_division_id", "event_id", "division_id", "id"),
        Index("ix_matches_happened_at", "happened_at"),
        Index("ix_matches_division_id_covering", "division_id", "happened_at", "id"),
    )


class MatchParticipant(db.Model):
    __tablename__ = "match_participants"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    match_id = Column(
        UUID(as_uuid=True), ForeignKey("matches.id", ondelete="CASCADE"), nullable=False
    )
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=False)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    seed = Column(Integer, nullable=False)
    red = Column(Boolean, nullable=False)
    winner = Column(Boolean, nullable=False)
    note = Column(Text)
    rating_note = Column(Text)
    start_rating = Column(Float, nullable=False)
    end_rating = Column(Float, nullable=False)
    weight_for_open = Column(String, nullable=True)
    start_match_count = Column(Integer, nullable=False)
    end_match_count = Column(Integer, nullable=False)
    scoreboard_position = Column(String, nullable=True)

    athlete = relationship("Athlete", lazy="select", viewonly=True)
    match = relationship("Match", lazy="select", viewonly=True)
    team = relationship("Team", lazy="select", viewonly=True)

    def to_dict(self):
        return {
            "id": self.id,
            "match_id": self.match_id,
            "athlete_id": self.athlete_id,
            "team_id": self.team_id,
            "seed": self.seed,
            "red": self.red,
            "winner": self.winner,
            "note": self.note,
            "start_rating": self.start_rating,
            "end_rating": self.end_rating,
            "weight_for_open": self.weight_for_open,
        }

    def to_json(self):
        return json.dumps(self.to_dict(), cls=JSONEncoder)

    __table_args__ = (
        Index("ix_match_participants_match_id", "match_id"),
        Index("ix_match_participants_athlete_id", "athlete_id"),
        Index("ix_match_participants_athlete_match_id", "athlete_id", "match_id"),
        Index("ix_match_participants_team_id", "team_id"),
        Index(
            "ix_match_participants_match_id_covering", "match_id", "athlete_id", "id"
        ),
    )


Index(
    "ix_match_participants_winners",
    MatchParticipant.match_id,
    MatchParticipant.athlete_id,
    postgresql_where=MatchParticipant.winner == True,
)
Index(
    "ix_match_participants_losers",
    MatchParticipant.match_id,
    MatchParticipant.athlete_id,
    postgresql_where=MatchParticipant.winner == False,
)


class AthleteRatingAverage(db.Model):
    __tablename__ = "athlete_rating_averages"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    gender = Column(String, nullable=False)
    age = Column(String, nullable=False)
    belt = Column(String, nullable=False)
    gi = Column(Boolean, nullable=False)
    weight = Column(String, nullable=True)
    avg_rating = Column(Float, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "gender",
            "age",
            "belt",
            "gi",
            "weight",
            name="uq_athlete_rating_averages_all",
        ),
    )


class AthleteRating(db.Model):
    __tablename__ = "athlete_ratings"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=False)
    gender = Column(String, nullable=False)
    age = Column(String, nullable=False)
    belt = Column(String, nullable=False)
    gi = Column(Boolean, nullable=False)
    weight = Column(String, nullable=True)
    rating = Column(Float, nullable=False)
    match_happened_at = Column(DateTime, nullable=False)
    rank = Column(Integer, nullable=True)
    percentile = Column(Float, nullable=True)
    match_count = Column(Integer, nullable=False)
    previous_rating = Column(Float, nullable=True)
    previous_rank = Column(Integer, nullable=True)
    previous_match_count = Column(Integer, nullable=True)
    previous_percentile = Column(Float, nullable=True)

    athlete = relationship("Athlete", lazy="select", viewonly=True)

    __table_args__ = (
        Index("ix_athlete_ratings_athlete_id", "athlete_id"),
        Index("ix_athlete_ratings_rating", "rating"),
        Index("ix_athlete_ratings_all", "gender", "age", "belt", "gi", "weight"),
        UniqueConstraint(
            "athlete_id",
            "gender",
            "age",
            "gi",
            "weight",
            name="uq_athlete_ratings_athlete_gender_age_gi",
        ),
    )


class BracketPage(db.Model):
    __tablename__ = "bracket_pages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    saved_at = Column(DateTime, nullable=False)
    link = Column(String, nullable=False)
    html = Column(Text, nullable=False)

    __table_args__ = (
        Index("ix_bracket_pages_saved_at", "saved_at"),
        Index("ix_bracket_pages_link", "link"),
    )


class BracketAuditRun(db.Model):
    __tablename__ = "bracket_audit_runs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    background_task_id = Column(
        UUID(as_uuid=True), ForeignKey("background_tasks.id"), nullable=True
    )
    registration_link_id = Column(
        UUID(as_uuid=True), ForeignKey("registration_links.id"), nullable=True
    )
    tournament_id = Column(String, nullable=False)
    tournament_name = Column(String, nullable=False)
    gi = Column(Boolean, nullable=False)
    status = Column(String, nullable=False, default="pending")
    registration_source_at = Column(DateTime, nullable=True)
    seeding_reference_date = Column(DateTime, nullable=True)
    medal_cutoff = Column(DateTime, nullable=True)
    total_category_count = Column(Integer, nullable=False, default=0)
    discovered_category_count = Column(Integer, nullable=False, default=0)
    processed_category_count = Column(Integer, nullable=False, default=0)
    error_category_count = Column(Integer, nullable=False, default=0)
    clean_category_count = Column(Integer, nullable=False, default=0)
    criteria_mismatch_count = Column(Integer, nullable=False, default=0)
    tie_only_count = Column(Integer, nullable=False, default=0)
    layout_mismatch_count = Column(Integer, nullable=False, default=0)
    missing_table_count = Column(Integer, nullable=False, default=0)
    unresolved_category_count = Column(Integer, nullable=False, default=0)
    fatal_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    background_task = relationship("BackgroundTask")
    registration_link = relationship("RegistrationLink")
    categories = relationship(
        "BracketAuditCategory",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="BracketAuditCategory.id",
    )

    __table_args__ = (
        Index("ix_bracket_audit_runs_created_at", "created_at"),
        Index("ix_bracket_audit_runs_status", "status"),
        Index("ix_bracket_audit_runs_tournament", "tournament_id"),
    )


class BracketAuditCategory(db.Model):
    __tablename__ = "bracket_audit_categories"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("bracket_audit_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_category_id = Column(String, nullable=True)
    category_url = Column(String, nullable=False)
    gender = Column(String, nullable=True)
    age = Column(String, nullable=True)
    belt = Column(String, nullable=True)
    weight = Column(String, nullable=True)
    raw_gender = Column(String, nullable=True)
    raw_age = Column(String, nullable=True)
    raw_belt = Column(String, nullable=True)
    raw_weight = Column(String, nullable=True)
    status = Column(String, nullable=False, default="pending")
    cache_saved_at = Column(DateTime, nullable=True)
    error_text = Column(Text, nullable=True)
    seeding_variant = Column(String, nullable=True)
    normalized_headers_json = Column(Text, nullable=True)
    unmapped_headers_json = Column(Text, nullable=True)
    official_competitor_count = Column(Integer, nullable=True)
    parsed_bracket_size = Column(Integer, nullable=True)
    theoretical_bracket_size = Column(Integer, nullable=True)
    ranking_status = Column(String, nullable=True)
    reconciliation_status = Column(String, nullable=True)
    criteria_status = Column(String, nullable=True)
    layout_status = Column(String, nullable=True)
    matched_competitor_count = Column(Integer, nullable=False, default=0)
    mismatched_competitor_count = Column(Integer, nullable=False, default=0)
    unresolved_row_count = Column(Integer, nullable=False, default=0)
    differing_criteria_count = Column(Integer, nullable=False, default=0)
    report_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    run = relationship("BracketAuditRun", back_populates="categories")

    __table_args__ = (
        UniqueConstraint("run_id", "category_url", name="uq_bracket_audit_run_url"),
        Index("ix_bracket_audit_categories_run", "run_id"),
        Index("ix_bracket_audit_categories_status", "status"),
    )

    @property
    def report(self):
        try:
            return json.loads(self.report_json or "{}")
        except (TypeError, json.JSONDecodeError):
            return {}

    @report.setter
    def report(self, value):
        self.report_json = json.dumps(value, cls=JSONEncoder, default=str)


class RegistrationLink(db.Model):
    __tablename__ = "registration_links"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    event_id = Column(String, nullable=True)
    normalized_name = Column(String, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    link = Column(String, nullable=False)
    hidden = Column(Boolean, nullable=True)
    event_start_date = Column(DateTime, nullable=True)
    event_end_date = Column(DateTime, nullable=True)
    registrations_imported_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_registration_links_link", "link", unique=True),
        Index("ix_registration_links_event_start_date", "event_start_date"),
        Index("ix_registration_links_event_end_date", "event_end_date"),
    )


class LiveStream(db.Model):
    __tablename__ = "live_streams"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = Column(String, nullable=False)
    platform = Column(String, nullable=False)
    mat_number = Column(Integer, nullable=False)
    day_number = Column(Integer, nullable=False)
    start_hour = Column(Integer, nullable=False)
    start_minute = Column(Integer, nullable=False)
    start_seconds = Column(Integer, nullable=False)
    end_hour = Column(Integer, nullable=False)
    end_minute = Column(Integer, nullable=False)
    drift_factor = Column(Float, nullable=False)
    hide_all = Column(Boolean, nullable=False)
    link = Column(String, nullable=False)

    __table_args__ = (Index("ix_live_streams_event_id", "event_id"),)


class SiteStatistic(db.Model):
    __tablename__ = "site_statistics"

    key = Column(String, primary_key=True)
    value = Column(BigInteger, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class LivestreamFrameArchive(db.Model):
    __tablename__ = "livestream_frame_archives"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    youtube_video_id = Column(String, nullable=False)
    canonical_url = Column(String, nullable=False)
    s3_prefix = Column(String, nullable=False)
    preview_s3_key = Column(String, nullable=True)
    preview_content_type = Column(String, nullable=True)
    scoreboard_crop_x = Column(Float, nullable=True)
    scoreboard_crop_y = Column(Float, nullable=True)
    scoreboard_crop_width = Column(Float, nullable=True)
    scoreboard_crop_height = Column(Float, nullable=True)
    timer_crop_x = Column(Float, nullable=True)
    timer_crop_y = Column(Float, nullable=True)
    timer_crop_width = Column(Float, nullable=True)
    timer_crop_height = Column(Float, nullable=True)
    is_bad = Column(Boolean, nullable=False, default=False)
    status = Column(String, nullable=False, default="pending")
    frame_rate = Column(Float, nullable=False, default=1.0)
    image_format = Column(String, nullable=False, default="jpg")
    jpeg_quality = Column(Integer, nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    expected_frame_count = Column(Integer, nullable=True)
    uploaded_frame_count = Column(Integer, nullable=False, default=0)
    last_uploaded_second = Column(Integer, nullable=True)
    format_id = Column(String, nullable=True)
    format_note = Column(String, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    source_fps = Column(Float, nullable=True)
    video_codec = Column(String, nullable=True)
    audio_codec = Column(String, nullable=True)
    tbr = Column(Float, nullable=True)
    protocol = Column(String, nullable=True)
    yt_dlp_version = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)
    capture_retry_at = Column(DateTime, nullable=True)
    queue_requested_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    segments = relationship(
        "LivestreamFrameCaptureSegment",
        back_populates="archive",
        cascade="all, delete-orphan",
        order_by="LivestreamFrameCaptureSegment.start_second",
    )

    __table_args__ = (
        UniqueConstraint(
            "youtube_video_id", name="uq_livestream_frame_archives_youtube_video_id"
        ),
        Index("ix_livestream_frame_archives_status", "status"),
        Index(
            "ix_livestream_frame_archives_capture_retry_at",
            "capture_retry_at",
        ),
    )


class LivestreamFrameCaptureSegment(db.Model):
    __tablename__ = "livestream_frame_capture_segments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    archive_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    start_second = Column(Integer, nullable=False)
    end_second = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="pending")
    attempt_count = Column(Integer, nullable=False, default=0)
    uploaded_frame_count = Column(Integer, nullable=False, default=0)
    sampled_frame_count = Column(Integer, nullable=False, default=0)
    last_uploaded_second = Column(Integer, nullable=True)
    batch_s3_key = Column(String, nullable=True)
    batch_uploaded_at = Column(DateTime, nullable=True)
    background_task_id = Column(
        UUID(as_uuid=True), ForeignKey("background_tasks.id"), nullable=True
    )
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    archive = relationship("LivestreamFrameArchive", back_populates="segments")
    background_task = relationship("BackgroundTask")

    __table_args__ = (
        UniqueConstraint(
            "archive_id",
            "start_second",
            "end_second",
            name="uq_livestream_frame_capture_segments_range",
        ),
        Index("ix_livestream_frame_capture_segments_archive_id", "archive_id"),
        Index("ix_livestream_frame_capture_segments_status", "status"),
        Index(
            "ix_livestream_frame_capture_segments_background_task_id",
            "background_task_id",
        ),
        Index(
            "ix_livestream_frame_capture_segments_archive_start",
            "archive_id",
            "start_second",
        ),
    )


class LivestreamFrameTextScan(db.Model):
    __tablename__ = "livestream_frame_text_scans"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    archive_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    status = Column(String, nullable=False, default="pending")
    parser_profile = Column(String, nullable=False, default="auto")
    score_engine = Column(String, nullable=False, default="fixed_digit")
    name_engine = Column(String, nullable=True, default="paddle")
    total_segment_count = Column(Integer, nullable=False, default=0)
    processed_segment_count = Column(Integer, nullable=False, default=0)
    last_processed_second = Column(Integer, nullable=True)
    background_task_id = Column(
        UUID(as_uuid=True), ForeignKey("background_tasks.id"), nullable=True
    )
    last_error = Column(Text, nullable=True)
    queue_requested_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    archive = relationship("LivestreamFrameArchive")
    background_task = relationship("BackgroundTask")
    segments = relationship(
        "LivestreamFrameTextScanSegment",
        back_populates="scan",
        cascade="all, delete-orphan",
        order_by="LivestreamFrameTextScanSegment.start_second",
    )
    events = relationship(
        "LivestreamFrameTextEvent",
        back_populates="scan",
        cascade="all, delete-orphan",
        order_by="LivestreamFrameTextEvent.frame_second",
    )

    __table_args__ = (
        UniqueConstraint("archive_id", name="uq_livestream_frame_text_scans_archive"),
        Index("ix_livestream_frame_text_scans_status", "status"),
        Index(
            "ix_livestream_frame_text_scans_background_task_id",
            "background_task_id",
        ),
    )


class LivestreamFrameTextScanSegment(db.Model):
    __tablename__ = "livestream_frame_text_scan_segments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_text_scans.id", ondelete="CASCADE"),
        nullable=False,
    )
    archive_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    capture_segment_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_capture_segments.id", ondelete="CASCADE"),
        nullable=False,
    )
    start_second = Column(Integer, nullable=False)
    end_second = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="pending")
    attempt_count = Column(Integer, nullable=False, default=0)
    event_count = Column(Integer, nullable=False, default=0)
    last_processed_second = Column(Integer, nullable=True)
    background_task_id = Column(
        UUID(as_uuid=True), ForeignKey("background_tasks.id"), nullable=True
    )
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    scan = relationship("LivestreamFrameTextScan", back_populates="segments")
    archive = relationship("LivestreamFrameArchive")
    capture_segment = relationship("LivestreamFrameCaptureSegment")
    background_task = relationship("BackgroundTask")
    events = relationship(
        "LivestreamFrameTextEvent",
        back_populates="scan_segment",
        cascade="all, delete-orphan",
        order_by="LivestreamFrameTextEvent.frame_second",
    )

    __table_args__ = (
        UniqueConstraint(
            "scan_id",
            "capture_segment_id",
            name="uq_livestream_frame_text_scan_segments_capture",
        ),
        Index("ix_livestream_frame_text_scan_segments_scan_id", "scan_id"),
        Index("ix_livestream_frame_text_scan_segments_archive_id", "archive_id"),
        Index("ix_livestream_frame_text_scan_segments_status", "status"),
        Index(
            "ix_livestream_frame_text_scan_segments_archive_start",
            "archive_id",
            "start_second",
        ),
        Index(
            "ix_livestream_frame_text_scan_segments_background_task_id",
            "background_task_id",
        ),
    )


class LivestreamFrameTextEvent(db.Model):
    __tablename__ = "livestream_frame_text_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_text_scans.id", ondelete="CASCADE"),
        nullable=False,
    )
    archive_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    match_id = Column(
        UUID(as_uuid=True), ForeignKey("matches.id", ondelete="SET NULL"), nullable=True
    )
    scan_segment_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_text_scan_segments.id", ondelete="CASCADE"),
        nullable=False,
    )
    capture_segment_id = Column(
        UUID(as_uuid=True),
        ForeignKey("livestream_frame_capture_segments.id", ondelete="CASCADE"),
        nullable=False,
    )
    frame_second = Column(Integer, nullable=False)
    top_points = Column(Integer, nullable=True)
    top_advantages = Column(Integer, nullable=True)
    top_penalties = Column(Integer, nullable=True)
    bottom_points = Column(Integer, nullable=True)
    bottom_advantages = Column(Integer, nullable=True)
    bottom_penalties = Column(Integer, nullable=True)
    scoreboard_state = Column(String, nullable=True)
    timer_state = Column(String, nullable=True)
    timer_value = Column(String, nullable=True)
    top_athlete_name = Column(Text, nullable=True)
    top_team_name = Column(Text, nullable=True)
    bottom_athlete_name = Column(Text, nullable=True)
    bottom_team_name = Column(Text, nullable=True)
    profile_id = Column(String, nullable=True)
    score_engine = Column(String, nullable=True)
    name_engine = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    evidence_json = Column(Text, nullable=True)
    qc_reasons = Column(JSON(none_as_null=True), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    scan = relationship("LivestreamFrameTextScan", back_populates="events")
    archive = relationship("LivestreamFrameArchive")
    match = relationship("Match", lazy="select", viewonly=True)
    scan_segment = relationship(
        "LivestreamFrameTextScanSegment", back_populates="events"
    )
    capture_segment = relationship("LivestreamFrameCaptureSegment")

    __table_args__ = (
        UniqueConstraint(
            "archive_id",
            "frame_second",
            name="uq_livestream_frame_text_events_archive_second",
        ),
        Index("ix_livestream_frame_text_events_scan_id", "scan_id"),
        Index("ix_livestream_frame_text_events_archive_id", "archive_id"),
        Index(
            "ix_livestream_frame_text_events_match_second",
            "match_id",
            "frame_second",
        ),
        Index(
            "ix_livestream_frame_text_events_archive_second",
            "archive_id",
            "frame_second",
        ),
        Index("ix_livestream_frame_text_events_scan_segment_id", "scan_segment_id"),
    )


class FloEventTag(db.Model):
    __tablename__ = "flo_event_tags"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = Column(String, nullable=False)
    tag = Column(String, nullable=False)

    __table_args__ = (Index("ix_flo_event_tags_event_id", "event_id"),)


class FloMatLink(db.Model):
    __tablename__ = "flo_mat_links"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = Column(String, nullable=False)
    mat_number = Column(Integer, nullable=False)
    link = Column(String, nullable=False)

    __table_args__ = (
        Index("ix_flo_mat_links_event_id", "event_id"),
        Index("ix_flo_mat_links_event_mat", "event_id", "mat_number", unique=True),
    )


class RegistrationLinkCompetitor(db.Model):
    __tablename__ = "registration_link_competitors"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    registration_link_id = Column(
        UUID(as_uuid=True),
        ForeignKey("registration_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    athlete_name = Column(String, nullable=False)
    team_name = Column(String, nullable=True)
    division_id = Column(UUID(as_uuid=True), ForeignKey("divisions.id"), nullable=False)

    __table_args__ = (
        Index(
            "ix_registration_competitors_link_name",
            "registration_link_id",
            "athlete_name",
        ),
        Index(
            "ix_registration_link_competitors_all",
            "athlete_name",
            "registration_link_id",
            "division_id",
        ),
    )


class Watchlist(db.Model):
    __tablename__ = "watchlists"
    id = Column(UUID(as_uuid=True), primary_key=True)
    schema_version = Column(Integer, nullable=False, default=2)
    canonical_selection = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)


class WatchlistSchedule(db.Model):
    __tablename__ = "watchlist_schedules"
    event_id = Column(String, primary_key=True)
    snapshot = Column(JSON, nullable=True)
    snapshot_version = Column(UUID(as_uuid=True), nullable=True)
    fetched_at = Column(DateTime(timezone=True), nullable=True)
    coverage = Column(JSON, nullable=True)
    discovery = Column(JSON, nullable=True)
    refresh_token = Column(UUID(as_uuid=True), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    failure_count = Column(Integer, nullable=False, default=0)
    last_error_code = Column(String, nullable=True)


class WatchlistRefreshSlot(db.Model):
    __tablename__ = "watchlist_refresh_slots"
    id = Column(Integer, primary_key=True)
    owner_token = Column(UUID(as_uuid=True), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)


class Suspension(db.Model):
    __tablename__ = "suspensions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_name = Column(String, nullable=False)
    start_date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=False)
    reason = Column(String, nullable=True)
    suspending_org = Column(String, nullable=True)


class LiveRating(db.Model):
    __tablename__ = "live_ratings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=False)
    rating = Column(Float, nullable=False)
    match_count = Column(Integer, nullable=False)
    gi = Column(Boolean, nullable=False)
    happened_at = Column(DateTime, nullable=False)
    division_id = Column(UUID(as_uuid=True), nullable=True)

    __table_args__ = (Index("ix_live_ratings_athlete_id", "athlete_id"),)


class ManualPromotions(db.Model):
    __tablename__ = "manual_promotions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id = Column(UUID(as_uuid=True), ForeignKey("athletes.id"), nullable=False)
    belt = Column(String, nullable=False)
    promoted_at = Column(DateTime, nullable=False)

    __table_args__ = (Index("ix_manual_promotions_athlete_id", "athlete_id"),)


class NewsViewDaily(db.Model):
    __tablename__ = "news_views_daily"

    post_id = Column(BigInteger, primary_key=True)
    day = Column(Date, primary_key=True)
    views = Column(Integer, nullable=False, default=0)


class BackgroundTask(db.Model):
    __tablename__ = "background_tasks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_type = Column(String, nullable=False)
    status = Column(String, nullable=False)
    params_json = Column(Text, nullable=True)
    log_text = Column(Text, nullable=True)
    exit_code = Column(Integer, nullable=True)
    pid = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    __table_args__ = (
        Index("ix_background_tasks_created_at", "created_at"),
        Index("ix_background_tasks_status", "status"),
        Index("ix_background_tasks_type", "task_type"),
    )


class FloSearchName(db.Model):
    __tablename__ = "flo_search_names"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_name = Column(String, nullable=False)
    search_name = Column(String, nullable=False)
    comment = Column(String, nullable=True)

    __table_args__ = (Index("ix_flo_search_names_athlete_name", "athlete_name"),)


class TeamNameMapping(db.Model):
    __tablename__ = "team_name_mappings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name_match = Column(String, nullable=False)
    mapped_name = Column(String, nullable=False)

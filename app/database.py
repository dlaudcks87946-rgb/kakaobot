from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Member(Base):
    """구인방/본방 활동 및 게임 참여 추적 테이블"""

    __tablename__ = "members"
    __table_args__ = (UniqueConstraint("room_name", "nickname", name="uq_member_room_nick"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_name: Mapped[str] = mapped_column(String(120), index=True)
    nickname: Mapped[str] = mapped_column(String(120), index=True)
    profile_hash: Mapped[str] = mapped_column(String(128), default="", index=True)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_game_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_game_name: Mapped[str] = mapped_column(String(120), default="")
    game_count: Mapped[int] = mapped_column(Integer, default=0)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class GameRecord(Base):
    """구인방 게임 플레이/구인 기록 테이블"""

    __tablename__ = "game_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_name: Mapped[str] = mapped_column(String(120), index=True)
    nickname: Mapped[str] = mapped_column(String(120), index=True)
    profile_hash: Mapped[str] = mapped_column(String(128), default="", index=True)
    category: Mapped[str] = mapped_column(String(32))  # 고정 / 스팀 / 기타 / 수동
    game_name: Mapped[str] = mapped_column(String(120), index=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class AdminUser(Base):
    """관리자 / 부관리자 권한 테이블 (프로필 해시 기반 사칭 방지)"""

    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nickname: Mapped[str] = mapped_column(String(120), index=True)
    profile_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(20), default="subadmin")  # admin / subadmin
    added_by: Mapped[str] = mapped_column(String(120), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class VoiceRoomState(Base):
    """본방 보이스룸 상태 및 48시간 자동 개설 스케줄 (단일 레코드 id=1)"""

    __tablename__ = "voice_room_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    auto_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_hours: Mapped[int] = mapped_column(Integer, default=48)
    last_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_opened_by: Mapped[str] = mapped_column(String(120), default="")
    next_auto_open_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_trigger_status: Mapped[str] = mapped_column(String(255), default="아직 실행 이력 없음")
    last_trigger_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    needs_manual_action: Mapped[bool] = mapped_column(Boolean, default=False)


class GameParty(Base):
    """구인방 게임 파티(그룹) 세션 — 누구랑 누가 어떤 게임을 했고 언제 쫑났는지 기록"""

    __tablename__ = "game_parties"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_name: Mapped[str] = mapped_column(String(120), index=True)
    category: Mapped[str] = mapped_column(String(32), default="고정")  # 고정 / 스팀 / 기타
    game_name: Mapped[str] = mapped_column(String(120), index=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    time_text: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # active / ended
    created_by: Mapped[str] = mapped_column(String(120), default="")
    current_members_json: Mapped[str] = mapped_column(Text, default="[]")
    waitlist_json: Mapped[str] = mapped_column(Text, default="[]")
    all_members_json: Mapped[str] = mapped_column(Text, default="[]")
    contributor_senders_json: Mapped[str] = mapped_column(Text, default="[]")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    last_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_by: Mapped[str] = mapped_column(String(120), default="")


class PartyEvent(Base):
    """파티 내 합류(join) · 이탈(leave) · 대기 · 쫑(end) 타임라인 이벤트"""

    __tablename__ = "party_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    party_id: Mapped[int] = mapped_column(Integer, index=True)
    event_type: Mapped[str] = mapped_column(String(24))  # create / join / leave / wait_join / wait_leave / end
    member_name: Mapped[str] = mapped_column(String(120), default="", index=True)
    actor_sender: Mapped[str] = mapped_column(String(120), default="")
    detail: Mapped[str] = mapped_column(String(255), default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


def _ensure_schema_migrations(engine) -> None:
    """기존 Railway PostgreSQL/SQLite 테이블에 새 컬럼이 없을 경우 안전하게 추가"""
    inspector = inspect(engine)
    is_postgres = engine.dialect.name == "postgresql"
    dt_type = "TIMESTAMP WITH TIME ZONE" if is_postgres else "DATETIME"
    bool_true = "TRUE" if is_postgres else "1"
    bool_false = "FALSE" if is_postgres else "0"

    statements: list[str] = []

    if inspector.has_table("members"):
        existing_cols = {col["name"] for col in inspector.get_columns("members")}
        if "last_game_at" not in existing_cols:
            statements.append(f"ALTER TABLE members ADD COLUMN last_game_at {dt_type}")
        if "last_game_name" not in existing_cols:
            statements.append("ALTER TABLE members ADD COLUMN last_game_name VARCHAR(120) DEFAULT '' NOT NULL")
        if "game_count" not in existing_cols:
            statements.append("ALTER TABLE members ADD COLUMN game_count INTEGER DEFAULT 0 NOT NULL")

    if inspector.has_table("voice_room_state"):
        vr_cols = {col["name"] for col in inspector.get_columns("voice_room_state")}
        if "last_trigger_ok" not in vr_cols:
            statements.append(
                f"ALTER TABLE voice_room_state ADD COLUMN last_trigger_ok BOOLEAN DEFAULT {bool_true} NOT NULL"
            )
        if "needs_manual_action" not in vr_cols:
            statements.append(
                f"ALTER TABLE voice_room_state ADD COLUMN needs_manual_action BOOLEAN DEFAULT {bool_false} NOT NULL"
            )

    if statements:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))


def create_session_factory(database_url: str):
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args, pool_pre_ping=True)
    Base.metadata.create_all(bind=engine)
    _ensure_schema_migrations(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal

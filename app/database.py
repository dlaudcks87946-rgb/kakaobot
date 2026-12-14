from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Member(Base):
    """구인방 활동 기록용 멤버 테이블"""

    __tablename__ = "members"
    __table_args__ = (UniqueConstraint("room_name", "nickname", name="uq_member_room_nick"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_name: Mapped[str] = mapped_column(String(120), index=True)
    nickname: Mapped[str] = mapped_column(String(120), index=True)
    profile_hash: Mapped[str] = mapped_column(String(128), default="", index=True)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class GameRecord(Base):
    """구인방 게임 플레이/구인 기록 테이블"""

    __tablename__ = "game_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_name: Mapped[str] = mapped_column(String(120), index=True)
    nickname: Mapped[str] = mapped_column(String(120), index=True)
    profile_hash: Mapped[str] = mapped_column(String(128), default="", index=True)
    category: Mapped[str] = mapped_column(String(32))  # 고정 / 스팀 / 기타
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


def create_session_factory(database_url: str):
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args, pool_pre_ping=True)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal

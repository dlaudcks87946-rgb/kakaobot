from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Awaitable, Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, to_kst
from app.database import (
    DEFAULT_AI_SYSTEM_PROMPT,
    AdminUser,
    AiConfig,
    GameParty,
    GameRecord,
    Member,
    PartyEvent,
    VoiceRoomState,
    utc_now,
)
from app.parsers import (
    get_template_for_command,
    parse_game_from_message,
    parse_party_end_signal,
    parse_party_form,
)

logger = logging.getLogger("kakao-bot")


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_kst(dt: datetime | None) -> str:
    if dt is None:
        return "없음"
    kst_dt = to_kst(ensure_utc(dt))
    return kst_dt.strftime("%Y-%m-%d %H:%M") if kst_dt else "없음"


def format_duration(delta: timedelta) -> str:
    total_seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}일")
    if hours > 0:
        parts.append(f"{hours}시간")
    if days == 0 and minutes > 0:
        parts.append(f"{minutes}분")
    return " ".join(parts) if parts else "방금 전"


def sync_member_game_stats(db: Session, room_name: str, nickname: str) -> None:
    """Member의 last_game_at / last_game_name / game_count를 GameRecord 기준으로 정확히 동기화"""
    member = db.scalar(
        select(Member).where(Member.room_name == room_name, Member.nickname == nickname)
    )
    if member is None:
        return

    count = db.scalar(
        select(func.count(GameRecord.id)).where(
            GameRecord.room_name == room_name, GameRecord.nickname == nickname
        )
    ) or 0
    latest = db.scalar(
        select(GameRecord)
        .where(GameRecord.room_name == room_name, GameRecord.nickname == nickname)
        .order_by(GameRecord.recorded_at.desc(), GameRecord.id.desc())
        .limit(1)
    )
    member.game_count = int(count)
    if latest is not None:
        member.last_game_at = latest.recorded_at
        member.last_game_name = latest.game_name
    else:
        member.last_game_at = None
        member.last_game_name = ""


def ensure_bootstrap_data(db: Session, settings: Settings) -> None:
    """서버 시작 시 기본 보이스룸 상태 레코드, 부트스트랩 관리자, 기존 멤버 게임 통계 동기화"""
    state = db.get(VoiceRoomState, 1)
    if state is None:
        state = VoiceRoomState(
            id=1,
            auto_enabled=True,
            interval_hours=settings.voice_room_interval_hours,
        )
        db.add(state)

    ai_cfg = db.get(AiConfig, 1)
    if ai_cfg is None:
        ai_cfg = AiConfig(
            id=1,
            enabled=True,
            wake_word="머슴아",
            model_name=settings.gemini_model,
            cooldown_seconds=5,
            system_prompt=DEFAULT_AI_SYSTEM_PROMPT,
        )
        db.add(ai_cfg)

    for idx, admin_hash in enumerate(settings.bootstrap_admin_hashes, start=1):
        exists = db.scalar(select(AdminUser).where(AdminUser.profile_hash == admin_hash))
        if exists is None:
            db.add(
                AdminUser(
                    nickname=f"초기관리자{idx}",
                    profile_hash=admin_hash,
                    role="admin",
                    added_by="bootstrap",
                )
            )
    db.commit()

    # 기존에 저장된 구인방 멤버 중 game_count가 비어 있으면 백필
    members = db.scalars(
        select(Member).where(Member.room_name == settings.recruit_room_name)
    ).all()
    changed = False
    for m in members:
        if m.game_count == 0 and m.last_game_at is None:
            sync_member_game_stats(db, m.room_name, m.nickname)
            changed = True
    if changed:
        db.commit()


def touch_member(
    db: Session,
    room_name: str,
    nickname: str,
    profile_hash: str,
    now: datetime | None = None,
) -> Member:
    """채팅 수신 시 해당 방 멤버의 마지막 활동 시간과 메시지 수 갱신 (PostgreSQL 길이·동시성 방어)"""
    ts = now or utc_now()
    r_name = (room_name or "").strip()[:120]
    nick = (nickname or "").strip()[:120]
    p_hash = (profile_hash or "").strip()[:128]

    member = db.scalar(
        select(Member).where(Member.room_name == r_name, Member.nickname == nick)
    )
    if member is None:
        member = Member(
            room_name=r_name,
            nickname=nick,
            profile_hash=p_hash,
            last_active_at=ts,
            message_count=1,
            created_at=ts,
        )
        db.add(member)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            member = db.scalar(
                select(Member).where(Member.room_name == r_name, Member.nickname == nick)
            )
            if member is not None:
                member.last_active_at = ts
                member.message_count += 1
                if p_hash:
                    member.profile_hash = p_hash
                db.commit()
    else:
        member.last_active_at = ts
        member.message_count += 1
        if p_hash:
            member.profile_hash = p_hash
        db.commit()

    # 등록된 관리자의 닉네임이 바뀌었다면 최신 닉네임 동기화
    if p_hash:
        admin = db.scalar(select(AdminUser).where(AdminUser.profile_hash == p_hash))
        if admin is not None and admin.nickname != nick:
            admin.nickname = nick
            db.commit()

    return member


def get_admin_role(db: Session, profile_hash: str) -> str | None:
    if not profile_hash:
        return None
    admin = db.scalar(select(AdminUser).where(AdminUser.profile_hash == profile_hash))
    return admin.role if admin else None


def is_admin_or_subadmin(db: Session, profile_hash: str) -> bool:
    return get_admin_role(db, profile_hash) in {"admin", "subadmin"}


def record_game_if_needed(
    db: Session,
    settings: Settings,
    room_name: str,
    nickname: str,
    profile_hash: str,
    msg: str,
    now: datetime | None = None,
) -> tuple[bool, str | None, str | None]:
    """
    메시지에서 게임 정보를 추출해 기록하고 멤버의 게임 활동 통계를 갱신합니다.
    반환: (기록여부, 카테고리, 게임명)
    """
    parsed = parse_game_from_message(msg)
    if parsed is None:
        return False, None, None

    ts = now or utc_now()
    cooldown = settings.game_record_cooldown_minutes
    if cooldown > 0:
        cutoff = ts - timedelta(minutes=cooldown)
        recent = db.scalar(
            select(GameRecord)
            .where(
                GameRecord.room_name == room_name,
                GameRecord.nickname == nickname,
                GameRecord.game_name == parsed.game_name,
                GameRecord.recorded_at >= cutoff,
            )
            .order_by(GameRecord.recorded_at.desc())
            .limit(1)
        )
        if recent is not None:
            return False, parsed.category, parsed.game_name

    db.add(
        GameRecord(
            room_name=room_name,
            nickname=nickname,
            profile_hash=profile_hash,
            category=parsed.category,
            game_name=parsed.game_name,
            recorded_at=ts,
        )
    )
    db.flush()
    sync_member_game_stats(db, room_name, nickname)
    db.commit()
    return True, parsed.category, parsed.game_name


async def default_webhook_caller(url: str, params: dict[str, str]) -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, params=params)
            if 200 <= resp.status_code < 300:
                return True, f"성공 (HTTP {resp.status_code})"
            return False, f"실패 (HTTP {resp.status_code})"
    except Exception as exc:
        logger.exception("MacroDroid 웹훅 호출 중 오류 발생")
        return False, f"오류 ({type(exc).__name__})"


WebhookCaller = Callable[[str, dict[str, str]], Awaitable[tuple[bool, str]]]


async def open_voice_room(
    db: Session,
    settings: Settings,
    triggered_by: str,
    is_auto: bool = False,
    now: datetime | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
) -> tuple[bool, str, VoiceRoomState]:
    """
    MacroDroid 웹훅을 1회 호출해 보이스룸을 개설합니다.
    - 성공 시: 오류 상태 해제 및 다음 48시간 자동 개설 예약
    - 실패 시: 무한 재시도를 막기 위해 자동 예약을 멈추고 수동 확인 필요(needs_manual_action=True) 상태로 전환
    """
    ts = now or utc_now()
    state = db.get(VoiceRoomState, 1)
    if state is None:
        state = VoiceRoomState(id=1, auto_enabled=True, interval_hours=settings.voice_room_interval_hours)
        db.add(state)

    if not settings.macrodroid_webhook_url:
        ok = False
        status_msg = "MACRODROID_WEBHOOK_URL 미설정"
    else:
        ok, status_msg = await webhook_caller(
            settings.macrodroid_webhook_url,
            {"source": "auto" if is_auto else "manual", "by": triggered_by},
        )

    state.last_trigger_ok = ok
    state.last_trigger_status = f"{format_kst(ts)} - {status_msg}"

    if ok:
        state.last_opened_at = ts
        state.last_opened_by = triggered_by
        state.next_auto_open_at = ts + timedelta(hours=state.interval_hours)
        state.needs_manual_action = False
    else:
        # 오류 시 자동 반복 시도 차단 -> 관리자가 홈페이지에서 수동으로 다시 켤 수 있도록 대기
        state.next_auto_open_at = None
        state.needs_manual_action = True

    db.commit()
    db.refresh(state)
    return ok, status_msg, state


async def check_and_run_auto_voiceroom(
    db: Session,
    settings: Settings,
    now: datetime | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
) -> bool:
    """48시간 자동 개설 시각이 도래했는지 검사하고 딱 1회만 실행합니다."""
    ts = now or utc_now()
    state = db.get(VoiceRoomState, 1)
    if (
        state is None
        or not state.auto_enabled
        or state.needs_manual_action
        or state.next_auto_open_at is None
    ):
        return False

    next_due = ensure_utc(state.next_auto_open_at)
    if next_due is not None and ts >= next_due:
        ok, status_msg, _ = await open_voice_room(
            db=db,
            settings=settings,
            triggered_by=f"{state.interval_hours}시간 자동개설",
            is_auto=True,
            now=ts,
            webhook_caller=webhook_caller,
        )
        logger.info("자동 보이스룸 1회 실행 완료: ok=%s, status=%s", ok, status_msg)
        return True
    return False


def rename_member_records(db: Session, recruit_room: str, old_nick: str, new_nick: str) -> tuple[bool, str]:
    old_nick = old_nick.strip()
    new_nick = new_nick.strip()
    if not old_nick or not new_nick or old_nick == new_nick:
        return False, "기존 닉네임과 새 닉네임을 올바르게 입력해 주세요."

    old_member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == old_nick)
    )
    if old_member is None:
        return False, f"'{old_nick}' 님의 기존 기록을 찾을 수 없습니다."

    new_member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == new_nick)
    )
    if new_member is None:
        old_member.nickname = new_nick
    else:
        new_member.message_count += old_member.message_count
        old_dt = ensure_utc(old_member.last_active_at)
        new_dt = ensure_utc(new_member.last_active_at)
        if old_dt and (new_dt is None or old_dt > new_dt):
            new_member.last_active_at = old_dt
        db.delete(old_member)

    records = db.scalars(
        select(GameRecord).where(GameRecord.room_name == recruit_room, GameRecord.nickname == old_nick)
    ).all()
    for rec in records:
        rec.nickname = new_nick

    db.flush()
    sync_member_game_stats(db, recruit_room, new_nick)
    db.commit()
    return True, f"'{old_nick}' → '{new_nick}' 기록 이관을 완료했습니다."


def delete_member_by_nick(db: Session, recruit_room: str, target_nick: str, delete_records: bool = False) -> tuple[bool, str]:
    member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == target_nick)
    )
    if member is None:
        return False, f"'{target_nick}' 님의 기록이 없습니다."
    db.delete(member)
    if delete_records:
        recs = db.scalars(
            select(GameRecord).where(GameRecord.room_name == recruit_room, GameRecord.nickname == target_nick)
        ).all()
        for r in recs:
            db.delete(r)
    db.commit()
    return True, f"'{target_nick}' 님을 목록에서 제거했습니다."


def add_manual_game_record(
    db: Session,
    recruit_room: str,
    nickname: str,
    game_name: str,
    category: str = "수동",
    now: datetime | None = None,
) -> GameRecord:
    ts = now or utc_now()
    nick = nickname.strip()
    game = game_name.strip()[:60]
    member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == nick)
    )
    if member is None:
        member = Member(
            room_name=recruit_room,
            nickname=nick,
            profile_hash="",
            last_active_at=ts,
            message_count=0,
            created_at=ts,
        )
        db.add(member)
        db.flush()

    rec = GameRecord(
        room_name=recruit_room,
        nickname=nick,
        profile_hash=member.profile_hash,
        category=category,
        game_name=game,
        recorded_at=ts,
    )
    db.add(rec)
    db.flush()
    sync_member_game_stats(db, recruit_room, nick)
    db.commit()
    db.refresh(rec)
    return rec


def delete_game_record_by_id(db: Session, record_id: int) -> bool:
    rec = db.get(GameRecord, record_id)
    if rec is None:
        return False
    room_name = rec.room_name
    nickname = rec.nickname
    db.delete(rec)
    db.flush()
    sync_member_game_stats(db, room_name, nickname)
    db.commit()
    return True


def add_manual_member(db: Session, recruit_room: str, nickname: str, now: datetime | None = None) -> tuple[bool, str]:
    nick = nickname.strip()
    if not nick:
        return False, "닉네임을 입력해 주세요."
    exists = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == nick)
    )
    if exists is not None:
        return False, f"'{nick}' 님은 이미 등록되어 있습니다."
    ts = now or utc_now()
    db.add(
        Member(
            room_name=recruit_room,
            nickname=nick,
            profile_hash="",
            last_active_at=ts,
            message_count=0,
            created_at=ts,
        )
    )
    db.commit()
    return True, f"'{nick}' 님을 추적 목록에 추가했습니다."


def add_bulk_members(
    db: Session,
    recruit_room: str,
    raw_nicknames: list[str],
    now: datetime | None = None,
) -> tuple[int, int]:
    """여러 멤버를 한꺼번에 등록합니다. 반환: (신규 등록 수, 이미 있어 건너뛴 수)"""
    ts = now or utc_now()
    cleaned: list[str] = []
    for raw in raw_nicknames:
        nick = raw.strip()[:120]
        if nick and nick not in cleaned:
            cleaned.append(nick)

    if not cleaned:
        return 0, 0

    existing = set(
        db.scalars(
            select(Member.nickname).where(
                Member.room_name == recruit_room,
                Member.nickname.in_(cleaned),
            )
        ).all()
    )

    added = 0
    skipped = 0
    for nick in cleaned:
        if nick in existing:
            skipped += 1
            continue
        db.add(
            Member(
                room_name=recruit_room,
                nickname=nick,
                profile_hash="",
                last_active_at=ts,
                message_count=0,
                created_at=ts,
            )
        )
        added += 1

    if added > 0:
        db.commit()
    return added, skipped


# ============================================================
# 웹 대시보드 조회/제어 서비스
# ============================================================


def get_voiceroom_status_dict(db: Session, settings: Settings, now: datetime | None = None) -> dict:
    ts = now or utc_now()
    state = db.get(VoiceRoomState, 1)
    if state is None:
        return {
            "auto_enabled": True,
            "interval_hours": settings.voice_room_interval_hours,
            "last_opened_at": None,
            "last_opened_by": "-",
            "next_auto_open_at": None,
            "remaining_text": "미예약",
            "last_trigger_status": "아직 실행 이력 없음",
            "last_trigger_ok": True,
            "needs_manual_action": False,
            "webhook_configured": bool(settings.macrodroid_webhook_url),
        }
    next_dt = ensure_utc(state.next_auto_open_at)
    if state.needs_manual_action:
        remain = "⚠️ 오류 일시정지 (수동 재실행 필요)"
    elif state.auto_enabled and next_dt is not None and next_dt > ts:
        remain = format_duration(next_dt - ts)
    elif state.auto_enabled and next_dt is not None:
        remain = "곧 실행 예정"
    else:
        remain = "미예약"
    return {
        "auto_enabled": state.auto_enabled,
        "interval_hours": state.interval_hours,
        "last_opened_at": format_kst(state.last_opened_at),
        "last_opened_by": state.last_opened_by or "-",
        "next_auto_open_at": format_kst(state.next_auto_open_at),
        "remaining_text": remain,
        "last_trigger_status": state.last_trigger_status,
        "last_trigger_ok": state.last_trigger_ok,
        "needs_manual_action": state.needs_manual_action,
        "webhook_configured": bool(settings.macrodroid_webhook_url),
    }


def get_dashboard_overview(
    db: Session,
    settings: Settings,
    basis: str = "game",  # "game" | "chat"
    min_inactive_days: int = 0,
    only_never_played: bool = False,
    query: str = "",
    now: datetime | None = None,
) -> dict:
    ts = now or utc_now()
    members = db.scalars(
        select(Member).where(Member.room_name == settings.recruit_room_name)
    ).all()

    seven_days_ago = ts - timedelta(days=7)
    total_members = len(members)
    active_7d_game = 0
    inactive_7d_game = 0

    rows: list[dict] = []
    q_lower = query.strip().lower()

    for m in members:
        last_game_utc = ensure_utc(m.last_game_at)
        last_chat_utc = ensure_utc(m.last_active_at)

        if last_game_utc is not None and last_game_utc >= seven_days_ago:
            active_7d_game += 1
        else:
            inactive_7d_game += 1

        if q_lower and q_lower not in m.nickname.lower() and q_lower not in (m.last_game_name or "").lower():
            continue

        if only_never_played and m.game_count > 0:
            continue

        ref_dt = last_game_utc if basis == "game" else last_chat_utc
        if ref_dt is None:
            inactive_days = 9999
            inactive_text = "게임 기록 없음" if basis == "game" else "기록 없음"
        else:
            delta = ts - ref_dt
            inactive_days = max(0, int(delta.total_seconds() // 86400))
            inactive_text = format_duration(delta)

        if min_inactive_days > 0 and inactive_days < min_inactive_days:
            continue

        if ref_dt is None:
            status = "never"
            status_label = "미참여"
        elif inactive_days >= 14:
            status = "danger"
            status_label = f"{inactive_days}일 미활동"
        elif inactive_days >= 7:
            status = "warn"
            status_label = f"{inactive_days}일 미활동"
        else:
            status = "active"
            status_label = "활동중"

        rows.append(
            {
                "id": m.id,
                "nickname": m.nickname,
                "profile_hash": m.profile_hash,
                "game_count": m.game_count,
                "last_game_name": m.last_game_name or "-",
                "last_game_at": format_kst(last_game_utc),
                "last_game_elapsed": format_duration(ts - last_game_utc) if last_game_utc else "없음",
                "last_chat_at": format_kst(last_chat_utc),
                "last_chat_elapsed": format_duration(ts - last_chat_utc) if last_chat_utc else "없음",
                "message_count": m.message_count,
                "inactive_days": inactive_days,
                "inactive_text": inactive_text,
                "status": status,
                "status_label": status_label,
            }
        )

    # 미활동 기간이 긴 사람(또는 미참여) 순으로 정렬
    rows.sort(key=lambda r: (-r["inactive_days"], r["nickname"]))

    total_games_30d = db.scalar(
        select(func.count(GameRecord.id)).where(
            GameRecord.room_name == settings.recruit_room_name,
            GameRecord.recorded_at >= ts - timedelta(days=30),
        )
    ) or 0

    return {
        "summary": {
            "total_members": total_members,
            "active_7d_game": active_7d_game,
            "inactive_7d_game": inactive_7d_game,
            "total_games_30d": int(total_games_30d),
            "recruit_room_name": settings.recruit_room_name,
            "main_room_name": settings.main_room_name,
            "silent_recruit_mode": settings.silent_recruit_mode,
        },
        "members": rows,
        "voiceroom": get_voiceroom_status_dict(db, settings, now=ts),
    }


def list_game_records_data(
    db: Session,
    settings: Settings,
    nickname: str = "",
    game_name: str = "",
    days: int = 30,
    limit: int = 100,
    now: datetime | None = None,
) -> dict:
    ts = now or utc_now()
    stmt = select(GameRecord).where(GameRecord.room_name == settings.recruit_room_name)
    stats_stmt = select(GameRecord.game_name, func.count(GameRecord.id)).where(
        GameRecord.room_name == settings.recruit_room_name
    )

    if days > 0:
        cutoff = ts - timedelta(days=days)
        stmt = stmt.where(GameRecord.recorded_at >= cutoff)
        stats_stmt = stats_stmt.where(GameRecord.recorded_at >= cutoff)

    if nickname.strip():
        stmt = stmt.where(GameRecord.nickname == nickname.strip())
    if game_name.strip():
        stmt = stmt.where(GameRecord.game_name == game_name.strip())

    records = db.scalars(stmt.order_by(GameRecord.recorded_at.desc(), GameRecord.id.desc()).limit(limit)).all()
    stats_rows = db.execute(
        stats_stmt.group_by(GameRecord.game_name).order_by(func.count(GameRecord.id).desc()).limit(20)
    ).all()

    return {
        "records": [
            {
                "id": r.id,
                "nickname": r.nickname,
                "category": r.category,
                "game_name": r.game_name,
                "recorded_at": format_kst(r.recorded_at),
            }
            for r in records
        ],
        "stats": [{"game_name": name, "count": int(cnt)} for name, cnt in stats_rows],
    }


def list_users_and_roles(db: Session) -> dict:
    admins = db.scalars(select(AdminUser).order_by(AdminUser.role.asc(), AdminUser.nickname.asc())).all()
    admin_by_hash = {a.profile_hash: a for a in admins}

    # 본방/구인방에서 프로필 해시가 수집된 모든 유저 목록 (중복 해시 제거)
    members = db.scalars(
        select(Member)
        .where(Member.profile_hash != "")
        .order_by(Member.last_active_at.desc())
    ).all()
    seen_hashes: dict[str, dict] = {}
    for m in members:
        if m.profile_hash not in seen_hashes:
            role_obj = admin_by_hash.get(m.profile_hash)
            seen_hashes[m.profile_hash] = {
                "nickname": m.nickname,
                "profile_hash": m.profile_hash,
                "room_name": m.room_name,
                "last_active_at": format_kst(m.last_active_at),
                "role": role_obj.role if role_obj else "member",
            }

    return {
        "admins": [
            {
                "id": a.id,
                "nickname": a.nickname,
                "profile_hash": a.profile_hash,
                "role": a.role,
                "added_by": a.added_by,
            }
            for a in admins
        ],
        "candidates": list(seen_hashes.values()),
    }


def set_admin_role(
    db: Session,
    nickname: str,
    profile_hash: str,
    role: str,  # "admin" | "subadmin" | "member"
    added_by: str = "web_dashboard",
) -> tuple[bool, str]:
    p_hash = profile_hash.strip()
    if not p_hash:
        return False, "프로필 해시가 필요합니다. 해당 사용자가 카톡방에서 채팅을 1회 친 뒤 다시 시도해 주세요."

    existing = db.scalar(select(AdminUser).where(AdminUser.profile_hash == p_hash))
    if role == "member":
        if existing is not None:
            db.delete(existing)
            db.commit()
        return True, f"'{nickname}' 님의 관리자 권한을 해제했습니다."

    if role not in {"admin", "subadmin"}:
        return False, "올바르지 않은 권한입니다."

    if existing is not None:
        existing.role = role
        existing.nickname = nickname.strip() or existing.nickname
    else:
        db.add(
            AdminUser(
                nickname=nickname.strip() or "이름없음",
                profile_hash=p_hash,
                role=role,
                added_by=added_by,
            )
        )
    db.commit()
    label = "관리자" if role == "admin" else "부관리자"
    return True, f"'{nickname}' 님을 {label}로 지정했습니다."


# ============================================================
# 카카오톡(메신저봇R) 수신 메시지 핸들러
# ============================================================


async def handle_incoming_message(
    db: Session,
    settings: Settings,
    room: str,
    sender: str,
    profile_hash: str,
    msg: str,
    is_group_chat: bool,
    now: datetime | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
    gemini_caller: GeminiCaller | None = None,
) -> str | None:
    """
    메신저봇R에서 전달된 메시지를 처리합니다.
    - 구인방: 활동 시간 + 게임 기록을 백그라운드에서 조용히 자동 기록 (기본 무응답)
    - 본방: 관리자/부관리자의 /보이스룸 명령어만 처리 (나머지 관리 기능은 웹 홈페이지에서!)
    - 1:1 톡: /내해시, /관리자등록 지원
    """
    ts = now or utc_now()
    text = (msg or "").strip()
    if not text:
        return None

    # 1) 구인방/본방 모든 채팅의 멤버 활동 및 프로필 해시 자동 기록
    if is_group_chat and room in {settings.recruit_room_name, settings.main_room_name}:
        touch_member(db, room, sender, profile_hash, now=ts)

    # 2) 1:1 개인톡 전용 유틸 (/내해시, /관리자등록)
    if not is_group_chat:
        if text == "/내해시":
            return f"🔑 닉네임: {sender}\n프로필 해시: {profile_hash or '없음'}"
        if text.startswith("/관리자등록 "):
            pw = text[len("/관리자등록 ") :].strip()
            if not settings.admin_setup_password or pw != settings.admin_setup_password:
                return "⛔ 비밀번호가 올바르지 않습니다."
            if not profile_hash:
                return "⚠️ 프로필 해시를 확인할 수 없습니다."
            ok, message = set_admin_role(db, sender, profile_hash, "admin", added_by="dm_setup")
            return ("✅ " if ok else "⚠️ ") + message
        return None

    # 3) 구인방: 조용히 게임 기록 + 파티(합류/이탈/쫑) + 활동만 수집 (카톡방에 잡답장 안 띄움!)
    if room == settings.recruit_room_name:
        # 파티 양식 합류/이탈 또는 쫑/ㅉ 종료 처리
        process_party_message(db, room, sender, text, now=ts)

        # 고정 명령어(/오버워치, /롤, /배그, /발로란트) 및 양식 게임명 기록
        recorded, _, game_name = record_game_if_needed(
            db, settings, room, sender, profile_hash, text, now=ts
        )

        # 옵션(SEND_TEMPLATE_ON_COMMAND=true)인 경우에만 빈 양식 답장
        if settings.send_template_on_command:
            template_reply = get_template_for_command(text)
            if template_reply is not None:
                return template_reply

        if recorded and game_name and not settings.silent_recruit_mode:
            return f"📝 [{sender}] '{game_name}' 기록 완료!"
        return None

    # 4) 본방: 관리자/부관리자 전용 보이스룸 개최 명령어
    if room == settings.main_room_name:
        if text in {"/보이스룸", "/보이스룸 열기", "/보이스룸 시작"}:
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 보이스룸을 개최할 수 있습니다."
            ok, status_msg, state = await open_voice_room(
                db=db,
                settings=settings,
                triggered_by=sender,
                is_auto=False,
                now=ts,
                webhook_caller=webhook_caller,
            )
            next_str = format_kst(state.next_auto_open_at)
            if ok:
                return (
                    f"🎙️ {sender} 님의 요청으로 보이스룸을 개설합니다!\n"
                    f"⏰ 다음 {state.interval_hours}시간 자동 개설: {next_str}"
                )
            return (
                f"⚠️ 보이스룸 개설 신호 전송 실패: {status_msg}\n"
                f"추가 재시도를 중단했습니다. 홈페이지에서 수동으로 다시 열어 주세요."
            )

        if text == "/보이스룸 상태":
            info = get_voiceroom_status_dict(db, settings, now=ts)
            return (
                f"🎙️ 보이스룸 상태\n"
                f"• 자동 개설: {'ON' if info['auto_enabled'] else 'OFF'} ({info['interval_hours']}시간 주기)\n"
                f"• 마지막 개설: {info['last_opened_at']} ({info['last_opened_by']})\n"
                f"• 다음 자동 개설: {info['next_auto_open_at']} (남은 시간: {info['remaining_text']})"
            )

        # 본방 전용 Gemini AI ("머슴아 ...")
        ai_reply = await handle_main_room_ai_question(
            db=db,
            settings=settings,
            sender=sender,
            msg=text,
            now=ts,
            gemini_caller=gemini_caller or default_gemini_caller,
        )
        if ai_reply is not None:
            return ai_reply

    return None


# ============================================================
# 구인방 파티(그룹) 합류 · 이탈 · 동료 · 쫑 추적 로직
# ============================================================


def _load_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(x) for x in data if str(x).strip()]
    except Exception:
        pass
    return []


def _dump_str_list(items: list[str]) -> str:
    return json.dumps(items, ensure_ascii=False)


def _nick_matches(sender: str, candidate: str) -> bool:
    s = sender.strip().lower()
    c = candidate.strip().lower()
    if not s or not c:
        return False
    if s == c:
        return True
    if len(c) >= 2 and c in s:
        return True
    if len(s) >= 2 and s in c:
        return True
    return False


def _sender_belongs_to_party(sender: str, party: GameParty) -> bool:
    contributors = _load_str_list(party.contributor_senders_json)
    if sender in contributors or sender == party.created_by:
        return True
    members = _load_str_list(party.current_members_json) + _load_str_list(party.all_members_json)
    return any(_nick_matches(sender, m) for m in members)


def process_party_message(
    db: Session,
    room_name: str,
    sender: str,
    msg: str,
    now: datetime | None = None,
) -> GameParty | None:
    """
    구인방 메시지에서:
    1) 6종 게임 구인 양식(참여자 작성됨)을 감지해 파티 생성 / 합류 / 이탈 타임라인을 기록
    2) '쫑' / 'ㅉ' 신호를 감지해 해당 진행중 파티를 쫑(종료) 처리
    """
    ts = now or utc_now()

    # 1. 구인 양식 파싱
    form = parse_party_form(msg)
    if form is not None:
        cutoff = ts - timedelta(hours=18)
        active_same_game = db.scalars(
            select(GameParty)
            .where(
                GameParty.room_name == room_name,
                GameParty.status == "active",
                GameParty.game_name == form.game_name,
                GameParty.last_updated_at >= cutoff,
            )
            .order_by(GameParty.last_updated_at.desc())
        ).all()

        best_party: GameParty | None = None
        best_score = 0
        new_set = set(form.players) | set(form.waitlist)

        for cand in active_same_game:
            cand_cur = set(_load_str_list(cand.current_members_json))
            cand_all = set(_load_str_list(cand.all_members_json))
            cand_wait = set(_load_str_list(cand.waitlist_json))
            overlap = len(new_set & (cand_cur | cand_all | cand_wait))
            sender_match = _sender_belongs_to_party(sender, cand)
            time_match = bool(form.time_text and cand.time_text and form.time_text == cand.time_text)
            score = overlap * 10 + (5 if sender_match else 0) + (3 if time_match else 0)
            if score > best_score:
                best_score = score
                best_party = cand

        if best_party is not None and best_score >= 5:
            prev_cur = _load_str_list(best_party.current_members_json)
            prev_wait = _load_str_list(best_party.waitlist_json)
            prev_all = _load_str_list(best_party.all_members_json)
            contributors = _load_str_list(best_party.contributor_senders_json)

            joined = [p for p in form.players if p not in prev_cur]
            left = [p for p in prev_cur if p not in form.players]
            wait_joined = [w for w in form.waitlist if w not in prev_wait]
            wait_left = [w for w in prev_wait if w not in form.waitlist]

            for m in joined:
                db.add(
                    PartyEvent(
                        party_id=best_party.id,
                        event_type="join",
                        member_name=m,
                        actor_sender=sender,
                        detail="파티 합류",
                        occurred_at=ts,
                    )
                )
            for m in left:
                db.add(
                    PartyEvent(
                        party_id=best_party.id,
                        event_type="leave",
                        member_name=m,
                        actor_sender=sender,
                        detail="파티 이탈",
                        occurred_at=ts,
                    )
                )
            for w in wait_joined:
                db.add(
                    PartyEvent(
                        party_id=best_party.id,
                        event_type="wait_join",
                        member_name=w,
                        actor_sender=sender,
                        detail="대기 합류",
                        occurred_at=ts,
                    )
                )
            for w in wait_left:
                if w not in joined:
                    db.add(
                        PartyEvent(
                            party_id=best_party.id,
                            event_type="wait_leave",
                            member_name=w,
                            actor_sender=sender,
                            detail="대기 이탈",
                            occurred_at=ts,
                        )
                    )

            updated_all = list(prev_all)
            for m in form.players:
                if m not in updated_all:
                    updated_all.append(m)
            if sender not in contributors:
                contributors.append(sender)

            best_party.current_members_json = _dump_str_list(form.players)
            best_party.waitlist_json = _dump_str_list(form.waitlist)
            best_party.all_members_json = _dump_str_list(updated_all)
            best_party.contributor_senders_json = _dump_str_list(contributors)
            if form.note:
                best_party.note = form.note
            if form.time_text:
                best_party.time_text = form.time_text
            best_party.last_updated_at = ts
            db.commit()
            db.refresh(best_party)
            return best_party

        # 신규 파티 생성
        party = GameParty(
            room_name=room_name,
            category=form.category,
            game_name=form.game_name,
            note=form.note,
            time_text=form.time_text,
            status="active",
            created_by=sender,
            current_members_json=_dump_str_list(form.players),
            waitlist_json=_dump_str_list(form.waitlist),
            all_members_json=_dump_str_list(list(form.players)),
            contributor_senders_json=_dump_str_list([sender]),
            started_at=ts,
            last_updated_at=ts,
        )
        db.add(party)
        db.flush()

        db.add(
            PartyEvent(
                party_id=party.id,
                event_type="create",
                member_name="",
                actor_sender=sender,
                detail=f"{form.game_name} 파티 시작",
                occurred_at=ts,
            )
        )
        for m in form.players:
            db.add(
                PartyEvent(
                    party_id=party.id,
                    event_type="join",
                    member_name=m,
                    actor_sender=sender,
                    detail="최초 합류",
                    occurred_at=ts,
                )
            )
        for w in form.waitlist:
            db.add(
                PartyEvent(
                    party_id=party.id,
                    event_type="wait_join",
                    member_name=w,
                    actor_sender=sender,
                    detail="대기 합류",
                    occurred_at=ts,
                )
            )
        db.commit()
        db.refresh(party)
        return party

    # 2. '쫑' / 'ㅉ' 종료 신호 처리
    end_signal = parse_party_end_signal(msg)
    if end_signal is not None:
        active_parties = db.scalars(
            select(GameParty)
            .where(GameParty.room_name == room_name, GameParty.status == "active")
            .order_by(GameParty.last_updated_at.desc())
        ).all()
        if not active_parties:
            return None

        target: GameParty | None = None

        # 우선순위 1: 게임명 힌트가 있는 경우 (예: "롤 쫑", "리썰 ㅉ")
        if end_signal.game_hint:
            hint_lower = end_signal.game_hint.lower()
            hint_matches = [
                p
                for p in active_parties
                if hint_lower == p.game_name.lower() or hint_lower in p.game_name.lower()
            ]
            if hint_matches:
                # 같은 게임 파티가 여러 개면 보낸 사람이 속한 파티 우선
                sender_in_hint = [p for p in hint_matches if _sender_belongs_to_party(sender, p)]
                target = sender_in_hint[0] if sender_in_hint else hint_matches[0]

        # 우선순위 2: 단독 "쫑"/"ㅉ" -> 보낸 사람이 속한 가장 최근 진행중 파티
        if target is None and end_signal.game_hint is None:
            sender_matches = [p for p in active_parties if _sender_belongs_to_party(sender, p)]
            if sender_matches:
                target = sender_matches[0]
            elif len(active_parties) == 1:
                # 진행중 파티가 딱 1개뿐이면 해당 파티 종료
                target = active_parties[0]

        if target is None:
            return None

        target.status = "ended"
        target.ended_at = ts
        target.ended_by = sender
        target.last_updated_at = ts
        db.add(
            PartyEvent(
                party_id=target.id,
                event_type="end",
                member_name="",
                actor_sender=sender,
                detail=f"파티 쫑 ({end_signal.raw_text})",
                occurred_at=ts,
            )
        )
        db.commit()
        db.refresh(target)
        return target

    return None


def end_party_manually(
    db: Session,
    party_id: int,
    ended_by: str = "웹 대시보드(관리자)",
    now: datetime | None = None,
) -> tuple[bool, str]:
    party = db.get(GameParty, party_id)
    if party is None:
        return False, "파티를 찾을 수 없습니다."
    if party.status == "ended":
        return False, "이미 쫑 처리된 파티입니다."
    ts = now or utc_now()
    party.status = "ended"
    party.ended_at = ts
    party.ended_by = ended_by
    party.last_updated_at = ts
    db.add(
        PartyEvent(
            party_id=party.id,
            event_type="end",
            member_name="",
            actor_sender=ended_by,
            detail="수동 쫑 처리",
            occurred_at=ts,
        )
    )
    db.commit()
    return True, f"'{party.game_name}' 파티를 쫑 처리했습니다."


def delete_party_by_id(db: Session, party_id: int) -> bool:
    party = db.get(GameParty, party_id)
    if party is None:
        return False
    events = db.scalars(select(PartyEvent).where(PartyEvent.party_id == party_id)).all()
    for ev in events:
        db.delete(ev)
    db.delete(party)
    db.commit()
    return True


def list_parties_data(
    db: Session,
    settings: Settings,
    status: str = "all",  # "all" | "active" | "ended"
    game_q: str = "",
    member_q: str = "",
    month: str = "",  # "YYYY-MM"
    date_str: str = "",  # "YYYY-MM-DD"
    limit: int = 80,
    now: datetime | None = None,
) -> dict:
    ts = now or utc_now()
    kst_now = to_kst(ts) or ts
    cal_year, cal_month = kst_now.year, kst_now.month
    if month and len(month) == 7 and month[4] == "-":
        try:
            y_val, m_val = int(month[:4]), int(month[5:7])
            if 2000 <= y_val <= 2100 and 1 <= m_val <= 12:
                cal_year, cal_month = y_val, m_val
        except ValueError:
            pass

    all_room_parties = db.scalars(
        select(GameParty)
        .where(GameParty.room_name == settings.recruit_room_name)
        .order_by(GameParty.started_at.desc(), GameParty.id.desc())
        .limit(1000)
    ).all()

    active_count = sum(1 for p in all_room_parties if p.status == "active")
    ended_count = sum(1 for p in all_room_parties if p.status == "ended")

    gq = game_q.strip().lower()
    mq = member_q.strip().lower()
    dq = date_str.strip()

    # 동료(같이 게임한 사람) 통계 & 월간 캘린더 날짜별 집계
    companion_counts: Counter[str] = Counter()
    companion_games: dict[str, Counter[str]] = defaultdict(Counter)
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_games: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)

    calendar_days: dict[str, dict] = {}
    filtered_parties: list[GameParty] = []

    for p in all_room_parties:
        all_members = _load_str_list(p.all_members_json)
        if len(all_members) >= 2:
            if mq:
                matched_self = [m for m in all_members if mq in m.lower()]
                if matched_self:
                    for m in all_members:
                        if m not in matched_self:
                            companion_counts[m] += 1
                            companion_games[m][p.game_name] += 1
            else:
                for a, b in combinations(sorted(set(all_members)), 2):
                    pair_counts[(a, b)] += 1
                    pair_games[(a, b)][p.game_name] += 1

        if status != "all" and p.status != status:
            continue
        if gq and gq not in p.game_name.lower():
            continue
        if mq:
            cur_members = _load_str_list(p.current_members_json)
            wait_members = _load_str_list(p.waitlist_json)
            searchable = all_members + cur_members + wait_members + [p.created_by, p.ended_by]
            if not any(mq in s.lower() for s in searchable if s):
                continue

        start_kst = to_kst(ensure_utc(p.started_at))
        p_date = start_kst.strftime("%Y-%m-%d") if start_kst else ""

        # 요청한 월(YYYY-MM)에 해당하는 날짜별 카운트 집계 (검색/상태 필터 반영)
        if start_kst and start_kst.year == cal_year and start_kst.month == cal_month:
            day_bucket = calendar_days.get(p_date)
            if day_bucket is None:
                day_bucket = {"total": 0, "active": 0, "ended": 0, "games": []}
                calendar_days[p_date] = day_bucket
            day_bucket["total"] += 1
            if p.status == "active":
                day_bucket["active"] += 1
            else:
                day_bucket["ended"] += 1
            if p.game_name not in day_bucket["games"]:
                day_bucket["games"].append(p.game_name)

        if dq and p_date != dq:
            continue

        filtered_parties.append(p)

    filtered_parties = filtered_parties[:limit]
    party_ids = [p.id for p in filtered_parties]
    events_by_party: dict[int, list[dict]] = defaultdict(list)

    if party_ids:
        events = db.scalars(
            select(PartyEvent)
            .where(PartyEvent.party_id.in_(party_ids))
            .order_by(PartyEvent.occurred_at.asc(), PartyEvent.id.asc())
        ).all()
        for ev in events:
            events_by_party[ev.party_id].append(
                {
                    "id": ev.id,
                    "event_type": ev.event_type,
                    "member_name": ev.member_name,
                    "actor_sender": ev.actor_sender,
                    "detail": ev.detail,
                    "occurred_at": format_kst(ev.occurred_at),
                }
            )

    serialized: list[dict] = []
    for p in filtered_parties:
        cur = _load_str_list(p.current_members_json)
        all_m = _load_str_list(p.all_members_json)
        wait = _load_str_list(p.waitlist_json)
        left_m = [m for m in all_m if m not in cur]

        start_utc = ensure_utc(p.started_at)
        start_kst = to_kst(start_utc) if start_utc else None
        end_utc = ensure_utc(p.ended_at)
        if start_utc and end_utc:
            duration_text = format_duration(end_utc - start_utc)
        elif start_utc:
            duration_text = f"{format_duration(ts - start_utc)} 진행중"
        else:
            duration_text = "-"

        serialized.append(
            {
                "id": p.id,
                "category": p.category,
                "game_name": p.game_name,
                "note": p.note,
                "time_text": p.time_text,
                "status": p.status,
                "created_by": p.created_by,
                "current_members": cur,
                "all_members": all_m,
                "left_members": left_m,
                "waitlist": wait,
                "started_date": start_kst.strftime("%Y-%m-%d") if start_kst else "",
                "started_at": format_kst(start_utc),
                "ended_at": format_kst(end_utc) if end_utc else None,
                "started_ts": int(start_utc.timestamp()) if start_utc else 0,
                "ended_ts": int(end_utc.timestamp()) if end_utc else 0,
                "ended_by": p.ended_by or "-",
                "duration_text": duration_text,
                "events": events_by_party.get(p.id, []),
            }
        )

    # 진행중끼리(시작 시간순) 먼저, 그다음 쫑 완료끼리(시작/쫑 시간순) 정렬
    active_items = sorted(
        [item for item in serialized if item["status"] == "active"],
        key=lambda x: (x["started_ts"], x["id"]),
    )
    ended_items = sorted(
        [item for item in serialized if item["status"] != "active"],
        key=lambda x: (x["started_ts"], x["ended_ts"], x["id"]),
    )
    serialized = active_items + ended_items

    if mq:
        companions = [
            {
                "label": name,
                "count": int(cnt),
                "games": [g for g, _ in companion_games[name].most_common(5)],
            }
            for name, cnt in companion_counts.most_common(15)
        ]
    else:
        companions = [
            {
                "label": f"{a} & {b}",
                "count": int(cnt),
                "games": [g for g, _ in pair_games[(a, b)].most_common(5)],
            }
            for (a, b), cnt in pair_counts.most_common(15)
        ]

    return {
        "summary": {
            "active_count": active_count,
            "ended_count": ended_count,
            "total_count": active_count + ended_count,
        },
        "calendar": {
            "year": cal_year,
            "month": cal_month,
            "days": calendar_days,
        },
        "selected_date": dq or None,
        "parties": serialized,
        "companions": companions,
        "companion_mode": "member" if mq else "pairs",
    }


# ============================================================
# 본방 전용 Gemini AI 비서 ("머슴아 ...")
# ============================================================

GeminiCaller = Callable[[str, str, str, str, str], Awaitable[tuple[bool, str, str]]]


def _clean_kakao_ai_text(raw: str) -> str:
    text = (raw or "").strip()
    # 마크다운 기호 정리 (카톡 평문 가독성)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = text.replace("```", "").replace("`", "")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > 500:
        text = text[:497].rstrip() + "..."
    return text


async def default_gemini_caller(
    api_key: str,
    model_name: str,
    system_prompt: str,
    sender: str,
    question: str,
) -> tuple[bool, str, str]:
    """
    Google Gemini REST API 호출.
    반환: (성공여부, 답변텍스트, 상태메시지)
    """
    models_to_try = [model_name]
    if model_name != "gemini-flash-latest":
        models_to_try.append("gemini-flash-latest")

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [
            {
                "role": "user",
                "parts": [{"text": f"[{sender}] {question}"}],
            }
        ],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 450,
        },
    }

    last_error = "알 수 없는 오류"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            for idx, mdl in enumerate(models_to_try):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
                resp = await client.post(
                    url,
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                    json=payload,
                )
                if resp.status_code == 404 and idx + 1 < len(models_to_try):
                    continue
                if resp.status_code == 429:
                    return False, "잠시 숨 좀 돌리겠습니다 주인님! 조금 뒤에 다시 불러주세요.", "호출 한도 초과 (HTTP 429)"
                if resp.status_code in {400, 401, 403}:
                    return False, "AI 키 설정에 문제가 있습니다. 관리자 홈페이지에서 확인해 주세요.", f"인증/요청 오류 (HTTP {resp.status_code})"
                if resp.status_code != 200:
                    last_error = f"HTTP {resp.status_code}"
                    continue

                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return False, "죄송합니다 주인님, 그 질문에는 답하기가 어렵습니다.", "응답 후보 없음"

                parts = (candidates[0].get("content") or {}).get("parts") or []
                answer_chunks = [
                    p.get("text", "")
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought") and p.get("text")
                ]
                answer = _clean_kakao_ai_text("".join(answer_chunks))
                if not answer:
                    return False, "죄송합니다 주인님, 답변을 생성하지 못했습니다.", "빈 응답"
                return True, answer, f"성공 ({mdl})"
    except httpx.TimeoutException:
        return False, "생각이 조금 길어졌습니다 주인님! 한 번만 다시 물어봐 주세요.", "시간 초과 (Timeout)"
    except Exception as exc:
        logger.exception("Gemini API 호출 중 오류")
        return False, "잠시 오류가 발생했습니다 주인님. 조금 뒤에 다시 불러주세요.", f"오류 ({type(exc).__name__})"

    return False, "AI 응답 중 오류가 발생했습니다.", last_error


def extract_ai_question(msg: str, wake_word: str) -> tuple[bool, str]:
    """
    메시지가 호출어(기본 '머슴아' 또는 '/머슴아')로 시작하는지 판별합니다.
    반환: (호출여부, 질문텍스트)
    """
    text = (msg or "").strip()
    ww = (wake_word or "머슴아").strip()
    if not text or not ww:
        return False, ""

    matched_prefix: str | None = None
    for prefix in (ww, "/" + ww):
        if text == prefix:
            return True, ""
        if text.startswith(prefix):
            rest = text[len(prefix) :]
            # 호출어 바로 뒤에 공백이나 문장부호가 와야 자연스럽게 일치 ("머슴아", "머슴아,", "머슴아!", "머슴아?")
            if rest and (rest[0].isspace() or rest[0] in {",", ":", "!", "?", "~", "."}):
                matched_prefix = prefix
                break

    if matched_prefix is None:
        return False, ""

    question = text[len(matched_prefix) :].lstrip(" ,:!?~.\t\n").strip()
    return True, question


def _get_or_create_ai_config(db: Session, settings: Settings) -> AiConfig:
    cfg = db.get(AiConfig, 1)
    if cfg is None:
        cfg = AiConfig(
            id=1,
            enabled=True,
            wake_word="머슴아",
            model_name=settings.gemini_model,
            cooldown_seconds=5,
            system_prompt=DEFAULT_AI_SYSTEM_PROMPT,
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def get_ai_config_dict(db: Session, settings: Settings) -> dict:
    cfg = _get_or_create_ai_config(db, settings)
    return {
        "enabled": cfg.enabled,
        "wake_word": cfg.wake_word,
        "model_name": cfg.model_name,
        "cooldown_seconds": cfg.cooldown_seconds,
        "system_prompt": cfg.system_prompt,
        "api_key_configured": bool(settings.gemini_api_key),
        "total_calls": cfg.total_calls,
        "last_asked_by": cfg.last_asked_by or "-",
        "last_question": cfg.last_question or "-",
        "last_called_at": format_kst(cfg.last_called_at),
        "last_status": cfg.last_status,
        "main_room_name": settings.main_room_name,
    }


def update_ai_config(
    db: Session,
    settings: Settings,
    enabled: bool,
    wake_word: str,
    model_name: str,
    cooldown_seconds: int,
    system_prompt: str,
) -> dict:
    cfg = _get_or_create_ai_config(db, settings)
    cfg.enabled = enabled
    cfg.wake_word = (wake_word or "머슴아").strip()[:40] or "머슴아"
    cfg.model_name = (model_name or settings.gemini_model).strip()[:80] or "gemini-flash-latest"
    cfg.cooldown_seconds = max(0, min(300, int(cooldown_seconds)))
    cfg.system_prompt = (system_prompt or DEFAULT_AI_SYSTEM_PROMPT).strip() or DEFAULT_AI_SYSTEM_PROMPT
    db.commit()
    db.refresh(cfg)
    return get_ai_config_dict(db, settings)


async def ask_ai_directly(
    db: Session,
    settings: Settings,
    sender: str,
    question: str,
    now: datetime | None = None,
    enforce_cooldown: bool = True,
    gemini_caller: GeminiCaller = default_gemini_caller,
) -> tuple[bool, str | None, str]:
    """
    Gemini AI에 질문하고 상태/통계를 갱신합니다.
    반환: (성공여부, 답변텍스트(쿨타임이면 None), 상태메시지)
    """
    ts = now or utc_now()
    cfg = _get_or_create_ai_config(db, settings)

    if enforce_cooldown and cfg.cooldown_seconds > 0 and cfg.last_called_at is not None:
        last_utc = ensure_utc(cfg.last_called_at)
        if last_utc is not None and (ts - last_utc).total_seconds() < cfg.cooldown_seconds:
            return False, None, "쿨타임 중"

    if not settings.gemini_api_key:
        cfg.last_status = f"{format_kst(ts)} - GEMINI_API_KEY 미설정"
        db.commit()
        return False, "아직 제미나이 API 키가 연결되지 않았습니다 주인님! Railway 환경변수에 GEMINI_API_KEY를 넣어주세요.", "GEMINI_API_KEY 미설정"

    ok, reply_text, status_msg = await gemini_caller(
        settings.gemini_api_key,
        cfg.model_name or settings.gemini_model,
        cfg.system_prompt or DEFAULT_AI_SYSTEM_PROMPT,
        sender,
        question,
    )

    cfg.last_called_at = ts
    cfg.last_asked_by = sender
    cfg.last_question = question[:250]
    cfg.last_status = f"{format_kst(ts)} - {status_msg}"
    if ok:
        cfg.total_calls += 1
    db.commit()
    return ok, reply_text, status_msg


async def handle_main_room_ai_question(
    db: Session,
    settings: Settings,
    sender: str,
    msg: str,
    now: datetime | None = None,
    gemini_caller: GeminiCaller = default_gemini_caller,
) -> str | None:
    cfg = _get_or_create_ai_config(db, settings)
    if not cfg.enabled:
        return None

    called, question = extract_ai_question(msg, cfg.wake_word)
    if not called:
        return None

    if not question:
        return f"네, 주인님! 무엇을 도와드릴까요? (예: {cfg.wake_word} 오늘 저녁 메뉴 추천해줘)"

    _, reply_text, _ = await ask_ai_directly(
        db=db,
        settings=settings,
        sender=sender,
        question=question,
        now=now,
        enforce_cooldown=True,
        gemini_caller=gemini_caller,
    )
    return reply_text

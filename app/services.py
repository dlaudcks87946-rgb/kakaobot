from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, to_kst
from app.database import AdminUser, GameRecord, Member, VoiceRoomState, utc_now
from app.parsers import get_template_for_command, parse_game_from_message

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
    """채팅 수신 시 해당 방 멤버의 마지막 활동 시간과 메시지 수 갱신"""
    ts = now or utc_now()
    member = db.scalar(
        select(Member).where(Member.room_name == room_name, Member.nickname == nickname)
    )
    if member is None:
        member = Member(
            room_name=room_name,
            nickname=nickname,
            profile_hash=profile_hash,
            last_active_at=ts,
            message_count=1,
            created_at=ts,
        )
        db.add(member)
    else:
        member.last_active_at = ts
        member.message_count += 1
        if profile_hash:
            member.profile_hash = profile_hash

    # 등록된 관리자의 닉네임이 바뀌었다면 최신 닉네임 동기화
    if profile_hash:
        admin = db.scalar(select(AdminUser).where(AdminUser.profile_hash == profile_hash))
        if admin is not None and admin.nickname != nickname:
            admin.nickname = nickname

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

    # 3) 구인방: 조용히 게임 기록 & 활동만 수집 (카톡방에 명령어/잡답장 안 띄움!)
    if room == settings.recruit_room_name:
        template_reply = get_template_for_command(text)
        if template_reply is not None:
            return template_reply if settings.send_template_on_command else None

        recorded, _, game_name = record_game_if_needed(
            db, settings, room, sender, profile_hash, text, now=ts
        )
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

    return None

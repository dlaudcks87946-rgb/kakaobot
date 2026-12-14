from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Awaitable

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


def ensure_bootstrap_data(db: Session, settings: Settings) -> None:
    """서버 시작 시 기본 보이스룸 상태 레코드 및 부트스트랩 관리자 생성"""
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
    메시지에서 게임 정보를 추출해 기록합니다.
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
    """MacroDroid 웹훅을 호출해 보이스룸을 개설하고 48시간 타이머를 갱신합니다."""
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

    state.last_opened_at = ts
    state.last_opened_by = triggered_by
    state.next_auto_open_at = ts + timedelta(hours=state.interval_hours)
    state.last_trigger_status = f"{format_kst(ts)} - {status_msg}"
    db.commit()
    db.refresh(state)
    return ok, status_msg, state


async def check_and_run_auto_voiceroom(
    db: Session,
    settings: Settings,
    now: datetime | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
) -> bool:
    """48시간 자동 개설 시각이 도래했는지 검사하고 필요 시 실행합니다."""
    ts = now or utc_now()
    state = db.get(VoiceRoomState, 1)
    if state is None or not state.auto_enabled or state.next_auto_open_at is None:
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
        logger.info("자동 보이스룸 실행 완료: ok=%s, status=%s", ok, status_msg)
        return True
    return False


def _handle_inactive_query(db: Session, recruit_room: str, days: int, now: datetime) -> str:
    cutoff = now - timedelta(days=days)
    members = db.scalars(
        select(Member)
        .where(Member.room_name == recruit_room)
        .order_by(Member.last_active_at.asc())
    ).all()

    inactive_lines: list[str] = []
    for m in members:
        last_dt = ensure_utc(m.last_active_at)
        if last_dt is not None and last_dt <= cutoff:
            elapsed = format_duration(now - last_dt)
            inactive_lines.append(f"- {m.nickname} ({elapsed} 미활동 / 마지막: {format_kst(last_dt)})")

    if not inactive_lines:
        return f"✅ 구인방에 {days}일 이상 미활동 인원이 없습니다."

    header = f"📋 구인방 {days}일 이상 미활동 명단 ({len(inactive_lines)}명)\n"
    return header + "\n".join(inactive_lines[:50])


def _handle_member_record(db: Session, recruit_room: str, target_nick: str, now: datetime) -> str:
    member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == target_nick)
    )
    game_rows = db.execute(
        select(GameRecord.game_name, func.count(GameRecord.id), func.max(GameRecord.recorded_at))
        .where(GameRecord.room_name == recruit_room, GameRecord.nickname == target_nick)
        .group_by(GameRecord.game_name)
        .order_by(func.count(GameRecord.id).desc())
    ).all()

    if member is None and not game_rows:
        return f"❓ '{target_nick}' 님의 구인방 기록이 아직 없습니다."

    lines = [f"📊 [{target_nick}] 구인방 활동 & 게임 기록"]
    if member is not None:
        last_dt = ensure_utc(member.last_active_at)
        elapsed = format_duration(now - last_dt) if last_dt else "-"
        lines.append(f"• 마지막 활동: {format_kst(last_dt)} ({elapsed} 전)")
        lines.append(f"• 누적 채팅 수: {member.message_count}회")

    if game_rows:
        lines.append("• 플레이/구인 게임:")
        for game_name, count, last_played in game_rows[:15]:
            lines.append(f"  - {game_name}: {count}회 (최근 {format_kst(last_played)})")
    else:
        lines.append("• 기록된 게임 없음")

    return "\n".join(lines)


def _handle_game_stats(db: Session, recruit_room: str, days: int, now: datetime) -> str:
    cutoff = now - timedelta(days=days)
    rows = db.execute(
        select(GameRecord.game_name, func.count(GameRecord.id))
        .where(GameRecord.room_name == recruit_room, GameRecord.recorded_at >= cutoff)
        .group_by(GameRecord.game_name)
        .order_by(func.count(GameRecord.id).desc())
        .limit(15)
    ).all()

    if not rows:
        return f"📊 최근 {days}일간 구인방에 기록된 게임이 없습니다."

    lines = [f"🎮 최근 {days}일 구인방 게임 통계"]
    for idx, (game_name, count) in enumerate(rows, start=1):
        lines.append(f"{idx}. {game_name} — {count}회")
    return "\n".join(lines)


def _handle_rename_member(db: Session, recruit_room: str, old_nick: str, new_nick: str) -> str:
    old_member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == old_nick)
    )
    if old_member is None:
        return f"❓ '{old_nick}' 님의 기존 기록을 찾을 수 없습니다."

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

    db.commit()
    return f"✅ '{old_nick}' → '{new_nick}' 기록 이관을 완료했습니다."


def _handle_delete_member(db: Session, recruit_room: str, target_nick: str) -> str:
    member = db.scalar(
        select(Member).where(Member.room_name == recruit_room, Member.nickname == target_nick)
    )
    if member is None:
        return f"❓ '{target_nick}' 님의 기록이 없습니다."
    db.delete(member)
    db.commit()
    return f"🗑️ '{target_nick}' 님을 미활동 추적 목록에서 제거했습니다."


def _find_latest_profile_hash(db: Session, nickname: str) -> str | None:
    member = db.scalar(
        select(Member)
        .where(Member.nickname == nickname, Member.profile_hash != "")
        .order_by(Member.last_active_at.desc())
        .limit(1)
    )
    return member.profile_hash if member else None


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
    """메신저봇R에서 전달된 모든 메시지를 처리하고 답장 텍스트(없으면 None)를 반환합니다."""
    ts = now or utc_now()
    text = (msg or "").strip()
    if not text:
        return None

    # 1) 공통: 모든 방에서 멤버 프로필 해시/활동 기록 (본방 포함: 부관리자 등록 시 해시 조회 용도)
    if is_group_chat and room in {settings.recruit_room_name, settings.main_room_name}:
        touch_member(db, room, sender, profile_hash, now=ts)

    # 2) 공통 유틸 명령어 (어느 방/1:1톡에서도 가능)
    if text == "/내해시":
        return (
            f"🔑 내 프로필 정보\n"
            f"• 닉네임: {sender}\n"
            f"• 프로필 해시: {profile_hash or '없음'}"
        )

    if text.startswith("/관리자등록 "):
        if is_group_chat:
            return "⚠️ 보안을 위해 /관리자등록 은 봇 계정과의 1:1 채팅에서만 사용할 수 있습니다."
        pw = text[len("/관리자등록 ") :].strip()
        if not settings.admin_setup_password or pw != settings.admin_setup_password:
            return "⛔ 관리자 등록 비밀번호가 올바르지 않습니다."
        if not profile_hash:
            return "⚠️ 프로필 해시를 확인할 수 없습니다."
        existing = db.scalar(select(AdminUser).where(AdminUser.profile_hash == profile_hash))
        if existing:
            existing.role = "admin"
            existing.nickname = sender
        else:
            db.add(
                AdminUser(
                    nickname=sender,
                    profile_hash=profile_hash,
                    role="admin",
                    added_by="self_setup",
                )
            )
        db.commit()
        return f"✅ {sender} 님이 관리자(admin)로 등록되었습니다."

    if text == "/도움말":
        return (
            "🤖 오픈채팅 봇 명령어 안내\n"
            "[구인방]\n"
            "• /오버워치 /롤 /배그 /발로란트 → 게임 자동 기록\n"
            "• 스팀/기타 양식의 게임이름 칸 작성 → 해당 게임명 자동 기록\n"
            "• /기록 [닉네임] → 활동 및 게임 기록 조회\n"
            "• /게임통계 [일수] → 인기 게임 통계\n"
            "• /미활동 [일수] → 미활동 인원 조회 (관리자)\n"
            "• /닉변 [기존닉] [새닉], /멤버삭제 [닉네임] (관리자)\n"
            "[본방]\n"
            "• /보이스룸 → 보이스룸 개설 + 48시간 타이머 리셋 (관리자/부관리자)\n"
            "• /보이스룸 상태 → 자동 개설 남은 시간 확인\n"
            "• /보이스룸 자동 켜기|끄기 / /보이스룸 시간 [시간]\n"
            "[권한]\n"
            "• /내해시, /관리자목록, /부관리자추가 [닉], /부관리자삭제 [닉]"
        )

    # 3) 관리자 목록 및 부관리자 관리 (구인방 / 본방 공용)
    if text == "/관리자목록":
        admins = db.scalars(select(AdminUser).order_by(AdminUser.role.asc(), AdminUser.nickname.asc())).all()
        if not admins:
            return "등록된 관리자가 없습니다. /내해시 로 해시를 확인해 초기 관리자를 등록해 주세요."
        lines = ["👑 등록된 관리자 / 부관리자 목록"]
        for a in admins:
            role_label = "관리자" if a.role == "admin" else "부관리자"
            lines.append(f"- [{role_label}] {a.nickname}")
        return "\n".join(lines)

    if text.startswith("/부관리자추가 ") or text.startswith("/관리자추가 "):
        if get_admin_role(db, profile_hash) != "admin":
            return "⛔ 관리자만 권한을 추가할 수 있습니다."
        is_main_admin = text.startswith("/관리자추가 ")
        target_nick = text.split(" ", 1)[1].strip()
        target_hash = _find_latest_profile_hash(db, target_nick)
        if not target_hash:
            return f"❓ '{target_nick}' 님의 채팅 기록을 찾을 수 없습니다. 해당 분이 방에서 채팅을 한 번 친 뒤 다시 시도해 주세요."
        role = "admin" if is_main_admin else "subadmin"
        existing = db.scalar(select(AdminUser).where(AdminUser.profile_hash == target_hash))
        if existing:
            existing.role = role
            existing.nickname = target_nick
        else:
            db.add(
                AdminUser(
                    nickname=target_nick,
                    profile_hash=target_hash,
                    role=role,
                    added_by=sender,
                )
            )
        db.commit()
        label = "관리자" if is_main_admin else "부관리자"
        return f"✅ '{target_nick}' 님을 {label}로 등록했습니다."

    if text.startswith("/부관리자삭제 "):
        if get_admin_role(db, profile_hash) != "admin":
            return "⛔ 관리자만 부관리자를 삭제할 수 있습니다."
        target_nick = text[len("/부관리자삭제 ") :].strip()
        target = db.scalar(
            select(AdminUser).where(AdminUser.nickname == target_nick, AdminUser.role == "subadmin")
        )
        if target is None:
            return f"❓ '{target_nick}' 님은 부관리자 목록에 없습니다."
        db.delete(target)
        db.commit()
        return f"🗑️ '{target_nick}' 님의 부관리자 권한을 해제했습니다."

    # 4) 구인방 전용 로직
    if is_group_chat and room == settings.recruit_room_name:
        # 4-1. 단독 /스팀, /기타 양식 응답 옵션
        template_reply = get_template_for_command(text)
        if template_reply is not None:
            return template_reply if settings.send_template_on_command else None

        # 4-2. 게임 기록 파싱 (/오버워치, /롤, /배그, /발로란트, 스팀/기타 양식)
        recorded, category, game_name = record_game_if_needed(
            db, settings, room, sender, profile_hash, text, now=ts
        )
        if recorded and game_name:
            return f"📝 [{sender}] '{game_name}' 기록 완료!"

        # 4-3. 조회 및 관리 명령어
        if text == "/기록" or text.startswith("/기록 ") or text == "/활동" or text.startswith("/활동 "):
            parts = text.split(" ", 1)
            target_nick = parts[1].strip() if len(parts) > 1 and parts[1].strip() else sender
            return _handle_member_record(db, room, target_nick, ts)

        if text == "/게임통계" or text.startswith("/게임통계 "):
            parts = text.split(" ", 1)
            days = 30
            if len(parts) > 1 and parts[1].strip().isdigit():
                days = max(1, min(365, int(parts[1].strip())))
            return _handle_game_stats(db, room, days, ts)

        if text == "/미활동" or text.startswith("/미활동 "):
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 미활동 명단을 조회할 수 있습니다."
            parts = text.split(" ", 1)
            days = 7
            if len(parts) > 1 and parts[1].strip().isdigit():
                days = max(1, min(365, int(parts[1].strip())))
            return _handle_inactive_query(db, room, days, ts)

        if text.startswith("/닉변 "):
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 닉네임 기록을 이관할 수 있습니다."
            parts = text.split()
            if len(parts) != 3:
                return "사용법: /닉변 [기존닉네임] [새닉네임]"
            return _handle_rename_member(db, room, parts[1], parts[2])

        if text.startswith("/멤버삭제 "):
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 멤버를 삭제할 수 있습니다."
            target_nick = text[len("/멤버삭제 ") :].strip()
            return _handle_delete_member(db, room, target_nick)

        return None

    # 5) 본방 전용 로직 (보이스룸)
    if is_group_chat and room == settings.main_room_name:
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
                f"공기계 MacroDroid 웹훅 설정을 확인해 주세요.\n"
                f"(다음 자동 예약 시각: {next_str})"
            )

        if text == "/보이스룸 상태":
            state = db.get(VoiceRoomState, 1)
            if state is None:
                return "보이스룸 상태 정보가 없습니다."
            auto_str = "ON" if state.auto_enabled else "OFF"
            next_dt = ensure_utc(state.next_auto_open_at)
            remain = format_duration(next_dt - ts) if (state.auto_enabled and next_dt and next_dt > ts) else "미예약"
            return (
                f"🎙️ 보이스룸 자동 개설 상태\n"
                f"• 자동 개설: {auto_str} (주기: {state.interval_hours}시간)\n"
                f"• 마지막 개설: {format_kst(state.last_opened_at)} ({state.last_opened_by or '-'})\n"
                f"• 다음 자동 개설: {format_kst(state.next_auto_open_at)} (남은 시간: {remain})\n"
                f"• 최근 실행 결과: {state.last_trigger_status}"
            )

        if text in {"/보이스룸 자동 켜기", "/보이스룸 자동 끄기"}:
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 자동 개설을 변경할 수 있습니다."
            state = db.get(VoiceRoomState, 1)
            if state is None:
                state = VoiceRoomState(id=1, interval_hours=settings.voice_room_interval_hours)
                db.add(state)
            turn_on = text.endswith("켜기")
            state.auto_enabled = turn_on
            if turn_on and state.next_auto_open_at is None:
                state.next_auto_open_at = ts + timedelta(hours=state.interval_hours)
            db.commit()
            if turn_on:
                return f"✅ {state.interval_hours}시간 자동 보이스룸을 켰습니다. (다음 예정: {format_kst(state.next_auto_open_at)})"
            return "⏸️ 48시간 자동 보이스룸을 껐습니다."

        if text.startswith("/보이스룸 시간 "):
            if not is_admin_or_subadmin(db, profile_hash):
                return "⛔ 관리자 또는 부관리자만 주기를 변경할 수 있습니다."
            raw_hours = text[len("/보이스룸 시간 ") :].strip()
            if not raw_hours.isdigit() or not (1 <= int(raw_hours) <= 168):
                return "사용법: /보이스룸 시간 [1~168 사이 숫자] (예: /보이스룸 시간 48)"
            hours = int(raw_hours)
            state = db.get(VoiceRoomState, 1)
            if state is None:
                state = VoiceRoomState(id=1, auto_enabled=True, interval_hours=hours)
                db.add(state)
            else:
                state.interval_hours = hours
                if state.last_opened_at is not None:
                    state.next_auto_open_at = ensure_utc(state.last_opened_at) + timedelta(hours=hours)
            db.commit()
            return f"✅ 보이스룸 자동 개설 주기를 {hours}시간으로 변경했습니다. (다음 예정: {format_kst(state.next_auto_open_at)})"

    return None

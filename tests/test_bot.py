from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.config import Settings
from app.database import GameRecord, create_session_factory
from app.main import create_app
from app.parsers import ETC_TEMPLATE, STEAM_TEMPLATE, parse_game_from_message
from app.services import (
    check_and_run_auto_voiceroom,
    ensure_bootstrap_data,
    handle_incoming_message,
)
from sqlalchemy import select


def make_settings(db_path: str) -> Settings:
    return Settings(
        api_secret="test-secret",
        database_url=f"sqlite:///{db_path}",
        recruit_room_name="구인방",
        main_room_name="본방",
        bootstrap_admin_hashes=["hash_boss"],
        admin_setup_password="pw1234",
        macrodroid_webhook_url="https://trigger.macrodroid.com/testdev/open_voiceroom",
        voice_room_interval_hours=48,
        game_record_cooldown_minutes=10,
        send_template_on_command=False,
    )


def test_parse_fixed_and_template_games():
    assert parse_game_from_message("/오버워치").game_name == "오버워치"
    assert parse_game_from_message("/롤 칼바람 2명").game_name == "롤"
    assert parse_game_from_message("/배그").game_name == "배그"
    assert parse_game_from_message("/발로란트").game_name == "발로란트"

    # 단독 /스팀, /기타는 기록하지 않음
    assert parse_game_from_message("/스팀") is None
    assert parse_game_from_message("/기타") is None

    # 빈 양식은 기록하지 않음
    assert parse_game_from_message(STEAM_TEMPLATE) is None
    assert parse_game_from_message(ETC_TEMPLATE) is None

    # 사용자 제공 스팀 양식 (게임이름 채움)
    steam_filled = (
        "🎮 스팀 🎮\n"
        "🕹️ 게임이름 : 리썰 컴퍼니\n"
        "☑️ 특이사항 : 즐겜\n"
        "⏰ 시간 : 10시\n"
        "1. 철수\n"
        "2. \n"
        "3. \n"
        "4. \n"
        "대기 -"
    )
    parsed_steam = parse_game_from_message(steam_filled)
    assert parsed_steam is not None
    assert parsed_steam.category == "스팀"
    assert parsed_steam.game_name == "리썰 컴퍼니"

    # 사용자 제공 기타 양식 (게임 이름 채움)
    etc_filled = (
        "🕹️기타 🕹️\n"
        "🎯게임 이름 : 마인크래프트\n"
        "☑️ 특이사항 : 야생\n"
        "⏰ 시간 : 지금\n"
        "1. 영희\n"
        "2. \n"
        "3. \n"
        "4."
    )
    parsed_etc = parse_game_from_message(etc_filled)
    assert parsed_etc is not None
    assert parsed_etc.category == "기타"
    assert parsed_etc.game_name == "마인크래프트"


def test_recruit_room_activity_and_game_records(tmp_path):
    settings = make_settings(str(tmp_path / "bot1.db"))
    engine, SessionLocal = create_session_factory(settings.database_url)
    with SessionLocal() as db:
        ensure_bootstrap_data(db, settings)

        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        t_later = t0 + timedelta(days=10)

        # 잠수 유저 (10일 전 활동)
        asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "잠수유저", "hash_afk", "안녕하세요", True, now=t0
            )
        )
        # 활발한 유저 (오늘 활동 + 스팀 양식 + 고정 명령어 + 중복 쿨타임 테스트)
        reply1 = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", "/오버워치", True, now=t_later
            )
        )
        assert "오버워치" in (reply1 or "")

        # 5분 뒤 같은 게임 재입력 -> 쿨타임으로 중복 기록 안 됨
        reply_dup = asyncio.run(
            handle_incoming_message(
                db,
                settings,
                "구인방",
                "철수",
                "hash_cs",
                "/오버워치",
                True,
                now=t_later + timedelta(minutes=5),
            )
        )
        assert reply_dup is None

        # 스팀 양식 전송
        steam_msg = (
            "🎮 스팀 🎮\n"
            "🕹️ 게임이름 : 몬스터헌터 와일즈\n"
            "☑️ 특이사항 : 초보환영\n"
            "⏰ 시간 : 9시\n"
            "1. 철수\n2. \n3. \n4. \n대기 -"
        )
        reply_steam = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", steam_msg, True, now=t_later
            )
        )
        assert "몬스터헌터 와일즈" in (reply_steam or "")

        # DB 확인
        recs = db.scalars(select(GameRecord).where(GameRecord.nickname == "철수")).all()
        assert [r.game_name for r in recs] == ["오버워치", "몬스터헌터 와일즈"]

        # 일반 유저가 /미활동 조회 시 차단
        denied = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", "/미활동 7", True, now=t_later
            )
        )
        assert "관리자 또는 부관리자만" in (denied or "")

        # 관리자가 /미활동 7 조회 시 잠수유저 출력, 철수는 미포함
        inactive_list = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "방장", "hash_boss", "/미활동 7", True, now=t_later
            )
        )
        assert "잠수유저" in (inactive_list or "")
        assert "철수" not in (inactive_list or "")

        # /기록 조회
        rec_text = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", "/기록", True, now=t_later
            )
        )
        assert "몬스터헌터 와일즈" in (rec_text or "")
        assert "오버워치" in (rec_text or "")

    engine.dispose()


def test_voiceroom_permissions_and_48h_auto_trigger(tmp_path):
    settings = make_settings(str(tmp_path / "bot2.db"))
    engine, SessionLocal = create_session_factory(settings.database_url)
    webhook_calls: list[tuple[str, dict[str, str]]] = []

    async def fake_webhook(url: str, params: dict[str, str]):
        webhook_calls.append((url, params))
        return True, "성공 (HTTP 200)"

    with SessionLocal() as db:
        ensure_bootstrap_data(db, settings)
        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

        # 1) 일반 유저 보이스룸 시도 -> 차단
        r_normal = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "일반인", "hash_user", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "관리자 또는 부관리자만" in (r_normal or "")
        assert len(webhook_calls) == 0

        # 2) 관리자 닉네임 사칭(다른 프로필 해시) -> 차단!
        r_fake = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "방장", "hash_impersonator", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "관리자 또는 부관리자만" in (r_fake or "")
        assert len(webhook_calls) == 0

        # 3) 부관리자 등록 (먼저 부관리자가 본방에 채팅 1회 -> 관리자가 /부관리자추가)
        asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "부방장A", "hash_sub", "하이요", True, now=t0, webhook_caller=fake_webhook
            )
        )
        r_add = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "방장", "hash_boss", "/부관리자추가 부방장A", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "부관리자로 등록" in (r_add or "")

        # 4) 부관리자가 /보이스룸 실행 -> 성공 & 웹훅 1회 호출
        r_open = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "부방장A", "hash_sub", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "보이스룸을 개설합니다" in (r_open or "")
        assert len(webhook_calls) == 1
        assert webhook_calls[0][1]["source"] == "manual"

        # 5) 47시간 59분 경과 -> 자동 개설 아직 안 됨
        fired_early = asyncio.run(
            check_and_run_auto_voiceroom(
                db, settings, now=t0 + timedelta(hours=47, minutes=59), webhook_caller=fake_webhook
            )
        )
        assert fired_early is False
        assert len(webhook_calls) == 1

        # 6) 48시간 1분 경과 -> 48시간 자동 개설 발동!
        fired_due = asyncio.run(
            check_and_run_auto_voiceroom(
                db, settings, now=t0 + timedelta(hours=48, minutes=1), webhook_caller=fake_webhook
            )
        )
        assert fired_due is True
        assert len(webhook_calls) == 2
        assert webhook_calls[1][1]["source"] == "auto"

        # 7) 방금 자동 개설했으므로 1분 뒤 다시 체크해도 중복 발동 안 됨
        fired_again = asyncio.run(
            check_and_run_auto_voiceroom(
                db, settings, now=t0 + timedelta(hours=48, minutes=2), webhook_caller=fake_webhook
            )
        )
        assert fired_again is False
        assert len(webhook_calls) == 2

    engine.dispose()


def test_fastapi_webhook_auth_and_flow(tmp_path):
    settings = make_settings(str(tmp_path / "bot3.db"))
    app = create_app(settings=settings, enable_scheduler=False)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        # 잘못된 API 키 -> 401
        bad_resp = client.post(
            "/webhook",
            headers={"X-API-KEY": "wrong"},
            json={"room": "구인방", "msg": "/롤", "sender": "유저1", "profile_hash": "h1", "is_group_chat": True},
        )
        assert bad_resp.status_code == 401

        # 올바른 API 키 -> 200
        ok_resp = client.post(
            "/webhook",
            headers={"X-API-KEY": "test-secret"},
            json={"room": "구인방", "msg": "/롤", "sender": "유저1", "profile_hash": "h1", "is_group_chat": True},
        )
        assert ok_resp.status_code == 200
        assert "롤" in ok_resp.json()["reply"]

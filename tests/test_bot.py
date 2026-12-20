from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import GameRecord, Member, create_session_factory
from app.main import create_app
from app.parsers import ETC_TEMPLATE, STEAM_TEMPLATE, parse_game_from_message
from app.services import (
    check_and_run_auto_voiceroom,
    ensure_bootstrap_data,
    get_dashboard_overview,
    handle_incoming_message,
)


def make_settings(db_path: str) -> Settings:
    return Settings(
        api_secret="test-secret",
        database_url=f"sqlite:///{db_path}",
        recruit_room_name="구인방",
        main_room_name="본방",
        bootstrap_admin_hashes=["hash_boss"],
        admin_setup_password="pw1234",
        dashboard_password="pw1234",
        macrodroid_webhook_url="https://trigger.macrodroid.com/testdev/open_voiceroom",
        voice_room_interval_hours=48,
        game_record_cooldown_minutes=10,
        send_template_on_command=False,
        silent_recruit_mode=True,
        gemini_api_key="fake-gemini-key",
        gemini_model="gemini-flash-latest",
    )


def test_parse_fixed_and_template_games():
    assert parse_game_from_message("/오버워치").game_name == "오버워치"
    assert parse_game_from_message("/롤 칼바람 2명").game_name == "롤"
    assert parse_game_from_message("/배그").game_name == "배그"
    assert parse_game_from_message("/발로란트").game_name == "발로란트"

    assert parse_game_from_message("/스팀") is None
    assert parse_game_from_message("/기타") is None
    assert parse_game_from_message(STEAM_TEMPLATE) is None
    assert parse_game_from_message(ETC_TEMPLATE) is None

    steam_filled = (
        "🎮 스팀 🎮\n"
        "🕹️ 게임이름 : 리썰 컴퍼니\n"
        "☑️ 특이사항 : 즐겜\n"
        "⏰ 시간 : 10시\n"
        "1. 철수\n2. \n3. \n4. \n대기 -"
    )
    parsed_steam = parse_game_from_message(steam_filled)
    assert parsed_steam is not None
    assert parsed_steam.category == "스팀"
    assert parsed_steam.game_name == "리썰 컴퍼니"

    etc_filled = (
        "🕹️기타 🕹️\n"
        "🎯게임 이름 : 마인크래프트\n"
        "☑️ 특이사항 : 야생\n"
        "⏰ 시간 : 지금\n"
        "1. 영희\n2. \n3. \n4."
    )
    parsed_etc = parse_game_from_message(etc_filled)
    assert parsed_etc is not None
    assert parsed_etc.category == "기타"
    assert parsed_etc.game_name == "마인크래프트"


def test_silent_recruit_tracking_and_game_activity_metrics(tmp_path):
    settings = make_settings(str(tmp_path / "bot1.db"))
    engine, SessionLocal = create_session_factory(settings.database_url)
    with SessionLocal() as db:
        ensure_bootstrap_data(db, settings)
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        t_later = t0 + timedelta(days=10)

        # 채팅만 치고 게임 안 한 유저 (10일 전)
        r_chat = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "잠수유저", "hash_afk", "안녕하세요", True, now=t0
            )
        )
        assert r_chat is None

        # 활발한 유저: 구인방에서는 무응답(None)이지만 DB에 게임 & 활동 완벽 기록
        r_ow = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", "/오버워치", True, now=t_later
            )
        )
        assert r_ow is None

        # 5분 뒤 중복 -> 쿨타임 무시
        asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", "/오버워치", True, now=t_later + timedelta(minutes=5)
            )
        )

        # 스팀 양식 전송
        steam_msg = (
            "🎮 스팀 🎮\n"
            "🕹️ 게임이름 : 몬스터헌터 와일즈\n"
            "☑️ 특이사항 : 초보환영\n"
            "⏰ 시간 : 9시\n"
            "1. 철수\n2. \n3. \n4. \n대기 -"
        )
        r_steam = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "hash_cs", steam_msg, True, now=t_later
            )
        )
        assert r_steam is None

        # DB 상태 검증 (last_game_at, last_game_name, game_count)
        cs = db.scalar(select(Member).where(Member.nickname == "철수"))
        assert cs is not None
        assert cs.game_count == 2
        assert cs.last_game_name == "몬스터헌터 와일즈"
        assert cs.last_game_at is not None

        recs = db.scalars(select(GameRecord).where(GameRecord.nickname == "철수")).all()
        assert [r.game_name for r in recs] == ["오버워치", "몬스터헌터 와일즈"]

        # 대시보드 개요 (게임 활동 기준 7일+ 미활동 필터 -> 잠수유저만 조회)
        ov = get_dashboard_overview(db, settings, basis="game", min_inactive_days=7, now=t_later)
        assert ov["summary"]["total_members"] == 2
        assert ov["summary"]["active_7d_game"] == 1
        assert ov["summary"]["inactive_7d_game"] == 1
        assert [m["nickname"] for m in ov["members"]] == ["잠수유저"]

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

        # 일반 유저 & 사칭 유저 차단
        r_normal = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "일반인", "hash_user", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "관리자 또는 부관리자만" in (r_normal or "")
        assert len(webhook_calls) == 0

        r_fake = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "방장", "hash_impersonator", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "관리자 또는 부관리자만" in (r_fake or "")

        # 관리자 보이스룸 실행 성공
        r_open = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "방장", "hash_boss", "/보이스룸", True, now=t0, webhook_caller=fake_webhook
            )
        )
        assert "보이스룸을 개설합니다" in (r_open or "")
        assert len(webhook_calls) == 1

        # 47시간 59분 -> 아직 미발동
        assert (
            asyncio.run(
                check_and_run_auto_voiceroom(
                    db, settings, now=t0 + timedelta(hours=47, minutes=59), webhook_caller=fake_webhook
                )
            )
            is False
        )

        # 48시간 1분 -> 자동 개설 발동!
        assert (
            asyncio.run(
                check_and_run_auto_voiceroom(
                    db, settings, now=t0 + timedelta(hours=48, minutes=1), webhook_caller=fake_webhook
                )
            )
            is True
        )
        assert len(webhook_calls) == 2
        assert webhook_calls[1][1]["source"] == "auto"

    engine.dispose()


def test_web_dashboard_auth_crud_roles_and_voiceroom(tmp_path):
    settings = make_settings(str(tmp_path / "bot3.db"))
    webhook_calls: list[tuple[str, dict[str, str]]] = []

    async def fake_webhook(url: str, params: dict[str, str]):
        webhook_calls.append((url, params))
        return True, "성공 (HTTP 200)"

    app = create_app(settings=settings, webhook_caller=fake_webhook, enable_scheduler=False)

    with TestClient(app) as client:
        # 홈페이지 HTML 로드
        home = client.get("/")
        assert home.status_code == 200
        assert "오픈채팅" in home.text

        # 로그인 전 대시보드 API는 401 차단
        assert client.get("/api/dashboard/overview").status_code == 401

        # 잘못된 비밀번호 -> 401 (한글 포함 시도해도 500 나지 않고 401 반환)
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"password": "한글비번"}).status_code == 401
        from app.main import _safe_equals
        assert _safe_equals("한글비밀키", "한글비밀키") is True
        assert _safe_equals("한글비밀키", "다른키") is False

        # 올바른 비밀번호 로그인 -> 세션 쿠키 발급
        assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200
        assert client.get("/api/auth/me").json()["authenticated"] is True

        # 메신저봇R webhook으로 구인방/본방 메시지 유입
        client.post(
            "/webhook",
            headers={"X-API-KEY": "test-secret"},
            json={"room": "구인방", "msg": "/배그", "sender": "영희", "profile_hash": "hash_yh", "is_group_chat": True},
        )
        client.post(
            "/webhook",
            headers={"X-API-KEY": "test-secret"},
            json={"room": "본방", "msg": "안녕하세요", "sender": "부방장후보", "profile_hash": "hash_sub", "is_group_chat": True},
        )

        # 웹에서 활동 현황 확인
        ov = client.get("/api/dashboard/overview").json()
        assert ov["summary"]["total_members"] == 1
        assert ov["members"][0]["nickname"] == "영희"
        assert ov["members"][0]["last_game_name"] == "배그"

        # 웹에서 수동 게임 추가 & 삭제
        added = client.post(
            "/api/dashboard/games",
            json={"nickname": "영희", "game_name": "발로란트", "category": "수동"},
        )
        assert added.status_code == 200
        rec_id = added.json()["id"]
        assert client.get("/api/dashboard/overview").json()["members"][0]["game_count"] == 2
        assert client.delete(f"/api/dashboard/games/{rec_id}").status_code == 200
        assert client.get("/api/dashboard/overview").json()["members"][0]["game_count"] == 1

        # 웹에서 닉변 통합
        assert (
            client.post("/api/dashboard/members/rename", json={"old_nick": "영희", "new_nick": "새영희"}).status_code
            == 200
        )
        assert client.get("/api/dashboard/overview").json()["members"][0]["nickname"] == "새영희"

        # CSV 내보내기
        csv_res = client.get("/api/dashboard/export.csv")
        assert csv_res.status_code == 200
        assert "새영희" in csv_res.text

        # 멤버 일괄 등록 (중복 건너뛰기 검증)
        bulk_res = client.post(
            "/api/dashboard/members/bulk",
            json={"nicknames": ["새영희", "신규A", "신규B", "신규A"]},
        )
        assert bulk_res.status_code == 200
        assert bulk_res.json()["added"] == 2
        assert bulk_res.json()["skipped"] == 1

        # 웹에서 원클릭 부관리자 지정 -> 본방 /보이스룸 권한 즉시 적용
        assert (
            client.post(
                "/api/dashboard/admins/role",
                json={"nickname": "부방장후보", "profile_hash": "hash_sub", "role": "subadmin"},
            ).status_code
            == 200
        )
        vr_chat = client.post(
            "/webhook",
            headers={"X-API-KEY": "test-secret"},
            json={"room": "본방", "msg": "/보이스룸", "sender": "부방장후보", "profile_hash": "hash_sub", "is_group_chat": True},
        )
        assert "보이스룸을 개설합니다" in vr_chat.json()["reply"]
        assert len(webhook_calls) == 1

        # 웹 버튼으로 보이스룸 즉시 열기 & 주기 설정
        vr_web = client.post("/api/dashboard/voiceroom/open")
        assert vr_web.status_code == 200
        assert vr_web.json()["ok"] is True
        assert len(webhook_calls) == 2

        cfg_res = client.post(
            "/api/dashboard/voiceroom/config",
            json={"auto_enabled": True, "interval_hours": 48},
        )
        assert cfg_res.status_code == 200
        assert cfg_res.json()["voiceroom"]["interval_hours"] == 48


def test_voiceroom_auto_runs_once_and_pauses_on_error_for_manual_retry(tmp_path):
    settings = make_settings(str(tmp_path / "bot4.db"))
    should_succeed = {"ok": True}
    calls: list[dict[str, str]] = []

    async def dynamic_webhook(url: str, params: dict[str, str]):
        calls.append(params)
        if should_succeed["ok"]:
            return True, "성공 (HTTP 200)"
        return False, "실패 (HTTP 500)"

    app = create_app(settings=settings, webhook_caller=dynamic_webhook, enable_scheduler=False)
    SessionLocal = app.state.session_factory
    t0 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200

        # 1) 최초 수동 개설 성공 -> 48시간 뒤 자동 개설 예약됨
        with SessionLocal() as db:
            asyncio.run(
                handle_incoming_message(
                    db, settings, "본방", "방장", "hash_boss", "/보이스룸", True, now=t0, webhook_caller=dynamic_webhook
                )
            )
        assert len(calls) == 1

        # 2) 48시간 뒤 자동 개설 시 오류 발생 -> 딱 1회만 실행하고 중단!
        should_succeed["ok"] = False
        with SessionLocal() as db:
            fired = asyncio.run(
                check_and_run_auto_voiceroom(
                    db, settings, now=t0 + timedelta(hours=48, minutes=1), webhook_caller=dynamic_webhook
                )
            )
            assert fired is True
        assert len(calls) == 2

        vr_err = client.get("/api/dashboard/voiceroom").json()
        assert vr_err["needs_manual_action"] is True
        assert vr_err["last_trigger_ok"] is False
        assert vr_err["next_auto_open_at"] == "없음"

        # 3) 이후 스케줄러가 여러 번 돌아도 절대 자동 재시도하지 않음!
        with SessionLocal() as db:
            assert (
                asyncio.run(
                    check_and_run_auto_voiceroom(
                        db, settings, now=t0 + timedelta(hours=48, minutes=2), webhook_caller=dynamic_webhook
                    )
                )
                is False
            )
            assert (
                asyncio.run(
                    check_and_run_auto_voiceroom(
                        db, settings, now=t0 + timedelta(hours=50), webhook_caller=dynamic_webhook
                    )
                )
                is False
            )
        assert len(calls) == 2

        # 4) 관리자가 홈페이지에서 수동으로 다시 열기 -> 성공 시 오류 해제 & 다시 48시간 예약!
        should_succeed["ok"] = True
        retry_res = client.post("/api/dashboard/voiceroom/open")
        assert retry_res.status_code == 200
        assert retry_res.json()["ok"] is True
        vr_recovered = retry_res.json()["voiceroom"]
        assert vr_recovered["needs_manual_action"] is False
        assert vr_recovered["last_trigger_ok"] is True
        assert vr_recovered["next_auto_open_at"] != "없음"
        assert len(calls) == 3


def test_party_lifecycle_join_leave_jjong_and_companions(tmp_path):
    from app.parsers import (
        LOL_TEMPLATE,
        OVERWATCH_TEMPLATE,
        PUBG_TEMPLATE,
        VALORANT_TEMPLATE,
        parse_party_end_signal,
        parse_party_form,
    )

    # 1) 6종 빈 양식은 파티를 생성하지 않음
    for blank in (OVERWATCH_TEMPLATE, LOL_TEMPLATE, PUBG_TEMPLATE, VALORANT_TEMPLATE, STEAM_TEMPLATE, ETC_TEMPLATE):
        assert parse_party_form(blank) is None

    # 2) 쫑 / ㅉ 파서 정밀도 ('ㅉㅉ'는 오인식 안 함)
    assert parse_party_end_signal("쫑") is not None
    assert parse_party_end_signal("ㅉ") is not None
    assert parse_party_end_signal("롤 쫑").game_hint == "롤"
    assert parse_party_end_signal("옵치 ㅉ").game_hint == "오버워치"
    assert parse_party_end_signal("ㅉㅉ") is None

    settings = make_settings(str(tmp_path / "bot5.db"))
    app = create_app(settings=settings, enable_scheduler=False)
    SessionLocal = app.state.session_factory
    t0 = datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc)

    lol_1 = "⚔️ 롤 ⚔️\n☑️ 특이사항 : 칼바람\n⏰ 시간 : 10시\n1. 철수\n2. \n3. \n4. \n5."
    lol_2 = "⚔️ 롤 ⚔️\n☑️ 특이사항 : 칼바람\n⏰ 시간 : 10시\n1. 철수\n2. 영희\n3. \n4. \n5."
    lol_3 = "⚔️ 롤 ⚔️\n☑️ 특이사항 : 칼바람\n⏰ 시간 : 10시\n1. 철수\n2. 영희\n3. 민수\n4. \n5."
    lol_4 = "⚔️ 롤 ⚔️\n☑️ 특이사항 : 칼바람\n⏰ 시간 : 10시\n1. 철수\n2. 영희\n3. 지훈\n4. \n5."
    # 동시에 열리는 별도 롤 파티 (참여자 겹침 없음)
    lol_other = "⚔️ 롤 ⚔️\n☑️ 특이사항 : 협곡\n⏰ 시간 : 11시\n1. 동현\n2. 수진\n3. \n4. \n5."
    # 오버워치 파티
    ow_1 = "⌚️ 오버워치 ⌚️\n☑️ 특이사항 : 빠대\n⏰ 시간 : 지금\n1. 철수\n2. 영희\n3. \n4. \n5. \n6."

    with SessionLocal() as db:
        asyncio.run(handle_incoming_message(db, settings, "구인방", "철수/25", "h1", lol_1, True, now=t0))
        asyncio.run(handle_incoming_message(db, settings, "구인방", "영희/24", "h2", lol_2, True, now=t0 + timedelta(minutes=5)))
        asyncio.run(handle_incoming_message(db, settings, "구인방", "민수/26", "h3", lol_3, True, now=t0 + timedelta(minutes=12)))
        # 민수 빠지고 지훈 합류
        asyncio.run(handle_incoming_message(db, settings, "구인방", "철수/25", "h1", lol_4, True, now=t0 + timedelta(minutes=40)))
        # 별도 동시 롤 파티
        asyncio.run(handle_incoming_message(db, settings, "구인방", "동현", "h4", lol_other, True, now=t0 + timedelta(minutes=45)))
        # 오버워치 파티
        asyncio.run(handle_incoming_message(db, settings, "구인방", "철수/25", "h1", ow_1, True, now=t0 + timedelta(minutes=50)))

        # 철수가 '롤 쫑' -> 파티 #1만 종료 (동현의 롤 파티와 오버워치는 계속 진행중!)
        asyncio.run(handle_incoming_message(db, settings, "구인방", "철수/25", "h1", "롤 쫑", True, now=t0 + timedelta(hours=2)))
        # 동현이 단독 'ㅉ' -> 동현이 속한 롤 파티 #2 종료!
        asyncio.run(handle_incoming_message(db, settings, "구인방", "동현", "h4", "ㅉ", True, now=t0 + timedelta(hours=2, minutes=10)))
        # 일반 감탄사 'ㅉㅉ' -> 오버워치 파티에 영향 없음!
        asyncio.run(handle_incoming_message(db, settings, "구인방", "철수/25", "h1", "ㅉㅉ", True, now=t0 + timedelta(hours=2, minutes=15)))

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200
        res = client.get("/api/dashboard/parties").json()
        assert res["summary"]["total_count"] == 3
        assert res["summary"]["active_count"] == 1  # 오버워치만 진행중
        assert res["summary"]["ended_count"] == 2

        # 진행중이 먼저 나오고, 쫑 완료끼리 시간 순서대로 정렬되는지 검증
        assert [p["status"] for p in res["parties"]] == ["active", "ended", "ended"]
        ended_only = [p for p in res["parties"] if p["status"] == "ended"]
        assert ended_only[0]["started_ts"] <= ended_only[1]["started_ts"]

        # 철수의 롤 파티 상세 타임라인 검증
        cs_lol = next(p for p in res["parties"] if p["game_name"] == "롤" and "철수" in p["all_members"])
        assert cs_lol["status"] == "ended"
        assert cs_lol["current_members"] == ["철수", "영희", "지훈"]
        assert cs_lol["left_members"] == ["민수"]
        assert set(cs_lol["all_members"]) == {"철수", "영희", "민수", "지훈"}

        ev_summary = [(e["event_type"], e["member_name"]) for e in cs_lol["events"]]
        assert ("join", "철수") in ev_summary
        assert ("join", "영희") in ev_summary
        assert ("join", "민수") in ev_summary
        assert ("leave", "민수") in ev_summary
        assert ("join", "지훈") in ev_summary
        assert ("end", "") in ev_summary

        # 철수 동료 검색 -> 영희와 2회 (롤 + 오버워치) 함께 플레이!
        cs_filter = client.get("/api/dashboard/parties", params={"member": "철수"}).json()
        assert cs_filter["companion_mode"] == "member"
        top_comp = cs_filter["companions"][0]
        assert top_comp["label"] == "영희"
        assert top_comp["count"] == 2
        assert set(top_comp["games"]) == {"롤", "오버워치"}

        # 진행중인 오버워치 파티를 웹에서 수동 쫑 처리
        ow_party = next(p for p in res["parties"] if p["game_name"] == "오버워치")
        end_res = client.post(f"/api/dashboard/parties/{ow_party['id']}/end")
        assert end_res.status_code == 200
        assert client.get("/api/dashboard/parties", params={"status": "active"}).json()["summary"]["active_count"] == 0

        # 월간 캘린더 날짜별 개수 집계 & 날짜 클릭 필터 검증 (t0 = 2026-12-15 13:00 UTC = 22:00 KST)
        cal_res = client.get("/api/dashboard/parties", params={"month": "2026-12", "date": "2026-12-15"}).json()
        assert cal_res["calendar"]["year"] == 2026
        assert cal_res["calendar"]["month"] == 12
        assert cal_res["calendar"]["days"]["2026-12-15"]["total"] == 3
        assert len(cal_res["parties"]) == 3

        empty_day = client.get("/api/dashboard/parties", params={"month": "2026-12", "date": "2026-12-14"}).json()
        assert len(empty_day["parties"]) == 0


def test_main_room_only_meoseum_gemini_ai(tmp_path):
    from app.services import extract_ai_question

    # 호출어 파싱 검증
    assert extract_ai_question("머슴아", "머슴아") == (True, "")
    assert extract_ai_question("머슴아 오늘 저녁 추천해줘", "머슴아") == (True, "오늘 저녁 추천해줘")
    assert extract_ai_question("머슴아, 롤 팁 알려줘", "머슴아") == (True, "롤 팁 알려줘")
    assert extract_ai_question("/머슴아 오버워치 팁", "머슴아") == (True, "오버워치 팁")
    assert extract_ai_question("머슴아닌데", "머슴아") == (False, "")
    assert extract_ai_question("안녕하세요", "머슴아") == (False, "")

    settings = make_settings(str(tmp_path / "bot6.db"))
    ai_calls: list[tuple[str, str]] = []

    async def fake_gemini(api_key: str, model: str, system_prompt: str, sender: str, question: str):
        ai_calls.append((sender, question))
        return True, f"주인님! '{question}'에 대한 추천은 치킨입니다.", f"성공 ({model})"

    app = create_app(settings=settings, gemini_caller=fake_gemini, enable_scheduler=False)
    SessionLocal = app.state.session_factory
    t0 = datetime(2026, 12, 18, 14, 0, tzinfo=timezone.utc)

    with SessionLocal() as db:
        # 1) 구인방에서 '머슴아' 부르면 절대 대답하지 않음!
        r_recruit = asyncio.run(
            handle_incoming_message(
                db, settings, "구인방", "철수", "h1", "머슴아 저녁 추천해줘", True, now=t0, gemini_caller=fake_gemini
            )
        )
        assert r_recruit is None
        assert len(ai_calls) == 0

        # 2) 본방에서 질문 없이 '머슴아'만 부르면 API 호출 없이 인사 응답
        r_ping = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "철수", "h1", "머슴아", True, now=t0, gemini_caller=fake_gemini
            )
        )
        assert "주인님" in (r_ping or "")
        assert len(ai_calls) == 0

        # 3) 본방에서 '머슴아 저녁 추천해줘' -> Gemini 응답!
        r_ans = asyncio.run(
            handle_incoming_message(
                db, settings, "본방", "철수", "h1", "머슴아 저녁 추천해줘", True, now=t0, gemini_caller=fake_gemini
            )
        )
        assert "치킨" in (r_ans or "")
        assert len(ai_calls) == 1

        # 4) 2초 뒤 연속 호출 -> 5초 쿨타임으로 조용히 무시
        r_cool = asyncio.run(
            handle_incoming_message(
                db,
                settings,
                "본방",
                "영희",
                "h2",
                "머슴아 야식 추천해줘",
                True,
                now=t0 + timedelta(seconds=2),
                gemini_caller=fake_gemini,
            )
        )
        assert r_cool is None
        assert len(ai_calls) == 1

        # 5) 6초 뒤 호출 -> 정상 응답
        r_ans2 = asyncio.run(
            handle_incoming_message(
                db,
                settings,
                "본방",
                "영희",
                "h2",
                "머슴아 야식 추천해줘",
                True,
                now=t0 + timedelta(seconds=6),
                gemini_caller=fake_gemini,
            )
        )
        assert "야식 추천해줘" in (r_ans2 or "")
        assert len(ai_calls) == 2

    # 6) 웹 대시보드 AI 설정 & 테스트 API 검증
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200
        info = client.get("/api/dashboard/ai").json()
        assert info["enabled"] is True
        assert info["wake_word"] == "머슴아"
        assert info["total_calls"] == 2

        test_res = client.post("/api/dashboard/ai/test", json={"question": "웹 테스트 질문"}).json()
        assert test_res["ok"] is True
        assert "웹 테스트 질문" in test_res["reply"]

        # OFF로 끄면 본방에서 불러도 무응답
        cfg_off = client.post(
            "/api/dashboard/ai/config",
            json={
                "enabled": False,
                "wake_word": "머슴아",
                "model_name": "gemini-flash-latest",
                "cooldown_seconds": 5,
                "system_prompt": "테스트 프롬프트",
            },
        )
        assert cfg_off.status_code == 200
        res_off = client.post(
            "/webhook",
            headers={"X-API-KEY": "test-secret"},
            json={"room": "본방", "msg": "머슴아 안녕", "sender": "철수", "profile_hash": "h1", "is_group_chat": True},
        )
        assert res_off.json()["reply"] is None

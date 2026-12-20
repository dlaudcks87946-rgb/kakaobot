from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import Settings, load_settings
from app.database import VoiceRoomState, create_session_factory, utc_now
from app.services import (
    GeminiCaller,
    WebhookCaller,
    add_bulk_members,
    add_manual_game_record,
    add_manual_member,
    ask_ai_directly,
    check_and_run_auto_voiceroom,
    default_gemini_caller,
    default_webhook_caller,
    delete_game_record_by_id,
    delete_member_by_nick,
    delete_party_by_id,
    end_party_manually,
    ensure_bootstrap_data,
    ensure_utc,
    get_ai_config_dict,
    get_dashboard_overview,
    get_voiceroom_status_dict,
    handle_incoming_message,
    list_game_records_data,
    list_parties_data,
    list_users_and_roles,
    open_voice_room,
    rename_member_records,
    set_admin_role,
    update_ai_config,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kakao-bot")

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE_NAME = "kakaobot_session"


class WebhookPayload(BaseModel):
    room: str = Field(..., min_length=1)
    msg: str = Field(...)
    sender: str = Field(..., min_length=1)
    profile_hash: str = Field(default="")
    is_group_chat: bool = Field(default=True)


class WebhookResponse(BaseModel):
    reply: str | None = None


class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1)


class ManualMemberRequest(BaseModel):
    nickname: str = Field(..., min_length=1, max_length=120)


class BulkMembersRequest(BaseModel):
    nicknames: list[str] = Field(..., min_length=1, max_length=500)


class RenameMemberRequest(BaseModel):
    old_nick: str = Field(..., min_length=1, max_length=120)
    new_nick: str = Field(..., min_length=1, max_length=120)


class ManualGameRequest(BaseModel):
    nickname: str = Field(..., min_length=1, max_length=120)
    game_name: str = Field(..., min_length=1, max_length=120)
    category: str = Field(default="수동", max_length=32)


class VoiceRoomConfigRequest(BaseModel):
    auto_enabled: bool
    interval_hours: int = Field(default=48, ge=1, le=168)


class RoleUpdateRequest(BaseModel):
    nickname: str = Field(..., min_length=1, max_length=120)
    profile_hash: str = Field(..., min_length=1, max_length=128)
    role: str = Field(..., pattern="^(admin|subadmin|member)$")


class AiConfigRequest(BaseModel):
    enabled: bool = True
    wake_word: str = Field(default="머슴아", min_length=1, max_length=40)
    model_name: str = Field(default="gemini-flash-latest", min_length=1, max_length=80)
    cooldown_seconds: int = Field(default=5, ge=0, le=300)
    system_prompt: str = Field(..., min_length=1, max_length=4000)


class AiTestRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)


def _safe_equals(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def _make_session_token(cfg: Settings) -> str:
    msg = f"kakaobot-dashboard:{cfg.dashboard_password}".encode("utf-8")
    key = cfg.api_secret.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def create_app(
    settings: Settings | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
    gemini_caller: GeminiCaller = default_gemini_caller,
    enable_scheduler: bool = True,
) -> FastAPI:
    cfg = settings or load_settings()
    engine, SessionLocal = create_session_factory(cfg.database_url)
    expected_token = _make_session_token(cfg)

    with SessionLocal() as db:
        ensure_bootstrap_data(db, cfg)

    async def scheduler_loop() -> None:
        logger.info("보이스룸 48시간 자동 스케줄러 시작")
        while True:
            try:
                with SessionLocal() as db:
                    await check_and_run_auto_voiceroom(
                        db=db,
                        settings=cfg,
                        webhook_caller=webhook_caller,
                    )
            except Exception:
                logger.exception("보이스룸 스케줄러 실행 중 오류 발생")
            await asyncio.sleep(60)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        task: asyncio.Task | None = None
        if enable_scheduler:
            task = asyncio.create_task(scheduler_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            engine.dispose()

    app = FastAPI(title="KakaoTalk OpenChat Bot Dashboard", lifespan=lifespan)
    app.state.settings = cfg
    app.state.session_factory = SessionLocal

    def require_dashboard_auth(
        kakaobot_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    ) -> None:
        if not kakaobot_session or not _safe_equals(kakaobot_session, expected_token):
            raise HTTPException(status_code=401, detail="로그인이 필요합니다.")

    # ------------------------------------------------------------
    # 기본 페이지 & 헬스체크
    # ------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def index():
        html_path = STATIC_DIR / "index.html"
        if not html_path.exists():
            return HTMLResponse("<h1>Dashboard UI not found</h1>", status_code=404)
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    # ------------------------------------------------------------
    # 메신저봇R Webhook
    # ------------------------------------------------------------
    @app.post("/webhook", response_model=WebhookResponse)
    async def webhook(
        payload: WebhookPayload,
        x_api_key: str = Header(default=""),
    ):
        if not _safe_equals(x_api_key, cfg.api_secret):
            raise HTTPException(status_code=401, detail="Invalid API key")

        with SessionLocal() as db:
            reply = await handle_incoming_message(
                db=db,
                settings=cfg,
                room=payload.room,
                sender=payload.sender,
                profile_hash=payload.profile_hash,
                msg=payload.msg,
                is_group_chat=payload.is_group_chat,
                webhook_caller=webhook_caller,
                gemini_caller=gemini_caller,
            )
        return WebhookResponse(reply=reply)

    # ------------------------------------------------------------
    # 웹 대시보드 로그인 / 인증
    # ------------------------------------------------------------
    @app.get("/api/auth/me")
    async def auth_me(
        kakaobot_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    ):
        ok = bool(kakaobot_session and _safe_equals(kakaobot_session, expected_token))
        return {"authenticated": ok}

    @app.post("/api/auth/login")
    async def auth_login(body: LoginRequest, response: Response):
        if not _safe_equals(body.password.strip(), cfg.dashboard_password):
            raise HTTPException(status_code=401, detail="비밀번호가 올바르지 않습니다.")
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=expected_token,
            httponly=True,
            samesite="lax",
            max_age=60 * 60 * 24 * 14,  # 14일 유지
        )
        return {"ok": True}

    @app.post("/api/auth/logout")
    async def auth_logout(response: Response):
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    # ------------------------------------------------------------
    # 웹 대시보드: 활동/미활동 & 멤버 관리
    # ------------------------------------------------------------
    @app.get("/api/dashboard/overview", dependencies=[Depends(require_dashboard_auth)])
    async def api_overview(
        basis: str = Query(default="game", pattern="^(game|chat)$"),
        min_inactive_days: int = Query(default=0, ge=0, le=365),
        only_never_played: bool = Query(default=False),
        q: str = Query(default=""),
    ):
        with SessionLocal() as db:
            return get_dashboard_overview(
                db=db,
                settings=cfg,
                basis=basis,
                min_inactive_days=min_inactive_days,
                only_never_played=only_never_played,
                query=q,
            )

    @app.post("/api/dashboard/members", dependencies=[Depends(require_dashboard_auth)])
    async def api_add_member(body: ManualMemberRequest):
        with SessionLocal() as db:
            ok, msg = add_manual_member(db, cfg.recruit_room_name, body.nickname)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "message": msg}

    @app.post("/api/dashboard/members/bulk", dependencies=[Depends(require_dashboard_auth)])
    async def api_add_bulk_members(body: BulkMembersRequest):
        with SessionLocal() as db:
            added, skipped = add_bulk_members(db, cfg.recruit_room_name, body.nicknames)
        return {
            "ok": True,
            "added": added,
            "skipped": skipped,
            "message": f"{added}명 등록 완료 (중복 {skipped}명 제외)",
        }

    @app.post("/api/dashboard/members/rename", dependencies=[Depends(require_dashboard_auth)])
    async def api_rename_member(body: RenameMemberRequest):
        with SessionLocal() as db:
            ok, msg = rename_member_records(db, cfg.recruit_room_name, body.old_nick, body.new_nick)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "message": msg}

    @app.delete("/api/dashboard/members/{nickname}", dependencies=[Depends(require_dashboard_auth)])
    async def api_delete_member(nickname: str, delete_records: bool = Query(default=False)):
        with SessionLocal() as db:
            ok, msg = delete_member_by_nick(db, cfg.recruit_room_name, nickname, delete_records=delete_records)
        if not ok:
            raise HTTPException(status_code=404, detail=msg)
        return {"ok": True, "message": msg}

    @app.get("/api/dashboard/export.csv", dependencies=[Depends(require_dashboard_auth)])
    async def api_export_csv():
        with SessionLocal() as db:
            data = get_dashboard_overview(db=db, settings=cfg, basis="game")

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["닉네임", "상태", "게임 횟수", "최근 게임", "마지막 게임 활동", "게임 경과", "마지막 채팅", "채팅 횟수"])
        for m in data["members"]:
            writer.writerow(
                [
                    m["nickname"],
                    m["status_label"],
                    m["game_count"],
                    m["last_game_name"],
                    m["last_game_at"],
                    m["last_game_elapsed"],
                    m["last_chat_at"],
                    m["message_count"],
                ]
            )
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return StreamingResponse(
            io.BytesIO(csv_bytes),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="openchat_activity.csv"'},
        )

    # ------------------------------------------------------------
    # 웹 대시보드: 게임 기록 & 통계
    # ------------------------------------------------------------
    @app.get("/api/dashboard/games", dependencies=[Depends(require_dashboard_auth)])
    async def api_games(
        nickname: str = Query(default=""),
        game_name: str = Query(default=""),
        days: int = Query(default=30, ge=0, le=3650),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        with SessionLocal() as db:
            return list_game_records_data(
                db=db,
                settings=cfg,
                nickname=nickname,
                game_name=game_name,
                days=days,
                limit=limit,
            )

    @app.post("/api/dashboard/games", dependencies=[Depends(require_dashboard_auth)])
    async def api_add_game(body: ManualGameRequest):
        with SessionLocal() as db:
            rec = add_manual_game_record(
                db=db,
                recruit_room=cfg.recruit_room_name,
                nickname=body.nickname,
                game_name=body.game_name,
                category=body.category,
            )
        return {"ok": True, "id": rec.id}

    @app.delete("/api/dashboard/games/{record_id}", dependencies=[Depends(require_dashboard_auth)])
    async def api_delete_game(record_id: int):
        with SessionLocal() as db:
            ok = delete_game_record_by_id(db, record_id)
        if not ok:
            raise HTTPException(status_code=404, detail="기록을 찾을 수 없습니다.")
        return {"ok": True}

    # ------------------------------------------------------------
    # 웹 대시보드: 게임 파티(그룹) 합류 · 이탈 · 동료 · 쫑 기록
    # ------------------------------------------------------------
    @app.get("/api/dashboard/parties", dependencies=[Depends(require_dashboard_auth)])
    async def api_parties(
        status: str = Query(default="all", pattern="^(all|active|ended)$"),
        game: str = Query(default=""),
        member: str = Query(default=""),
        month: str = Query(default=""),
        date: str = Query(default=""),
        limit: int = Query(default=80, ge=1, le=300),
    ):
        with SessionLocal() as db:
            return list_parties_data(
                db=db,
                settings=cfg,
                status=status,
                game_q=game,
                member_q=member,
                month=month,
                date_str=date,
                limit=limit,
            )

    @app.post("/api/dashboard/parties/{party_id}/end", dependencies=[Depends(require_dashboard_auth)])
    async def api_end_party(party_id: int):
        with SessionLocal() as db:
            ok, msg = end_party_manually(db, party_id)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "message": msg}

    @app.delete("/api/dashboard/parties/{party_id}", dependencies=[Depends(require_dashboard_auth)])
    async def api_delete_party(party_id: int):
        with SessionLocal() as db:
            ok = delete_party_by_id(db, party_id)
        if not ok:
            raise HTTPException(status_code=404, detail="파티를 찾을 수 없습니다.")
        return {"ok": True}

    # ------------------------------------------------------------
    # 웹 대시보드: 본방 보이스룸 제어
    # ------------------------------------------------------------
    @app.get("/api/dashboard/voiceroom", dependencies=[Depends(require_dashboard_auth)])
    async def api_voiceroom_status():
        with SessionLocal() as db:
            return get_voiceroom_status_dict(db, cfg)

    @app.post("/api/dashboard/voiceroom/open", dependencies=[Depends(require_dashboard_auth)])
    async def api_voiceroom_open():
        with SessionLocal() as db:
            ok, status_msg, _ = await open_voice_room(
                db=db,
                settings=cfg,
                triggered_by="웹 대시보드(관리자)",
                is_auto=False,
                webhook_caller=webhook_caller,
            )
            info = get_voiceroom_status_dict(db, cfg)
        return {"ok": ok, "message": status_msg, "voiceroom": info}

    @app.post("/api/dashboard/voiceroom/config", dependencies=[Depends(require_dashboard_auth)])
    async def api_voiceroom_config(body: VoiceRoomConfigRequest):
        ts = utc_now()
        with SessionLocal() as db:
            state = db.get(VoiceRoomState, 1)
            if state is None:
                state = VoiceRoomState(id=1, auto_enabled=body.auto_enabled, interval_hours=body.interval_hours)
                db.add(state)
            else:
                state.auto_enabled = body.auto_enabled
                state.interval_hours = body.interval_hours
                if body.auto_enabled and not state.needs_manual_action:
                    base_dt = ensure_utc(state.last_opened_at) or ts
                    next_dt = base_dt + timedelta(hours=body.interval_hours)
                    if next_dt <= ts:
                        next_dt = ts + timedelta(hours=body.interval_hours)
                    state.next_auto_open_at = next_dt
                elif not body.auto_enabled:
                    state.next_auto_open_at = None
            db.commit()
            info = get_voiceroom_status_dict(db, cfg, now=ts)
        return {"ok": True, "voiceroom": info}

    # ------------------------------------------------------------
    # 웹 대시보드: 관리자 / 부관리자 권한 관리
    # ------------------------------------------------------------
    @app.get("/api/dashboard/admins", dependencies=[Depends(require_dashboard_auth)])
    async def api_admins():
        with SessionLocal() as db:
            return list_users_and_roles(db)

    @app.post("/api/dashboard/admins/role", dependencies=[Depends(require_dashboard_auth)])
    async def api_set_role(body: RoleUpdateRequest):
        with SessionLocal() as db:
            ok, msg = set_admin_role(
                db=db,
                nickname=body.nickname,
                profile_hash=body.profile_hash,
                role=body.role,
                added_by="web_dashboard",
            )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "message": msg}

    # ------------------------------------------------------------
    # 웹 대시보드: 본방 전용 Gemini AI ("머슴아") 관리 & 테스트
    # ------------------------------------------------------------
    @app.get("/api/dashboard/ai", dependencies=[Depends(require_dashboard_auth)])
    async def api_ai_get():
        with SessionLocal() as db:
            return get_ai_config_dict(db, cfg)

    @app.post("/api/dashboard/ai/config", dependencies=[Depends(require_dashboard_auth)])
    async def api_ai_config(body: AiConfigRequest):
        with SessionLocal() as db:
            info = update_ai_config(
                db=db,
                settings=cfg,
                enabled=body.enabled,
                wake_word=body.wake_word,
                model_name=body.model_name,
                cooldown_seconds=body.cooldown_seconds,
                system_prompt=body.system_prompt,
            )
        return {"ok": True, "ai": info}

    @app.post("/api/dashboard/ai/test", dependencies=[Depends(require_dashboard_auth)])
    async def api_ai_test(body: AiTestRequest):
        with SessionLocal() as db:
            ok, reply, status_msg = await ask_ai_directly(
                db=db,
                settings=cfg,
                sender="관리자(웹 테스트)",
                question=body.question.strip(),
                enforce_cooldown=False,
                gemini_caller=gemini_caller,
            )
            info = get_ai_config_dict(db, cfg)
        return {"ok": ok, "reply": reply, "status": status_msg, "ai": info}

    return app


app = create_app()

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from app.config import Settings, load_settings
from app.database import create_session_factory
from app.services import (
    WebhookCaller,
    check_and_run_auto_voiceroom,
    default_webhook_caller,
    ensure_bootstrap_data,
    handle_incoming_message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kakao-bot")


class WebhookPayload(BaseModel):
    room: str = Field(..., min_length=1)
    msg: str = Field(...)
    sender: str = Field(..., min_length=1)
    profile_hash: str = Field(default="")
    is_group_chat: bool = Field(default=True)


class WebhookResponse(BaseModel):
    reply: str | None = None


def create_app(
    settings: Settings | None = None,
    webhook_caller: WebhookCaller = default_webhook_caller,
    enable_scheduler: bool = True,
) -> FastAPI:
    cfg = settings or load_settings()
    engine, SessionLocal = create_session_factory(cfg.database_url)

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

    app = FastAPI(title="KakaoTalk OpenChat Custom Bot", lifespan=lifespan)
    app.state.settings = cfg
    app.state.session_factory = SessionLocal

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/webhook", response_model=WebhookResponse)
    async def webhook(
        payload: WebhookPayload,
        x_api_key: str = Header(default=""),
    ):
        if x_api_key != cfg.api_secret:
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
            )
        return WebhookResponse(reply=reply)

    return app


app = create_app()

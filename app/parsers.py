from __future__ import annotations

import re
from dataclasses import dataclass

FIXED_GAME_COMMANDS: dict[str, str] = {
    "/오버워치": "오버워치",
    "/롤": "롤",
    "/배그": "배그",
    "/발로란트": "발로란트",
}

STEAM_TEMPLATE = (
    "🎮 스팀 🎮\n"
    "🕹️ 게임이름 : \n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n"
    "2. \n"
    "3. \n"
    "4. \n"
    "대기 -"
)

ETC_TEMPLATE = (
    "🕹️기타 🕹️\n"
    "🎯게임 이름 :\n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n"
    "2. \n"
    "3. \n"
    "4."
)

# 양식 내 "게임이름 :" / "게임 이름 :" 뒤의 게임명을 추출 (줄바꿈은 넘기지 않음)
_GAME_NAME_LINE_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:🕹️?|🎯)?[ \t]*게임[ \t]*이름[ \t]*[:：][ \t]*([^\r\n]*)",
    re.MULTILINE,
)

# 게임 이름이 비어있거나 의미 없는 기호만 있는 경우 필터링
_EMPTY_PLACEHOLDER_RE = re.compile(r"^[\s\-_~.·•]*$")


@dataclass(frozen=True)
class ParsedGame:
    category: str  # "고정" | "스팀" | "기타"
    game_name: str


def _clean_game_name(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or _EMPTY_PLACEHOLDER_RE.match(cleaned):
        return None
    # 너무 긴 문장이 들어오면 60자로 제한
    return cleaned[:60]


def parse_game_from_message(msg: str) -> ParsedGame | None:
    """
    구인방 메시지에서 기록할 게임명을 추출합니다.
    1) /오버워치, /롤, /배그, /발로란트 명령어 -> 고정 게임명으로 기록
    2) /스팀 <게임명>, /기타 <게임명> -> 뒤의 게임명으로 기록 (단독 /스팀, /기타는 기록 안 함)
    3) 스팀/기타 구인 양식 -> '게임이름 :' 또는 '게임 이름 :' 옆의 텍스트를 추출해 기록
       (게임이름 칸이 비어있는 빈 양식은 기록하지 않음)
    """
    text = (msg or "").strip()
    if not text:
        return None

    first_line = text.splitlines()[0].strip()

    # 1. 고정 게임 명령어 (/오버워치, /롤, /배그, /발로란트)
    for cmd, canonical_name in FIXED_GAME_COMMANDS.items():
        if first_line == cmd or first_line.startswith(cmd + " "):
            return ParsedGame(category="고정", game_name=canonical_name)

    # 2. /스팀, /기타 직접 한 줄 입력 (예: "/스팀 리썰컴퍼니", "/기타 마인크래프트")
    #    단독 "/스팀" 또는 "/기타"는 기록하지 않음!
    for prefix, category in (("/스팀", "스팀"), ("/기타", "기타")):
        if first_line == prefix:
            return None
        if first_line.startswith(prefix + " "):
            candidate = _clean_game_name(first_line[len(prefix) :])
            if candidate:
                return ParsedGame(category=category, game_name=candidate)
            return None

    # 3. 스팀 양식 / 기타 양식 파싱
    is_steam_form = ("🎮" in text and "스팀" in text) or ("🕹" in text and "게임이름" in text)
    is_etc_form = ("기타" in first_line) or ("🎯" in text and "게임" in text)

    match = _GAME_NAME_LINE_RE.search(text)
    if match and (is_steam_form or is_etc_form):
        game_name = _clean_game_name(match.group(1))
        if not game_name:
            return None
        if is_etc_form and not ("🎮" in first_line and "스팀" in first_line):
            category = "기타"
        else:
            category = "스팀"
        return ParsedGame(category=category, game_name=game_name)

    return None


def get_template_for_command(msg: str) -> str | None:
    """단독 /스팀 또는 /기타 명령어일 때 빈 양식을 반환 (옵션 활성화 시 사용)"""
    text = (msg or "").strip()
    if text == "/스팀":
        return STEAM_TEMPLATE
    if text == "/기타":
        return ETC_TEMPLATE
    return None

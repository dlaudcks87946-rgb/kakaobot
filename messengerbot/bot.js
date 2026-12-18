/**
 * 카카오톡 오픈채팅 커스텀 봇 - 메신저봇R (레거시 API) 중계 스크립트
 *
 * 아래 4개 설정값만 본인 환경에 맞게 수정해서 사용하세요.
 */
var SERVER_URL = "https://여기에-railway-도메인.up.railway.app/webhook";
var API_SECRET = "여기에_Railway_API_SECRET_입력";
var RECRUIT_ROOM_NAME = "🧡HEAVEN 헤븐 구인방🧡"; // 실제 구인방 제목과 100% 일치
var MAIN_ROOM_NAME = "✨신생✨🪽헤븐🪽성인종합게임방"; // 실제 본방 제목과 100% 일치
var AI_WAKE_WORD = "머슴아"; // 본방에서 AI를 부르는 호출어

// 본방에서 관리자/부관리자 등록 시 프로필 해시를 한 번 서버에 동기화하기 위한 캐시
var syncedMainSenders = {};

function getSafeProfileHash(imageDB, sender) {
    try {
        if (imageDB && typeof imageDB.getProfileHash === "function") {
            var h = imageDB.getProfileHash();
            if (h !== null && h !== undefined && String(h) !== "") {
                return String(h);
            }
        }
    } catch (e) {
        // 디버그 룸 등 imageDB가 없는 환경 예외 처리
    }
    return "debug_" + sender;
}

function shouldForward(room, msg, sender, isGroupChat) {
    var trimmed = String(msg || "").trim();
    if (!trimmed) return false;

    // 1) 1:1 개인 채팅: /내해시, /관리자등록 등 명령어만 전달
    if (!isGroupChat) {
        return trimmed.indexOf("/") === 0;
    }

    // 2) 구인방: 미활동 추적 + 양식 파싱 + 명령어를 위해 모든 채팅 전달
    if (room === RECRUIT_ROOM_NAME) {
        return true;
    }

    // 3) 본방: '/' 명령어 및 '머슴아' AI 호출은 항상 전달 + 처음 채팅 치는 유저는 해시 동기화용으로 1회 전달
    if (room === MAIN_ROOM_NAME) {
        if (trimmed.indexOf("/") === 0 || trimmed.indexOf(AI_WAKE_WORD) === 0) {
            return true;
        }
        if (!syncedMainSenders[sender]) {
            syncedMainSenders[sender] = true;
            return true;
        }
        return false;
    }

    return false;
}

function response(room, msg, sender, isGroupChat, replier, imageDB, packageName) {
    if (!shouldForward(room, msg, sender, isGroupChat)) {
        return;
    }

    var profileHash = getSafeProfileHash(imageDB, sender);

    try {
        var payload = JSON.stringify({
            room: String(room),
            msg: String(msg),
            sender: String(sender),
            profile_hash: profileHash,
            is_group_chat: Boolean(isGroupChat)
        });

        var res = org.jsoup.Jsoup.connect(SERVER_URL)
            .header("Content-Type", "application/json; charset=UTF-8")
            .header("X-API-KEY", API_SECRET)
            .requestBody(payload)
            .method(org.jsoup.Connection.Method.POST)
            .ignoreContentType(true)
            .ignoreHttpErrors(true)
            .timeout(25000)
            .execute();

        if (res.statusCode() === 200) {
            var body = res.body();
            if (body) {
                var data = JSON.parse(body);
                if (data && data.reply) {
                    replier.reply(String(data.reply));
                }
            }
        } else {
            Log.e("Railway 응답 오류 HTTP " + res.statusCode() + ": " + res.body());
        }
    } catch (e) {
        Log.e("Railway 통신 실패: " + e);
    }
}

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()

@app.get("/")
def home():
    return {"message": "server alive"}

@app.post("/kakao")
async def kakao():
    return JSONResponse({
        "version": "2.0",
        "template": {
            "outputs": [
                {
                    "simpleText": {
                        "text": "안녕하세요 🙂"
                    }
                }
            ]
        }
    })


# Official group bot: initial integration test.
import os
import hmac
import logging
from datetime import datetime, timezone, timedelta
import httpx
from fastapi import Request, Response, BackgroundTasks, HTTPException

log = logging.getLogger("uvicorn.error")
KST = timezone(timedelta(hours=9))
bot_votes = {}

def text_output(text):
    return {"simpleText": {"text": text}}

def poll_output(day):
    return {"textCard": {
        "title": "오늘 점심 먹을 사람?",
        "description": day + "\n아래 버튼으로 투표해 주세요.",
        "buttons": [
            {"label": "네", "action": "message", "messageText": "참석 " + day},
            {"label": "아니오", "action": "message", "messageText": "불참 " + day},
            {"label": "투표 결과", "action": "message", "messageText": "투표 결과"}
        ]
    }}

def tally(ballot):
    yes = sum(v == "yes" for v in ballot.values())
    no = sum(v == "no" for v in ballot.values())
    return f"오늘 투표 결과\n참석: {yes}명\n불참: {no}명\n총 참여: {yes+no}명"

async def process_event(data):
    token = os.getenv("BOT_TOKEN", "")
    callback = data.get("callbackToken")
    if not token or not callback:
        log.warning("Bot token or callback token missing")
        return
    content = data.get("content", "")
    if not isinstance(content, str):
        content = ""
    content = content.strip()
    group = data.get("botGroupKey")
    user = data.get("botUserKey")
    day = datetime.now(KST).strftime("%Y-%m-%d")
    if not group or not user:
        output = text_output("정기투표봇이 정상 작동 중입니다.")
    else:
        ballot = bot_votes.setdefault((group, day), {})
        if content.endswith("투표 결과"):
            output = text_output(tally(ballot))
        elif content.endswith("불참 " + day) or content.endswith("참석 " + day):
            if user in ballot:
                output = text_output("이미 투표하셨습니다.\n" + tally(ballot))
            else:
                ballot[user] = "no" if content.endswith("불참 " + day) else "yes"
                output = text_output("투표 완료!\n" + tally(ballot))
        elif content.endswith("투표"):
            output = poll_output(day)
        else:
            output = text_output("정기투표봇이 정상 작동 중입니다.\n명령어: 투표, 투표 결과")
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(
                "https://kapi.kakao.com/v1/bot/callback",
                headers={"Authorization": "KakaoAK " + token,
                         "X-Bot-Callback-Token": callback},
                json={"skillResponse": {"version": "2.0",
                      "template": {"outputs": [output]}}}
            )
        log.info("Kakao callback HTTP %s", response.status_code)
    except Exception as exc:
        log.error("Kakao callback failed: %s", type(exc).__name__)

@app.post("/webhook")
async def webhook(request: Request, background_tasks: BackgroundTasks):
    secret = os.getenv("WEBHOOK_SECRET", "")
    if not secret or not hmac.compare_digest(
        request.headers.get("X-Webhook-Secret", "").encode(), secret.encode()
    ):
        raise HTTPException(403)
    event = await request.json()
    log.info("Kakao event type: %s", event.get("t"))
    if event.get("t") == "MESSAGE_CREATE":
        background_tasks.add_task(process_event, event.get("d", {}))
    return Response(status_code=204)

@app.get("/bot/status")
def bot_status():
    return {"status": "online",
            "bot_token_configured": bool(os.getenv("BOT_TOKEN")),
            "webhook_secret_configured": bool(os.getenv("WEBHOOK_SECRET"))}

@app.get("/bot/ip")
async def bot_ip(request: Request):
    secret = os.getenv("WEBHOOK_SECRET", "")
    if not secret or not hmac.compare_digest(
        request.headers.get("X-Webhook-Secret", "").encode(), secret.encode()
    ):
        raise HTTPException(403)
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get("https://api.ipify.org?format=json")
        response.raise_for_status()
        return response.json()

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


# Persistent group polls
import os, hmac, logging, sqlite3, asyncio, re, json, hashlib
from datetime import datetime, timezone, timedelta
from contextlib import closing
import httpx
import holidays
from functools import lru_cache
from fastapi import Request, Response, BackgroundTasks, HTTPException

log=logging.getLogger("uvicorn.error")
KST=timezone(timedelta(hours=9))
DB=os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH","/data"),"polls.sqlite3")
DEFAULT=["참석","불참"]
DEFAULT_TITLE="오늘 저녁 식사 투표해주세요~!"
WEEK="월화수목금토일"
HELP=("투표 / 투표 현황 / 투표 취소\n자동투표 시작 / 자동투표 중지 / 자동투표 정리\n"
      "설정 / 제목 변경 제목 / 선택지 변경 항목1|항목2\n자동발송 시험 / 새 투표\n"
      "시간 변경 10:00 17:30 / 투표 마감\n요일 변경 월화수목 / 공휴일 제외 / 공휴일 포함\n금요일 공휴일 단축 켜기 / 금요일 공휴일 단축 끄기\n기본값 적용\n설정 및 마감은 최초 투표 생성자만 가능합니다.")

def now():
    return datetime.now(KST)

def db():
    c=sqlite3.connect(DB,timeout=5)
    c.row_factory=sqlite3.Row
    return c

def init():
    os.makedirs(os.path.dirname(DB),exist_ok=True)
    with closing(db()) as c,c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS rooms(g TEXT PRIMARY KEY, owner TEXT NOT NULL,
          enabled INTEGER DEFAULT 0, title TEXT NOT NULL, opts TEXT NOT NULL,
          start TEXT DEFAULT '10:00', stop TEXT DEFAULT '17:30');
        CREATE TABLE IF NOT EXISTS polls(g TEXT, day TEXT, title TEXT, opts TEXT,
          deadline TEXT, closed INTEGER DEFAULT 0, announced INTEGER DEFAULT 0,
          final_sent INTEGER DEFAULT 0, PRIMARY KEY(g,day));
        CREATE TABLE IF NOT EXISTS votes(g TEXT,day TEXT,u TEXT,choice INTEGER,
          updated TEXT,PRIMARY KEY(g,day,u));
        CREATE TABLE IF NOT EXISTS poll_runs(g TEXT NOT NULL, schedule TEXT NOT NULL,
          poll_key TEXT NOT NULL, PRIMARY KEY(g,schedule));
        CREATE TABLE IF NOT EXISTS delivery_attempts(g TEXT, day TEXT, kind TEXT, attempts INTEGER, next_at TEXT, PRIMARY KEY(g,day,kind));
        CREATE TABLE IF NOT EXISTS maintenance_runs(name TEXT PRIMARY KEY, created_at TEXT);
        """)
        for table,col,decl in (
            ("rooms","weekdays","TEXT NOT NULL DEFAULT '0123'"),
            ("rooms","skip_holidays","INTEGER NOT NULL DEFAULT 1"),
            ("rooms","short_friday","INTEGER NOT NULL DEFAULT 1"),
            ("polls","reminded","INTEGER NOT NULL DEFAULT 0"),
            ("polls","created_at","TEXT"),
            ("polls","reminder_eligible","INTEGER NOT NULL DEFAULT 0")):
            if col not in {row["name"] for row in c.execute("PRAGMA table_info("+table+")")}:
                c.execute("ALTER TABLE "+table+" ADD COLUMN "+col+" "+decl)
        # Preserve explicitly configured room settings; upgrade untouched defaults.
        c.execute("UPDATE rooms SET title=? WHERE title=?", (DEFAULT_TITLE,"오늘 점심 식사 투표"))
        c.execute("UPDATE rooms SET start='10:00',stop='17:30' WHERE start='09:00' AND stop='10:30'")

@lru_cache(maxsize=12)
def kr_holidays(year):
    return holidays.country_holidays("KR",years=[year-1,year,year+1],observed=True)

def is_holiday(d):
    return d in kr_holidays(d.year)

def allowed_day(r,d):
    if str(d.weekday()) not in r["weekdays"]:
        return False
    if not r["skip_holidays"]:
        return True
    if is_holiday(d):
        return False
    return not (r["short_friday"] and d.weekday()==3 and is_holiday(d+timedelta(days=1)))

def schedule_label(r):
    days="".join(WEEK[int(i)] for i in r["weekdays"])
    return days+" "+r["start"]+"~"+r["stop"]+" (한국시간)\n공휴일: "+("제외" if r["skip_holidays"] else "포함")+" / 금요일 공휴일 주 목요일 제외: "+("켜짐" if r["skip_holidays"] and r["short_friday"] else "꺼짐")

def roomtag(g):
    return hashlib.sha256(g.encode()).hexdigest()[:10] if g else "-"

def disable_room(g,reason):
    with closing(db()) as c,c:
        n=c.execute("UPDATE rooms SET enabled=0 WHERE g=? AND enabled=1",(g,)).rowcount
    log.info("Auto room disabled room=%s reason=%s changed=%d",roomtag(g),reason,n)

def getroom(c,g):
    return c.execute("SELECT * FROM rooms WHERE g=?",(g,)).fetchone()

def getpoll(c,g,day):
    return c.execute("SELECT * FROM polls WHERE g=? AND (day=? OR day LIKE ?) ORDER BY rowid DESC LIMIT 1",(g,day,day+"~%")).fetchone()

def bykey(c,g,key):
    return c.execute("SELECT * FROM polls WHERE g=? AND day=?",(g,key)).fetchone()

def freshpoll(c,r,day,deadline,t):
    key=day+"~"+t.strftime("%H%M%S%f")
    c.execute("UPDATE polls SET closed=1,final_sent=1 WHERE g=? AND closed=0",(r["g"],))
    c.execute("INSERT INTO polls(g,day,title,opts,deadline,created_at,reminder_eligible) VALUES(?,?,?,?,?,?,?)",
              (r["g"],key,r["title"],r["opts"],deadline.isoformat(),t.isoformat(),int(deadline-t>timedelta(minutes=30))))
    return bykey(c,r["g"],key)

def newpoll(c,r,day,deadline):
    c.execute("INSERT OR IGNORE INTO polls(g,day,title,opts,deadline) VALUES(?,?,?,?,?)",
              (r["g"],day,r["title"],r["opts"],deadline.isoformat()))
    return getpoll(c,r["g"],day)

def isclosed(p,t):
    return bool(p["closed"]) or t>=datetime.fromisoformat(p["deadline"])

def skill(text,mentions=None):
    s={"version":"2.0","template":{"outputs":[{"simpleText":{"text":text}}]}}
    if mentions:
        s["extra"]={"mentions":mentions}
    return s

def user_reply(u,text):
    return skill("{{#mentions.voter}}님, "+text,{"voter":{"type":"botUserKey","id":u}})

def card(p):
    opts=json.loads(p["opts"])
    buttons=[{"label":o,"action":"message","messageText":"선택 %d %s"%(i+1,p["day"])}
             for i,o in enumerate(opts)]
    buttons.append({"label":"투표 현황","action":"message","messageText":"투표 현황"})
    return {"version":"2.0","template":{"outputs":[{"textCard":{
      "title":p["title"],"description":p["day"].split("~")[0]+" · 마감 "+datetime.fromisoformat(p["deadline"]).strftime("%H:%M")+" (한국시간)\n재투표하면 선택이 변경됩니다.",
      "buttons":buttons,"buttonLayout":"vertical"}}],
      "quickReplies":[{"label":"투표 취소","action":"message","messageText":"투표 취소"}]}}

def reminder_card(title,description):
    return {"version":"2.0","template":{"outputs":[{"textCard":{
        "title":title,"description":description,
        "buttons":[{"label":"투표하러가기","action":"message","messageText":"투표하러가기"}],
        "buttonLayout":"vertical"}}]}}

def results(c,p,t,page=1):
    opts=json.loads(p["opts"])
    rows=c.execute("SELECT u,choice FROM votes WHERE g=? AND day=? ORDER BY choice,updated,u",(p["g"],p["day"])).fetchall()
    counts=[sum(v["choice"]==i for v in rows) for i in range(len(opts))]
    pages=max(1,(len(rows)+14)//15)
    if not 1<=page<=pages:
        return skill("결과 페이지는 1~%d입니다."%pages)
    selected=rows[(page-1)*15:page*15]
    mentions={}
    lines=[p["title"]+(" 투표 결과" if isclosed(p,t) else " 투표 현황"),p["day"].split("~")[0]+" · "+("마감" if isclosed(p,t) else "진행 중")]
    for i,o in enumerate(opts):
        names=[]
        for v in selected:
            if v["choice"]==i:
                k="u"+str(len(mentions)+1)
                mentions[k]={"type":"botUserKey","id":v["u"]}
                names.append("{{#mentions."+k+"}}")
        lines.append("%s: %d명"%(o,counts[i]))
        if names:
            lines.append(", ".join(names))
    lines.append("총 참여: %d명"%len(rows))
    if pages>1:
        lines.append("명단 %d/%d · 투표 현황 숫자 로 페이지 조회"%(page,pages))
    response=skill("\n".join(lines),mentions)
    if not isclosed(p,t):
        response["template"]["outputs"].append({"textCard": {
            "title":"투표 참여",
            "description":"현재 투표를 다시 열 수 있습니다.",
            "buttons":[{"label":"투표하러가기","action":"message","messageText":"투표하러가기"}],
            "buttonLayout":"vertical"}})
    return response

def handle(c,g,u,content,t):
    cmd=re.sub(r"^@\S+\s+","",content.strip()).strip()
    day=t.date().isoformat()
    r=getroom(c,g)
    if not r and cmd in ("투표","자동투표 시작"):
        c.execute("INSERT OR IGNORE INTO rooms(g,owner,title,opts,start,stop) VALUES(?,?,?,?,?,?)",
                  (g,u,DEFAULT_TITLE,json.dumps(DEFAULT,ensure_ascii=False),"10:00","17:30"))
        r=getroom(c,g)
    if not r:
        return skill("먼저 투표 명령으로 시작해 주세요.")
    p=getpoll(c,g,day)
    if cmd in ("도움말","명령어"):
        return skill(HELP)
    if cmd=="설정":
        return skill("제목: %s\n선택지: %s\n자동투표: %s\n%s\n마감 30분 전 알림: 켜짐\n%s"%
                     (r["title"]," / ".join(json.loads(r["opts"])),"켜짐" if r["enabled"] else "꺼짐",schedule_label(r),HELP))
    if cmd in ("자동투표 시작","자동투표 중지","자동투표 정리","투표 마감","새 투표","자동발송 시험","공휴일 제외","공휴일 포함","금요일 공휴일 단축 켜기","금요일 공휴일 단축 끄기","기본값 적용") or cmd.startswith(("제목 변경 ","선택지 변경 ","시간 변경 ","요일 변경 ")):
        if r["owner"]!=u:
            return skill("최초 투표 생성자만 설정을 변경할 수 있습니다.")
        if cmd=="자동투표 정리":
            n=c.execute("UPDATE rooms SET enabled=0 WHERE owner=? AND g<>? AND enabled=1",(u,g)).rowcount
            log.info("Owner cleanup current=%s disabled=%d",roomtag(g),n)
            return skill("다른 채팅방 자동투표 %d개를 중지했습니다. 현재 방 설정과 투표 기록은 유지됩니다."%n)
        if cmd=="기본값 적용":
            c.execute("UPDATE rooms SET title=?,opts=?,start='10:00',stop='17:30',weekdays='0123',skip_holidays=1,short_friday=1 WHERE g=?",(DEFAULT_TITLE,json.dumps(DEFAULT,ensure_ascii=False),g))
            return skill("기본값 적용 완료. 다음 자동투표부터 반영됩니다.\n"+schedule_label(getroom(c,g)))
        if cmd.startswith("요일 변경 "):
            days=re.sub(r"[\s,·]+","",cmd[len("요일 변경 "):])
            if days=="매일":
                days=WEEK
            if not days or any(ch not in WEEK for ch in days):
                return skill("요일 변경 월화수목 또는 요일 변경 매일 형식으로 입력하세요.")
            codes="".join(str(i) for i,ch in enumerate(WEEK) if ch in days)
            c.execute("UPDATE rooms SET weekdays=? WHERE g=?",(codes,g))
            return skill("요일 변경 완료.\n"+schedule_label(getroom(c,g)))
        if cmd in ("공휴일 제외","공휴일 포함"):
            c.execute("UPDATE rooms SET skip_holidays=? WHERE g=?",(int(cmd=="공휴일 제외"),g))
            return skill(schedule_label(getroom(c,g)))
        if cmd in ("금요일 공휴일 단축 켜기","금요일 공휴일 단축 끄기"):
            c.execute("UPDATE rooms SET short_friday=? WHERE g=?",(int(cmd.endswith("켜기")),g))
            return skill(schedule_label(getroom(c,g)))
        if cmd=="자동발송 시험":
            return skill("자동발송 API 시험을 요청했습니다.")
        if cmd=="새 투표":
            p=freshpoll(c,r,day,t+timedelta(hours=1),t)
            return card(p)
        if cmd in ("자동투표 시작","자동투표 중지"):
            enabled=cmd.endswith("시작")
            c.execute("UPDATE rooms SET enabled=? WHERE g=?",(int(enabled),g))
            if enabled:
                c.execute("DELETE FROM delivery_attempts WHERE g=? AND day LIKE ?",(g,day+"%"))
            return skill("자동투표 활성화: "+schedule_label(r) if enabled else "자동투표 중지")
        if cmd.startswith("제목 변경 "):
            title=cmd[len("제목 변경 "):].strip()
            if not 1<=len(title)<=50:
                return skill("제목은 1~50자로 입력하세요.")
            c.execute("UPDATE rooms SET title=? WHERE g=?",(title,g))
            return skill("제목 변경 완료. 다음 투표부터 적용됩니다.")
        if cmd.startswith("선택지 변경 "):
            opts=[x.strip() for x in cmd[len("선택지 변경 "):].split("|")]
            if len(opts)!=2 or len(set(opts))!=2 or any(not 1<=len(x)<=14 for x in opts) or any(x in ("투표","투표 결과","투표 현황","투표하러가기","투표 취소","설정","도움말","투표 마감","자동투표 시작","자동투표 중지","자동투표 정리","자동발송 시험") for x in opts):
                return skill("서로 다른 선택지 2개를 각각 1~14자로 입력하세요. 명령어는 제외합니다.")
            c.execute("UPDATE rooms SET opts=? WHERE g=?",(json.dumps(opts,ensure_ascii=False),g))
            return skill("선택지 변경 완료. 다음 투표부터 적용됩니다.")
        if cmd.startswith("시간 변경 "):
            times=cmd[len("시간 변경 "):].split()
            if len(times)!=2 or any(not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",v) for v in times) or times[0]>=times[1]:
                return skill("시간 변경 10:00 17:30 형식으로 입력하세요.")
            c.execute("UPDATE rooms SET start=?,stop=? WHERE g=?",(*times,g))
            return skill("시간 변경 완료. 새 예약 시간에 새로운 투표가 자동 생성됩니다.")
        if not p:
            return skill("오늘 생성된 투표가 없습니다.")
        c.execute("UPDATE polls SET closed=1,final_sent=1 WHERE g=? AND day=?",(g,p["day"]))
        return results(c,bykey(c,g,p["day"]),t)
    if cmd=="투표하러가기":
        if not p:
            return skill("오늘 생성된 투표가 없습니다.")
        return results(c,p,t) if isclosed(p,t) else card(p)
    if cmd=="투표":
        if not p:
            deadline=datetime.fromisoformat(day+"T"+r["stop"]).replace(tzinfo=KST)
            if t>=deadline or t.strftime("%H:%M")<r["start"] or not allowed_day(r,t.date()):
                deadline=t+timedelta(hours=1)
            p=freshpoll(c,r,day,deadline,t)
        return results(c,p,t) if isclosed(p,t) else card(p)
    if cmd.startswith(("투표 결과","투표 현황")):
        if not p:
            return skill("오늘 생성된 투표가 없습니다.")
        m=re.fullmatch(r"투표 (?:결과|현황)\s+(\d+)",cmd)
        return results(c,p,t,int(m.group(1)) if m else 1)
    if not p:
        return skill("오늘 생성된 투표가 없습니다. 먼저 투표 명령을 사용하세요.")
    opts=json.loads(p["opts"])
    choice=None
    m=re.fullmatch(r"선택 ([12]) (\d{4}-\d{2}-\d{2}(?:~\d{12})?)",cmd)
    if m:
        if m.group(2)!=p["day"]:
            return skill("이전 투표입니다. 최신 투표를 이용해 주세요.")
        choice=int(m.group(1))-1
    elif any(cmd==o+" "+p["day"].split("~")[-1][:6] for o in opts):
        choice=next(i for i,o in enumerate(opts) if cmd==o+" "+p["day"].split("~")[-1][:6])
    elif cmd in opts:
        choice=opts.index(cmd)
    elif opts==DEFAULT:
        for i,aliases in enumerate((("네","예","참석"),("아니오","아니요","불참"))):
            if cmd in aliases or cmd in [a+" "+day for a in aliases]:
                choice=i
    if choice is not None or cmd=="투표 취소":
        if isclosed(p,t):
            return skill("이미 마감된 투표입니다.")
        day=p["day"]
        old=c.execute("SELECT choice FROM votes WHERE g=? AND day=? AND u=?",(g,day,u)).fetchone()
        if cmd=="투표 취소":
            c.execute("DELETE FROM votes WHERE g=? AND day=? AND u=?",(g,day,u))
            return user_reply(u,"투표를 취소했습니다." if old else "등록된 투표가 없습니다.")
        if old and old["choice"]==choice:
            return user_reply(u,"이미 "+opts[choice]+"으로 등록되어 있습니다.")
        c.execute("INSERT INTO votes VALUES(?,?,?,?,?) ON CONFLICT(g,day,u) DO UPDATE SET choice=excluded.choice,updated=excluded.updated",
                  (g,day,u,choice,t.isoformat()))
        return user_reply(u,"✅ "+opts[choice]+("으로 변경했습니다." if old else "으로 등록했습니다."))
    return skill(HELP)

async def send(s,group=None,callback=None,kind="reply",outcome=None):
    if outcome is None:
        outcome={}
    outcome["retryable"]=False
    token=os.getenv("BOT_TOKEN","")
    if not token:
        log.warning("Kakao %s missing token",kind)
        return False
    headers={"Authorization":"KakaoAK "+token}
    body={"skillResponse":s}
    endpoint="send_message"
    if callback:
        endpoint="callback"
        headers["X-Bot-Callback-Token"]=callback
    else:
        body["botGroupKey"]=group
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r=await client.post("https://kapi.kakao.com/v1/bot/"+endpoint,headers=headers,json=body)
        try:
            d=r.json()
            if not isinstance(d,dict):
                d={}
        except ValueError:
            d={}
        extras=d.get("extras")
        extras=extras if isinstance(extras,dict) else {}
        code=str(d.get("code",""))
        def safe(v):
            x=str(v)
            for secret in (token,group,callback,os.getenv("WEBHOOK_SECRET")):
                if secret:
                    x=x.replace(secret,"[redacted]")
            return " ".join(x.split())[:240]
        ok=r.is_success and d.get("sendCount",0)>0 and d.get("errorCount",0)==0
        if ok:
            log.info("Kakao %s kind=%s room=%s HTTP %s success count=%s",endpoint,kind,roomtag(group),r.status_code,d.get("sendCount"))
            return True
        log.warning("Kakao %s kind=%s room=%s HTTP %s code=%s msg=%s extra_code=%s extra_msg=%s send=%s error=%s",endpoint,kind,roomtag(group),r.status_code,safe(code),safe(d.get("msg","")),safe(extras.get("code","")),safe(extras.get("message","")),safe(d.get("sendCount","")),safe(d.get("errorCount","")))
        if group and not callback and code in ("-876","-880"):
            disable_room(group,"kakao_"+code)
        outcome["retryable"]=(r.status_code==429 or r.status_code>=500 or code=="-1")
        return False
    except Exception as exc:
        outcome["retryable"]=True
        log.warning("Kakao %s kind=%s room=%s failed: %s",endpoint,kind,roomtag(group),type(exc).__name__)
        return False

async def process_event(data):
    g,u,cb=(data.get(k) for k in ("botGroupKey","botUserKey","callbackToken"))
    content=data.get("content","")
    if not all((g,u,cb)) or not isinstance(content,str):
        return
    try:
        with closing(db()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            s=handle(c,g,u,content,now())
        await send(s,callback=cb)
        cmd=re.sub(r"^@\S+\s+","",content.strip()).strip()
        if cmd=="자동발송 시험":
            with closing(db()) as c:
                r=getroom(c,g)
            if r and r["owner"]==u:
                ok=await send(reminder_card("✅ 자동발송 테스트","마감 알림 발송 기능 시험입니다. 기존 투표는 그대로 유지됩니다."),group=g,kind="manual_test")
                log.info("Direct send test success=%s",ok)
    except Exception as exc:
        log.error("Poll event failed: %s",type(exc).__name__)

async def tick():
    t=now()
    day=t.date().isoformat()
    hhmm=t.strftime("%H:%M")
    with closing(db()) as c:
        rooms=c.execute("SELECT * FROM rooms WHERE enabled=1").fetchall()
    log.info("Scheduler tick KST %s enabled_rooms=%d",t.strftime("%Y-%m-%d %H:%M:%S"),len(rooms))
    for r in rooms:
        g=r["g"]
        with closing(db()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            r=getroom(c,g)
            if not r or not r["enabled"]:
                continue
            # One execution per date and configured start time. Changing start
            # time creates a separate reservation; changing only stop does not.
            reservation=day+"T"+r["start"]
            run=c.execute("SELECT poll_key FROM poll_runs WHERE g=? AND schedule=?",(g,reservation)).fetchone()
            if allowed_day(r,t.date()) and r["start"]<=hhmm<r["stop"] and not run:
                p=freshpoll(c,r,day,datetime.fromisoformat(day+"T"+r["stop"]).replace(tzinfo=KST),t)
                c.execute("INSERT INTO poll_runs VALUES(?,?,?)",(g,reservation,p["day"]))
                log.info("New scheduled poll created room=%s",roomtag(g))
            p=getpoll(c,g,day)
            if not p:
                continue
            is_auto=c.execute("SELECT 1 FROM poll_runs WHERE g=? AND poll_key=?",(g,p["day"])).fetchone()
            if not is_auto:
                continue
            if isclosed(p,t):
                c.execute("UPDATE polls SET closed=1 WHERE g=? AND day=?",(g,p["day"]))
                msg=results(c,p,t) if not p["final_sent"] else None
                field="final_sent"
            elif p["reminder_eligible"] and not p["reminded"] and timedelta(0)<datetime.fromisoformat(p["deadline"])-t<=timedelta(minutes=30):
                remaining=int((datetime.fromisoformat(p["deadline"])-t).total_seconds()/60+0.999)
                msg=reminder_card("⏰ 투표 마감까지 약 %d분 남았습니다!"%remaining,"아직 투표하지 않으신 분은 참석 또는 불참을 선택해 주세요.\n마감: %s"%datetime.fromisoformat(p["deadline"]).strftime("%H:%M"))
                field="reminded"
            elif not p["announced"]:
                msg=card(p)
                field="announced"
            else:
                msg=None
            key=p["day"]
            if msg:
                state=c.execute("SELECT * FROM delivery_attempts WHERE g=? AND day=? AND kind=?",(g,key,field)).fetchone()
                attempts=state["attempts"] if state else 0
                if state and (attempts>=4 or state["next_at"] is None or t<datetime.fromisoformat(state["next_at"])):
                    # A failed reminder must not prevent a still-pending initial announcement.
                    if field=="reminded" and not p["announced"]:
                        field="announced"
                        msg=card(p)
                        state=c.execute("SELECT * FROM delivery_attempts WHERE g=? AND day=? AND kind=?",(g,key,field)).fetchone()
                        attempts=state["attempts"] if state else 0
                        if state and (attempts>=4 or state["next_at"] is None or t<datetime.fromisoformat(state["next_at"])):
                            continue
                    else:
                        continue
        if msg:
            outcome={}
            ok=await send(msg,group=g,kind=field,outcome=outcome)
            with closing(db()) as c,c:
                if ok:
                    c.execute("UPDATE polls SET "+field+"=1 WHERE g=? AND day=?",(g,key))
                    log.info("Scheduled poll %s delivered room=%s",field,roomtag(g))
                else:
                    delay=(60,120,240)[min(attempts,2)]
                    next_at=(now()+timedelta(seconds=delay)).isoformat() if outcome.get("retryable") and attempts<3 else None
                    c.execute("INSERT OR REPLACE INTO delivery_attempts VALUES(?,?,?,?,?)",(g,key,field,attempts+1,next_at))
                    log.warning("Scheduled poll %s failed room=%s attempt=%d retry=%s",field,roomtag(g),attempts+1,bool(next_at))

async def upgrade_test():
    # One explicitly requested test, directed only to the uniquely identified
    # room with a successfully announced automatic poll today.
    t=now()
    if t.date().isoformat()!="2026-12-17":
        return
    with closing(db()) as c,c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM maintenance_runs WHERE name='v2.7-send-test'").fetchone():
            return
        candidates=c.execute("SELECT DISTINCT r.g FROM rooms r JOIN polls p ON p.g=r.g JOIN poll_runs x ON x.g=p.g AND x.poll_key=p.day WHERE r.enabled=1 AND p.announced=1 AND (p.day=? OR p.day LIKE ?)",(t.date().isoformat(),t.date().isoformat()+"~%")).fetchall()
        if len(candidates)!=1:
            log.warning("Upgrade send test skipped: candidate rooms=%d",len(candidates))
            return
        g=candidates[0]["g"]
        c.execute("INSERT INTO maintenance_runs VALUES(?,?)",("v2.7-send-test",t.isoformat()))
    ok=await send(reminder_card("✅ 자동발송 테스트","마감 알림 발송 기능 시험입니다. 기존 투표는 변경되지 않습니다."),group=g,kind="upgrade_test")
    log.info("Upgrade send test result room=%s success=%s",roomtag(g),ok)
    if not ok:
        with closing(db()) as c:
            r=getroom(c,g)
        if r and r["enabled"]:
            plain=await send(skill("자동발송 테스트: 일반 텍스트 메시지입니다."),group=g,kind="upgrade_test_plain")
            log.info("Upgrade plain test result room=%s success=%s",roomtag(g),plain)

async def scheduler():
    try:
        await upgrade_test()
    except Exception as exc:
        log.warning("Upgrade test failed: %s",type(exc).__name__)
    while True:
        try:
            await tick()
        except Exception as exc:
            log.error("Scheduler failed: %s",type(exc).__name__)
        await asyncio.sleep(15)

@app.on_event("startup")
async def startup():
    init()
    app.state.scheduler=asyncio.create_task(scheduler())

@app.on_event("shutdown")
async def shutdown():
    app.state.scheduler.cancel()

def authorized(request):
    secret=os.getenv("WEBHOOK_SECRET","")
    return bool(secret) and hmac.compare_digest(request.headers.get("X-Webhook-Secret","").encode(),secret.encode())

@app.post("/webhook")
async def webhook(request: Request, background_tasks: BackgroundTasks):
    if not authorized(request):
        raise HTTPException(403)
    event=await request.json()
    if event.get("t")=="MESSAGE_CREATE":
        background_tasks.add_task(process_event,event.get("d",{}))
    elif event.get("t")=="LEAVE":
        g=event.get("d",{}).get("botGroupKey")
        if isinstance(g,str) and g:
            background_tasks.add_task(disable_room,g,"leave_event")
    return Response(status_code=204)

@app.get("/bot/status")
def bot_status():
    with closing(db()) as c:
        c.execute("SELECT 1 FROM rooms LIMIT 1")
    return {"status":"online","version":"2.7","bot_token_configured":bool(os.getenv("BOT_TOKEN")),
            "webhook_secret_configured":bool(os.getenv("WEBHOOK_SECRET")),"database":"ready",
            "scheduler_running":not app.state.scheduler.done()}

@app.get("/bot/ip")
async def bot_ip(request: Request):
    if not authorized(request):
        raise HTTPException(403)
    async with httpx.AsyncClient(timeout=8) as client:
        r=await client.get("https://api.ipify.org?format=json")
        r.raise_for_status()
        return r.json()

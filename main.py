import os, re, json, math, bisect, sqlite3, datetime as dt, time, hashlib, hmac, secrets
from contextlib import closing
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from openai import OpenAI

DB = os.getenv("DB_PATH", "data.db")
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")  # V4.1-Flash, 支持图片
client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY", ""), base_url="https://api.deepseek.com", max_retries=0)
SESSION_DAYS = 30  # 登录会话有效期（天）
ADMIN_USER = os.getenv("ADMIN_USER", "admin")  # 首次启动创建的管理员账号（旧单账号数据归属它）
ADMIN_PASS = os.getenv("ADMIN_PASS", "")  # 未配置则随机生成并打印到启动日志


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def hash_pw(pw: str, salt: str = "") -> str:
    """PBKDF2-SHA256 加盐哈希，返回 salt$hash"""
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120000).hex()
    return f"{salt}${h}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_pw(pw, salt), stored)


with closing(db()) as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
      password TEXT NOT NULL, created_at TEXT);
    CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
      expires_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS profile(id INTEGER PRIMARY KEY, user_id INTEGER, sex TEXT, birth TEXT,
      height_cm REAL, name TEXT);
    CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY, user_id INTEGER, target_weight_kg REAL, target_date TEXT,
      start_weight_kg REAL, created_date TEXT, enabled INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS meals(id INTEGER PRIMARY KEY, user_id INTEGER, date TEXT, time TEXT, meal_type TEXT,
      name TEXT, amount TEXT, kcal REAL);
    CREATE TABLE IF NOT EXISTS workouts(id INTEGER PRIMARY KEY, user_id INTEGER, date TEXT, name TEXT, detail TEXT, kcal REAL);
    CREATE TABLE IF NOT EXISTS weights(id INTEGER PRIMARY KEY, user_id INTEGER, date TEXT, kg REAL);
    CREATE TABLE IF NOT EXISTS sleeps(id INTEGER PRIMARY KEY, user_id INTEGER, date TEXT, sleep_time TEXT, wake_time TEXT,
      nap_sleep_time TEXT, nap_wake_time TEXT, note TEXT);
    CREATE TABLE IF NOT EXISTS foods(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, amount TEXT,
      kcal REAL, carb REAL, protein REAL, fat REAL);
    CREATE INDEX IF NOT EXISTS i_foods ON foods(user_id);
    DROP INDEX IF EXISTS i_wt; DROP INDEX IF EXISTS i_sl;
    DROP INDEX IF EXISTS i_m; DROP INDEX IF EXISTS i_w;
    """)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(sleeps)")}
    for col in ("nap_sleep_time", "nap_wake_time"):  # 兼容旧库
        if col not in cols:
            c.execute(f"ALTER TABLE sleeps ADD COLUMN {col} TEXT")
    pcols = {r["name"] for r in c.execute("PRAGMA table_info(profile)")}
    if "birth" not in pcols:  # 兼容旧库：年龄改为出生年月，旧目标迁到 goals 表
        c.execute("ALTER TABLE profile ADD COLUMN birth TEXT")
        if "age" in pcols:
            c.execute("UPDATE profile SET birth=printf('%04d-01', CAST(strftime('%Y','now') AS INT) - age) WHERE birth IS NULL AND age IS NOT NULL")
        if "target_weight_kg" in pcols and not c.execute("SELECT 1 FROM goals LIMIT 1").fetchone():
            c.execute("""INSERT INTO goals(target_weight_kg,target_date,start_weight_kg,created_date,enabled)
                SELECT target_weight_kg,target_date,weight_kg,date('now'),1 FROM profile
                WHERE id=1 AND target_weight_kg IS NOT NULL""")
    mcols = {r["name"] for r in c.execute("PRAGMA table_info(meals)")}
    for col in ("carb", "protein", "fat"):  # 兼容旧库，旧记录留空
        if col not in mcols:
            c.execute(f"ALTER TABLE meals ADD COLUMN {col} REAL")
    # 多用户：旧库补 user_id 列，旧数据统一归属 admin
    for t in ("profile", "goals", "meals", "workouts", "weights", "sleeps"):
        if "user_id" not in {r["name"] for r in c.execute(f"PRAGMA table_info({t})")}:
            c.execute(f"ALTER TABLE {t} ADD COLUMN user_id INTEGER")
    if "name" not in pcols:
        c.execute("ALTER TABLE profile ADD COLUMN name TEXT")
    if not c.execute("SELECT 1 FROM users WHERE username=?", (ADMIN_USER,)).fetchone():
        pw = ADMIN_PASS or secrets.token_urlsafe(9)
        c.execute("INSERT INTO users(username,password,created_at) VALUES(?,?,?)",
                  (ADMIN_USER, hash_pw(pw), dt.datetime.now().isoformat(timespec="seconds")))
        if not ADMIN_PASS:
            print(f"[keepfit] 已创建管理员账号 {ADMIN_USER}，初始密码：{pw}（请登录后尽快修改）", flush=True)
    admin_id = c.execute("SELECT id FROM users WHERE username=?", (ADMIN_USER,)).fetchone()["id"]
    for t in ("profile", "goals", "meals", "workouts", "weights", "sleeps"):
        c.execute(f"UPDATE {t} SET user_id=? WHERE user_id IS NULL", (admin_id,))
    # 复合索引：多用户下查询均按 (user_id, date) 过滤，须在补齐 user_id 列后创建
    for _idx, _tbl, _cols in (("i_meals", "meals", "user_id, date"),
                              ("i_workouts", "workouts", "user_id, date"),
                              ("i_weights", "weights", "user_id, date"),
                              ("i_sleeps", "sleeps", "user_id, date"),
                              ("i_goals", "goals", "user_id")):
        c.execute(f"CREATE INDEX IF NOT EXISTS {_idx} ON {_tbl}({_cols})")
    # profile 改为每用户一行：旧表 id=1 单行结构迁移为按 user_id 唯一（仅首次迁移）
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_profile_user'").fetchone():
        c.execute("ALTER TABLE profile RENAME TO profile_old")
        c.execute("""CREATE TABLE profile(id INTEGER PRIMARY KEY, user_id INTEGER UNIQUE, sex TEXT, birth TEXT,
          height_cm REAL, name TEXT)""")
        c.execute("INSERT INTO profile(user_id,sex,birth,height_cm,name) SELECT user_id,sex,birth,height_cm,name FROM profile_old")
        c.execute("DROP TABLE profile_old")
        c.execute("CREATE UNIQUE INDEX ux_profile_user ON profile(user_id)")
    c.commit()


def auth(authorization: str = Header("")):
    """校验 Authorization: Bearer <token>，返回当前用户 id"""
    token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(401, "未登录")
    with closing(db()) as c:
        r = c.execute("SELECT user_id, expires_at FROM sessions WHERE token=?", (token,)).fetchone()
        if not r or r["expires_at"] < dt.datetime.now().isoformat(timespec="seconds"):
            raise HTTPException(401, "登录已过期，请重新登录")
        return r["user_id"]


app = FastAPI()


class LoginIn(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(b: LoginIn):
    with closing(db()) as c:
        u = c.execute("SELECT * FROM users WHERE username=?", (b.username.strip(),)).fetchone()
        if not u or not check_pw(b.password, u["password"]):
            raise HTTPException(401, "用户名或密码错误")
        token = secrets.token_urlsafe(32)
        exp = (dt.datetime.now() + dt.timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
        c.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)", (token, u["id"], exp))
        c.execute("DELETE FROM sessions WHERE expires_at<?", (dt.datetime.now().isoformat(timespec="seconds"),))
        c.commit()
    return {"token": token, "username": u["username"]}


@app.post("/api/logout")
def logout(uid: int = Depends(auth), authorization: str = Header("")):
    token = authorization[7:].strip()
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE token=?", (token,))
        c.commit()
    return {"ok": True}


@app.get("/api/me")
def me(uid: int = Depends(auth)):
    with closing(db()) as c:
        u = c.execute("SELECT id, username FROM users WHERE id=?", (uid,)).fetchone()
    return dict(u)


class PasswordIn(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/password")
def change_password(b: PasswordIn, uid: int = Depends(auth), authorization: str = Header("")):
    if len(b.new_password) < 6:
        raise HTTPException(400, "新密码至少 6 位")
    with closing(db()) as c:
        u = c.execute("SELECT password FROM users WHERE id=?", (uid,)).fetchone()
        if not check_pw(b.old_password, u["password"]):
            raise HTTPException(400, "原密码错误")
        c.execute("UPDATE users SET password=? WHERE id=?", (hash_pw(b.new_password), uid))
        # 改密后其他设备的会话失效，当前会话保留
        c.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (uid, authorization[7:].strip()))
        c.commit()
    return {"ok": True}


def get_profile(uid: int):
    with closing(db()) as c:
        r = c.execute("SELECT * FROM profile WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


class Profile(BaseModel):
    sex: str = "male"
    birth: str
    height_cm: float
    name: str = ""


@app.get("/api/profile")
def profile_get(uid: int = Depends(auth)):
    p = get_profile(uid) or {}
    w = latest_weight_rec(uid) or {}  # 最近一次称重及其日期，供基本信息卡片展示
    p["latest_weight"], p["latest_weight_date"] = w.get("kg"), w.get("date")
    return p


@app.post("/api/profile")
def profile_set(p: Profile, uid: int = Depends(auth)):
    try:
        dt.date.fromisoformat(p.birth + "-01")
    except ValueError:
        raise HTTPException(400, "出生年月格式应为 YYYY-MM")
    with closing(db()) as c:
        c.execute("""INSERT INTO profile(user_id,sex,birth,height_cm,name) VALUES(?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET sex=excluded.sex,birth=excluded.birth,
            height_cm=excluded.height_cm,name=excluded.name""",
                  (uid, p.sex, p.birth, p.height_cm, p.name))
        c.commit()
    return {"ok": True}


class Goal(BaseModel):
    target_weight_kg: float
    target_date: str
    start_weight_kg: float
    created_date: str
    enabled: bool = False


def get_goal(uid: int, gid: int):
    with closing(db()) as c:
        r = c.execute("SELECT * FROM goals WHERE id=? AND user_id=?", (gid, uid)).fetchone()
    return dict(r) if r else None


def expire_goals(c, uid: int):
    """目标日期已过的目标自动停用（调用方负责 commit）"""
    c.execute("UPDATE goals SET enabled=0 WHERE user_id=? AND enabled=1 AND target_date<?",
              (uid, dt.date.today().isoformat()))


def active_goal(uid: int):
    """当前启用的目标（最多一个）；过期目标先自动停用"""
    with closing(db()) as c:
        expire_goals(c, uid)
        c.commit()
        r = c.execute("SELECT * FROM goals WHERE user_id=? AND enabled=1 ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    return dict(r) if r else None


@app.get("/api/goals")
def goals_list(uid: int = Depends(auth)):
    with closing(db()) as c:
        expire_goals(c, uid)
        c.commit()
        return [dict(r) for r in c.execute("SELECT * FROM goals WHERE user_id=? ORDER BY id DESC", (uid,))]


def check_goal(g: Goal):
    """校验目标日期格式；已过期的目标不允许启用"""
    try:
        td = dt.date.fromisoformat(g.target_date)
        dt.date.fromisoformat(g.created_date)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    if g.enabled and td < dt.date.today():
        raise HTTPException(400, "目标日期已过，不能启用；请先把目标日期改到今天或以后")


@app.post("/api/goals")
def goal_create(g: Goal, uid: int = Depends(auth)):
    check_goal(g)
    with closing(db()) as c:
        if g.enabled:
            c.execute("UPDATE goals SET enabled=0 WHERE user_id=?", (uid,))
        cur = c.execute("INSERT INTO goals(user_id,target_weight_kg,target_date,start_weight_kg,created_date,enabled) VALUES(?,?,?,?,?,?)",
                        (uid, g.target_weight_kg, g.target_date, g.start_weight_kg, g.created_date, int(g.enabled)))
        c.commit()
        return {"id": cur.lastrowid}


@app.put("/api/goals/{gid}")
def goal_update(gid: int, g: Goal, uid: int = Depends(auth)):
    if not get_goal(uid, gid):
        raise HTTPException(404)
    check_goal(g)
    with closing(db()) as c:
        if g.enabled:
            c.execute("UPDATE goals SET enabled=0 WHERE user_id=?", (uid,))
        c.execute("UPDATE goals SET target_weight_kg=?,target_date=?,start_weight_kg=?,created_date=?,enabled=? WHERE id=? AND user_id=?",
                  (g.target_weight_kg, g.target_date, g.start_weight_kg, g.created_date, int(g.enabled), gid, uid))
        c.commit()
    return {"ok": True}


@app.post("/api/goals/{gid}/enable")
def goal_enable(gid: int, uid: int = Depends(auth)):
    g = get_goal(uid, gid)
    if not g:
        raise HTTPException(404)
    if (g["target_date"] or "") < dt.date.today().isoformat():
        raise HTTPException(400, "目标日期已过，不能启用；请先把目标日期改到今天或以后")
    with closing(db()) as c:
        c.execute("UPDATE goals SET enabled=0 WHERE user_id=?", (uid,))
        c.execute("UPDATE goals SET enabled=1 WHERE id=? AND user_id=?", (gid, uid))
        c.commit()
    return {"ok": True}


@app.delete("/api/goals/{gid}")
def goal_delete(gid: int, uid: int = Depends(auth)):
    with closing(db()) as c:
        c.execute("DELETE FROM goals WHERE id=? AND user_id=?", (gid, uid))
        c.commit()
    return {"ok": True}


def latest_weight_rec(uid: int):
    """最近一次称重记录 {kg, date}（无记录返回 None）"""
    with closing(db()) as c:
        r = c.execute("SELECT kg, date FROM weights WHERE user_id=? ORDER BY date DESC, id DESC LIMIT 1", (uid,)).fetchone()
    return dict(r) if r else None


def latest_weight(uid: int):
    """最近一次称重（无记录返回 None）"""
    r = latest_weight_rec(uid)
    return r["kg"] if r else None


def weight_on(uid: int, date: str):
    """某天的参考体重：当天或之前最近一次称重；之前从未称重则取之后最早一次；无记录返回 None"""
    with closing(db()) as c:
        r = (c.execute("SELECT kg FROM weights WHERE user_id=? AND date<=? ORDER BY date DESC, id DESC LIMIT 1", (uid, date)).fetchone()
             or c.execute("SELECT kg FROM weights WHERE user_id=? ORDER BY date, id LIMIT 1", (uid,)).fetchone())
    return r["kg"] if r else None


def age_of(birth: str):
    """出生年月（YYYY-MM）换算周岁"""
    try:
        y, m = int(birth[:4]), int(birth[5:7])
    except Exception:
        return None
    t = dt.date.today()
    return t.year - y - (1 if t.month < m else 0)


def bmr_calc(p, weight):
    """基础代谢率：Mifflin-St Jeor 公式；资料或体重缺失返回 0"""
    if not p or not p.get("height_cm") or not p.get("birth") or weight is None:
        return 0
    age = age_of(p["birth"])
    if age is None:
        return 0
    return 10 * weight + 6.25 * p["height_cm"] - 5 * age + (5 if p["sex"] == "male" else -161)


def bmr_value(uid: int, p=None, weight=None):
    """基础代谢率（体重未给出时取最近一次称重）"""
    p = p or get_profile(uid)
    if weight is None:
        weight = latest_weight(uid)
    return bmr_calc(p, weight)


def budget(uid: int, burn, p=None, weight=None, date=None):
    """某天的预算：基础代谢*1.2(久坐系数,运动单独记) - 为达成启用目标每日需要的热量缺口 + 运动消耗。
    体重取该日当天或之前最近一次称重；目标只在其创建日期到目标日期之间生效，剩余天数从该日起算"""
    date = date or dt.date.today().isoformat()
    p = p or get_profile(uid)
    if not p:
        return {}
    if weight is None:
        weight = weight_on(uid, date)
    bmr = bmr_calc(p, weight)
    if weight is None or not bmr:
        return {}
    base = bmr * 1.2
    g = active_goal(uid)
    deficit = 0
    if g and (g["created_date"] or "") <= date <= (g["target_date"] or ""):
        try:
            days = max((dt.date.fromisoformat(g["target_date"]) - dt.date.fromisoformat(date)).days, 1)
        except Exception:
            days = 90
        deficit = min(max((weight - g["target_weight_kg"]) * 7700 / days, 0), 1000)
    return {"bmr": round(bmr), "base": round(base), "deficit": round(deficit),
            "budget": round(base - deficit + burn)}


def macros(uid: int, date: str, burn: float = 0):
    """当天三大营养素：优先用记录里已存的数值，旧记录缺失时按食物名称规则估算；理想值按体重与预算推算"""
    p = get_profile(uid) or {}
    with closing(db()) as c:
        rows = c.execute("SELECT name,amount,kcal,carb,protein,fat FROM meals WHERE user_id=? AND date=? ORDER BY time,id",
                         (uid, date)).fetchall()
    carb = protein = fat = 0.0
    for r in rows:
        if r["carb"] is not None or r["protein"] is not None or r["fat"] is not None:
            carb += r["carb"] or 0
            protein += r["protein"] or 0
            fat += r["fat"] or 0
            continue
        # 旧记录没有营养素，按食物名称关键词估算供能占比
        name = r["name"] or ""
        kcal = r["kcal"] or 0
        if any(k in name for k in ("米饭", "面", "面包", "馒头", "粥", "粉", "土豆", "红薯", "玉米", "水果", "香蕉", "苹果")):
            c_, p_, f_ = .75, .10, .15
        elif any(k in name for k in ("鸡", "牛", "鱼", "虾", "蛋", "奶", "豆腐", "肉", "蛋白")):
            c_, p_, f_ = .10, .55, .35
        elif any(k in name for k in ("油", "坚果", "花生", "芝士", "黄油", "肥肉")):
            c_, p_, f_ = .10, .10, .80
        elif any(k in name for k in ("菜", "蔬", "沙拉", "西兰花", "菠菜")):
            c_, p_, f_ = .60, .25, .15
        else:
            c_, p_, f_ = .50, .20, .30
        carb += kcal * c_ / 4
        protein += kcal * p_ / 4
        fat += kcal * f_ / 9
    # 理想值：蛋白质按体重 1.6g/kg，脂肪占预算 25%，碳水占剩余热量
    weight = weight_on(uid, date)
    bud = budget(uid, burn, p, weight, date).get("budget") or 0
    weight = weight or 65
    ideal_protein = round(weight * 1.6)
    ideal_fat = round(bud * .25 / 9)
    ideal_carb = round(max(bud - ideal_protein * 4 - ideal_fat * 9, 0) / 4)
    return {"carb": round(carb), "protein": round(protein), "fat": round(fat),
            "ideal": {"carb": ideal_carb, "protein": ideal_protein, "fat": ideal_fat}}


@app.get("/api/macros")
def get_macros(date: str, uid: int = Depends(auth)):
    with closing(db()) as c:
        burn = c.execute("SELECT COALESCE(SUM(kcal),0) FROM workouts WHERE user_id=? AND date=?", (uid, date)).fetchone()[0]
    return macros(uid, date, burn)


@app.get("/api/day")
def day(date: str, uid: int = Depends(auth)):
    with closing(db()) as c:
        meals = [dict(r) for r in c.execute("SELECT * FROM meals WHERE user_id=? AND date=? ORDER BY time,id", (uid, date))]
        works = [dict(r) for r in c.execute("SELECT * FROM workouts WHERE user_id=? AND date=? ORDER BY id", (uid, date))]
        weights = [dict(r) for r in c.execute("SELECT * FROM weights WHERE user_id=? AND date=? ORDER BY id", (uid, date))]
        sleeps = [dict(r) for r in c.execute("SELECT * FROM sleeps WHERE user_id=? AND date=? ORDER BY id", (uid, date))]
    intake = sum(m["kcal"] or 0 for m in meals)
    burn = sum(w["kcal"] or 0 for w in works)
    return {"meals": meals, "workouts": works, "weights": weights, "sleeps": sleeps, "intake": round(intake), "burn": round(burn), **budget(uid, burn, date=date)}


def sleep_minutes(sleep_time, wake_time):
    """计算睡眠时长（分钟）。支持完整日期时间（YYYY-MM-DD HH:MM）或纯时间（HH:MM，跨零点自动加一天）；缺任一时间返回 0"""
    if not sleep_time or not wake_time:
        return 0
    try:
        a = dt.datetime.fromisoformat(sleep_time)
        b = dt.datetime.fromisoformat(wake_time)
    except ValueError:
        try:
            a = dt.datetime.strptime(sleep_time, "%H:%M")
            b = dt.datetime.strptime(wake_time, "%H:%M")
        except ValueError:
            return 0
        m = int((b - a).total_seconds() // 60)
        return m + 1440 if m < 0 else m
    m = int((b - a).total_seconds() // 60)
    return m if m > 0 else 0


def row_sleep_minutes(s):
    """一条睡眠记录的总时长：夜间睡眠 + 午休"""
    return sleep_minutes(s["sleep_time"], s["wake_time"]) + sleep_minutes(s["nap_sleep_time"], s["nap_wake_time"])


def _day_map(uid: int, start: str, end: str):
    """返回 [start,end] 区间内每日的摄入/运动/体重/睡眠聚合，供日历与跨月图表共用"""
    with closing(db()) as c:
        rows = c.execute("""SELECT date, SUM(i) i, SUM(b) b FROM (
            SELECT date, kcal i, 0 b FROM meals WHERE user_id=? AND date>=? AND date<=? UNION ALL
            SELECT date, 0, kcal FROM workouts WHERE user_id=? AND date>=? AND date<=?) GROUP BY date""",
            (uid, start, end, uid, start, end)).fetchall()
        # 取到区间末为止的全部称重：既用于区间内的体重点，也用于推算每天的参考体重
        all_ws = c.execute("SELECT date, kg FROM weights WHERE user_id=? AND date<=? ORDER BY date, id", (uid, end)).fetchall()
        first_w = all_ws[0]["kg"] if all_ws else (lambda r: r["kg"] if r else None)(
            c.execute("SELECT kg FROM weights WHERE user_id=? ORDER BY date, id LIMIT 1", (uid,)).fetchone())
        ss = c.execute("SELECT date, sleep_time, wake_time, nap_sleep_time, nap_wake_time FROM sleeps WHERE user_id=? AND date>=? AND date<=? ORDER BY id", (uid, start, end)).fetchall()
    out = {r["date"]: {"intake": round(r["i"] or 0), "burn": round(r["b"] or 0), "weight": None, "sleep": None} for r in rows}
    by_day = {}  # 同一天多次称重取最后一次
    for w in all_ws:
        by_day[w["date"]] = w["kg"]
    for d, kg in by_day.items():
        if d >= start:
            out.setdefault(d, {"intake": 0, "burn": 0, "weight": None, "sleep": None})["weight"] = kg
    for s in ss:  # 同一天多条睡眠累加时长（分钟）
        m = row_sleep_minutes(s)
        if m:
            d = out.setdefault(s["date"], {"intake": 0, "burn": 0, "weight": None, "sleep": None})
            d["sleep"] = (d["sleep"] or 0) + m
    # 每天的基础消耗 = 基础代谢*1.2(久坐系数)，体重取当天或之前最近一次称重，与记录页预算口径一致
    p = get_profile(uid)
    w_dates = sorted(by_day)
    for d, v in out.items():
        i = bisect.bisect_right(w_dates, d)
        v["base"] = round(bmr_calc(p, by_day[w_dates[i - 1]] if i else first_w) * 1.2)
    return out


def _month_bounds(month: str):
    """返回某月（YYYY-MM）的首末日期"""
    y, m = int(month[:4]), int(month[5:7])
    first = dt.date(y, m, 1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    return first.isoformat(), last.isoformat()


@app.get("/api/weeks")
def weeks(month: str, uid: int = Depends(auth)):  # YYYY-MM，返回该月覆盖到的各周（周一至周日）平均体重
    y, m = int(month[:4]), int(month[5:7])
    first = dt.date(y, m, 1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    start = first - dt.timedelta(days=first.weekday())  # 回退到周一
    end = last + dt.timedelta(days=6 - last.weekday())  # 前进到周日
    with closing(db()) as c:
        rows = c.execute("SELECT date, kg FROM weights WHERE user_id=? AND date>=? AND date<=? ORDER BY date, id",
                         (uid, start.isoformat(), end.isoformat())).fetchall()
    by_day = {}  # 同一天多次称重取最后一次
    for r in rows:
        by_day[r["date"]] = r["kg"]
    out = []
    d = start
    while d <= end:
        vals = [by_day[k] for k in ((d + dt.timedelta(days=i)).isoformat() for i in range(7)) if k in by_day]
        if vals:
            out.append({"start": d.isoformat(), "end": (d + dt.timedelta(days=6)).isoformat(),
                        "avg": round(sum(vals) / len(vals), 2), "days": len(vals)})
        d += dt.timedelta(days=7)
    return out


@app.get("/api/month")
def month(month: str, uid: int = Depends(auth)):  # YYYY-MM
    start, end = _month_bounds(month)
    return _day_map(uid, start, end)


@app.get("/api/range")
def range_data(start: str, end: str, uid: int = Depends(auth)):  # YYYY-MM-DD，跨月区间
    return _day_map(uid, start, end)


@app.get("/api/export")
def export(start: str, end: str, kinds: str, uid: int = Depends(auth)):  # kinds: 逗号分隔 w,i,b,s
    """导出区间内所选指标为 Excel，每个指标一个子表"""
    from io import BytesIO
    from urllib.parse import quote
    from openpyxl import Workbook
    from fastapi.responses import Response
    try:
        s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    if s > e:
        s, e = e, s
    start, end = s.isoformat(), e.isoformat()
    ks = [k for k in ("w", "i", "b", "s") if k in kinds.split(",")]
    if not ks:
        raise HTTPException(400, "请至少选择一项")
    with closing(db()) as c:
        ws = c.execute("SELECT date, kg FROM weights WHERE user_id=? AND date>=? AND date<=? ORDER BY date, id",
                       (uid, start, end)).fetchall()
        ms = c.execute("SELECT date, time, meal_type, name, amount, kcal, carb, protein, fat FROM meals WHERE user_id=? AND date>=? AND date<=? ORDER BY date, time, id",
                       (uid, start, end)).fetchall()
        wo = c.execute("SELECT date, name, detail, kcal FROM workouts WHERE user_id=? AND date>=? AND date<=? ORDER BY date, id",
                       (uid, start, end)).fetchall()
        sl = c.execute("SELECT * FROM sleeps WHERE user_id=? AND date>=? AND date<=? ORDER BY date, id",
                       (uid, start, end)).fetchall()
    wb = Workbook()
    wb.remove(wb.active)
    if "w" in ks:
        sh = wb.create_sheet("体重")
        sh.append(["日期", "体重(kg)"])
        for r in ws:
            sh.append([r["date"], r["kg"]])
    if "i" in ks:
        sh = wb.create_sheet("摄入")
        sh.append(["日期", "时间", "餐次", "食物", "份量", "热量(kcal)", "碳水(g)", "蛋白质(g)", "脂肪(g)"])
        for r in ms:
            sh.append([r["date"], r["time"], r["meal_type"], r["name"], r["amount"], r["kcal"], r["carb"], r["protein"], r["fat"]])
    if "b" in ks:
        sh = wb.create_sheet("运动")
        sh.append(["日期", "项目", "详情", "消耗(kcal)"])
        for r in wo:
            sh.append([r["date"], r["name"], r["detail"], r["kcal"]])
    if "s" in ks:
        sh = wb.create_sheet("睡眠")
        sh.append(["日期", "入睡时间", "起床时间", "夜间时长(h)", "午休入睡", "午休起床", "午休时长(h)", "总时长(h)", "备注"])
        for r in sl:
            night, nap = sleep_minutes(r["sleep_time"], r["wake_time"]), sleep_minutes(r["nap_sleep_time"], r["nap_wake_time"])
            sh.append([r["date"], r["sleep_time"], r["wake_time"], round(night / 60, 2), r["nap_sleep_time"], r["nap_wake_time"],
                       round(nap / 60, 2), round((night + nap) / 60, 2), r["note"]])
    for sh in wb.worksheets:
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = max(10, min(40, max(len(str(x.value or "")) for x in col) * 2 + 2))
    buf = BytesIO()
    wb.save(buf)
    name = f"keepfit_{start}_{end}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=keepfit.xlsx; filename*=UTF-8''{quote(name)}"})


MEAL_TYPES = ("早餐", "午餐", "晚餐", "加餐")


class MealEdit(BaseModel):
    meal_type: str


@app.put("/api/meals/{mid}")
def meal_update(mid: int, b: MealEdit, uid: int = Depends(auth)):
    """修改已保存饮食记录的餐次"""
    if b.meal_type not in MEAL_TYPES:
        raise HTTPException(400, "餐次应为早餐/午餐/晚餐/加餐")
    with closing(db()) as c:
        n = c.execute("UPDATE meals SET meal_type=? WHERE id=? AND user_id=?", (b.meal_type, mid, uid)).rowcount
        c.commit()
    if not n:
        raise HTTPException(404)
    return {"ok": True}


class Food(BaseModel):
    name: str
    amount: str = ""
    kcal: float
    carb: float | None = None
    protein: float | None = None
    fat: float | None = None
    restore: bool = False  # 撤销删除：原样恢复，不覆盖其他同名食物


def check_food(f: Food):
    f.name, f.amount = f.name.strip(), (f.amount or "").strip()
    if not f.name:
        raise HTTPException(400, "请填写食物名称")
    if f.kcal < 0 or any(v is not None and v < 0 for v in (f.carb, f.protein, f.fat)):
        raise HTTPException(400, "热量和营养素不能为负数")


@app.get("/api/foods")
def foods_list(uid: int = Depends(auth)):
    """常吃食物；附带最近一次吃的份量（按名称匹配饮食记录），最近吃过的排前面，没吃过的排最后"""
    with closing(db()) as c:
        foods = [dict(r) for r in c.execute("SELECT * FROM foods WHERE user_id=? ORDER BY id", (uid,))]
        # SQLite 约定：与 MAX() 同时查询的普通列取自最大值所在的那一行
        last = {r["n"]: r for r in c.execute(
            """SELECT TRIM(name) n, amount, MAX(date||' '||COALESCE(time,'')||' '||printf('%012d',id)) t FROM meals
               WHERE user_id=? AND TRIM(name) IN (SELECT name FROM foods WHERE user_id=?) GROUP BY TRIM(name)""",
            (uid, uid))}
    for f in foods:
        r = last.get(f["name"])
        f["last_amount"], f["last_used"] = (r["amount"] or "", r["t"][:10]) if r else (None, None)
    foods.sort(key=lambda f: last[f["name"]]["t"] if f["name"] in last else "", reverse=True)
    return foods


@app.post("/api/foods")
def food_create(f: Food, uid: int = Depends(auth)):
    """新增常吃食物；份量只是换算基准，同名即同一食物：已存在时更新其基准份量和数值"""
    check_food(f)
    vals = (f.kcal, f.carb, f.protein, f.fat)
    with closing(db()) as c:
        # 旧数据可能有同名不同份量的多条：优先更新份量也相同的那条
        r = c.execute("""SELECT id FROM foods WHERE user_id=? AND name=? AND (?=0 OR COALESCE(amount,'')=?)
                         ORDER BY COALESCE(amount,'')=? DESC, id LIMIT 1""",
                      (uid, f.name, f.restore, f.amount, f.amount)).fetchone()
        if r:
            c.execute("UPDATE foods SET amount=?,kcal=?,carb=?,protein=?,fat=? WHERE id=?", (f.amount, *vals, r["id"]))
            fid = r["id"]
        else:
            fid = c.execute("INSERT INTO foods(user_id,name,amount,kcal,carb,protein,fat) VALUES(?,?,?,?,?,?,?)",
                            (uid, f.name, f.amount, *vals)).lastrowid
        c.commit()
    return {"id": fid, "updated": bool(r)}


@app.put("/api/foods/{fid}")
def food_update(fid: int, f: Food, uid: int = Depends(auth)):
    check_food(f)
    with closing(db()) as c:
        if c.execute("""SELECT 1 FROM foods WHERE user_id=? AND name=? AND id<>?
                        AND name<>(SELECT name FROM foods WHERE id=? AND user_id=?)""",
                     (uid, f.name, fid, fid, uid)).fetchone():  # 只拦改名撞名，旧的同名多条仍可编辑
            raise HTTPException(400, "已有同名的常吃食物")
        n = c.execute("UPDATE foods SET name=?,amount=?,kcal=?,carb=?,protein=?,fat=? WHERE id=? AND user_id=?",
                      (f.name, f.amount, f.kcal, f.carb, f.protein, f.fat, fid, uid)).rowcount
        c.commit()
    if not n:
        raise HTTPException(404)
    return {"ok": True}


@app.delete("/api/{kind}/{id}")
def delete(kind: str, id: int, uid: int = Depends(auth)):
    """删除记录，并返回被删除的那一行，供前端“撤销”时原样恢复"""
    if kind not in ("meals", "workouts", "weights", "sleeps", "foods"):
        raise HTTPException(404)
    with closing(db()) as c:
        r = c.execute(f"SELECT * FROM {kind} WHERE id=? AND user_id=?", (id, uid)).fetchone()
        c.execute(f"DELETE FROM {kind} WHERE id=? AND user_id=?", (id, uid))
        c.commit()
    return {"ok": True, "row": dict(r) if r else None}


SYSTEM = """你是饮食与运动记录助手。把用户消息拆分成结构化记录，只输出一个JSON对象，不要任何其他文字：
{{"date":"YYYY-MM-DD","meals":[{{"time":"HH:MM","meal_type":"早餐|午餐|晚餐|加餐","name":"","amount":"","kcal":0,"carb":0,"protein":0,"fat":0}}],
"workouts":[{{"name":"","detail":"","kcal":0}}],"weights":[{{"kg":0.0}}],"sleeps":[{{"sleep_time":"YYYY-MM-DD HH:MM","wake_time":"YYYY-MM-DD HH:MM","nap_sleep_time":"YYYY-MM-DD HH:MM","nap_wake_time":"YYYY-MM-DD HH:MM","note":""}}],"reply":"一句简短中文说明/估算依据，需要追问时写在这里"}}
规则：
1. 今天是{today}，现在时间{now}，用户当前查看的日期是{date}。date默认取查看日期；消息里若有明确日期（如“1001”表示10月1日，年份取今年）则用该日期。
2. 用户直接给出kcal就原样使用；否则根据食物和份量估算（拳头大小≈一个中等水果/约150-200g主食），kcal为整数。
2.1 每条饮食同时估算三大营养素克数：carb为碳水、protein为蛋白质、fat为脂肪，均为整数；三者热量之和应接近kcal（碳水4kcal/g、蛋白质4kcal/g、脂肪9kcal/g）。用户直接给出营养素数值时原样使用。
3. 时间：用户说“刚起床/刚吃/现在”等用现在时间；说了具体时间用该时间；否则早餐08:00、午餐12:30、晚餐18:30、加餐16:00。meal_type按用户描述或时间判断。
4. 运动：每个动作/项目单独一条，name为项目名，detail保留用户原始数据（时长/组数x次数/重量），kcal按体重{weight}kg估算该项目消耗；力量训练考虑组数、次数、重量和间歇；辅助引体向上的重量是辅助重量。
5. 用户发的图片如果是食物就识别并估算；如果是营养成分表就按表计算。
6. 体重：用户提到称重/体重数值时记入weights（kg，一天可多次），不要估算体重。
7. 作息：一条sleeps代表一天的睡眠，包含夜间睡眠和午休两部分，时间一律用完整日期时间“YYYY-MM-DD HH:MM”。
   - 夜间睡眠：sleep_time是“昨晚睡觉时间”，日期取查看日期的前一天；wake_time是“今天起床时间”，日期取查看日期。例如查看日期是{date}，“昨晚11点半睡、今早7点起”=sleep_time为前一天23:30、wake_time为{date} 07:00。
   - 午休：nap_sleep_time是午休入睡时间、nap_wake_time是午休起床时间，日期都取查看日期（如“中午睡了半小时”=nap_sleep_time为{date} 13:00、nap_wake_time为{date} 13:30）。没有午休时两个字段填空字符串。
   - 只知夜间或午休其一时，另一个填空字符串；note只写用户提到的睡眠情况。作息不影响热量计算；同一条消息可同时包含饮食、运动、体重、作息。
8. 无法判断时所有数组留空，并在reply里提问。
9. 引用历史：用户说“和昨天/前天/某天吃的一样”“照旧”“同上”等时，从下方【历史饮食记录】中找到对应日期的饮食，原样复制其name、amount、kcal（meal_type、time可沿用原记录），date用用户当前要记录的日期（默认查看日期）。历史里没有对应日期时不要编造，在reply里说明并追问。
10. 多轮对话：本次请求可能包含同一会话中此前的对话消息（user/assistant）。当用户当前消息是补充、修正或指代上文时（如“再加一个鸡蛋”“刚才那个改成200g”“也是晚餐”），结合上文理解并只输出本次要新增/修正的记录；不要重复输出上文已确认过的记录。
【历史饮食记录】
{history}"""


class ParseIn(BaseModel):
    text: str = ""
    images: list[str] = []  # data URI
    date: str
    today: str
    now: str
    history: list[dict] = []  # 本会话已发生的多轮对话：[{"role":"user|assistant","content":"..."}]


def meal_history(uid: int, days: int = 7) -> str:
    """最近若干天的饮食记录，供模型处理“和昨天吃的一样”等引用"""
    with closing(db()) as c:
        rows = c.execute(
            """SELECT date,time,meal_type,name,amount,kcal FROM meals
               WHERE user_id=? AND date IN (
                 SELECT date FROM meals WHERE user_id=? GROUP BY date ORDER BY date DESC LIMIT ?)
               ORDER BY date DESC,time,id""",
            (uid, uid, days)).fetchall()
    by_date = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)
    lines = []
    for d in sorted(by_date, reverse=True):
        items = "；".join(f'{r["meal_type"]} {r["name"]} {r["amount"] or ""} {round(r["kcal"] or 0)}kcal'.strip()
                          for r in by_date[d])
        lines.append(f"{d}: {items}")
    return "\n".join(lines) if lines else "（暂无历史记录）"


# 引用历史饮食的触发词：命中才查库，避免每次请求都读 meals 表
HISTORY_HINTS = ("昨天", "前天", "昨天吃", "一样", "照旧", "同上", "老样子", "老规矩", "和上次", "跟上次", "之前吃")


def needs_history(text: str) -> bool:
    """判断用户消息是否在引用历史饮食（如“和昨天一样”“照旧”）"""
    return any(k in text for k in HISTORY_HINTS)


MODEL_BUDGET_S = 55  # 单次请求的模型总时限（含网络重试与重新生成）；前端 65s 超时，留出余量
MAX_REGEN = 2  # 输出不符合格式时最多重新生成的次数


class ModelTimeout(Exception):
    """模型总时限用尽"""


class BadOutput(Exception):
    """重新生成后输出仍不符合格式"""


def call_model(msgs, deadline):
    """调用模型，单次超时取剩余时限；耗时 >10s 的失败（多为冷连接/网络抖动）在时限内重试，快速失败（如参数错误）直接抛出"""
    while True:
        remain = deadline - time.time()
        if remain < 3:
            raise ModelTimeout()
        t = time.time()
        try:
            return client.chat.completions.create(
                model=MODEL, response_format={"type": "json_object"}, timeout=remain, messages=msgs)
        except Exception:
            if time.time() - t < 10:
                raise


# ---------- 模型输出校验：能安全修正的直接修正，修不了的反馈给模型重新生成 ----------
_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_HM = re.compile(r"(\d{1,2}):(\d{2})")
MEAL_TIME = {"早餐": "08:00", "午餐": "12:30", "晚餐": "18:30", "加餐": "16:00"}


def _num(v):
    """数值规范化：支持 300 / "300" / "300kcal"；无法识别或 NaN/Inf 返回 None"""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        m = _NUM.search(v)
        v = float(m.group()) if m else None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _str(v):
    return "" if v is None else str(v).strip()


def _is_date(s):
    try:
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s)) and bool(dt.date.fromisoformat(s))
    except ValueError:
        return False


def _hm(v):
    """从 "8:00" / "08:00:00" / "2026-10-01 08:00" 中取出 HH:MM，取不到返回 None"""
    m = _HM.search(v or "")
    if m and int(m[1]) < 24 and int(m[2]) < 60:
        return f"{int(m[1]):02d}:{m[2]}"
    return None


def _clock(v):
    """睡眠时间规范为 YYYY-MM-DD HH:MM（或纯 HH:MM）；空串原样返回；无法识别返回 None"""
    if not v:
        return ""
    try:
        return dt.datetime.fromisoformat(v).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        pass
    return _hm(v) if re.fullmatch(r"\d{1,2}:\d{2}", v) else None


def _items(data, key, errs):
    """取数组字段：缺失/null 视为空数组，单个对象包成数组，其余类型记为错误"""
    v = data.get(key)
    if v is None:
        return []
    if isinstance(v, dict):
        v = [v]
    if not isinstance(v, list):
        errs.append(f"{key} 应为数组")
        return []
    out = []
    for i, x in enumerate(v):
        if isinstance(x, dict):
            out.append(x)
        else:
            errs.append(f"{key}[{i}] 应为对象")
    return out


def check_parse(data, default_date):
    """校验记录解析结果，返回 (规范后的数据, 错误列表)"""
    if not isinstance(data, dict):
        return None, ["顶层应为JSON对象"]
    errs = []
    date = _str(data.get("date")) or default_date
    if not _is_date(date):
        errs.append(f"date「{date}」不是 YYYY-MM-DD")
    meals = []
    for i, m in enumerate(_items(data, "meals", errs)):
        name, kcal = _str(m.get("name")), _num(m.get("kcal"))
        if not name and not kcal:  # 照抄模板的空占位，丢弃
            continue
        if not name:
            errs.append(f"meals[{i}].name 为空")
        if kcal is None or kcal < 0:
            errs.append(f"meals[{i}].kcal 不是有效数字")
            continue
        mt = _str(m.get("meal_type"))
        macro = {}
        for k in ("carb", "protein", "fat"):
            v = _num(m.get(k))
            macro[k] = round(v) if v is not None and v >= 0 else None
        meals.append({"time": _hm(_str(m.get("time"))) or MEAL_TIME.get(mt, "12:00"), "meal_type": mt,
                      "name": name, "amount": _str(m.get("amount")), "kcal": round(kcal), **macro})
    workouts = []
    for i, w in enumerate(_items(data, "workouts", errs)):
        name, kcal = _str(w.get("name")), _num(w.get("kcal"))
        if not name and not kcal:
            continue
        if not name:
            errs.append(f"workouts[{i}].name 为空")
        if kcal is None or kcal < 0:
            errs.append(f"workouts[{i}].kcal 不是有效数字")
            continue
        workouts.append({"name": name, "detail": _str(w.get("detail")), "kcal": round(kcal)})
    weights = []
    for i, w in enumerate(_items(data, "weights", errs)):
        kg = _num(w.get("kg"))
        if not kg:  # None 或 0：模板占位，视为没有称重
            continue
        if not 20 <= kg <= 300:
            errs.append(f"weights[{i}].kg={kg} 不是合理的公斤数")
            continue
        weights.append({"kg": round(kg, 1)})
    sleeps = []
    for i, x in enumerate(_items(data, "sleeps", errs)):
        rec = {k: _clock(_str(x.get(k))) for k in ("sleep_time", "wake_time", "nap_sleep_time", "nap_wake_time")}
        bad = [k for k, v in rec.items() if v is None]
        if bad:
            errs.append(f"sleeps[{i}] 的 {'/'.join(bad)} 不是 YYYY-MM-DD HH:MM")
            continue
        if not any(rec.values()):
            continue
        rec["note"] = _str(x.get("note"))
        sleeps.append(rec)
    reply = _str(data.get("reply"))
    if not (meals or workouts or weights or sleeps or reply):
        errs.append("没有任何记录，reply 也为空")
    return {"date": date, "meals": meals, "workouts": workouts, "weights": weights,
            "sleeps": sleeps, "reply": reply}, errs


def check_summary(data):
    """校验综合建议结果，返回 (规范后的数据, 错误列表)"""
    if not isinstance(data, dict):
        return None, ["顶层应为JSON对象"]
    errs = []
    score = _num(data.get("score"))
    if score is None:
        errs.append("score 不是数字")
    verdict = _str(data.get("verdict"))
    if not verdict:
        errs.append("verdict 为空")
    tips = data.get("tips")
    if isinstance(tips, str):
        tips = [tips]
    tips = [_str(t) for t in tips if _str(t)] if isinstance(tips, list) else []
    if not tips:
        errs.append("tips 应为非空字符串数组")
    if errs:
        return None, errs
    return {"score": round(min(max(score, 0), 100)), "verdict": verdict,
            "focus": _str(data.get("focus")), "tips": tips[:3]}, []


def _loads(raw):
    """解析模型输出；兼容被 ```json 代码块包裹的情况"""
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    return json.loads(s)


def ask_json(msgs, check, deadline):
    """调用模型并校验输出；不符合格式时把问题反馈给模型重新生成，最多 MAX_REGEN 次"""
    msgs = list(msgs)
    problem = ""
    for attempt in range(MAX_REGEN + 1):
        r = call_model(msgs, deadline)
        raw = (r.choices[0].message.content or "") if r.choices else ""
        try:
            data, errs = check(_loads(raw))
        except ValueError as e:  # json.JSONDecodeError 是 ValueError 子类（含输出被截断的情况）
            data, errs = None, [f"不是合法的JSON（{getattr(e, 'msg', e)}）"]
        if not errs:
            return data
        problem = "；".join(errs[:6])
        print(f"[keepfit] 模型输出不符合格式（第 {attempt + 1} 次）：{problem}", flush=True)
        msgs += [{"role": "assistant", "content": raw[:2000] or "（空）"},
                 {"role": "user", "content": f"你上一次的输出不符合格式要求：{problem}。"
                                             "请严格按系统提示中的JSON结构重新生成，只输出一个JSON对象。"}]
    raise BadOutput(problem)


@app.post("/api/parse")
def parse(b: ParseIn, uid: int = Depends(auth)):
    sys = SYSTEM.format(today=b.today, now=b.now, date=b.date, weight=weight_on(uid, b.date) or 65,
                        history=meal_history(uid) if needs_history(b.text) else "（本次未引用历史记录）")
    content = [{"type": "text", "text": b.text or "（见图片）"}]
    content += [{"type": "image_url", "image_url": {"url": u}} for u in b.images]
    msgs = [{"role": "system", "content": sys}]
    for h in b.history[-10:]:  # 仅保留最近若干轮，控制上下文长度
        role = h.get("role")
        if role in ("user", "assistant") and h.get("content"):
            msgs.append({"role": role, "content": h["content"]})
    msgs.append({"role": "user", "content": content})
    return run_model(msgs, lambda d: check_parse(d, b.date))


def run_model(msgs, check):
    """带总时限、格式校验与自动重新生成的模型调用，并把异常转换为 HTTP 错误"""
    try:
        return ask_json(msgs, check, time.time() + MODEL_BUDGET_S)
    except ModelTimeout:
        raise HTTPException(504, f"模型响应超时（{MODEL_BUDGET_S}s），请重试")
    except BadOutput as e:
        raise HTTPException(502, f"模型连续 {MAX_REGEN + 1} 次返回的格式都不正确（{e}），请重试或换种说法")
    except Exception as e:
        raise HTTPException(502, f"模型调用失败: {e}")


class SummaryIn(BaseModel):
    date: str


def day_meals_text(uid: int, date: str) -> str:
    """把某天的饮食记录拼成一行文本，供综合建议使用"""
    with closing(db()) as c:
        rows = c.execute("SELECT time,meal_type,name,amount,kcal FROM meals WHERE user_id=? AND date=? ORDER BY time,id",
                         (uid, date)).fetchall()
    if not rows:
        return "（无记录）"
    return "；".join(f'{r["meal_type"]} {r["name"]} {r["amount"] or ""} {round(r["kcal"] or 0)}kcal'.replace("  ", " ").strip()
                    for r in rows)


SUMMARY_SYSTEM = """你是减脂顾问。根据用户当天的饮食记录与营养素摄入，给出综合结论，只输出一个JSON对象，不要任何其他文字：
{{"score":0,"verdict":"","focus":"","tips":["",""]}}
字段说明：
- score：0-100 的综合分，综合饮食质量与热量缺口。
- verdict：一句话总评（不超过30字），点明当天整体是否利于减脂。
- focus：当天最需要改进的一件事（不超过20字）。
- tips：2-3条综合建议，每条不超过25字。
规则：
1. 用户资料：性别{sex}，年龄{age}岁，体重{weight}kg，目标体重{target}kg，每日热量预算{budget}kcal，当天摄入{intake}kcal，运动消耗{burn}kcal。
2. 营养素：碳水{carb}g（理想{ideal_carb}g）、蛋白质{protein}g（理想{ideal_protein}g）、脂肪{fat}g（理想{ideal_fat}g）。
3. 综合判断：热量缺口是否合理、蛋白质是否充足、三大营养素比例是否合理。
4. 若营养素与热量缺口存在冲突或互补，明确指出；若数据缺失，说明局限并给出可执行建议。
5. 语气简洁务实，不堆砌术语，不输出markdown。
【当天饮食】
{meals}"""


@app.post("/api/summary")
def summary(b: SummaryIn, uid: int = Depends(auth)):
    p = get_profile(uid) or {}
    with closing(db()) as c:
        intake = c.execute("SELECT COALESCE(SUM(kcal),0) FROM meals WHERE user_id=? AND date=?", (uid, b.date)).fetchone()[0]
        burn = c.execute("SELECT COALESCE(SUM(kcal),0) FROM workouts WHERE user_id=? AND date=?", (uid, b.date)).fetchone()[0]
    if not intake:
        raise HTTPException(400, "当天还没有饮食记录")
    m = macros(uid, b.date, burn)
    g = active_goal(uid) or {}
    sys = SUMMARY_SYSTEM.format(
        sex="女" if p.get("sex") == "female" else "男", age=age_of(p.get("birth")) or "-",
        weight=weight_on(uid, b.date) or "-", target=g.get("target_weight_kg", "-"),
        budget=budget(uid, burn, date=b.date).get("budget", "-"), intake=round(intake), burn=round(burn),
        carb=m["carb"], protein=m["protein"], fat=m["fat"],
        ideal_carb=m["ideal"]["carb"], ideal_protein=m["ideal"]["protein"], ideal_fat=m["ideal"]["fat"],
        meals=day_meals_text(uid, b.date))
    return run_model([{"role": "system", "content": sys},
                      {"role": "user", "content": f"请给出 {b.date} 的综合建议"}], check_summary)


class Commit(BaseModel):
    date: str
    meals: list[dict] = []
    workouts: list[dict] = []
    weights: list[dict] = []
    sleeps: list[dict] = []


@app.post("/api/commit")
def commit(b: Commit, uid: int = Depends(auth)):
    """写入一批记录；返回新增饮食的 id，供前端“撤销”"""
    meal_ids = []
    with closing(db()) as c:
        for m in b.meals:
            cur = c.execute(
                "INSERT INTO meals(user_id,date,time,meal_type,name,amount,kcal,carb,protein,fat) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uid, b.date, m.get("time"), m.get("meal_type"), m.get("name"), m.get("amount"), m.get("kcal", 0),
                 m.get("carb"), m.get("protein"), m.get("fat")))
            meal_ids.append(cur.lastrowid)
        for w in b.workouts:
            c.execute("INSERT INTO workouts(user_id,date,name,detail,kcal) VALUES(?,?,?,?,?)",
                      (uid, b.date, w.get("name"), w.get("detail"), w.get("kcal", 0)))
        for w in b.weights:
            if w.get("kg"):
                c.execute("INSERT INTO weights(user_id,date,kg) VALUES(?,?,?)", (uid, b.date, w["kg"]))
        for x in b.sleeps:
            c.execute("INSERT INTO sleeps(user_id,date,sleep_time,wake_time,nap_sleep_time,nap_wake_time,note) VALUES(?,?,?,?,?,?,?)",
                      (uid, b.date, x.get("sleep_time"), x.get("wake_time"),
                       x.get("nap_sleep_time"), x.get("nap_wake_time"), x.get("note")))
        c.commit()
    return {"ok": True, "meal_ids": meal_ids}


@app.middleware("http")
async def cache_static(request, call_next):
    """静态资源加缓存头，减少公网重复下载；API 响应不缓存；index.html 每次校验，保证发版即时生效"""
    r = await call_next(request)
    path = request.url.path
    if not path.startswith("/api/"):
        if path in ("/", "/index.html"):
            r.headers["Cache-Control"] = "no-cache"
        else:
            r.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
    return r


app.mount("/", StaticFiles(directory="static", html=True))

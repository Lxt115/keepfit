import os, json, sqlite3, datetime as dt, time
from contextlib import closing
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from openai import OpenAI, APITimeoutError

DB = os.getenv("DB_PATH", "data.db")
TOKEN = os.getenv("APP_TOKEN", "")
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")  # V4.1-Flash, 支持图片
client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY", ""), base_url="https://api.deepseek.com", max_retries=0)


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


with closing(db()) as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS profile(id INTEGER PRIMARY KEY CHECK(id=1), sex TEXT, birth TEXT,
      height_cm REAL);
    CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY, target_weight_kg REAL, target_date TEXT,
      start_weight_kg REAL, created_date TEXT, enabled INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS meals(id INTEGER PRIMARY KEY, date TEXT, time TEXT, meal_type TEXT,
      name TEXT, amount TEXT, kcal REAL);
    CREATE TABLE IF NOT EXISTS workouts(id INTEGER PRIMARY KEY, date TEXT, name TEXT, detail TEXT, kcal REAL);
    CREATE TABLE IF NOT EXISTS weights(id INTEGER PRIMARY KEY, date TEXT, kg REAL);
    CREATE TABLE IF NOT EXISTS sleeps(id INTEGER PRIMARY KEY, date TEXT, sleep_time TEXT, wake_time TEXT,
      nap_sleep_time TEXT, nap_wake_time TEXT, note TEXT);
    CREATE INDEX IF NOT EXISTS i_wt ON weights(date); CREATE INDEX IF NOT EXISTS i_sl ON sleeps(date);
    CREATE INDEX IF NOT EXISTS i_m ON meals(date); CREATE INDEX IF NOT EXISTS i_w ON workouts(date);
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
    c.commit()


def auth(x_token: str = Header("")):
    if TOKEN and x_token != TOKEN:
        raise HTTPException(401, "bad token")


app = FastAPI(dependencies=[Depends(auth)])


def get_profile():
    with closing(db()) as c:
        r = c.execute("SELECT * FROM profile WHERE id=1").fetchone()
    return dict(r) if r else None


class Profile(BaseModel):
    sex: str = "male"
    birth: str
    height_cm: float


@app.get("/api/profile")
def profile_get():
    p = get_profile() or {}
    p["latest_weight"] = latest_weight()  # 最近一次称重，供基本信息卡片展示
    return p


@app.post("/api/profile")
def profile_set(p: Profile):
    try:
        dt.date.fromisoformat(p.birth + "-01")
    except ValueError:
        raise HTTPException(400, "出生年月格式应为 YYYY-MM")
    with closing(db()) as c:
        c.execute("REPLACE INTO profile(id,sex,birth,height_cm) VALUES(1,?,?,?)",
                  (p.sex, p.birth, p.height_cm))
        c.commit()
    return {"ok": True}


class Goal(BaseModel):
    target_weight_kg: float
    target_date: str
    start_weight_kg: float
    created_date: str
    enabled: bool = False


def get_goal(gid: int):
    with closing(db()) as c:
        r = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
    return dict(r) if r else None


def active_goal():
    """当前启用的目标（最多一个）"""
    with closing(db()) as c:
        r = c.execute("SELECT * FROM goals WHERE enabled=1 ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


@app.get("/api/goals")
def goals_list():
    with closing(db()) as c:
        return [dict(r) for r in c.execute("SELECT * FROM goals ORDER BY id DESC")]


@app.post("/api/goals")
def goal_create(g: Goal):
    try:
        dt.date.fromisoformat(g.target_date)
        dt.date.fromisoformat(g.created_date)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    with closing(db()) as c:
        if g.enabled:
            c.execute("UPDATE goals SET enabled=0")
        cur = c.execute("INSERT INTO goals(target_weight_kg,target_date,start_weight_kg,created_date,enabled) VALUES(?,?,?,?,?)",
                        (g.target_weight_kg, g.target_date, g.start_weight_kg, g.created_date, int(g.enabled)))
        c.commit()
        return {"id": cur.lastrowid}


@app.put("/api/goals/{gid}")
def goal_update(gid: int, g: Goal):
    if not get_goal(gid):
        raise HTTPException(404)
    try:
        dt.date.fromisoformat(g.target_date)
        dt.date.fromisoformat(g.created_date)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    with closing(db()) as c:
        if g.enabled:
            c.execute("UPDATE goals SET enabled=0")
        c.execute("UPDATE goals SET target_weight_kg=?,target_date=?,start_weight_kg=?,created_date=?,enabled=? WHERE id=?",
                  (g.target_weight_kg, g.target_date, g.start_weight_kg, g.created_date, int(g.enabled), gid))
        c.commit()
    return {"ok": True}


@app.post("/api/goals/{gid}/enable")
def goal_enable(gid: int):
    if not get_goal(gid):
        raise HTTPException(404)
    with closing(db()) as c:
        c.execute("UPDATE goals SET enabled=0")
        c.execute("UPDATE goals SET enabled=1 WHERE id=?", (gid,))
        c.commit()
    return {"ok": True}


@app.delete("/api/goals/{gid}")
def goal_delete(gid: int):
    with closing(db()) as c:
        c.execute("DELETE FROM goals WHERE id=?", (gid,))
        c.commit()
    return {"ok": True}


def latest_weight():
    """最近一次称重（无记录返回 None）"""
    with closing(db()) as c:
        r = c.execute("SELECT kg FROM weights ORDER BY date DESC, id DESC LIMIT 1").fetchone()
    return r["kg"] if r else None


def age_of(birth: str):
    """出生年月（YYYY-MM）换算周岁"""
    try:
        y, m = int(birth[:4]), int(birth[5:7])
    except Exception:
        return None
    t = dt.date.today()
    return t.year - y - (1 if t.month < m else 0)


def bmr_value(p=None):
    """基础代谢率：按 Mifflin-St Jeor 公式计算（体重取最近一次称重）"""
    p = p or get_profile()
    if not p or not p.get("height_cm") or not p.get("birth"):
        return 0
    weight = latest_weight()
    if weight is None:
        return 0
    age = age_of(p["birth"])
    return 10 * weight + 6.25 * p["height_cm"] - 5 * age + (5 if p["sex"] == "male" else -161)


def budget(burn, p=None):
    """基础代谢*1.2(久坐系数,运动单独记) - 为达成启用目标每日需要的热量缺口 + 运动消耗"""
    p = p or get_profile()
    if not p:
        return {}
    weight = latest_weight()
    bmr = bmr_value(p)
    if weight is None or not bmr:
        return {}
    base = bmr * 1.2
    g = active_goal()
    if g:
        try:
            days = max((dt.date.fromisoformat(g["target_date"]) - dt.date.today()).days, 1)
        except Exception:
            days = 90
        deficit = min(max((weight - g["target_weight_kg"]) * 7700 / days, 0), 1000)
    else:
        deficit = 0
    return {"bmr": round(bmr), "base": round(base), "deficit": round(deficit),
            "budget": round(base - deficit + burn)}


def macros(date: str, burn: float = 0):
    """当天三大营养素：优先用记录里已存的数值，旧记录缺失时按食物名称规则估算；理想值按体重与预算推算"""
    p = get_profile() or {}
    with closing(db()) as c:
        rows = c.execute("SELECT name,amount,kcal,carb,protein,fat FROM meals WHERE date=? ORDER BY time,id",
                         (date,)).fetchall()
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
    weight = latest_weight() or 65
    bud = budget(burn, p).get("budget") or 0
    ideal_protein = round(weight * 1.6)
    ideal_fat = round(bud * .25 / 9)
    ideal_carb = round(max(bud - ideal_protein * 4 - ideal_fat * 9, 0) / 4)
    return {"carb": round(carb), "protein": round(protein), "fat": round(fat),
            "ideal": {"carb": ideal_carb, "protein": ideal_protein, "fat": ideal_fat}}


@app.get("/api/macros")
def get_macros(date: str):
    with closing(db()) as c:
        burn = c.execute("SELECT COALESCE(SUM(kcal),0) FROM workouts WHERE date=?", (date,)).fetchone()[0]
    return macros(date, burn)


@app.get("/api/day")
def day(date: str):
    with closing(db()) as c:
        meals = [dict(r) for r in c.execute("SELECT * FROM meals WHERE date=? ORDER BY time,id", (date,))]
        works = [dict(r) for r in c.execute("SELECT * FROM workouts WHERE date=? ORDER BY id", (date,))]
        weights = [dict(r) for r in c.execute("SELECT * FROM weights WHERE date=? ORDER BY id", (date,))]
        sleeps = [dict(r) for r in c.execute("SELECT * FROM sleeps WHERE date=? ORDER BY id", (date,))]
    intake = sum(m["kcal"] or 0 for m in meals)
    burn = sum(w["kcal"] or 0 for w in works)
    return {"meals": meals, "workouts": works, "weights": weights, "sleeps": sleeps, "intake": round(intake), "burn": round(burn), **budget(burn)}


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


def _day_map(start: str, end: str):
    """返回 [start,end] 区间内每日的摄入/运动/体重/睡眠聚合，供日历与跨月图表共用"""
    with closing(db()) as c:
        rows = c.execute("""SELECT date, SUM(i) i, SUM(b) b FROM (
            SELECT date, kcal i, 0 b FROM meals WHERE date>=? AND date<=? UNION ALL
            SELECT date, 0, kcal FROM workouts WHERE date>=? AND date<=?) GROUP BY date""",
            (start, end, start, end)).fetchall()
        ws = c.execute("SELECT date, kg FROM weights WHERE date>=? AND date<=? ORDER BY id", (start, end)).fetchall()
        ss = c.execute("SELECT date, sleep_time, wake_time, nap_sleep_time, nap_wake_time FROM sleeps WHERE date>=? AND date<=? ORDER BY id", (start, end)).fetchall()
    out = {r["date"]: {"intake": round(r["i"] or 0), "burn": round(r["b"] or 0), "weight": None, "sleep": None} for r in rows}
    for w in ws:  # 同一天多次称重取最后一次
        out.setdefault(w["date"], {"intake": 0, "burn": 0, "weight": None, "sleep": None})["weight"] = w["kg"]
    for s in ss:  # 同一天多条睡眠累加时长（分钟）
        m = row_sleep_minutes(s)
        if m:
            d = out.setdefault(s["date"], {"intake": 0, "burn": 0, "weight": None, "sleep": None})
            d["sleep"] = (d["sleep"] or 0) + m
    base = round(bmr_value() * 1.2)  # 基础代谢*1.2(久坐系数)，与记录页预算口径一致
    for v in out.values():
        v.setdefault("weight", None)
        v.setdefault("sleep", None)
        v["base"] = base
    return out


def _month_bounds(month: str):
    """返回某月（YYYY-MM）的首末日期"""
    y, m = int(month[:4]), int(month[5:7])
    first = dt.date(y, m, 1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    return first.isoformat(), last.isoformat()


@app.get("/api/weeks")
def weeks(month: str):  # YYYY-MM，返回该月覆盖到的各周（周一至周日）平均体重
    y, m = int(month[:4]), int(month[5:7])
    first = dt.date(y, m, 1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    start = first - dt.timedelta(days=first.weekday())  # 回退到周一
    end = last + dt.timedelta(days=6 - last.weekday())  # 前进到周日
    with closing(db()) as c:
        rows = c.execute("SELECT date, kg FROM weights WHERE date>=? AND date<=? ORDER BY date, id",
                         (start.isoformat(), end.isoformat())).fetchall()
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
def month(month: str):  # YYYY-MM
    start, end = _month_bounds(month)
    return _day_map(start, end)


@app.get("/api/range")
def range_data(start: str, end: str):  # YYYY-MM-DD，跨月区间
    return _day_map(start, end)


@app.get("/api/export")
def export(start: str, end: str, kinds: str):  # kinds: 逗号分隔 w,i,b,s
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
        ws = c.execute("SELECT date, kg FROM weights WHERE date>=? AND date<=? ORDER BY date, id",
                       (start, end)).fetchall()
        ms = c.execute("SELECT date, time, meal_type, name, amount, kcal, carb, protein, fat FROM meals WHERE date>=? AND date<=? ORDER BY date, time, id",
                       (start, end)).fetchall()
        wo = c.execute("SELECT date, name, detail, kcal FROM workouts WHERE date>=? AND date<=? ORDER BY date, id",
                       (start, end)).fetchall()
        sl = c.execute("SELECT * FROM sleeps WHERE date>=? AND date<=? ORDER BY date, id",
                       (start, end)).fetchall()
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


@app.delete("/api/{kind}/{id}")
def delete(kind: str, id: int):
    if kind not in ("meals", "workouts", "weights", "sleeps"):
        raise HTTPException(404)
    with closing(db()) as c:
        c.execute(f"DELETE FROM {kind} WHERE id=?", (id,))
        c.commit()
    return {"ok": True}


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


def meal_history(days: int = 7) -> str:
    """最近若干天的饮食记录，供模型处理“和昨天吃的一样”等引用"""
    with closing(db()) as c:
        rows = c.execute("SELECT date,time,meal_type,name,amount,kcal FROM meals ORDER BY date DESC,time,id").fetchall()
    by_date = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)
    lines = []
    for d in sorted(by_date, reverse=True)[:days]:
        items = "；".join(f'{r["meal_type"]} {r["name"]} {r["amount"] or ""} {round(r["kcal"] or 0)}kcal'.strip()
                          for r in by_date[d])
        lines.append(f"{d}: {items}")
    return "\n".join(lines) if lines else "（暂无历史记录）"


# 引用历史饮食的触发词：命中才查库，避免每次请求都读 meals 表
HISTORY_HINTS = ("昨天", "前天", "昨天吃", "一样", "照旧", "同上", "老样子", "老规矩", "和上次", "跟上次", "之前吃")


def needs_history(text: str) -> bool:
    """判断用户消息是否在引用历史饮食（如“和昨天一样”“照旧”）"""
    return any(k in text for k in HISTORY_HINTS)


def call_model(msgs):
    """调用模型；请求超过 10s 失败（多为冷连接/网络抖动）则重试，最多重试 2 次后放弃"""
    for i in range(3):  # 首次 + 最多 2 次重试
        t = time.time()
        try:
            return client.chat.completions.create(
                model=MODEL, response_format={"type": "json_object"}, timeout=60, messages=msgs)
        except Exception:
            if time.time() - t < 10 or i == 2:  # 快速失败（如参数错误）不重试；已重试 2 次则放弃
                raise


@app.post("/api/parse")
def parse(b: ParseIn):
    sys = SYSTEM.format(today=b.today, now=b.now, date=b.date, weight=latest_weight() or 65,
                        history=meal_history() if needs_history(b.text) else "（本次未引用历史记录）")
    content = [{"type": "text", "text": b.text or "（见图片）"}]
    content += [{"type": "image_url", "image_url": {"url": u}} for u in b.images]
    msgs = [{"role": "system", "content": sys}]
    for h in b.history[-10:]:  # 仅保留最近若干轮，控制上下文长度
        role = h.get("role")
        if role in ("user", "assistant") and h.get("content"):
            msgs.append({"role": role, "content": h["content"]})
    msgs.append({"role": "user", "content": content})
    try:
        r = call_model(msgs)
        data = json.loads(r.choices[0].message.content)
    except APITimeoutError:
        raise HTTPException(504, "模型响应超时（60s），请重试")
    except Exception as e:
        raise HTTPException(502, f"模型调用/解析失败: {e}")
    data.setdefault("date", b.date)
    data.setdefault("meals", [])
    data.setdefault("workouts", [])
    data.setdefault("weights", [])
    data.setdefault("sleeps", [])
    return data


class SummaryIn(BaseModel):
    date: str


def day_meals_text(date: str) -> str:
    """把某天的饮食记录拼成一行文本，供综合建议使用"""
    with closing(db()) as c:
        rows = c.execute("SELECT time,meal_type,name,amount,kcal FROM meals WHERE date=? ORDER BY time,id",
                         (date,)).fetchall()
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
def summary(b: SummaryIn):
    p = get_profile() or {}
    with closing(db()) as c:
        intake = c.execute("SELECT COALESCE(SUM(kcal),0) FROM meals WHERE date=?", (b.date,)).fetchone()[0]
        burn = c.execute("SELECT COALESCE(SUM(kcal),0) FROM workouts WHERE date=?", (b.date,)).fetchone()[0]
    if not intake:
        raise HTTPException(400, "当天还没有饮食记录")
    m = macros(b.date, burn)
    g = active_goal() or {}
    sys = SUMMARY_SYSTEM.format(
        sex="女" if p.get("sex") == "female" else "男", age=age_of(p.get("birth")) or "-",
        weight=latest_weight() or "-", target=g.get("target_weight_kg", "-"),
        budget=budget(burn).get("budget", "-"), intake=round(intake), burn=round(burn),
        carb=m["carb"], protein=m["protein"], fat=m["fat"],
        ideal_carb=m["ideal"]["carb"], ideal_protein=m["ideal"]["protein"], ideal_fat=m["ideal"]["fat"],
        meals=day_meals_text(b.date))
    try:
        r = call_model([{"role": "system", "content": sys},
                        {"role": "user", "content": f"请给出 {b.date} 的综合建议"}])
        data = json.loads(r.choices[0].message.content)
    except APITimeoutError:
        raise HTTPException(504, "模型响应超时（60s），请重试")
    except Exception as e:
        raise HTTPException(502, f"模型调用/解析失败: {e}")
    data.setdefault("score", 0)
    data.setdefault("verdict", "")
    data.setdefault("focus", "")
    data.setdefault("tips", [])
    return data


class Commit(BaseModel):
    date: str
    meals: list[dict] = []
    workouts: list[dict] = []
    weights: list[dict] = []
    sleeps: list[dict] = []


@app.post("/api/commit")
def commit(b: Commit):
    with closing(db()) as c:
        for m in b.meals:
            c.execute("INSERT INTO meals(date,time,meal_type,name,amount,kcal,carb,protein,fat) VALUES(?,?,?,?,?,?,?,?,?)",
                      (b.date, m.get("time"), m.get("meal_type"), m.get("name"), m.get("amount"), m.get("kcal", 0),
                       m.get("carb"), m.get("protein"), m.get("fat")))
        for w in b.workouts:
            c.execute("INSERT INTO workouts(date,name,detail,kcal) VALUES(?,?,?,?)",
                      (b.date, w.get("name"), w.get("detail"), w.get("kcal", 0)))
        for w in b.weights:
            if w.get("kg"):
                c.execute("INSERT INTO weights(date,kg) VALUES(?,?)", (b.date, w["kg"]))
        for x in b.sleeps:
            c.execute("INSERT INTO sleeps(date,sleep_time,wake_time,nap_sleep_time,nap_wake_time,note) VALUES(?,?,?,?,?,?)",
                      (b.date, x.get("sleep_time"), x.get("wake_time"),
                       x.get("nap_sleep_time"), x.get("nap_wake_time"), x.get("note")))
        c.commit()
    return {"ok": True}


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

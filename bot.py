import asyncio
import os
import sqlite3
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import ui
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent

# まず通常の .env を読む。なければ従来配置の discord_secretary/.venv/.env をフォールバックで読む。
_root_env = PROJECT_ROOT / ".env"
_venv_env = PROJECT_ROOT / "discord_secretary" / ".venv" / ".env"
if _root_env.is_file():
    load_dotenv(_root_env)
if _venv_env.is_file():
    load_dotenv(_venv_env)

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tokyo"))
DB_PATH = os.getenv("DB_PATH", "secretary.db")

REMIND_TIMES = [t.strip() for t in os.getenv("REMIND_TIMES", "19:00,21:30,22:30").split(",")]
STRONG_REMIND_TIME = os.getenv("STRONG_REMIND_TIME", "22:30")
SNOOZE_DEFAULT = int(os.getenv("SNOOZE_MINUTES_DEFAULT", "30"))

GOOGLE_ENABLED = os.getenv("GOOGLE_ENABLED", "0") == "1"
GOOGLE_CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "primary")
GOOGLE_SCOPES = [
    s.strip() for s in os.getenv(
        "GOOGLE_SCOPES",
        "https://www.googleapis.com/auth/calendar.freebusy"
    ).split(",") if s.strip()
]
AUTO_SNOOZE_IF_BUSY = int(os.getenv("AUTO_SNOOZE_IF_BUSY_MINUTES", "15"))
GOOGLE_TOKEN_PATH = os.getenv("GOOGLE_TOKEN_PATH", "google_token.json")
GOOGLE_CREDENTIALS_PATH = os.getenv("GOOGLE_CREDENTIALS_PATH", "credentials.json")

intents = discord.Intents.default()
intents.message_content = True  # DMテキストを読む
client = discord.Client(intents=intents)

scheduler = AsyncIOScheduler(timezone=TZ)

def now_jst() -> datetime:
    return datetime.now(TZ)

def today_jst() -> date:
    return now_jst().date()

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',  -- open/done
            due_date TEXT NOT NULL,               -- YYYY-MM-DD
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            snooze_until TEXT,                    -- ISO datetime
            last_reminded_at TEXT,
            remind_count_today INTEGER NOT NULL DEFAULT 0
        );
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES tasks(id)
        );
        """)
        conn.commit()

def resolve_google_credentials_path() -> Path:
    configured = Path(GOOGLE_CREDENTIALS_PATH)
    if configured.is_absolute() and configured.is_file():
        return configured
    candidate = PROJECT_ROOT / configured
    if candidate.is_file():
        return candidate

    # Google Cloud Console から落とした既定名（client_secret_*.json）も自動検出する
    matches = sorted(PROJECT_ROOT.glob("client_secret_*.json"))
    if matches:
        return matches[0]

    raise FileNotFoundError(
        f"Google credentials file not found: {configured}. "
        "Set GOOGLE_CREDENTIALS_PATH or place client_secret_*.json in project root."
    )

def get_google_service():
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Google integration requires google-api-python-client/google-auth/google-auth-oauthlib."
        ) from exc

    creds = None
    token_path = PROJECT_ROOT / GOOGLE_TOKEN_PATH
    cred_path = resolve_google_credentials_path()
    if token_path.is_file():
        creds = Credentials.from_authorized_user_file(token_path, GOOGLE_SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), GOOGLE_SCOPES)
        creds = flow.run_local_server(port=0)
        with token_path.open("w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("calendar", "v3", credentials=creds)

def google_is_busy(start_dt: datetime, end_dt: datetime) -> bool:
    service = get_google_service()
    body = {
        "timeMin": start_dt.isoformat(),
        "timeMax": end_dt.isoformat(),
        "timeZone": str(TZ),
        "items": [{"id": GOOGLE_CALENDAR_ID}],
    }
    res = service.freebusy().query(body=body).execute()
    cal = res.get("calendars", {}).get(GOOGLE_CALENDAR_ID, {})
    busy = cal.get("busy", [])
    return len(busy) > 0

def add_task(text: str, due: date | None = None) -> int:
    due = due or today_jst()
    ts = now_jst().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
            INSERT INTO tasks(text, status, due_date, created_at, updated_at)
            VALUES(?,?,?,?,?)
        """, (text, "open", due.isoformat(), ts, ts))
        conn.commit()
        return c.lastrowid

def list_open_tasks_for_date(d: date) -> list[tuple]:
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
            SELECT id, text, snooze_until, remind_count_today
            FROM tasks
            WHERE status='open' AND due_date=?
            ORDER BY id ASC
        """, (d.isoformat(),))
        return c.fetchall()

def mark_done(task_id: int):
    ts = now_jst().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("UPDATE tasks SET status='done', updated_at=? WHERE id=?", (ts, task_id))
        conn.commit()

def set_snooze(task_id: int, minutes: int):
    ts = now_jst().isoformat()
    snooze_until = (now_jst() + timedelta(minutes=minutes)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
            UPDATE tasks SET snooze_until=?, updated_at=? WHERE id=?
        """, (snooze_until, ts, task_id))
        conn.commit()

def move_to_tomorrow(task_id: int):
    ts = now_jst().isoformat()
    tomorrow = (today_jst() + timedelta(days=1)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
            UPDATE tasks SET due_date=?, snooze_until=NULL, remind_count_today=0, updated_at=?
            WHERE id=?
        """, (tomorrow, ts, task_id))
        conn.commit()

def add_note(task_id: int, note: str):
    ts = now_jst().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("INSERT INTO notes(task_id, note, created_at) VALUES(?,?,?)", (task_id, note, ts))
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (ts, task_id))
        conn.commit()

def get_latest_note(task_id: int) -> str | None:
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""
            SELECT note FROM notes WHERE task_id=? ORDER BY id DESC LIMIT 1
        """, (task_id,))
        row = c.fetchone()
        return row[0] if row else None

def should_skip_due_to_snooze(snooze_until: str | None) -> bool:
    if not snooze_until:
        return False
    try:
        dt = datetime.fromisoformat(snooze_until)
        return now_jst() < dt
    except Exception:
        return False

class MemoModal(ui.Modal, title="メモを追加"):
    def __init__(self, task_id: int):
        super().__init__(timeout=300)
        self.task_id = task_id
        self.memo = ui.TextInput(
            label="メモ（ここまでやった、次にやる等）",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000
        )
        self.add_item(self.memo)

    async def on_submit(self, interaction: discord.Interaction):
        add_note(self.task_id, str(self.memo.value))
        await interaction.response.send_message(f"📝 メモを保存しました（Task #{self.task_id}）", ephemeral=True)

class TaskActionView(ui.View):
    def __init__(self, task_id: int):
        super().__init__(timeout=None)
        self.task_id = task_id

    @ui.button(label="✅ 完了", style=discord.ButtonStyle.success, custom_id="task_done")
    async def done_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != ALLOWED_USER_ID:
            return
        mark_done(self.task_id)
        await interaction.response.send_message(f"✅ 完了にしました（Task #{self.task_id}）", ephemeral=True)

    @ui.button(label="⏰ 30分後", style=discord.ButtonStyle.secondary, custom_id="task_snooze")
    async def snooze_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != ALLOWED_USER_ID:
            return
        set_snooze(self.task_id, SNOOZE_DEFAULT)
        await interaction.response.send_message(f"⏰ {SNOOZE_DEFAULT}分後に再通知します（Task #{self.task_id}）", ephemeral=True)

    @ui.button(label="📅 明日", style=discord.ButtonStyle.primary, custom_id="task_tomorrow")
    async def tomorrow_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != ALLOWED_USER_ID:
            return
        move_to_tomorrow(self.task_id)
        await interaction.response.send_message(f"📅 明日に回しました（Task #{self.task_id}）", ephemeral=True)

    @ui.button(label="📝 メモ", style=discord.ButtonStyle.secondary, custom_id="task_memo")
    async def memo_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != ALLOWED_USER_ID:
            return
        await interaction.response.send_modal(MemoModal(self.task_id))

async def send_reminder(user: discord.User, strong: bool):
    d = today_jst()
    tasks = list_open_tasks_for_date(d)
    if not tasks:
        return

    lines = []
    for (task_id, text, snooze_until, cnt) in tasks:
        if should_skip_due_to_snooze(snooze_until):
            continue
        note = get_latest_note(task_id)
        note_part = f"\n   └ メモ: {note}" if note else ""
        lines.append(f"#{task_id} {text}{note_part}")

    if not lines:
        return

    header = "⚠️【強リマインド】" if strong else "🔔 リマインド"
    msg = header + "\n" + "\n".join(lines) + "\n\n操作は各タスクのボタンで。"

    # タスクごとにボタンを付けたメッセージを分ける（操作を確実にする）
    await user.send(msg)
    for (task_id, text, snooze_until, cnt) in tasks:
        if should_skip_due_to_snooze(snooze_until):
            continue
        note = get_latest_note(task_id)
        body = f"Task #{task_id}: {text}"
        if note:
            body += f"\n直近メモ: {note}"
        await user.send(body, view=TaskActionView(task_id))

def schedule_jobs():
    # 19:00 / 21:30 / 22:30 の定時リマインド
    for t in REMIND_TIMES:
        hh, mm = map(int, t.split(":"))
        strong = (t == STRONG_REMIND_TIME)
        scheduler.add_job(
            reminder_job,
            CronTrigger(hour=hh, minute=mm),
            id=f"remind_{t}",
            args=[strong],
            replace_existing=True
        )

    # 0:05 に当日リマインド回数などをリセット（必要なら拡張）
    scheduler.add_job(daily_maintenance, CronTrigger(hour=0, minute=5), id="daily_maintenance", replace_existing=True)

async def reminder_job(strong: bool):
    user = client.get_user(ALLOWED_USER_ID)
    if not user:
        try:
            user = await client.fetch_user(ALLOWED_USER_ID)
        except Exception:
            return

    if GOOGLE_ENABLED:
        start_dt = now_jst()
        end_dt = start_dt + timedelta(minutes=5)
        try:
            # 外部API呼び出しはイベントループを塞がないように別スレッドに逃がす
            if await asyncio.to_thread(google_is_busy, start_dt, end_dt):
                # 会議中：今回は送らず、15分後に"強制的にもう一度"試す
                scheduler.add_job(
                    reminder_job,
                    run_date=(now_jst() + timedelta(minutes=AUTO_SNOOZE_IF_BUSY)),
                    id=f"busy_snooze_{start_dt.isoformat()}",
                    args=[strong],
                    replace_existing=False
                )
                return
        except Exception:
            # 失敗時は「気遣い」は諦めて普通に送る（止血優先）
            pass

    await send_reminder(user, strong)

def daily_maintenance():
    # 将来拡張用：日次集計や自動繰り越し等をここに足す
    pass

def parse_add_command(content: str) -> str | None:
    prefixes = ["add ", "todo ", "やる: ", "やる：", "タスク: ", "タスク："]
    for p in prefixes:
        if content.startswith(p):
            return content[len(p):].strip()
    return None

@client.event
async def on_ready():
    init_db()
    schedule_jobs()
    if not scheduler.running:
        scheduler.start()
    print(f"Logged in as {client.user} (timezone={TZ})")

@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if message.author.id != ALLOWED_USER_ID:
        return
    if not isinstance(message.channel, discord.DMChannel):
        return

    content = message.content.strip()

    if content.lower() in ["status", "list", "一覧", "未完了"]:
        tasks = list_open_tasks_for_date(today_jst())
        if not tasks:
            await message.channel.send("未完了タスクはありません。")
            return
        lines = []
        for (task_id, text, snooze_until, cnt) in tasks:
            note = get_latest_note(task_id)
            note_part = f" / メモ: {note}" if note else ""
            lines.append(f"#{task_id} {text}{note_part}")
        await message.channel.send("未完了:\n" + "\n".join(lines))
        return

    text = parse_add_command(content)
    if text:
        task_id = add_task(text)
        await message.channel.send(f"✅ 追加しました（Task #{task_id}）: {text}")
        return

    # ガード：誤爆防止（短文はタスク化しない）
    if len(content) < 6:
        await message.channel.send("タスク追加は `やる: 〇〇` / `add 〇〇` で送ってください。")
        return

    await message.channel.send("タスク追加は `やる: 〇〇` / `add 〇〇` で送ってください。")

client.run(DISCORD_TOKEN)

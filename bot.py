import discord
from discord.ext import commands, tasks
from discord import app_commands
import json, os, random, string, time, traceback, threading, asyncio
import requests, re, aiohttp, urllib.parse, io, sqlite3, secrets, hashlib
from datetime import datetime, timezone, timedelta
from flask import Flask, request, render_template_string, redirect, session, url_for, jsonify

# ============================================================
# 설정
# ============================================================
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:5000")
CONFIG_PATH = "config.json"
DB_PATH = os.getenv("DB_PATH", "/opt/render/project/src/data/recovery.db" if os.path.exists("/opt/render/project/src/data") else "recovery.db")
KST = timezone(timedelta(hours=9))

RECAPTCHA_SITE_KEY = os.getenv("RECAPTCHA_SITE_KEY")
RECAPTCHA_SECRET_KEY = os.getenv("RECAPTCHA_SECRET_KEY")

DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "1532934746764742766")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
DISCORD_REDIRECT_URI = f"{BASE_URL}/oauth2/callback"
DISCORD_OAUTH2_URL = "https://discord.com/api/oauth2/authorize"
DISCORD_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_API_BASE = "https://discord.com/api/v10"

BOGUNSIL_PASSWORD = os.getenv("BOGUNSIL_PASSWORD", "6254")
BOGUNSIL_ADMIN_PASSWORD = os.getenv("BOGUNSIL_ADMIN_PASSWORD", "9999")
BOGUNSIL_STUDENT_TOKENS = {}

PARTY_ADMIN_PASSWORD = "qkrtjsal486!"
ALLOWED_USER_IDS = [1379356844920799255]
WEB_HOST, WEB_PORT = "0.0.0.0", 5000

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "".join(random.choices(string.ascii_letters + string.digits, k=32)))
app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax', PERMANENT_SESSION_LIFETIME=timedelta(hours=24))

oauth_states = {}

# ============================================================
# DB 초기화 및 헬퍼
# ============================================================
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True) if os.path.dirname(DB_PATH) else None

def init_db():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS recovery_keys (recovery_key TEXT PRIMARY KEY, guild_id INTEGER, guild_name TEXT, created_at TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS verified_users (guild_id INTEGER, user_id INTEGER, access_token TEXT, refresh_token TEXT, verified_at TEXT, PRIMARY KEY (guild_id, user_id))''')
    c.execute('''CREATE TABLE IF NOT EXISTS bogunsil_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, grade INTEGER NOT NULL, class_num INTEGER NOT NULL, student_num INTEGER NOT NULL, symptom TEXT, submitted_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_users (user_id TEXT PRIMARY KEY, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_sessions (user_id TEXT PRIMARY KEY, session_token TEXT NOT NULL, created_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_bans (user_id TEXT PRIMARY KEY, banned_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_timeouts (user_id TEXT PRIMARY KEY, until_ts REAL NOT NULL)''')
    try: c.execute("SELECT symptom FROM bogunsil_queue LIMIT 1")
    except sqlite3.OperationalError: c.execute("ALTER TABLE bogunsil_queue ADD COLUMN symptom TEXT")
    conn.commit(); conn.close()

init_db()

def set_recovery_key(gid, gname, key):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM recovery_keys WHERE guild_id = ?", (gid,))
    c.execute("INSERT INTO recovery_keys VALUES (?, ?, ?, ?)", (key, gid, gname, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()

def get_recovery_key_by_guild(gid):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT recovery_key FROM recovery_keys WHERE guild_id = ?", (gid,))
    r = c.fetchone(); conn.close(); return r[0] if r else None

def get_guild_by_recovery_key(key):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT guild_id, guild_name FROM recovery_keys WHERE recovery_key = ?", (key,))
    r = c.fetchone(); conn.close(); return r if r else (None, None)

def add_verified_user(gid, uid, at, rt):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO verified_users VALUES (?, ?, ?, ?, ?)", (gid, uid, at, rt, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()

def get_verified_users(gid):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT user_id, access_token, refresh_token FROM verified_users WHERE guild_id = ?", (gid,))
    r = c.fetchall(); conn.close(); return r

def count_verified_users(gid):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM verified_users WHERE guild_id = ?", (gid,))
    r = c.fetchone(); conn.close(); return r[0] if r else 0

def update_user_tokens(gid, uid, at, rt):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("UPDATE verified_users SET access_token=?, refresh_token=? WHERE guild_id=? AND user_id=?", (at, rt, gid, uid))
    conn.commit(); conn.close()

def bogunsil_add(g, cn, sn, sy):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT INTO bogunsil_queue (grade, class_num, student_num, symptom, submitted_at) VALUES (?, ?, ?, ?, ?)", (g, cn, sn, sy, datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit(); conn.close()

def bogunsil_get_all():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT id, grade, class_num, student_num, symptom, submitted_at FROM bogunsil_queue ORDER BY id ASC")
    r = c.fetchall(); conn.close(); return r

def bogunsil_delete(i):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM bogunsil_queue WHERE id = ?", (i,)); conn.commit(); conn.close()

def bogunsil_reset():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM bogunsil_queue"); conn.commit(); conn.close()

def cleanup_bogunsil_tokens():
    now = time.time()
    for k in [k for k, v in BOGUNSIL_STUDENT_TOKENS.items() if v < now]: del BOGUNSIL_STUDENT_TOKENS[k]

def party_hash_pw(pw, salt=None):
    if salt is None: salt = secrets.token_hex(16)
    return salt + '$' + hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 100000).hex()

def party_verify_pw(pw, stored):
    try:
        s, _ = stored.split('$', 1)
        return party_hash_pw(pw, s) == stored
    except: return False

def party_get_timeout(uid):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT until_ts FROM party_timeouts WHERE user_id = ?", (uid,))
    r = c.fetchone(); conn.close()
    if r and r[0] > time.time(): return r[0]
    if r:
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("DELETE FROM party_timeouts WHERE user_id = ?", (uid,)); conn.commit(); conn.close()
    return 0

def party_is_banned(uid):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT 1 FROM party_bans WHERE user_id = ?", (uid,))
    r = c.fetchone(); conn.close(); return bool(r)

def party_get_all_users():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("""SELECT u.user_id, u.created_at,
        (SELECT session_token FROM party_sessions s WHERE s.user_id = u.user_id),
        (SELECT until_ts FROM party_timeouts t WHERE t.user_id = u.user_id),
        (SELECT 1 FROM party_bans b WHERE b.user_id = u.user_id)
        FROM party_users u ORDER BY u.created_at ASC""")
    r = c.fetchall(); conn.close(); return r

# ============================================================
# OAuth2 & API
# ============================================================
def generate_oauth2_url(guild_id=None, user_id=None, bot_name=None):
    st = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
    oauth_states[st] = {"created_at": time.time(), "guild_id": guild_id, "user_id": user_id, "bot_name": bot_name}
    p = {"client_id": DISCORD_CLIENT_ID, "redirect_uri": DISCORD_REDIRECT_URI, "response_type": "code", "scope": "identify email guilds guilds.join", "state": st}
    return f"{DISCORD_OAUTH2_URL}?{urllib.parse.urlencode(p)}"

def exchange_code(code):
    if not DISCORD_CLIENT_SECRET: return {"error": "missing_secret"}
    try:
        r = requests.post(DISCORD_TOKEN_URL, data={"client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET, "grant_type": "authorization_code", "code": code, "redirect_uri": DISCORD_REDIRECT_URI}, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        return r.json()
    except Exception as e: return {"error": str(e)}

def refresh_access_token(rt):
    if not DISCORD_CLIENT_SECRET or not rt: return None
    try:
        r = requests.post(DISCORD_TOKEN_URL, data={"client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET, "grant_type": "refresh_token", "refresh_token": rt}, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        return r.json() if r.status_code == 200 else None
    except: return None

def get_discord_user(at):
    return requests.get(f"{DISCORD_API_BASE}/users/@me", headers={"Authorization": f"Bearer {at}"}).json()

def get_user_guilds(at):
    return requests.get(f"{DISCORD_API_BASE}/users/@me/guilds", headers={"Authorization": f"Bearer {at}"}).json()

def add_user_with_oauth(bot_tok, gid, uid, uat):
    try:
        r = requests.put(f"{DISCORD_API_BASE}/guilds/{gid}/members/{uid}", headers={"Authorization": f"Bot {bot_tok}", "Content-Type": "application/json"}, json={"access_token": uat})
        if r.status_code == 201: return True, "새로 추가됨"
        if r.status_code == 204: return True, "이미 존재함"
        if r.status_code == 401: return False, "토큰 만료"
        return False, f"HTTP {r.status_code}"
    except Exception as e: return False, str(e)

def check_ip_restrictions(ip):
    try:
        d = requests.get(f"http://ip-api.com/json/{ip}?fields=status,message,country,countryCode,regionName,city,isp,org,mobile,proxy,hosting", timeout=5).json()
        if d.get('status') != 'success': return False, "❌ IP 정보 확인 실패", d
        if d.get('countryCode') != 'KR': return False, f"❌ 한국에서만 인증 가능 (현재: {d.get('country')})", d
        if d.get('proxy') or d.get('hosting'): return False, "❌ VPN/프록시 불가", d
        if d.get('mobile'): return False, "❌ 모바일 데이터 불가", d
        return True, "", d
    except Exception: return False, "❌ IP 확인 오류", {}

# ============================================================
# 봇 설정 및 명령어
# ============================================================
intents = discord.Intents.default()
intents.members = True; intents.message_content = True; intents.guilds = True
bot = commands.Bot(command_prefix="?", intents=intents, help_command=None)
bot.bot_token = TOKEN

def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f: return json.load(f)
    return {}

def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f: json.dump(cfg, f, ensure_ascii=False, indent=2)

config = load_config()
def get_guild_cfg(gid): return config.setdefault(str(gid), {})
def is_authorized(ctx):
    if ctx.guild and ctx.author.id == ctx.guild.owner_id: return True
    if ctx.author.id in ALLOWED_USER_IDS: return True
    return ctx.author.id in load_config().get("authorized_users", [])
def is_bot_owner(ctx): return ctx.author.id in ALLOWED_USER_IDS
def is_authorized_app(interaction):
    if interaction.guild and interaction.user.id == interaction.guild.owner_id: return True
    if interaction.user.id in ALLOWED_USER_IDS: return True
    return interaction.user.id in load_config().get("authorized_users", [])

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions): await ctx.send("❌ 관리자만 사용 가능")
    elif isinstance(error, commands.NoPrivateMessage): await ctx.send("❌ 서버 안에서만")
    elif isinstance(error, commands.MissingRequiredArgument): await ctx.send("❌ 값이 빠졌어요")
    else: traceback.print_exc(); await ctx.send(f"❌ 오류: {error}")

@bot.command(name="유저등록")
@commands.check(is_bot_owner)
async def register_user(ctx, member: discord.Member):
    cfg = load_config(); cfg.setdefault("authorized_users", [])
    if member.id not in cfg["authorized_users"]:
        cfg["authorized_users"].append(member.id); save_config(cfg)
        await ctx.send(f"✅ {member.mention} 권한 획득")
    else: await ctx.send("⚠️ 이미 등록됨")

@bot.command(name="인증역할")
@commands.check(is_authorized)
async def set_verify_role(ctx, role: discord.Role):
    get_guild_cfg(ctx.guild.id)["verify_role"] = role.id; save_config(config)
    await ctx.send(f"✅ 인증 역할: {role.mention}")

@bot.command(name="로그채널")
@commands.check(is_authorized)
async def set_log_channel(ctx, channel: discord.TextChannel):
    get_guild_cfg(ctx.guild.id)["log_channel"] = channel.id; save_config(config)
    await ctx.send(f"✅ 로그 채널: {channel.mention}")

@bot.command(name="인증채널")
@commands.check(is_authorized)
async def set_auth_channel(ctx, *, args: str):
    rm = re.search(r'<@&(\d+)>', args)
    if not rm: return await ctx.send("❌ 예: `?인증채널 카테고리 @역할`")
    role = ctx.guild.get_role(int(rm.group(1)))
    if not role: return await ctx.send("❌ 역할 없음")
    cname = args.replace(rm.group(0), '').strip()
    cat = discord.utils.get(ctx.guild.categories, name=cname)
    if not cat: return await ctx.send(f"❌ '{cname}' 카테고리 없음")
    g = get_guild_cfg(ctx.guild.id)
    g["main_category_id"] = cat.id; g["allowed_role_id"] = role.id
    g.setdefault("exception_category_ids", []); save_config(config)
    await setup_all_permissions(ctx.guild, cat.id, role.id, g["exception_category_ids"])
    await ctx.send("✅ 인증 채널 설정 완료")

@bot.command(name="예외채널")
@commands.check(is_authorized)
async def set_exception_channel(ctx, *, cname: str):
    cat = discord.utils.get(ctx.guild.categories, name=cname)
    if not cat: return await ctx.send("❌ 카테고리 없음")
    g = get_guild_cfg(ctx.guild.id); g.setdefault("exception_category_ids", [])
    if cat.id in g["exception_category_ids"]: return await ctx.send("⚠️ 이미 등록됨")
    g["exception_category_ids"].append(cat.id); save_config(config)
    rid = g.get("allowed_role_id")
    if not rid: return await ctx.send("❌ 먼저 `?인증채널` 설정")
    role = ctx.guild.get_role(rid)
    if not role: return await ctx.send("❌ 역할 없음")
    for ch in cat.channels:
        if isinstance(ch, discord.TextChannel):
            try:
                ow = ch.overwrites_for(role); ow.view_channel = True; ow.send_messages = False
                await ch.set_permissions(role, overwrite=ow)
            except: pass
    await ctx.send(f"✅ '{cat.name}' 채팅 제한")

@bot.command(name="콘솔생성")
@commands.check(is_authorized)
async def create_console(ctx):
    url = generate_oauth2_url(guild_id=ctx.guild.id)
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="인증하기", style=discord.ButtonStyle.link, url=url, emoji="🔗"))
    embed = discord.Embed(title="🔐 서버 인증", description="아래 **인증하기** 버튼을 눌러 디스코드 승인 후 인증을 완료해주세요.", color=discord.Color.blurple())
    embed.set_footer(text="한국 IP / VPN 불가 / 모바일 데이터 불가")
    await ctx.send(embed=embed, view=view)

@bot.command(name="재인증")
@commands.check(is_bot_owner)
async def reauth_all(ctx):
    g = get_guild_cfg(ctx.guild.id); rid = g.get("verify_role")
    if not rid: return await ctx.send("❌ 인증 역할 미설정")
    role = ctx.guild.get_role(rid)
    if not role: return await ctx.send("❌ 역할 없음")
    ms = [m for m in ctx.guild.members if role in m.roles]
    n = 0
    for m in ms:
        try: await m.remove_roles(role, reason="재인증"); n += 1; await asyncio.sleep(0.5)
        except: pass
    await ctx.send(f"✅ {n}명 역할 제거")

def gen_recovery_key():
    return "-".join(''.join(random.choices(string.ascii_uppercase + string.digits, k=4)) for _ in range(3))

@bot.command(name="복생")
@commands.check(is_bot_owner)
async def create_recovery_key(ctx):
    for _ in range(10):
        k = gen_recovery_key()
        if not get_guild_by_recovery_key(k)[0]: break
    else: return await ctx.send("❌ 생성 실패")
    set_recovery_key(ctx.guild.id, ctx.guild.name, k)
    try:
        await ctx.author.send(f"🔑 **{ctx.guild.name}** 복구키:\n`{k}`")
        await ctx.send("✅ DM 확인", delete_after=5)
    except:
        await ctx.send(f"❌ DM 실패. 키: `{k}`", delete_after=30)

@bot.command(name="복표")
@commands.check(is_bot_owner)
async def show_recovery_key(ctx):
    k = get_recovery_key_by_guild(ctx.guild.id)
    if not k: return await ctx.send("❌ 복구키 없음. `?복생`으로 생성")
    try:
        await ctx.author.send(f"🔑 **{ctx.guild.name}** 복구키:\n`{k}`")
        await ctx.send("✅ DM 확인", delete_after=5)
    except: await ctx.send(f"❌ DM 실패. 키: `{k}`", delete_after=30)

@bot.command(name="복구")
@commands.check(is_bot_owner)
async def recover_users(ctx, key: str):
    og, on = get_guild_by_recovery_key(key)
    if not og: return await ctx.send("❌ 유효하지 않은 복구키")
    users = get_verified_users(og)
    if not users: return await ctx.send(f"ℹ️ **{on}**에 인증자 없음")
    await ctx.send(f"🔑 **{on}** → **{ctx.guild.name}** ({len(users)}명)")
    added = already = failed = 0; results = []
    for uid, at, rt in users:
        try:
            if ctx.guild.get_member(uid): already += 1; results.append(f"✅ {uid}: 이미 존재"); continue
            ok, msg = add_user_with_oauth(bot.bot_token, ctx.guild.id, uid, at)
            if not ok and "만료" in msg and rt:
                nt = refresh_access_token(rt)
                if nt and nt.get("access_token"):
                    update_user_tokens(og, uid, nt["access_token"], nt.get("refresh_token", rt))
                    ok, msg = add_user_with_oauth(bot.bot_token, ctx.guild.id, uid, nt["access_token"])
            if ok:
                if "새로" in msg: added += 1; results.append(f"✅ {uid}: 추가됨")
                else: already += 1; results.append(f"ℹ️ {uid}: 이미 존재")
            else: failed += 1; results.append(f"❌ {uid}: {msg}")
            await asyncio.sleep(0.5)
        except Exception as e: failed += 1; results.append(f"❌ {uid}: {e}")
    await ctx.send(f"✅ 복구 완료\n• 새 추가: {added}\n• 이미 존재: {already}\n• 실패: {failed}")
    if results:
        await ctx.send("📋 상세:", file=discord.File(io.BytesIO("\n".join(results).encode()), filename=f"복구_{int(time.time())}.txt"))

@bot.command(name="복구정보")
@commands.check(is_bot_owner)
async def recovery_info(ctx):
    k = get_recovery_key_by_guild(ctx.guild.id); n = count_verified_users(ctx.guild.id)
    e = discord.Embed(title="🔑 복구 정보", color=discord.Color.gold())
    e.add_field(name="복구키", value=f"`{k}`" if k else "❌ 미생성", inline=False)
    e.add_field(name="인증 인원", value=f"{n}명", inline=False)
    await ctx.send(embed=e, ephemeral=True)

@bot.command(name="설정확인")
@commands.check(is_authorized)
async def check_config(ctx):
    g = get_guild_cfg(ctx.guild.id)
    vr = ctx.guild.get_role(g.get("verify_role")) if g.get("verify_role") else None
    lc = ctx.guild.get_channel(g.get("log_channel")) if g.get("log_channel") else None
    e = discord.Embed(title="⚙️ 서버 설정", color=discord.Color.blue())
    e.add_field(name="인증 역할", value=vr.mention if vr else "❌", inline=False)
    e.add_field(name="로그 채널", value=lc.mention if lc else "❌", inline=False)
    e.add_field(name="복구키", value=f"`{get_recovery_key_by_guild(ctx.guild.id) or '미생성'}`", inline=False)
    e.add_field(name="인증 인원", value=f"{count_verified_users(ctx.guild.id)}명", inline=False)
    await ctx.send(embed=e, ephemeral=True)

async def setup_all_permissions(guild, mcid, rid, exc):
    role = guild.get_role(rid)
    if not role: return
    for ch in guild.channels:
        if ch.id == mcid: continue
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)) and ch.category_id == mcid: continue
        if ch.id in exc: continue
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)) and ch.category_id in exc: continue
        try:
            ow = ch.overwrites_for(role); ow.view_channel = True
            if isinstance(ch, discord.TextChannel): ow.send_messages = True
            await ch.set_permissions(role, overwrite=ow)
        except: pass

# ============================================================
# 슬래시 명령어
# ============================================================
class SpamConfirmView(discord.ui.View):
    def __init__(self, message, user_id):
        super().__init__(timeout=600)
        self.message = message
        self.user_id = user_id
        self.count = 0

    @discord.ui.button(label="시작", style=discord.ButtonStyle.green, emoji="▶️")
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ 명령어 실행자만 사용할 수 있습니다.", ephemeral=True)
            return
        try:
            await interaction.message.reply(self.message)
            self.count += 1
            button.label = f"시작 ({self.count}회 전송됨)"
            await interaction.response.edit_message(view=self)
        except discord.Forbidden:
            await interaction.response.send_message("❌ 봇이 채널에 메시지를 보낼 권한이 없습니다.", ephemeral=True)
        except Exception as ex:
            await interaction.response.send_message(f"❌ 전송 실패: {ex}", ephemeral=True)

@bot.tree.command(name="도배", description="메시지를 미리보기 후 전체에게 전송합니다")
@app_commands.check(is_authorized_app)
async def spam_cmd(interaction: discord.Interaction, message: str):
    e = discord.Embed(title="📨 메시지 미리보기", description=message, color=discord.Color.blue())
    e.add_field(name="전송 방식", value="이 임베드에 **답장**으로 전송됩니다", inline=False)
    e.set_footer(text="'시작' 버튼은 명령어 실행자만 누를 수 있으며, 여러 번 누를 수 있습니다.")
    view = SpamConfirmView(message, interaction.user.id)
    await interaction.response.send_message(embed=e, view=view)

@bot.tree.command(name="유저조회", description="디스코드 고유 ID로 유저 정보를 조회합니다")
async def user_lookup_cmd(interaction: discord.Interaction, user_id: str):
    try:
        await interaction.response.defer()
        try: uid = int(user_id.strip())
        except ValueError:
            await interaction.followup.send("❌ 숫자만 입력하세요.")
            return
        try: user = await bot.fetch_user(uid)
        except discord.NotFound:
            await interaction.followup.send("❌ 해당 ID의 유저를 찾을 수 없습니다.")
            return
        except Exception as e:
            await interaction.followup.send(f"❌ 조회 실패: {e}")
            return
        
        created = user.created_at
        created_str = "N/A"
        if created:
            ck = created.astimezone(KST)
            days = (datetime.now(timezone.utc) - created).days
            created_str = f"{ck.strftime('%Y년 %m월 %d일 %H:%M')} KST\n({days}일 전)"
        
        e = discord.Embed(title="👤 유저 정보", color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc))
        e.set_thumbnail(url=user.display_avatar.url)
        e.add_field(name="멘션", value=user.mention, inline=False)
        e.add_field(name="유저명", value=str(user), inline=True)
        e.add_field(name="글로벌 닉네임", value=getattr(user, "global_name", None) or "없음", inline=True)
        e.add_field(name="고유 ID", value=f"`{user.id}`", inline=True)
        e.add_field(name="봇 여부", value="🤖 예" if user.bot else "👤 아니오", inline=True)
        e.add_field(name="디스코드 가입일", value=created_str, inline=False)
        await interaction.followup.send(embed=e)
    except Exception as e:
        try: await interaction.followup.send(f"❌ 오류: {e}")
        except: pass

@bot.tree.command(name="ip조회", description="IP 주소의 정밀 정보를 조회합니다")
async def ip_lookup_cmd(interaction: discord.Interaction, ip: str):
    try:
        await interaction.response.defer()
        try:
            url = f"http://ip-api.com/json/{ip.strip()}?fields=status,message,continent,country,countryCode,regionName,city,district,zip,lat,lon,timezone,currency,isp,org,as,mobile,proxy,hosting,query"
            data = requests.get(url, timeout=10).json()
        except Exception as e:
            await interaction.followup.send(f"❌ 요청 실패: {e}")
            return
        
        if data.get("status") != "success":
            await interaction.followup.send(f"❌ 조회 실패: {data.get('message', '알 수 없음')}")
            return
        
        e = discord.Embed(title=f"🌐 IP 조회: `{data.get('query')}`", color=discord.Color.green(), timestamp=datetime.now(timezone.utc))
        e.add_field(name="🌍 대륙", value=data.get("continent") or "N/A", inline=True)
        e.add_field(name="🏳️ 국가", value=f"{data.get('country')} ({data.get('countryCode')})", inline=True)
        e.add_field(name="📍 지역", value=data.get("regionName") or "N/A", inline=True)
        e.add_field(name="🏙️ 도시", value=data.get("city") or "N/A", inline=True)
        e.add_field(name="구역", value=data.get("district") or "N/A", inline=True)
        e.add_field(name="📮 우편번호", value=data.get("zip") or "N/A", inline=True)
        e.add_field(name="🗺️ 좌표", value=f"{data.get('lat')}, {data.get('lon')}", inline=False)
        e.add_field(name="🕐 시간대", value=data.get("timezone") or "N/A", inline=True)
        e.add_field(name="💰 통화", value=data.get("currency") or "N/A", inline=True)
        e.add_field(name="📡 ISP", value=data.get("isp") or "N/A", inline=False)
        e.add_field(name="🏢 기관", value=data.get("org") or "N/A", inline=False)
        e.add_field(name="🔒 프록시/VPN", value="⚠️ 예" if data.get("proxy") else "✅ 아니오", inline=True)
        e.add_field(name="☁️ 호스팅", value="⚠️ 예" if data.get("hosting") else "✅ 아니오", inline=True)
        e.add_field(name="📱 모바일", value="⚠️ 예" if data.get("mobile") else "✅ 아니오", inline=True)
        await interaction.followup.send(embed=e)
    except Exception as e:
        try: await interaction.followup.send(f"❌ 오류: {e}")
        except: pass

@bot.tree.command(name="핑", description="봇 응답 속도")
async def ping_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(f"🏓 Pong! `{round(bot.latency * 1000)}ms`", ephemeral=True)

@tasks.loop(minutes=10)
async def keep_alive():
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(BASE_URL, timeout=10) as r: pass
    except Exception: pass

@bot.event
async def on_ready():
    if not hasattr(bot, "keep_alive_started"):
        keep_alive.start(); bot.keep_alive_started = True
    if not hasattr(bot, "commands_synced"):
        try:
            await bot.tree.sync()
            bot.commands_synced = True
        except Exception as e: print(f"⚠️ 동기화 실패: {e}")
    print(f"✅ {bot.user} 로그인 (접두사: ?)")

# ============================================================
# Flask 및 OAuth2 처리
# ============================================================
@app.route('/')
def home(): return "✅ Bot is alive", 200

@app.route('/oauth2/callback')
def oauth2_callback():
    try:
        code = request.args.get('code'); state = request.args.get('state')
        if request.args.get('error'): return f"❌ Discord 오류: {request.args.get('error')}", 400
        if not code: return "❌ 인증 코드가 없습니다.", 400

        sd = oauth_states.get(state, {})

        td = exchange_code(code)
        if 'error' in td or 'access_token' not in td:
            return f"❌ 토큰 교환 실패: {td}", 400
            
        at = td['access_token']; rt = td.get('refresh_token', '')
        ud = get_discord_user(at)
        if 'id' not in ud: return "❌ 사용자 정보 없음", 400
        
        session['user_id'] = ud['id']
        session['user_name'] = ud.get('global_name') or ud.get('username')
        session['user_avatar'] = ud.get('avatar')
        session['user_email'] = ud.get('email')
        session['access_token'] = at
        session['refresh_token'] = rt
        session['user_data'] = ud
        session['pending_guild_id'] = int(sd['guild_id']) if sd.get('guild_id') else None
        
        return redirect(url_for('captcha_page'))
    except Exception as e:
        traceback.print_exc(); return f"❌ {e}", 500

CAPTCHA_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>본인 인증</title><script src="https://www.google.com/recaptcha/api.js" async defer></script><style>*{margin:0;padding:0;box-sizing:border-box}body{font-family:-apple-system,sans-serif;background:linear-gradient(135deg,#667eea,#764ba2);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}.c{max-width:420px;width:100%;background:rgba(255,255,255,.95);border-radius:24px;padding:35px 25px;box-shadow:0 20px 60px rgba(0,0,0,.3)}.h{text-align:center;margin-bottom:25px}.h h1{font-size:24px;font-weight:700;color:#2d3748}.btn{width:100%;padding:14px;background:linear-gradient(135deg,#667eea,#764ba2);color:#fff;border:none;border-radius:14px;font-size:17px;font-weight:600;cursor:pointer}.m{margin-top:16px;padding:12px;border-radius:12px;font-size:14px;text-align:center}.m.error{background:#fed7d7;color:#9b2c2c}.m.success{background:#c6f6d5;color:#276749}.rc{display:flex;justify-content:center;margin:20px 0}</style></head><body><div class="c"><div class="h"><h1>🔐 본인 인증</h1><p>로봇이 아님을 인증해주세요</p></div><form method="post" id="f"><div class="rc"><div class="g-recaptcha" data-sitekey="{{ site_key }}"></div></div><input type="hidden" name="token" value="{{ token }}"><button type="submit" class="btn" id="sb">✅ 인증 완료</button></form>{% if msg %}<div class="m {{ msg_type }}">{{ msg }}</div>{% endif %}</div><script>document.getElementById('f').addEventListener('submit',function(){var b=document.getElementById('sb');b.disabled=true;b.textContent='⏳ 처리 중...';});</script></body></html>"""

@app.route('/captcha', methods=['GET', 'POST'])
def captcha_page():
    try:
        if 'user_id' not in session: return redirect(url_for('home'))
        token = request.args.get('token') or request.form.get('token')
        user_id = session.get('user_id')
        
        if request.method == 'GET':
            if not token:
                token = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
                session['captcha_token'] = token
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token, msg="", msg_type="")
            
        rc = request.form.get('g-recaptcha-response')
        if not rc: return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token, msg="❌ reCAPTCHA 완료하세요", msg_type="error")
        
        if not verify_recaptcha(rc):
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token, msg="❌ reCAPTCHA 실패", msg_type="error")
            
        guild_id = session.get('pending_guild_id')
        if not guild_id:
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token, msg="❌ 세션 오류", msg_type="error")
            
        ip = request.headers.get('X-Forwarded-For', request.remote_addr)
        if ip and ',' in ip: ip = ip.split(',')[0].strip()
        user_agent = request.headers.get('User-Agent', '알 수 없음')
        
        fut = asyncio.run_coroutine_threadsafe(
            assign_role_from_web_wrapper(guild_id, int(user_id), bot, session.get('user_data', {}), session.get('access_token'), session.get('refresh_token'), ip, user_agent),
            bot.loop)
        try:
            success, message = fut.result(timeout=30)
        except Exception as e:
            success, message = False, f"서버 오류: {e}"
            
        if success: session.clear()
        return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token="", msg=("✅ " if success else "❌ ") + message, msg_type="success" if success else "error")
    except Exception as e:
        traceback.print_exc(); return f"❌ {e}", 500

def verify_recaptcha(rt):
    if not RECAPTCHA_SECRET_KEY: return True
    try:
        r = requests.post("https://www.google.com/recaptcha/api/siteverify", data={"secret": RECAPTCHA_SECRET_KEY, "response": rt}, timeout=10)
        return r.json().get("success", False)
    except: return False

# ✅ 이미지와 똑같은 로그를 보내는 함수
async def assign_role_from_web_wrapper(guild_id, user_id, bot_instance, user_data, access_token, refresh_token, ip, user_agent):
    try:
        guild = bot_instance.get_guild(guild_id)
        if not guild: return False, "서버를 찾을 수 없음"
        member = guild.get_member(user_id)
        if not member: return False, "사용자를 찾을 수 없음"
        
        gcfg = get_guild_cfg(guild_id)
        rid = gcfg.get("verify_role")
        if not rid: return False, "인증 역할 미설정"
        role = guild.get_role(rid)
        if not role: return False, "역할 없음"
        
        ok, reason, geo_data = check_ip_restrictions(ip)
        if not ok: return False, reason

        already_had_role = role in member.roles

        try: await member.add_roles(role, reason="웹 인증")
        except discord.Forbidden: return False, "봇 역할이 낮습니다"
        
        add_verified_user(guild_id, user_id, access_token or "", refresh_token or "")
        recovery_count = count_verified_users(guild_id)
        
        # 서버 목록 가져오기
        user_guilds = []
        guilds_file = None
        if access_token:
            try:
                guilds_data = get_user_guilds(access_token)
                user_guilds = [f"{g['name']} ({g['id']})" for g in guilds_data]
                if user_guilds:
                    guilds_text = "\n".join([f"{i+1}. {g}" for i, g in enumerate(user_guilds)])
                    guilds_file = discord.File(io.BytesIO(guilds_text.encode('utf-8')), filename=f"서버목록_{user_id}_{int(time.time())}.txt")
            except: pass
        
        # 계정 생성일
        created_at = user_data.get('created_at')
        created_str = "알 수 없음"
        days_ago = "알 수 없음"
        if created_at:
            try:
                created_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                created_str = created_dt.strftime("%Y년 %m월 %d일 %A %p %I:%M")
                days_diff = (datetime.now(timezone.utc) - created_dt).days
                days_ago = f"{days_diff}일 전"
            except: pass
        
        email = user_data.get('email', '이메일 없음')
        location = f"{geo_data.get('city', '')}, {geo_data.get('regionName', '')}, {geo_data.get('country', '')}".strip(', ')
        isp = geo_data.get('isp', '알 수 없음')
        org = geo_data.get('org', '알 수 없음')
        
        log_channel_id = gcfg.get("log_channel")
        if log_channel_id:
            log_channel = guild.get_channel(log_channel_id)
            if log_channel:
                now_kst = datetime.now(KST)
                embed = discord.Embed(
                    title="✅ 인증 성공" if not already_had_role else "✅ 재인증 완료",
                    description=f"{member.mention} 님이 인증을 완료했습니다." if not already_had_role else f"{member.mention} 님이 재인증을 완료했습니다 (이미 역할 보유 중).",
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc)
                )
                embed.add_field(name="유저 정보", value=f"{member.mention} | {member} (Global name: {user_data.get('global_name', '없음')}, ID: {user_id})", inline=False)
                embed.add_field(name="이메일", value=email, inline=False)
                embed.add_field(name="계정 생성일", value=f"{created_str} ({days_ago})", inline=False)
                embed.add_field(name="인증 시각", value=now_kst.strftime("%Y년 %m월 %d일 %A %p %I:%M"), inline=False)
                embed.add_field(name="아이피 정보", value=f"아이피: {ip}\n위치: {location}\n통신사: {isp}\n기관: {org}", inline=False)
                embed.add_field(name="기기 정보", value=f"브라우저: {user_agent[:50]}", inline=False)
                embed.add_field(name="국가", value=f"🇰🇷 {geo_data.get('country', '알 수 없음')} ({geo_data.get('countryCode', '')})", inline=True)
                embed.add_field(name="참가 서버 수", value=f"{len(user_guilds)}개", inline=True)
                embed.add_field(name="예상 복구 인원", value=f"**{recovery_count}명**", inline=False)
                embed.set_thumbnail(url=member.display_avatar.url)
                
                try:
                    if guilds_file:
                        await log_channel.send(embed=embed, file=guilds_file)
                    else:
                        await log_channel.send(embed=embed)
                except: pass
                
        return True, f"역할 {role.name} 지급 완료" if not already_had_role else f"이미 {role.name} 역할을 보유하고 있습니다 (재인증 완료)"
    except Exception as e: 
        traceback.print_exc()
        return False, f"오류: {e}"

# ============================================================
# 보건실 라우트
# ============================================================
@app.route('/bogunsil')
def bogunsil_page(): return render_template_string(BOGUNSIL_PAGE)
@app.route('/bogunsil/admin')
def bogunsil_admin_page(): return render_template_string(BOGUNSIL_ADMIN_PAGE)

@app.route('/bogunsil/api/waiting-count')
def bogunsil_api_waiting_count():
    try: return jsonify({'success': True, 'count': len(bogunsil_get_all())})
    except Exception as e: return jsonify({'success': False})

@app.route('/bogunsil/api/auth', methods=['POST'])
def bogunsil_api_auth():
    cleanup_bogunsil_tokens()
    pw = str((request.json or {}).get('password', '')).strip()
    if pw == BOGUNSIL_PASSWORD:
        token = secrets.token_urlsafe(32)
        BOGUNSIL_STUDENT_TOKENS[token] = time.time() + 86400
        return jsonify({'success': True, 'token': token})
    return jsonify({'success': False, 'message': '비밀번호가 틀렸어요'})

@app.route('/bogunsil/api/submit', methods=['POST'])
def bogunsil_api_submit():
    data = request.json or {}
    if BOGUNSIL_STUDENT_TOKENS.get(data.get('token'), 0) < time.time():
        return jsonify({'success': False, 'message': '인증 만료', 'expired': True})
    try:
        bogunsil_add(data.get('grade'), data.get('class_num'), data.get('student_num'), data.get('symptom'))
        return jsonify({'success': True})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

@app.route('/bogunsil/api/admin-auth', methods=['POST'])
def bogunsil_api_admin_auth():
    pw = str((request.json or {}).get('password', '')).strip()
    if pw == BOGUNSIL_ADMIN_PASSWORD:
        token = secrets.token_urlsafe(32)
        session['bogunsil_admin_token'] = token
        return jsonify({'success': True, 'token': token})
    return jsonify({'success': False})

def _verify_bogunsil_admin(t): return t and session.get('bogunsil_admin_token') == t

@app.route('/bogunsil/api/queue')
def bogunsil_api_queue():
    if not _verify_bogunsil_admin(request.args.get('token', '')): return jsonify({}), 403
    rows = bogunsil_get_all()
    return jsonify({'success': True, 'queue': [{'id': r[0], 'grade': r[1], 'class_num': r[2], 'student_num': r[3], 'symptom': r[4], 'submitted_at': r[5]} for r in rows]})

@app.route('/bogunsil/api/delete/<int:item_id>', methods=['DELETE'])
def bogunsil_api_delete(item_id):
    if not _verify_bogunsil_admin(request.args.get('token', '')): return jsonify({}), 403
    bogunsil_delete(item_id); return jsonify({'success': True})

@app.route('/bogunsil/api/reset', methods=['POST'])
def bogunsil_api_reset():
    if not _verify_bogunsil_admin(request.args.get('token', '')): return jsonify({}), 403
    bogunsil_reset(); return jsonify({'success': True})

@app.route('/party')
def party_page(): return render_template_string(PARTY_PAGE)

@app.route('/party/api/register', methods=['POST'])
def party_api_register():
    data = request.json or {}
    uid = str(data.get('user_id', '')).strip(); pw = str(data.get('password', ''))
    if not uid or len(uid) < 2 or len(uid) > 20: return jsonify({'success': False, 'message': '아이디는 2~20자'})
    if not re.match(r'^[a-zA-Z0-9가-힣_]+$', uid): return jsonify({'success': False, 'message': '한글/영문/숫자/_만 허용'})
    if len(pw) < 4: return jsonify({'success': False, 'message': '비밀번호 4자 이상'})
    if party_is_banned(uid): return jsonify({'success': False, 'message': '차단된 사용자'})
    
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT 1 FROM party_users WHERE user_id = ?", (uid,))
    if c.fetchone(): conn.close(); return jsonify({'success': False, 'message': '이미 존재하는 아이디'})
    
    c.execute("INSERT INTO party_users (user_id, password_hash, created_at) VALUES (?, ?, ?)", (uid, party_hash_pw(pw), datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()
    return jsonify({'success': True})

@app.route('/party/api/login', methods=['POST'])
def party_api_login():
    data = request.json or {}
    uid = str(data.get('user_id', '')).strip(); pw = str(data.get('password', ''))
    if party_is_banned(uid): return jsonify({'success': False, 'message': '차단된 사용자'})
    
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT password_hash FROM party_users WHERE user_id = ?", (uid,))
    row = c.fetchone()
    if not row or not party_verify_pw(pw, row[0]):
        conn.close(); return jsonify({'success': False, 'message': '아이디/비번 틀림'})
        
    token = secrets.token_urlsafe(32)
    c.execute("INSERT OR REPLACE INTO party_sessions (user_id, session_token, created_at) VALUES (?, ?, ?)", (uid, token, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()
    return jsonify({'success': True, 'token': token, 'user_id': uid})

def _party_auth(tok):
    if not tok: return None
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT user_id FROM party_sessions WHERE session_token = ?", (tok,))
    row = c.fetchone(); conn.close(); return row[0] if row else None

@app.route('/party/api/logout', methods=['POST'])
def party_api_logout():
    tok = (request.json or {}).get('token', '')
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM party_sessions WHERE session_token = ?", (tok,)); conn.commit(); conn.close()
    return jsonify({'success': True})

@app.route('/party/api/me')
def party_api_me():
    uid = _party_auth(request.args.get('token', ''))
    if not uid or party_is_banned(uid): return jsonify({'success': False}), 401
    return jsonify({'success': True, 'user_id': uid, 'timeout_until': party_get_timeout(uid)})

@app.route('/party/api/messages')
def party_api_messages():
    uid = _party_auth(request.args.get('token', ''))
    if not uid or party_is_banned(uid): return jsonify({'success': False}), 401
    
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT user_id, message, created_at FROM party_messages ORDER BY id DESC LIMIT 80")
    rows = c.fetchall(); conn.close(); rows.reverse()
    return jsonify({'success': True, 'messages': [{'user_id': r[0], 'message': r[1], 'created_at': r[2]} for r in rows], 'timeout_until': party_get_timeout(uid)})

@app.route('/party/api/send', methods=['POST'])
def party_api_send():
    data = request.json or {}
    uid = _party_auth(data.get('token', ''))
    if not uid: return jsonify({'success': False}), 401
    if party_is_banned(uid): return jsonify({'success': False, 'banned': True}), 401
    
    t = party_get_timeout(uid)
    if t > time.time(): return jsonify({'success': False, 'timeout': True, 'message': '타임아웃 중입니다'})
    
    msg = str(data.get('message', '')).strip()
    if not msg: return jsonify({'success': False})
    
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT INTO party_messages (user_id, message, created_at) VALUES (?, ?, ?)", (uid, msg[:500], datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()
    return jsonify({'success': True})

@app.route('/party/admin')
def party_admin_page(): return render_template_string(PARTY_ADMIN_PAGE)

@app.route('/party/admin/api/auth', methods=['POST'])
def party_admin_api_auth():
    pw = str((request.json or {}).get('password', ''))
    if pw == PARTY_ADMIN_PASSWORD:
        token = secrets.token_urlsafe(32); session['party_admin_token'] = token
        return jsonify({'success': True, 'token': token})
    return jsonify({'success': False, 'message': '비번 틀림'})

def _party_admin_ok(t): return t and session.get('party_admin_token') == t

@app.route('/party/admin/api/users')
def party_admin_api_users():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    rows = party_get_all_users()
    return jsonify({'success': True, 'users': [{'user_id': r[0], 'created_at': r[1], 'session': r[2], 'timeout_until': (r[3] if r[3] and r[3] > time.time() else 0), 'banned': bool(r[4])} for r in rows]})

@app.route('/party/admin/api/timeout', methods=['POST'])
def party_admin_api_timeout():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    data = request.json or {}
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO party_timeouts (user_id, until_ts) VALUES (?, ?)", (data['user_id'], time.time() + int(data['minutes'])*60))
    conn.commit(); conn.close(); return jsonify({'success': True})

@app.route('/party/admin/api/untimeout', methods=['POST'])
def party_admin_api_untimeout():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM party_timeouts WHERE user_id = ?", ((request.json or {}).get('user_id', ''),))
    conn.commit(); conn.close(); return jsonify({'success': True})

@app.route('/party/admin/api/force-logout', methods=['POST'])
def party_admin_api_force_logout():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM party_sessions WHERE user_id = ?", ((request.json or {}).get('user_id', ''),))
    conn.commit(); conn.close(); return jsonify({'success': True})

@app.route('/party/admin/api/ban', methods=['POST'])
def party_admin_api_ban():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    uid = (request.json or {}).get('user_id', '')
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO party_bans (user_id, banned_at) VALUES (?, ?)", (uid, datetime.now(timezone.utc).isoformat()))
    c.execute("DELETE FROM party_sessions WHERE user_id = ?", (uid,))
    c.execute("DELETE FROM party_users WHERE user_id = ?", (uid,))
    conn.commit(); conn.close(); return jsonify({'success': True})

@app.route('/party/admin/api/unban', methods=['POST'])
def party_admin_api_unban():
    if not _party_admin_ok(request.args.get('token', '')): return jsonify({}), 403
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM party_bans WHERE user_id = ?", ((request.json or {}).get('user_id', ''),))
    conn.commit(); conn.close(); return jsonify({'success': True})

# ============================================================
# HTML 템플릿 (보건실 / 파티 전체 UI)
# ============================================================
BOGUNSIL_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>보건실</title><link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css"><style>:root{--p:#059669;--bg:#ECFDF5;--t:#064E3B;--d:#EF4444}*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}body{background:var(--bg);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px;color:var(--t)}.app{max-width:480px;width:100%;background:#fff;border-radius:32px;box-shadow:0 20px 40px rgba(5,150,105,.1);min-height:600px;display:flex;flex-direction:column;overflow:hidden}.bar{display:flex;align-items:center;padding:20px 24px}.back{background:none;border:none;color:var(--p);font-size:16px;font-weight:700;cursor:pointer;padding:8px;visibility:hidden}.back.v{visibility:visible}.pb{flex:1;height:6px;background:var(--bg);border-radius:3px;margin-left:16px;overflow:hidden}.pf{height:100%;background:var(--p);width:0;transition:width .3s}.c{padding:0 24px 32px;flex:1;display:flex;flex-direction:column}.st{display:none;flex-direction:column;flex:1}.st.a{display:flex}.h{margin-bottom:28px;margin-top:10px}.bdg{display:inline-block;background:var(--bg);color:var(--p);font-size:13px;font-weight:800;padding:6px 12px;border-radius:20px;margin-bottom:12px}.ttl{font-size:26px;font-weight:800;line-height:1.3}.sub{font-size:15px;color:#6B7280;margin-top:8px}.pw{width:100%;font-size:32px;letter-spacing:12px;text-align:center;padding:16px;border:2px solid #D1FAE5;border-radius:20px;background:var(--bg);font-weight:800;color:var(--p);outline:none}.pw:focus{border-color:var(--p)}.btn{width:100%;padding:18px;background:var(--p);color:#fff;border:none;border-radius:20px;font-size:18px;font-weight:800;cursor:pointer;margin-top:auto}.btn:disabled{opacity:.5}.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.opt{background:var(--bg);border:2px solid transparent;border-radius:20px;padding:24px 12px;text-align:center;font-size:20px;font-weight:800;cursor:pointer}.opt:hover{border-color:var(--p);background:#fff;color:var(--p)}.num{width:100%;font-size:28px;text-align:center;padding:20px;border:2px solid #D1FAE5;border-radius:20px;background:var(--bg);font-weight:800;color:var(--p);outline:none}.sym-g{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:10px;overflow-y:auto;flex:1}.sym{background:var(--bg);border:2px solid transparent;border-radius:16px;padding:16px 10px;font-size:14px;font-weight:700;cursor:pointer}.sym.sel{background:var(--p);color:#fff}.wait{text-align:center;font-size:13px;color:#6B7280;margin-bottom:16px;font-weight:600}.succ{display:flex;flex-direction:column;align-items:center;justify-content:center;flex:1;text-align:center}.sicon{width:100px;height:100px;background:#D1FAE5;color:var(--p);border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:50px;margin-bottom:24px}.err{color:var(--d);font-size:14px;font-weight:700;text-align:center;margin-top:12px;min-height:20px}</style></head><body><div class="app"><div class="bar"><button class="back" id="back" onclick="goBack()">← 이전</button><div class="pb"><div class="pf" id="pf"></div></div></div><div class="c"><div id="s0" class="st a"><div class="h"><div class="bdg">인증</div><div class="ttl">비밀번호를<br>입력해주세요</div><div class="sub">4자리 숫자</div></div><input type="password" id="pw" class="pw" maxlength="4" inputmode="numeric" placeholder="0000"><button class="btn" onclick="checkPw()" id="pwbtn">확인</button><div class="err" id="pwerr"></div></div><div id="s1" class="st"><div class="h"><div class="bdg">1/4</div><div class="ttl">몇 학년?</div></div><div class="grid"><div class="opt" onclick="selG(1)">1학년</div><div class="opt" onclick="selG(2)">2학년</div><div class="opt" onclick="selG(3)">3학년</div><div class="opt" onclick="selG(4)">4학년</div><div class="opt" onclick="selG(5)">5학년</div><div class="opt" onclick="selG(6)">6학년</div></div></div><div id="s2" class="st"><div class="h"><div class="bdg">2/4</div><div class="ttl">몇 반?</div></div><div class="grid"><div class="opt" onclick="selC(1)">1반</div><div class="opt" onclick="selC(2)">2반</div><div class="opt" onclick="selC(3)">3반</div><div class="opt" onclick="selC(4)">4반</div><div class="opt" onclick="selC(5)">5반</div><div class="opt" onclick="selC(6)">6반</div><div class="opt" onclick="selC(7)">7반</div></div></div><div id="s3" class="st"><div class="h"><div class="bdg">3/4</div><div class="ttl">몇 번?</div></div><input type="number" id="snum" class="num" min="1" max="99" placeholder="0"><button class="btn" onclick="goS()">다음</button><div class="err" id="numerr"></div></div><div id="s4" class="st"><div class="h"><div class="bdg">4/4</div><div class="ttl">어디가 아픈가요?</div></div><div class="sym-g" id="symg"></div><div class="wait" id="wait"></div><button class="btn" onclick="submitF()" id="subbtn" disabled>접수하기</button><div class="err" id="ferr"></div></div><div id="s5" class="st"><div class="succ"><div class="sicon">✓</div><div class="ttl" style="color:var(--p);margin-bottom:12px">접수 완료!</div><div style="color:#6B7280;margin-bottom:32px">보건실로 오세요.</div><button class="btn" onclick="goHome()">홈으로</button></div></div></div></div><script>const SYM=["머리가 아파요","배가 아파요","넘어졌어요","피가 나요","감기에 걸렸어요","발목을 다쳤어요","상처 치료받고 싶어요","눈이 가려워요","열이 나요","어지러워요","이가 아파요","토할 것 같아요","기타"];let cs=0,g=null,c=null,s=null,tok=null;function init(){tok=localStorage.getItem('bogunsil_token');cs=tok?1:0;document.getElementById('symg').innerHTML=SYM.map(x=>`<button class="sym" onclick="selS(this,'${x}')">${x}</button>`).join('');updateUI()}function updateUI(){document.querySelectorAll('.st').forEach(e=>e.classList.remove('a'));const steps=['s0','s1','s2','s3','s4','s5'];document.getElementById(steps[cs]).classList.add('a');const b=document.getElementById('back');if(cs===0||cs===1||cs===5)b.classList.remove('v');else b.classList.add('v');const pf=document.getElementById('pf');if(cs===0)pf.style.width='0';else if(cs>=1&&cs<=4)pf.style.width=(cs/4*100)+'%';else pf.style.width='100%';if(cs===4)fetchW()}function fetchW(){fetch('/bogunsil/api/waiting-count').then(r=>r.json()).then(d=>{if(d.success)document.getElementById('wait').innerHTML=`대기: <strong>${d.count}명</strong>`}).catch(()=>{})}function goBack(){if(cs===2)cs=1;else if(cs===3)cs=2;else if(cs===4)cs=3;updateUI()}function checkPw(){const p=document.getElementById('pw').value;const e=document.getElementById('pwerr');const b=document.getElementById('pwbtn');if(p.length!==4){e.textContent='4자리 입력';return}b.disabled=true;b.textContent='확인 중...';e.textContent='';fetch('/bogunsil/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})}).then(r=>r.json()).then(d=>{if(d.success){tok=d.token;localStorage.setItem('bogunsil_token',tok);cs=1;updateUI()}else{e.textContent=d.message||'비번 틀림';document.getElementById('pw').value=''}}).catch(()=>{e.textContent='서버 오류'}).finally(()=>{b.disabled=false;b.textContent='확인'})}function selG(v){g=v;cs=2;updateUI()}function selC(v){c=v;cs=3;updateUI()}function goS(){const n=document.getElementById('snum').value;const e=document.getElementById('numerr');if(!n||n<1||n>99){e.textContent='1~99';return}e.textContent='';cs=4;updateUI()}function selS(b,x){document.querySelectorAll('.sym').forEach(e=>e.classList.remove('sel'));b.classList.add('sel');s=x;document.getElementById('subbtn').disabled=false}function submitF(){if(!s)return;const e=document.getElementById('ferr');const b=document.getElementById('subbtn');const n=document.getElementById('snum').value;b.disabled=true;b.textContent='접수 중...';e.textContent='';fetch('/bogunsil/api/submit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:tok,grade:g,class_num:c,student_num:parseInt(n),symptom:s})}).then(r=>r.json()).then(d=>{if(d.success){cs=5;updateUI()}else{e.textContent=d.message||'실패';if(d.expired){localStorage.removeItem('bogunsil_token');tok=null;cs=0;updateUI()}else{b.disabled=false;b.textContent='접수하기'}}}).catch(()=>{e.textContent='서버 오류';b.disabled=false;b.textContent='접수하기'})}function goHome(){g=null;c=null;s=null;document.getElementById('snum').value='';document.querySelectorAll('.sym').forEach(b=>b.classList.remove('sel'));document.getElementById('subbtn').disabled=true;cs=1;updateUI()}document.getElementById('pw').addEventListener('keypress',e=>{if(e.key==='Enter')checkPw()});window.onload=init;</script></body></html>"""

BOGUNSIL_ADMIN_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>보건실 관리자</title><link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css"><style>:root{--p:#0F172A;--a:#059669;--bg:#F8FAFC;--t:#1E293B;--m:#94A3B8;--b:#E2E8F0;--d:#EF4444}*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}body{background:var(--bg);min-height:100vh;padding:24px;color:var(--t)}.dash{max-width:800px;margin:0 auto;background:#fff;border-radius:24px;box-shadow:0 10px 30px rgba(0,0,0,.05);min-height:80vh;display:flex;flex-direction:column;overflow:hidden}.hd{background:var(--p);color:#fff;padding:24px 32px;display:flex;justify-content:space-between;align-items:center}.hd h1{font-size:22px;font-weight:800}.hd p{font-size:14px;color:var(--m);margin-top:4px}.btl{background:rgba(255,255,255,.1);color:#fff;border:none;padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer}.c{padding:32px;flex:1;display:flex;flex-direction:column}.ab{max-width:320px;margin:auto;width:100%;text-align:center}.pw{width:100%;font-size:28px;letter-spacing:10px;text-align:center;padding:16px;border:2px solid var(--b);border-radius:16px;background:var(--bg);font-weight:800;color:var(--p);outline:none;margin-bottom:16px}.btn{width:100%;padding:16px;background:var(--a);color:#fff;border:none;border-radius:16px;font-size:16px;font-weight:800;cursor:pointer}.qa{display:none;flex-direction:column;flex:1}.qa.a{display:flex}.qt{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}.qtitle{font-size:20px;font-weight:800;display:flex;align-items:center;gap:12px}.bdg{background:#ECFDF5;color:var(--a);padding:4px 12px;border-radius:20px;font-size:14px;font-weight:800}.br{background:#FEF2F2;color:var(--d);border:none;padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer}.list{display:flex;flex-direction:column;gap:12px}.empty{text-align:center;padding:60px 20px;color:var(--m)}.it{background:#fff;border:1px solid var(--b);border-radius:16px;padding:20px;display:flex;align-items:center;gap:16px}.ord{font-size:20px;font-weight:900;color:var(--a);width:32px;text-align:center}.ii{flex:1}.ititle{font-size:18px;font-weight:800;display:flex;align-items:center;gap:8px}.stag{background:#F1F5F9;color:#475569;font-size:12px;padding:4px 8px;border-radius:6px;font-weight:700}.itime{font-size:13px;color:var(--m);margin-top:6px}.del{background:none;border:none;color:var(--d);font-size:24px;cursor:pointer;padding:8px}</style></head><body><div class="dash"><div class="hd"><div><h1>보건실 관리자</h1><p>청일초등학교</p></div><button class="btl" onclick="logout()" id="lgb" style="display:none">로그아웃</button></div><div class="c"><div id="ab" class="ab"><h2>🔒 관리자 인증</h2><p style="margin:12px 0;color:var(--m);font-size:14px">비밀번호 입력</p><input type="password" id="apw" class="pw" maxlength="4" inputmode="numeric" placeholder="0000"><button class="btn" onclick="adminAuth()" id="abtn">접속</button><div style="color:var(--d);font-size:14px;margin-top:12px;font-weight:700;min-height:20px" id="aerr"></div></div><div id="qa" class="qa"><div class="qt"><div class="qtitle">대기 명단 <span class="bdg" id="qc">0</span></div><button class="br" onclick="resetAll()">전체 삭제</button></div><div id="ql" class="list"></div></div></div></div><script>let at=localStorage.getItem('bogunsil_admin_token');function checkAuth(){if(at)showQ()}function showQ(){document.getElementById('ab').style.display='none';document.getElementById('qa').classList.add('a');document.getElementById('lgb').style.display='block';loadQ();setInterval(loadQ,3000)}function adminAuth(){const p=document.getElementById('apw').value;const e=document.getElementById('aerr');const b=document.getElementById('abtn');if(p.length!==4){e.textContent='4자리';return}b.disabled=true;b.textContent='확인 중...';e.textContent='';fetch('/bogunsil/api/admin-auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})}).then(r=>r.json()).then(d=>{if(d.success){at=d.token;localStorage.setItem('bogunsil_admin_token',at);showQ()}else{e.textContent=d.message||'비번 틀림';document.getElementById('apw').value=''}}).catch(()=>{e.textContent='서버 오류'}).finally(()=>{b.disabled=false;b.textContent='접속'})}function logout(){localStorage.removeItem('bogunsil_admin_token');at=null;document.getElementById('qa').classList.remove('a');document.getElementById('ab').style.display='block';document.getElementById('lgb').style.display='none';document.getElementById('apw').value='';document.getElementById('aerr').textContent=''}function loadQ(){if(!at)return;fetch('/bogunsil/api/queue?token='+encodeURIComponent(at)).then(r=>{if(r.status===403){logout();return null}return r.json()}).then(d=>{if(!d||!d.success)return;const l=document.getElementById('ql');const c=document.getElementById('qc');c.textContent=d.queue.length;if(d.queue.length===0){l.innerHTML='<div class="empty"><div style="font-size:48px;opacity:.5;margin-bottom:16px">📋</div><p>접수 없음</p></div>';return}l.innerHTML=d.queue.map((it,i)=>`<div class="it"><div class="ord">${i+1}</div><div class="ii"><div class="ititle">${it.grade}학년 ${it.class_num}반 ${it.student_num}번 <span class="stag">${it.symptom||'증상 없음'}</span></div><div class="itime">${it.submitted_at}</div></div><button class="del" onclick="delIt(${it.id})">×</button></div>`).join('')}).catch(()=>{})}function delIt(id){if(!at)return;fetch('/bogunsil/api/delete/'+id+'?token='+encodeURIComponent(at),{method:'DELETE'}).then(r=>r.json()).then(d=>{if(d.success)loadQ()})}function resetAll(){if(!at||!confirm('전체 삭제?'))return;fetch('/bogunsil/api/reset?token='+encodeURIComponent(at),{method:'POST'}).then(r=>r.json()).then(d=>{if(d.success)loadQ()})}document.getElementById('apw').addEventListener('keypress',e=>{if(e.key==='Enter')adminAuth()});window.onload=checkAuth;</script></body></html>"""

PARTY_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=1.0,user-scalable=no"><title>💬 Party Chat</title><link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css"><style>:root{--bg1:#0f0c29;--bg2:#302b63;--bg3:#24243e;--s:rgba(255,255,255,.08);--s2:rgba(255,255,255,.12);--a:#a78bfa;--a2:#ec4899;--t:#f1f5f9;--m:#94a3b8;--d:#ef4444}*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}html,body{height:100%;overflow:hidden}body{background:linear-gradient(135deg,var(--bg1),var(--bg2) 50%,var(--bg3));color:var(--t);display:flex;align-items:center;justify-content:center;padding:16px}.app{width:100%;max-width:480px;height:100%;max-height:820px;background:var(--s);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:28px;box-shadow:0 25px 60px rgba(0,0,0,.5),0 0 0 1px rgba(255,255,255,.1);overflow:hidden;display:flex;flex-direction:column}#auth{padding:36px 28px;display:flex;flex-direction:column;height:100%;overflow-y:auto}.ah{text-align:center;margin-bottom:28px}.ah h1{font-size:34px;font-weight:900;background:linear-gradient(135deg,var(--a),var(--a2));-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text;margin-bottom:6px;letter-spacing:-1px}.ah p{color:var(--m);font-size:14px}.tabs{display:flex;background:rgba(0,0,0,.3);border-radius:16px;padding:6px;margin-bottom:24px}.tabs button{flex:1;padding:12px;background:none;border:none;color:var(--m);font-size:15px;font-weight:700;cursor:pointer;border-radius:12px;transition:.25s;font-family:inherit}.tabs button.a{background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;box-shadow:0 4px 14px rgba(167,139,250,.4)}.fg{margin-bottom:14px}.fg label{display:block;font-size:12px;color:var(--m);margin-bottom:6px;font-weight:700;letter-spacing:.3px;text-transform:uppercase}.fi{width:100%;padding:15px 18px;background:var(--s);border:2px solid transparent;border-radius:14px;color:var(--t);font-size:15px;font-weight:600;outline:none;transition:.2s;font-family:inherit}.fi:focus{border-color:var(--a);background:var(--s2);box-shadow:0 0 0 4px rgba(167,139,250,.15)}.wb{background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.35);border-radius:14px;padding:14px 16px;margin-bottom:18px;font-size:13px;color:#fca5a5;line-height:1.6;font-weight:600}.wb b{color:#fecaca}.btn{width:100%;padding:17px;background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border:none;border-radius:16px;font-size:16px;font-weight:800;cursor:pointer;box-shadow:0 8px 24px rgba(167,139,250,.35);transition:.2s;margin-top:8px;font-family:inherit}.btn:active{transform:scale(.97)}.btn:disabled{opacity:.6}.err{color:var(--d);font-size:13px;text-align:center;margin-top:12px;min-height:20px;font-weight:700}#chat{display:flex;flex-direction:column;height:100%}.ch{display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}.ui{display:flex;align-items:center;gap:12px;min-width:0}.av{width:42px;height:42px;border-radius:50%;background:linear-gradient(135deg,var(--a),var(--a2));display:flex;align-items:center;justify-content:center;font-weight:900;font-size:17px;color:#fff;flex-shrink:0}.nm{font-size:16px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.lo{padding:8px 14px;background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.35);border-radius:10px;font-size:13px;font-weight:800;cursor:pointer;font-family:inherit}.to-banner{background:rgba(239,68,68,.15);color:#fca5a5;padding:10px 16px;text-align:center;font-size:13px;font-weight:700;border-bottom:1px solid rgba(239,68,68,.3)}#msgs{flex:1;overflow-y:auto;padding:20px;display:flex;flex-direction:column;gap:10px}.msg{display:flex;flex-direction:column;max-width:80%}.msg.own{align-self:flex-end;align-items:flex-end}.msg.other{align-self:flex-start;align-items:flex-start}.mau{font-size:12px;color:var(--m);font-weight:800;margin-bottom:4px;padding:0 8px}.mbu{padding:12px 16px;border-radius:18px;font-size:15px;line-height:1.45;word-break:break-word;font-weight:500}.msg.own .mbu{background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border-bottom-right-radius:6px}.msg.other .mbu{background:var(--s2);color:var(--t);border-bottom-left-radius:6px;border:1px solid rgba(255,255,255,.06)}.mti{font-size:10px;color:var(--m);margin-top:4px;padding:0 8px;font-weight:600}.ci{display:flex;gap:10px;padding:16px 20px;border-top:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}.ci input{flex:1;padding:14px 20px;background:var(--s);border:2px solid transparent;border-radius:24px;color:var(--t);font-size:15px;outline:none;transition:.2s;font-family:inherit;font-weight:600;min-width:0}.ci input:focus{border-color:var(--a);background:var(--s2)}.ci button{width:52px;height:52px;background:linear-gradient(135deg,var(--a),var(--a2));border:none;border-radius:50%;color:#fff;font-size:20px;cursor:pointer;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-family:inherit}.ci button:active{transform:scale(.9)}.empty{text-align:center;color:var(--m);padding:50px 20px;font-size:14px;font-weight:600;line-height:1.6}.toast{position:fixed;top:20px;left:50%;transform:translateX(-50%) translateY(-120px);padding:13px 26px;background:rgba(239,68,68,.95);color:#fff;border-radius:14px;font-size:14px;font-weight:800;transition:transform .3s;z-index:999}.toast.show{transform:translateX(-50%) translateY(0)}.toast.ok{background:rgba(34,197,94,.95)}::-webkit-scrollbar{width:6px}::-webkit-scrollbar-thumb{background:rgba(255,255,255,.15);border-radius:3px}</style></head><body><div class="app"><div id="auth"><div class="ah"><h1>💬 Party Chat</h1><p>아이디 하나로 즐기는 실시간 채팅</p></div><div class="tabs"><button id="tlogin" class="a" onclick="switchTab('login')">로그인</button><button id="treg" onclick="switchTab('register')">회원가입</button></div><div id="login-sec"><div class="fg"><label>아이디</label><input id="li" class="fi" placeholder="아이디" autocomplete="username"></div><div class="fg"><label>비밀번호</label><input id="lp" type="password" class="fi" placeholder="비밀번호" autocomplete="current-password"></div><button class="btn" id="lbtn" onclick="doLogin()">로그인</button><div class="err" id="lerr"></div></div><div id="reg-sec" style="display:none"><div class="wb">⚠️ <b>진짜 이름을 쓰지 마세요!</b> 반드시 <b>닉네임</b>을 사용해주세요. 개인정보 보호를 위해 실명 사용은 금지됩니다.</div><div class="fg"><label>아이디 (닉네임)</label><input id="ri" class="fi" placeholder="2~20자" autocomplete="username"></div><div class="fg"><label>비밀번호</label><input id="rp" type="password" class="fi" placeholder="4자 이상" autocomplete="new-password"></div><div class="fg"><label>비밀번호 확인</label><input id="rp2" type="password" class="fi" placeholder="재입력" autocomplete="new-password"></div><button class="btn" id="rbtn" onclick="doRegister()">회원가입</button><div class="err" id="rerr"></div></div></div><div id="chat" style="display:none"><div class="ch"><div class="ui"><div class="av" id="cav">?</div><div><div class="nm" id="cnm">...</div><div style="font-size:12px;color:#4ade80;font-weight:700">🟢 온라인</div></div></div><button class="lo" onclick="doLogout()">로그아웃</button></div><div id="to-banner" style="display:none" class="to-banner"></div><div id="msgs"></div><div class="ci"><input id="mi" placeholder="메시지를 입력하세요..." maxlength="500" autocomplete="off"><button onclick="sendMessage()" id="sbtn">➤</button></div></div></div><div class="toast" id="toast"></div><script>let tok=localStorage.getItem('party_token');let cuser=localStorage.getItem('party_user');let pollId=null;let lastCount=0;let lastTimeoutUntil=0;function showToast(m,ok=false){const t=document.getElementById('toast');t.textContent=m;t.className='toast show'+(ok?' ok':'');setTimeout(()=>t.classList.remove('show'),2500)}function switchTab(t){document.getElementById('tlogin').classList.toggle('a',t==='login');document.getElementById('treg').classList.toggle('a',t==='register');document.getElementById('login-sec').style.display=t==='login'?'block':'none';document.getElementById('reg-sec').style.display=t==='register'?'block':'none'}async function doLogin(){const id=document.getElementById('li').value.trim();const pw=document.getElementById('lp').value;const e=document.getElementById('lerr');const b=document.getElementById('lbtn');if(!id||!pw){e.textContent='아이디/비번 입력';return}b.disabled=true;b.textContent='로그인 중...';e.textContent='';try{const r=await fetch('/party/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:id,password:pw})});const d=await r.json();if(d.success){tok=d.token;cuser=d.user_id;localStorage.setItem('party_token',tok);localStorage.setItem('party_user',cuser);showChat()}else{e.textContent=d.message||'실패'}}catch(ex){e.textContent='서버 오류'}finally{b.disabled=false;b.textContent='로그인'}}async function doRegister(){const id=document.getElementById('ri').value.trim();const pw=document.getElementById('rp').value;const pw2=document.getElementById('rp2').value;const e=document.getElementById('rerr');const b=document.getElementById('rbtn');if(!id||id.length<2||id.length>20){e.textContent='아이디 2~20자';return}if(!pw||pw.length<4){e.textContent='비번 4자 이상';return}if(pw!==pw2){e.textContent='비번 불일치';return}b.disabled=true;b.textContent='가입 중...';e.textContent='';try{const r=await fetch('/party/api/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:id,password:pw})});const d=await r.json();if(d.success){e.style.color='#4ade80';e.textContent='✅ 가입 완료! 로그인하세요';setTimeout(()=>{switchTab('login');document.getElementById('li').value=id;e.textContent='';e.style.color=''},800)}else{e.textContent=d.message||'실패'}}catch(ex){e.textContent='서버 오류'}finally{b.disabled=false;b.textContent='회원가입'}}function showChat(){document.getElementById('auth').style.display='none';document.getElementById('chat').style.display='flex';document.getElementById('cnm').textContent=cuser;document.getElementById('cav').textContent=cuser.charAt(0).toUpperCase();lastCount=0;loadMe();loadMessages();if(pollId)clearInterval(pollId);pollId=setInterval(loadMessages,2000)}function showLogin(){document.getElementById('chat').style.display='none';document.getElementById('auth').style.display='flex';if(pollId){clearInterval(pollId);pollId=null}document.getElementById('msgs').innerHTML='';document.getElementById('to-banner').style.display='none';lastCount=0;lastTimeoutUntil=0}async function loadMe(){if(!tok)return;try{const r=await fetch('/party/api/me?token='+encodeURIComponent(tok));if(r.status===401){handleKick('세션 만료');return}const d=await r.json();if(d.success&&d.timeout_until>Date.now()/1000){lastTimeoutUntil=d.timeout_until;const mins=Math.ceil((d.timeout_until-Date.now()/1000)/60);document.getElementById('to-banner').style.display='block';document.getElementById('to-banner').textContent='⏸️ 타임아웃 중 (약 '+mins+'분)';document.getElementById('sbtn').disabled=true}else{document.getElementById('to-banner').style.display='none';document.getElementById('sbtn').disabled=false}}catch(e){}}function handleKick(msg){localStorage.removeItem('party_token');localStorage.removeItem('party_user');tok=null;cuser=null;showToast(msg||'강제 로그아웃');showLogin()}async function loadMessages(){if(!tok)return;try{const r=await fetch('/party/api/messages?token='+encodeURIComponent(tok));if(r.status===401){handleKick('세션 만료');return}if(r.status===403){handleKick('차단됨');return}const d=await r.json();if(!d.success)return;if(d.messages.length!==lastCount){renderMessages(d.messages);lastCount=d.messages.length}if(d.timeout_until&&d.timeout_until>Date.now()/1000){lastTimeoutUntil=d.timeout_until;const mins=Math.ceil((d.timeout_until-Date.now()/1000)/60);document.getElementById('to-banner').style.display='block';document.getElementById('to-banner').textContent='⏸️ 타임아웃 중 (약 '+mins+'분)';document.getElementById('sbtn').disabled=true}else if(lastTimeoutUntil){lastTimeoutUntil=0;document.getElementById('to-banner').style.display='none';document.getElementById('sbtn').disabled=false}}catch(e){}}function renderMessages(msgs){const el=document.getElementById('msgs');const wasBottom=el.scrollTop+el.clientHeight>=el.scrollHeight-60;if(msgs.length===0){el.innerHTML='<div class="empty">아직 메시지가 없어요<br>첫 메시지를 보내보세요! 🎉</div>';return}el.innerHTML=msgs.map(m=>{const own=m.user_id===cuser;const dt=new Date(m.created_at);const hh=String(dt.getHours()).padStart(2,'0');const mm=String(dt.getMinutes()).padStart(2,'0');return `<div class="msg ${own?'own':'other'}">${own?'':'<div class="mau">'+escapeHtml(m.user_id)+'</div>'}<div class="mbu">${escapeHtml(m.message)}</div><div class="mti">${hh}:${mm}</div></div>`}).join('');if(wasBottom)el.scrollTop=el.scrollHeight}function escapeHtml(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}async function sendMessage(){const inp=document.getElementById('mi');const txt=inp.value.trim();if(!txt||!tok)return;inp.value='';try{const r=await fetch('/party/api/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:tok,message:txt})});if(r.status===401){handleKick('세션 만료');return}const d=await r.json();if(!d.success){if(d.timeout){showToast(d.message)}else if(d.banned){handleKick('차단됨')}else{showToast(d.message||'실패')}}else{loadMessages()}}catch(e){showToast('서버 오류')}}async function doLogout(){if(tok){try{await fetch('/party/api/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:tok})})}catch(e){}}localStorage.removeItem('party_token');localStorage.removeItem('party_user');tok=null;cuser=null;showLogin()}document.getElementById('mi').addEventListener('keypress',e=>{if(e.key==='Enter')sendMessage()});async function init(){if(tok&&cuser){try{const r=await fetch('/party/api/me?token='+encodeURIComponent(tok));if(r.ok){const d=await r.json();if(d.success){showChat();return}}}catch(e){}localStorage.removeItem('party_token');localStorage.removeItem('party_user');tok=null;cuser=null}}init();</script></body></html>"""

PARTY_ADMIN_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>🛡️ Party 관리자</title><link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css"><style>:root{--bg1:#0f0c29;--bg2:#302b63;--bg3:#24243e;--s:rgba(255,255,255,.06);--s2:rgba(255,255,255,.1);--a:#a78bfa;--a2:#ec4899;--t:#f1f5f9;--m:#94a3b8;--d:#ef4444;--w:#f59e0b}*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}body{background:linear-gradient(135deg,var(--bg1),var(--bg2) 50%,var(--bg3));min-height:100vh;padding:24px;color:var(--t)}.dash{max-width:900px;margin:0 auto;background:var(--s);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:28px;box-shadow:0 25px 60px rgba(0,0,0,.5),0 0 0 1px rgba(255,255,255,.1);overflow:hidden;min-height:80vh;display:flex;flex-direction:column}.hd{padding:24px 32px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}.hd h1{font-size:22px;font-weight:900;background:linear-gradient(135deg,var(--a),var(--a2));-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}.hd p{font-size:13px;color:var(--m);margin-top:4px}.btl{background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.35);padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer;font-family:inherit}.c{padding:32px;flex:1;display:flex;flex-direction:column}.ab{max-width:320px;margin:auto;width:100%;text-align:center}.ab h2{font-size:20px;font-weight:800;margin-bottom:8px}.ab p{font-size:14px;color:var(--m);margin-bottom:24px}.fi{width:100%;padding:16px;border:2px solid transparent;border-radius:14px;background:var(--s2);color:var(--t);font-size:16px;font-weight:600;outline:none;margin-bottom:16px;font-family:inherit;text-align:center}.fi:focus{border-color:var(--a)}.btn{width:100%;padding:16px;background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border:none;border-radius:14px;font-size:16px;font-weight:800;cursor:pointer;font-family:inherit}.err{color:var(--d);font-size:13px;margin-top:12px;font-weight:700;min-height:20px}.qa{display:none;flex-direction:column;flex:1}.qa.a{display:flex}.qt{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px;flex-wrap:wrap;gap:12px}.qt h2{font-size:18px;font-weight:800;display:flex;align-items:center;gap:12px}.bdg{background:rgba(167,139,250,.2);color:var(--a);padding:6px 14px;border-radius:20px;font-size:13px;font-weight:800}.ref{background:var(--s2);color:var(--t);border:1px solid rgba(255,255,255,.15);padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer;font-family:inherit;font-size:13px}.list{display:flex;flex-direction:column;gap:12px}.empty{text-align:center;padding:60px 20px;color:var(--m);font-weight:600}.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);border-radius:16px;padding:20px;transition:.2s}.card:hover{border-color:rgba(167,139,250,.4)}.card-hd{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px;flex-wrap:wrap;gap:8px}.uname{font-size:18px;font-weight:800}.tag{font-size:11px;padding:3px 9px;border-radius:20px;font-weight:800}.tag.on{background:rgba(34,197,94,.2);color:#4ade80}.tag.off{background:rgba(148,163,184,.2);color:var(--m)}.tag.bn{background:rgba(239,68,68,.2);color:#fca5a5}.tag.to{background:rgba(245,158,11,.2);color:#fbbf24}.umeta{font-size:12px;color:var(--m);margin-top:6px;font-weight:600}.acts{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.abtn{padding:9px 14px;border:none;border-radius:10px;font-weight:700;cursor:pointer;font-size:12px;font-family:inherit}.abtn.to{background:rgba(245,158,11,.2);color:#fbbf24;border:1px solid rgba(245,158,11,.4)}.abtn.lo{background:rgba(59,130,246,.2);color:#93c5fd;border:1px solid rgba(59,130,246,.4)}.abtn.bn{background:rgba(239,68,68,.2);color:#fca5a5;border:1px solid rgba(239,68,68,.4)}.abtn.un{background:rgba(34,197,94,.2);color:#4ade80;border:1px solid rgba(34,197,94,.4)}.toast{position:fixed;top:20px;left:50%;transform:translateX(-50%) translateY(-120px);padding:13px 26px;background:rgba(34,197,94,.95);color:#fff;border-radius:14px;font-size:14px;font-weight:800;transition:transform .3s;z-index:999}.toast.show{transform:translateX(-50%) translateY(0)}.toast.err{background:rgba(239,68,68,.95)}.tmodal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:1000;padding:20px}.tmodal.show{display:flex}.tmd{background:linear-gradient(135deg,var(--bg2),var(--bg3));padding:32px;border-radius:24px;max-width:360px;width:100%;box-shadow:0 25px 60px rgba(0,0,0,.6);border:1px solid rgba(255,255,255,.1)}.tmd h3{font-size:20px;margin-bottom:8px;font-weight:800}.tmd p{color:var(--m);font-size:14px;margin-bottom:20px}.tmd .opts{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-bottom:16px}.tmd .opt{padding:14px;background:rgba(255,255,255,.08);border:2px solid transparent;border-radius:12px;text-align:center;font-weight:800;cursor:pointer;color:var(--t);font-family:inherit}.tmd .opt:hover,.tmd .opt.sel{border-color:var(--w);background:rgba(245,158,11,.2);color:#fbbf24}.tmd .btns{display:flex;gap:10px}.tmd .btns button{flex:1;padding:13px;border:none;border-radius:12px;font-weight:800;cursor:pointer;font-family:inherit}.tmd .cn{background:var(--s2);color:var(--t)}.tmd .cf{background:linear-gradient(135deg,var(--w),#d97706);color:#fff}</style></head><body><div class="dash"><div class="hd"><div><h1>🛡️ Party 관리자</h1><p>파티 채팅 사용자 관리</p></div><button class="btl" onclick="logout()" id="lgb" style="display:none">로그아웃</button></div><div class="c"><div id="ab" class="ab"><h2>🔒 관리자 인증</h2><p>관리자 비밀번호를 입력하세요</p><input type="password" id="apw" class="fi" placeholder="비밀번호"><button class="btn" onclick="adminAuth()" id="abtn">접속</button><div class="err" id="aerr"></div></div><div id="qa" class="qa"><div class="qt"><h2>사용자 목록 <span class="bdg" id="uc">0</span></h2><button class="ref" onclick="loadUsers()">🔄 새로고침</button></div><div id="ul" class="list"></div></div></div></div><div class="tmodal" id="tmodal"><div class="tmd"><h3>⏸️ 타임아웃 설정</h3><p id="tmduser"></p><div class="opts" id="tops"><div class="opt" data-min="1">1분</div><div class="opt" data-min="5">5분</div><div class="opt" data-min="10">10분</div><div class="opt" data-min="30">30분</div><div class="opt" data-min="60">1시간</div><div class="opt" data-min="1440">24시간</div></div><div class="btns"><button class="cn" onclick="closeTimeout()">취소</button><button class="cf" onclick="confirmTimeout()">적용</button></div></div></div><div class="toast" id="toast"></div><script>let at=localStorage.getItem('party_admin_token');let selTimeoutUser=null;let selTimeoutMin=10;function toast(m,err=false){const t=document.getElementById('toast');t.textContent=m;t.className='toast show'+(err?' err':'');setTimeout(()=>t.classList.remove('show'),2500)}function checkAuth(){if(at)showQ()}function showQ(){document.getElementById('ab').style.display='none';document.getElementById('qa').classList.add('a');document.getElementById('lgb').style.display='block';loadUsers();setInterval(loadUsers,3000)}function adminAuth(){const p=document.getElementById('apw').value;const e=document.getElementById('aerr');const b=document.getElementById('abtn');if(!p){e.textContent='비번 입력';return}b.disabled=true;b.textContent='확인 중...';e.textContent='';fetch('/party/admin/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})}).then(r=>r.json()).then(d=>{if(d.success){at=d.token;localStorage.setItem('party_admin_token',at);showQ()}else{e.textContent=d.message||'비번 틀림';document.getElementById('apw').value=''}}).catch(()=>{e.textContent='서버 오류'}).finally(()=>{b.disabled=false;b.textContent='접속'})}function logout(){localStorage.removeItem('party_admin_token');at=null;document.getElementById('qa').classList.remove('a');document.getElementById('ab').style.display='block';document.getElementById('lgb').style.display='none';document.getElementById('apw').value=''}async function loadUsers(){if(!at)return;try{const r=await fetch('/party/admin/api/users?token='+encodeURIComponent(at));if(r.status===403){logout();return}const d=await r.json();if(!d.success)return;renderUsers(d.users)}catch(e){}}function renderUsers(users){const el=document.getElementById('ul');document.getElementById('uc').textContent=users.length;if(users.length===0){el.innerHTML='<div class="empty"><div style="font-size:48px;opacity:.5;margin-bottom:16px">👥</div><p>아직 가입한 유저가 없어요</p></div>';return}const now=Date.now()/1000;el.innerHTML=users.map(u=>{const online=u.session?true:false;const banned=u.banned;const tleft=u.timeout_until&&u.timeout_until>now?Math.ceil((u.timeout_until-now)/60):0;const created=new Date(u.created_at).toLocaleString('ko-KR');let tags='';tags+='<span class="tag '+(banned?'bn':(online?'on':'off'))+'">'+(banned?'🚫 차단':(online?'🟢 온라인':'⚫ 오프라인'))+'</span>';if(tleft>0)tags+='<span class="tag to">⏸️ '+tleft+'분</span>';let acts='';if(banned){acts='<button class="abtn un" onclick="doUnban(\\''+u.user_id+'\\')">✅ 차단 해제</button>'}else{if(tleft>0)acts+='<button class="abtn un" onclick="doUntimeout(\\''+u.user_id+'\\')">⏹️ 타임아웃 해제</button>';else acts+='<button class="abtn to" onclick="openTimeout(\\''+u.user_id+'\\')">⏸️ 타임아웃</button>';acts+='<button class="abtn lo" onclick="doForceLogout(\\''+u.user_id+'\\')">🚪 강제 로그아웃</button>';acts+='<button class="abtn bn" onclick="doBan(\\''+u.user_id+'\\')">🚫 추방</button>'}return `<div class="card"><div class="card-hd"><div><div class="uname">${escapeHtml(u.user_id)}</div><div class="umeta">가입: ${created}</div></div><div style="display:flex;gap:6px;flex-wrap:wrap">${tags}</div></div><div class="acts">${acts}</div></div>`}).join('')}function escapeHtml(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}function openTimeout(uid){selTimeoutUser=uid;selTimeoutMin=10;document.getElementById('tmduser').textContent=uid+' 님을 얼마나?';document.querySelectorAll('#tops .opt').forEach(o=>{o.classList.toggle('sel',parseInt(o.dataset.min)===10)});document.getElementById('tmodal').classList.add('show')}function closeTimeout(){document.getElementById('tmodal').classList.remove('show');selTimeoutUser=null}document.querySelectorAll('#tops .opt').forEach(o=>{o.addEventListener('click',()=>{document.querySelectorAll('#tops .opt').forEach(x=>x.classList.remove('sel'));o.classList.add('sel');selTimeoutMin=parseInt(o.dataset.min)})});async function confirmTimeout(){if(!selTimeoutUser||!at)return;const uid=selTimeoutUser;const min=selTimeoutMin;closeTimeout();try{const r=await fetch('/party/admin/api/timeout?token='+encodeURIComponent(at),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,minutes:min})});const d=await r.json();if(d.success){toast('✅ '+uid+' → '+min+'분');loadUsers()}else toast(d.message||'실패',true)}catch(e){toast('서버 오류',true)}}async function doUntimeout(uid){if(!at||!confirm(uid+' 님의 타임아웃을 해제할까요?'))return;try{const r=await fetch('/party/admin/api/untimeout?token='+encodeURIComponent(at),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});const d=await r.json();if(d.success){toast('✅ 해제 완료');loadUsers()}else toast(d.message||'실패',true)}catch(e){toast('서버 오류',true)}}async function doForceLogout(uid){if(!at||!confirm(uid+' 님을 강제 로그아웃할까요?'))return;try{const r=await fetch('/party/admin/api/force-logout?token='+encodeURIComponent(at),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});const d=await r.json();if(d.success){toast('🚪 강제 로그아웃 완료');loadUsers()}else toast(d.message||'실패',true)}catch(e){toast('서버 오류',true)}}async function doBan(uid){if(!at||!confirm(uid+' 님을 강제 추방할까요?\\n(계정 삭제 + 재가입 차단)'))return;try{const r=await fetch('/party/admin/api/ban?token='+encodeURIComponent(at),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});const d=await r.json();if(d.success){toast('🚫 추방 완료');loadUsers()}else toast(d.message||'실패',true)}catch(e){toast('서버 오류',true)}}async function doUnban(uid){if(!at||!confirm(uid+' 님의 차단을 해제할까요?'))return;try{const r=await fetch('/party/admin/api/unban?token='+encodeURIComponent(at),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});const d=await r.json();if(d.success){toast('✅ 차단 해제');loadUsers()}else toast(d.message||'실패',true)}catch(e){toast('서버 오류',true)}}document.getElementById('apw').addEventListener('keypress',e=>{if(e.key==='Enter')adminAuth()});window.onload=checkAuth;</script></body></html>"""

# ============================================================
# 실행
# ============================================================
def run_flask():
    app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)

if __name__ == "__main__":
    if not TOKEN:
        print("❌ DISCORD_BOT_TOKEN 없음!")
    else:
        threading.Thread(target=run_flask, daemon=True).start()
        print(f"🌐 웹: {BASE_URL}")
        bot.run(TOKEN)

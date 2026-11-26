import discord
from discord.ext import commands, tasks
from discord import app_commands
import json
import os
import random
import string
import time
import traceback
import threading
import asyncio
import requests
import re
import aiohttp
import urllib.parse
import io
import sqlite3
import secrets
import hashlib
from datetime import datetime, timezone, timedelta
from flask import Flask, request, render_template_string, redirect, session, url_for, jsonify, send_file

# ============================================================
# 공통 설정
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

PARTY_ADMIN_PASSWORD = "qkrtjsal486!"  # 파티 관리자 비번

ALLOWED_USER_IDS = [1379356844920799255]
WEB_HOST = "0.0.0.0"
WEB_PORT = 5000

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "".join(random.choices(string.ascii_letters + string.digits, k=32)))
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(hours=24)
)

pending_verifications_global = {}
oauth_states = {}

# ============================================================
# SQLite DB 초기화
# ============================================================
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True) if os.path.dirname(DB_PATH) else None

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS recovery_keys (
        recovery_key TEXT PRIMARY KEY, guild_id INTEGER, guild_name TEXT, created_at TEXT
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS verified_users (
        guild_id INTEGER, user_id INTEGER, access_token TEXT, refresh_token TEXT, verified_at TEXT,
        PRIMARY KEY (guild_id, user_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS bogunsil_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        grade INTEGER NOT NULL, class_num INTEGER NOT NULL, student_num INTEGER NOT NULL,
        symptom TEXT, submitted_at TEXT NOT NULL
    )''')
    # ✅ Party 테이블
    c.execute('''CREATE TABLE IF NOT EXISTS party_users (
        user_id TEXT PRIMARY KEY, password_hash TEXT NOT NULL, created_at TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_sessions (
        user_id TEXT PRIMARY KEY, session_token TEXT NOT NULL, created_at TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_bans (
        user_id TEXT PRIMARY KEY, banned_at TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS party_timeouts (
        user_id TEXT PRIMARY KEY, until_ts REAL NOT NULL
    )''')
    try:
        c.execute("SELECT symptom FROM bogunsil_queue LIMIT 1")
    except sqlite3.OperationalError:
        c.execute("ALTER TABLE bogunsil_queue ADD COLUMN symptom TEXT")
    conn.commit()
    conn.close()

init_db()

# ============================================================
# 복구 DB 헬퍼
# ============================================================
def set_recovery_key(guild_id, guild_name, key):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM recovery_keys WHERE guild_id = ?", (guild_id,))
    c.execute("INSERT INTO recovery_keys (recovery_key, guild_id, guild_name, created_at) VALUES (?, ?, ?, ?)",
              (key, guild_id, guild_name, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()

def get_recovery_key_by_guild(guild_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT recovery_key FROM recovery_keys WHERE guild_id = ?", (guild_id,))
    row = c.fetchone(); conn.close()
    return row[0] if row else None

def get_guild_by_recovery_key(key):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT guild_id, guild_name FROM recovery_keys WHERE recovery_key = ?", (key,))
    row = c.fetchone(); conn.close()
    return row if row else (None, None)

def add_verified_user(guild_id, user_id, access_token, refresh_token):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO verified_users (guild_id, user_id, access_token, refresh_token, verified_at) VALUES (?, ?, ?, ?, ?)",
              (guild_id, user_id, access_token, refresh_token, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()

def get_verified_users(guild_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT user_id, access_token, refresh_token FROM verified_users WHERE guild_id = ?", (guild_id,))
    rows = c.fetchall(); conn.close()
    return rows

def count_verified_users(guild_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM verified_users WHERE guild_id = ?", (guild_id,))
    row = c.fetchone(); conn.close()
    return row[0] if row else 0

def update_user_tokens(guild_id, user_id, access_token, refresh_token):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("UPDATE verified_users SET access_token = ?, refresh_token = ? WHERE guild_id = ? AND user_id = ?",
              (access_token, refresh_token, guild_id, user_id))
    conn.commit(); conn.close()

# ============================================================
# 보건실 DB 헬퍼
# ============================================================
def bogunsil_add(grade, class_num, student_num, symptom):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    submitted = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("INSERT INTO bogunsil_queue (grade, class_num, student_num, symptom, submitted_at) VALUES (?, ?, ?, ?, ?)",
              (grade, class_num, student_num, symptom, submitted))
    conn.commit(); conn.close()

def bogunsil_get_all():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT id, grade, class_num, student_num, symptom, submitted_at FROM bogunsil_queue ORDER BY id ASC")
    rows = c.fetchall(); conn.close(); return rows

def bogunsil_delete(item_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM bogunsil_queue WHERE id = ?", (item_id,))
    conn.commit(); conn.close()

def bogunsil_reset():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("DELETE FROM bogunsil_queue")
    conn.commit(); conn.close()

def cleanup_bogunsil_tokens():
    now = time.time()
    for k in [k for k, v in BOGUNSIL_STUDENT_TOKENS.items() if v < now]:
        del BOGUNSIL_STUDENT_TOKENS[k]

# ============================================================
# Party DB 헬퍼
# ============================================================
def party_hash_password(password, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
    return salt + '$' + h.hex()

def party_verify_password(password, stored):
    try:
        salt, _ = stored.split('$', 1)
        return party_hash_password(password, salt) == stored
    except Exception:
        return False

def party_verify_session(user_id, token):
    if not user_id or not token:
        return False
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT session_token FROM party_sessions WHERE user_id = ?", (user_id,))
    row = c.fetchone(); conn.close()
    return bool(row and row[0] == token)

def party_get_timeout(user_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT until_ts FROM party_timeouts WHERE user_id = ?", (user_id,))
    row = c.fetchone(); conn.close()
    if row and row[0] > time.time():
        return row[0]
    if row:
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("DELETE FROM party_timeouts WHERE user_id = ?", (user_id,))
        conn.commit(); conn.close()
    return 0

def party_is_banned(user_id):
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT 1 FROM party_bans WHERE user_id = ?", (user_id,))
    row = c.fetchone(); conn.close()
    return bool(row)

def party_get_all_users():
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("""SELECT u.user_id, u.created_at,
                 (SELECT session_token FROM party_sessions s WHERE s.user_id = u.user_id) AS sess,
                 (SELECT until_ts FROM party_timeouts t WHERE t.user_id = u.user_id) AS tout,
                 (SELECT 1 FROM party_bans b WHERE b.user_id = u.user_id) AS banned
                 FROM party_users u ORDER BY u.created_at ASC""")
    rows = c.fetchall(); conn.close(); return rows

# ============================================================
# OAuth2 헬퍼
# ============================================================
def generate_oauth2_url(guild_id=None, user_id=None, bot_name=None):
    state = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
    oauth_states[state] = {"created_at": time.time(), "guild_id": guild_id, "user_id": user_id, "bot_name": bot_name}
    params = {"client_id": DISCORD_CLIENT_ID, "redirect_uri": DISCORD_REDIRECT_URI,
              "response_type": "code", "scope": "identify email guilds guilds.join", "state": state}
    return f"{DISCORD_OAUTH2_URL}?{urllib.parse.urlencode(params)}"

def exchange_code(code):
    if not DISCORD_CLIENT_SECRET:
        return {"error": "missing_secret"}
    data = {"client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET,
            "grant_type": "authorization_code", "code": code, "redirect_uri": DISCORD_REDIRECT_URI}
    try:
        r = requests.post(DISCORD_TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        return r.json()
    except Exception as e:
        return {"error": "request_failed", "error_description": str(e)}

def refresh_access_token(refresh_token):
    if not DISCORD_CLIENT_SECRET or not refresh_token:
        return None
    data = {"client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET,
            "grant_type": "refresh_token", "refresh_token": refresh_token}
    try:
        r = requests.post(DISCORD_TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        return r.json() if r.status_code == 200 else None
    except:
        return None

def get_discord_user(access_token):
    return requests.get(f"{DISCORD_API_BASE}/users/@me", headers={"Authorization": f"Bearer {access_token}"}).json()

def get_user_guilds(access_token):
    return requests.get(f"{DISCORD_API_BASE}/users/@me/guilds", headers={"Authorization": f"Bearer {access_token}"}).json()

def add_user_with_oauth(bot_token, target_guild_id, user_id, user_access_token):
    url = f"{DISCORD_API_BASE}/guilds/{target_guild_id}/members/{user_id}"
    headers = {"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"}
    try:
        r = requests.put(url, headers=headers, json={"access_token": user_access_token})
        if r.status_code == 201: return True, "새로 추가됨"
        if r.status_code == 204: return True, "이미 존재함"
        if r.status_code == 401: return False, "토큰 만료"
        return False, f"HTTP {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, str(e)

# ============================================================
# IP 제한 검사
# ============================================================
def check_ip_restrictions(ip):
    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,message,country,countryCode,regionName,city,isp,org,as,mobile,proxy,hosting"
        data = requests.get(url, timeout=5).json()
        print(f"[IP-CHECK] {ip} → {data}")
        if data.get('status') != 'success':
            return False, f"❌ IP 정보를 확인할 수 없습니다. ({data.get('message', '알 수 없음')})", data
        if data.get('countryCode') != 'KR':
            return False, f"❌ 한국에서만 인증이 가능합니다. (현재 위치: {data.get('country', '알 수 없음')})", data
        if data.get('proxy') or data.get('hosting'):
            return False, "❌ VPN / 프록시 / 호스팅 IP는 인증이 불가능합니다.", data
        if data.get('mobile'):
            return False, "❌ 모바일 데이터는 인증이 불가능합니다. Wi-Fi에 연결해주세요.", data
        return True, "", data
    except Exception as e:
        return False, "❌ IP 확인 중 오류가 발생했습니다.", {}

# ============================================================
# 봇 클라이언트
# ============================================================
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.guilds = True

bot = commands.Bot(command_prefix="?", intents=intents, help_command=None)
bot.bot_token = TOKEN
bot.custom_console_button_id = "verify_console_authbot"

def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

config = load_config()

def get_guild_cfg(guild_id):
    return config.setdefault(str(guild_id), {})

def is_authorized(ctx):
    if ctx.guild and ctx.author.id == ctx.guild.owner_id: return True
    if ctx.author.id in ALLOWED_USER_IDS: return True
    return ctx.author.id in load_config().get("authorized_users", [])

def is_bot_owner(ctx):
    return ctx.author.id in ALLOWED_USER_IDS

def is_authorized_app(interaction: discord.Interaction):
    if interaction.guild and interaction.user.id == interaction.guild.owner_id: return True
    if interaction.user.id in ALLOWED_USER_IDS: return True
    return interaction.user.id in load_config().get("authorized_users", [])

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ 관리자만 사용할 수 있어요.")
    elif isinstance(error, commands.NoPrivateMessage):
        await ctx.send("❌ 서버 안에서만 사용할 수 있어요.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("❌ 필요한 값이 빠졌어요.")
    else:
        traceback.print_exc()
        await ctx.send(f"❌ 오류: {str(error)}")

@bot.command(name="유저등록")
@commands.check(is_bot_owner)
async def register_user(ctx, member: discord.Member):
    cfg = load_config()
    cfg.setdefault("authorized_users", [])
    if member.id not in cfg["authorized_users"]:
        cfg["authorized_users"].append(member.id)
        save_config(cfg)
        await ctx.send(f"✅ {member.mention} 님이 명령어 권한을 얻었습니다.")
    else:
        await ctx.send("⚠️ 이미 등록되어 있습니다.")

@bot.command(name="인증역할")
@commands.check(is_authorized)
async def set_verify_role(ctx, role: discord.Role):
    get_guild_cfg(ctx.guild.id)["verify_role"] = role.id
    save_config(config)
    await ctx.send(f"✅ 인증 역할: {role.mention}")

@bot.command(name="로그채널")
@commands.check(is_authorized)
async def set_log_channel(ctx, channel: discord.TextChannel):
    get_guild_cfg(ctx.guild.id)["log_channel"] = channel.id
    save_config(config)
    await ctx.send(f"✅ 로그 채널: {channel.mention}")

@bot.command(name="인증채널")
@commands.check(is_authorized)
async def set_auth_channel(ctx, *, args: str):
    role_match = re.search(r'<@&(\d+)>', args)
    if not role_match:
        await ctx.send("❌ 예: `?인증채널 카테고리이름 @역할`"); return
    role = ctx.guild.get_role(int(role_match.group(1)))
    if not role:
        await ctx.send("❌ 역할을 찾을 수 없어요."); return
    category_name = args.replace(role_match.group(0), '').strip()
    category = discord.utils.get(ctx.guild.categories, name=category_name)
    if not category:
        await ctx.send(f"❌ '{category_name}' 카테고리를 찾을 수 없어요."); return
    gcfg = get_guild_cfg(ctx.guild.id)
    gcfg["main_category_id"] = category.id
    gcfg["allowed_role_id"] = role.id
    gcfg.setdefault("exception_category_ids", [])
    save_config(config)
    await setup_all_permissions(ctx.guild, category.id, role.id, gcfg["exception_category_ids"])
    await ctx.send("✅ 인증 채널 설정 완료!")

@bot.command(name="예외채널")
@commands.check(is_authorized)
async def set_exception_channel(ctx, *, category_name: str):
    category = discord.utils.get(ctx.guild.categories, name=category_name)
    if not category:
        await ctx.send("❌ 카테고리를 찾을 수 없어요."); return
    gcfg = get_guild_cfg(ctx.guild.id)
    gcfg.setdefault("exception_category_ids", [])
    if category.id in gcfg["exception_category_ids"]:
        await ctx.send("⚠️ 이미 등록된 예외 카테고리입니다."); return
    gcfg["exception_category_ids"].append(category.id)
    save_config(config)
    role_id = gcfg.get("allowed_role_id")
    if not role_id:
        await ctx.send("❌ 먼저 `?인증채널`로 설정해주세요."); return
    role = ctx.guild.get_role(role_id)
    if not role:
        await ctx.send("❌ 역할을 찾을 수 없어요."); return
    for channel in category.channels:
        if isinstance(channel, discord.TextChannel):
            try:
                ow = channel.overwrites_for(role)
                ow.view_channel = True; ow.send_messages = False
                await channel.set_permissions(role, overwrite=ow)
            except: pass
    await ctx.send(f"✅ '{category.name}' 채팅 제한 완료")

@bot.command(name="콘솔생성")
@commands.check(is_authorized)
async def create_console(ctx):
    embed = discord.Embed(title="🔐 서버 인증",
                          description="아래 버튼을 눌러 **디스코드로 로그인**하고 인증을 완료하세요.",
                          color=discord.Color.blurple())
    await ctx.send(embed=embed, view=ConsoleView(bot.custom_console_button_id))

@bot.command(name="재인증")
@commands.check(is_bot_owner)
async def reauth_all(ctx):
    gcfg = get_guild_cfg(ctx.guild.id)
    role_id = gcfg.get("verify_role")
    if not role_id:
        await ctx.send("❌ 인증 역할이 설정되지 않았습니다."); return
    role = ctx.guild.get_role(role_id)
    if not role:
        await ctx.send("❌ 역할이 존재하지 않습니다."); return
    members = [m for m in ctx.guild.members if role in m.roles]
    if not members:
        await ctx.send("ℹ️ 인증 역할을 가진 사용자가 없습니다."); return
    removed = 0
    for m in members:
        try:
            await m.remove_roles(role, reason="재인증"); removed += 1; await asyncio.sleep(0.5)
        except: pass
    await ctx.send(f"✅ {removed}명 역할 제거 완료")

def generate_recovery_key():
    return "-".join(''.join(random.choices(string.ascii_uppercase + string.digits, k=4)) for _ in range(3))

@bot.command(name="복생")
@commands.check(is_bot_owner)
async def create_recovery_key(ctx):
    for _ in range(10):
        key = generate_recovery_key()
        if not get_guild_by_recovery_key(key)[0]:
            break
    else:
        await ctx.send("❌ 복구키 생성 실패."); return
    set_recovery_key(ctx.guild.id, ctx.guild.name, key)
    try:
        await ctx.author.send(f"🔑 **{ctx.guild.name}** 서버의 복구키:\n`{key}`")
        await ctx.send("✅ 복구키가 생성되었습니다. DM을 확인해주세요.", delete_after=5)
    except discord.Forbidden:
        await ctx.send(f"❌ DM 전송 실패. 복구키: `{key}` (30초 후 삭제)", delete_after=30)

@bot.command(name="복표")
@commands.check(is_bot_owner)
async def show_recovery_key(ctx):
    key = get_recovery_key_by_guild(ctx.guild.id)
    if not key:
        try: await ctx.author.send("❌ 복구키가 없습니다. `?복생`으로 생성하세요.")
        except: pass
        return
    try:
        await ctx.author.send(f"🔑 **{ctx.guild.name}** 서버의 복구키:\n`{key}`")
        await ctx.send("✅ DM을 확인해주세요.", delete_after=5)
    except discord.Forbidden:
        await ctx.send(f"❌ DM 전송 실패. 복구키: `{key}` (30초 후 삭제)", delete_after=30)

@bot.command(name="복구")
@commands.check(is_bot_owner)
async def recover_users(ctx, key: str):
    origin_gid, origin_name = get_guild_by_recovery_key(key)
    if not origin_gid:
        await ctx.send("❌ 유효하지 않은 복구키입니다."); return
    users = get_verified_users(origin_gid)
    if not users:
        await ctx.send(f"ℹ️ **{origin_name}** 서버에서 인증한 사용자가 없습니다."); return
    await ctx.send(f"🔑 **{origin_name}** → **{ctx.guild.name}** ({len(users)}명)")
    added = already = failed = refreshed = 0
    results = []
    for user_id, at, rt in users:
        try:
            if ctx.guild.get_member(user_id):
                already += 1; results.append(f"✅ {user_id}: 이미 존재함"); continue
            ok, msg = add_user_with_oauth(bot.bot_token, ctx.guild.id, user_id, at)
            if not ok and "만료" in msg and rt:
                nt = refresh_access_token(rt)
                if nt and nt.get("access_token"):
                    update_user_tokens(origin_gid, user_id, nt["access_token"], nt.get("refresh_token", rt))
                    ok, msg = add_user_with_oauth(bot.bot_token, ctx.guild.id, user_id, nt["access_token"])
                    if ok: refreshed += 1
            if ok:
                if "새로" in msg: added += 1; results.append(f"✅ {user_id}: 새로 추가됨")
                else: already += 1; results.append(f"ℹ️ {user_id}: 이미 존재함")
            else:
                failed += 1; results.append(f"❌ {user_id}: {msg}")
            await asyncio.sleep(0.5)
        except Exception as e:
            failed += 1; results.append(f"❌ {user_id}: {e}")
    await ctx.send(f"✅ **복구 완료!**\n• 새로 추가: {added}\n• 이미 존재: {already}\n• 실패: {failed}\n• 토큰 갱신: {refreshed}")
    if results:
        f = discord.File(io.BytesIO("\n".join(results).encode()), filename=f"복구결과_{int(time.time())}.txt")
        await ctx.send("📋 상세 결과:", file=f)

@bot.command(name="복구정보")
@commands.check(is_bot_owner)
async def recovery_info(ctx):
    key = get_recovery_key_by_guild(ctx.guild.id)
    count = count_verified_users(ctx.guild.id)
    e = discord.Embed(title="🔑 복구 정보", color=discord.Color.gold())
    e.add_field(name="복구키", value=f"`{key}`" if key else "❌ 미생성", inline=False)
    e.add_field(name="인증 인원", value=f"{count}명", inline=False)
    await ctx.send(embed=e, ephemeral=True)

@bot.command(name="설정확인")
@commands.check(is_authorized)
async def check_config(ctx):
    gcfg = get_guild_cfg(ctx.guild.id)
    vr = ctx.guild.get_role(gcfg.get("verify_role")) if gcfg.get("verify_role") else None
    lc = ctx.guild.get_channel(gcfg.get("log_channel")) if gcfg.get("log_channel") else None
    e = discord.Embed(title="⚙️ 서버 설정", color=discord.Color.blue())
    e.add_field(name="인증 역할", value=vr.mention if vr else "❌ 없음", inline=False)
    e.add_field(name="로그 채널", value=lc.mention if lc else "❌ 없음", inline=False)
    e.add_field(name="복구키", value=f"`{get_recovery_key_by_guild(ctx.guild.id) or '미생성'}`", inline=False)
    e.add_field(name="인증 인원", value=f"{count_verified_users(ctx.guild.id)}명", inline=False)
    await ctx.send(embed=e, ephemeral=True)

async def setup_all_permissions(guild, main_cat_id, role_id, exceptions):
    role = guild.get_role(role_id)
    if not role: return
    for ch in guild.channels:
        if ch.id == main_cat_id: continue
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)) and ch.category_id == main_cat_id: continue
        if ch.id in exceptions: continue
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)) and ch.category_id in exceptions: continue
        try:
            ow = ch.overwrites_for(role); ow.view_channel = True
            if isinstance(ch, discord.TextChannel): ow.send_messages = True
            await ch.set_permissions(role, overwrite=ow)
        except: pass
    for cat_id in exceptions:
        cat = guild.get_channel(cat_id)
        if cat and isinstance(cat, discord.CategoryChannel):
            for ch in cat.channels:
                if isinstance(ch, discord.TextChannel):
                    try:
                        ow = ch.overwrites_for(role); ow.view_channel = True; ow.send_messages = False
                        await ch.set_permissions(role, overwrite=ow)
                    except: pass

class ConsoleView(discord.ui.View):
    def __init__(self, custom_id):
        super().__init__(timeout=None)
        self.custom_id = custom_id

    @discord.ui.button(label="🔑 디스코드로 인증하기", style=discord.ButtonStyle.blurple, emoji="🔐", custom_id="verify_console_open_button")
    async def console_verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
            gcfg = get_guild_cfg(interaction.guild_id)
            if not gcfg.get("verify_role"):
                return await interaction.followup.send("❌ 인증 역할이 설정되지 않았어요.", ephemeral=True)
            url = generate_oauth2_url(guild_id=interaction.guild_id, user_id=interaction.user.id, bot_name="인증봇")
            e = discord.Embed(title="🔐 디스코드 인증",
                              description=f"[디스코드로 로그인하여 인증을 완료하세요]({url})",
                              color=discord.Color.blue())
            e.add_field(name="📋 필요 권한", value="• 이메일\n• 서버 목록\n• 나 대신 서버 참가", inline=False)
            e.add_field(name="⚠️ 인증 조건", value="• 🇰🇷 한국 IP만\n• 🚫 VPN 불가\n• 🚫 모바일 데이터 불가", inline=False)
            await interaction.followup.send(embed=e, ephemeral=True)
        except Exception as ex:
            traceback.print_exc()

# ============================================================
# 슬래시 명령어
# ============================================================
class SpamConfirmView(discord.ui.View):
    def __init__(self, message, channel):
        super().__init__(timeout=180)
        self.message = message; self.channel = channel; self.used = False

    @discord.ui.button(label="시작", style=discord.ButtonStyle.green, emoji="▶️")
    async def start_btn(self, interaction, button):
        if self.used:
            await interaction.response.send_message("⚠️ 이미 실행됨", ephemeral=True); return
        self.used = True
        try:
            await self.channel.send(self.message)
            button.disabled = True; button.label = "✅ 전송 완료"
            await interaction.response.edit_message(view=self)
        except Exception as ex:
            await interaction.response.send_message(f"❌ 전송 실패: {ex}", ephemeral=True)

@bot.tree.command(name="도배", description="메시지를 미리보기 후 전체에게 전송합니다")
@app_commands.check(is_authorized_app)
async def spam_cmd(interaction: discord.Interaction, message: str):
    e = discord.Embed(title="📨 메시지 미리보기 (나만 보임)", description=message, color=discord.Color.blue())
    e.add_field(name="전송 채널", value=interaction.channel.mention, inline=False)
    e.set_footer(text="아래 '시작' 버튼을 누르면 모두에게 공개됩니다.")
    await interaction.response.send_message(embed=e, view=SpamConfirmView(message, interaction.channel), ephemeral=True)

@bot.tree.command(name="유저조회", description="디스코드 고유 ID로 유저 정보를 조회합니다")
async def user_lookup_cmd(interaction: discord.Interaction, user_id: str):
    await interaction.response.defer()
    try: uid = int(user_id.strip())
    except ValueError:
        await interaction.followup.send("❌ 숫자만 입력하세요."); return
    user = bot.get_user(uid) or (await bot.fetch_user(uid) if True else None)
    if user is None:
        try: user = await bot.fetch_user(uid)
        except Exception:
            await interaction.followup.send("❌ 유저를 찾을 수 없습니다."); return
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
    e.add_field(name="가입일", value=created_str, inline=False)
    await interaction.followup.send(embed=e)

@bot.tree.command(name="ip조회", description="IP 주소의 정밀 정보를 조회합니다")
async def ip_lookup_cmd(interaction: discord.Interaction, ip: str):
    await interaction.response.defer()
    try:
        url = f"http://ip-api.com/json/{ip.strip()}?fields=status,message,continent,country,countryCode,regionName,city,district,zip,lat,lon,timezone,currency,isp,org,as,mobile,proxy,hosting,query"
        data = requests.get(url, timeout=10).json()
        if data.get("status") != "success":
            await interaction.followup.send(f"❌ {data.get('message', '알 수 없음')}"); return
        e = discord.Embed(title=f"🌐 IP 조회: `{data.get('query')}`", color=discord.Color.green(),
                          timestamp=datetime.now(timezone.utc))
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
    except Exception as ex:
        await interaction.followup.send(f"❌ 오류: {ex}")

@bot.tree.command(name="핑", description="봇 응답 속도")
async def ping_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(f"🏓 Pong! `{round(bot.latency * 1000)}ms`", ephemeral=True)

@tasks.loop(minutes=10)
async def keep_alive():
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(BASE_URL, timeout=10) as r:
                print(f"✅ 핑 성공 ({r.status})")
    except Exception as e:
        print(f"⚠️ 핑 실패: {e}")

@bot.event
async def on_ready():
    if not hasattr(bot, "console_view_added"):
        bot.add_view(ConsoleView(bot.custom_console_button_id))
        bot.console_view_added = True
    if not hasattr(bot, "keep_alive_started"):
        keep_alive.start()
        bot.keep_alive_started = True
    if not hasattr(bot, "commands_synced"):
        try:
            synced = await bot.tree.sync()
            print(f"✅ {len(synced)}개 슬래시 명령어 동기화")
            bot.commands_synced = True
        except Exception as e:
            print(f"⚠️ 동기화 실패: {e}")
    print(f"✅ {bot.user} 로그인 완료 (접두사: ?)")

# ============================================================
# ✅ 페이지들
# ============================================================
BOGUNSIL_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>보건실 접수</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css">
<style>
:root{--p:#059669;--bg:#ECFDF5;--s:#FFF;--t:#064E3B;--d:#EF4444}
*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}
body{background:var(--bg);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px;color:var(--t)}
.app{max-width:480px;width:100%;background:var(--s);border-radius:32px;box-shadow:0 20px 40px rgba(5,150,105,.1);overflow:hidden;display:flex;flex-direction:column;min-height:600px}
.bar{display:flex;align-items:center;padding:20px 24px}
.back{background:none;border:none;color:var(--p);font-size:16px;font-weight:700;cursor:pointer;padding:8px;border-radius:12px;visibility:hidden}
.back.v{visibility:visible}
.pb{flex:1;height:6px;background:var(--bg);border-radius:3px;margin-left:16px;overflow:hidden}
.pf{height:100%;background:var(--p);width:0;transition:width .3s;border-radius:3px}
.c{padding:0 24px 32px;flex:1;display:flex;flex-direction:column}
.st{display:none;flex-direction:column;flex:1}
.st.a{display:flex}
.h{margin-bottom:28px;margin-top:10px}
.bdg{display:inline-block;background:var(--bg);color:var(--p);font-size:13px;font-weight:800;padding:6px 12px;border-radius:20px;margin-bottom:12px}
.ttl{font-size:26px;font-weight:800;line-height:1.3}
.sub{font-size:15px;color:#6B7280;margin-top:8px}
.pw{width:100%;font-size:32px;letter-spacing:12px;text-align:center;padding:16px;border:2px solid #D1FAE5;border-radius:20px;background:var(--bg);font-weight:800;color:var(--p);outline:none}
.pw:focus{border-color:var(--p)}
.btn{width:100%;padding:18px;background:var(--p);color:#fff;border:none;border-radius:20px;font-size:18px;font-weight:800;cursor:pointer;box-shadow:0 8px 20px rgba(5,150,105,.2);margin-top:auto}
.btn:disabled{opacity:.5;cursor:not-allowed}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.opt{background:var(--bg);border:2px solid transparent;border-radius:20px;padding:24px 12px;text-align:center;font-size:20px;font-weight:800;cursor:pointer}
.opt:hover,.opt.sel{border-color:var(--p);background:var(--s);color:var(--p)}
.num-box{position:relative;margin-bottom:24px}
.num{width:100%;font-size:28px;text-align:center;padding:20px;border:2px solid #D1FAE5;border-radius:20px;background:var(--bg);font-weight:800;color:var(--p);outline:none}
.num::-webkit-inner-spin-button{-webkit-appearance:none}
.unit{position:absolute;right:24px;top:50%;transform:translateY(-50%);font-size:18px;font-weight:700;color:#9CA3AF}
.sym-g{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:10px;overflow-y:auto;flex:1}
.sym{background:var(--bg);border:2px solid transparent;border-radius:16px;padding:16px 10px;font-size:14px;font-weight:700;cursor:pointer;text-align:center}
.sym.sel{background:var(--p);color:#fff;border-color:var(--p)}
.wait{text-align:center;font-size:13px;color:#6B7280;margin-bottom:16px;font-weight:600}
.wait strong{color:var(--p);font-weight:800}
.succ{display:flex;flex-direction:column;align-items:center;justify-content:center;flex:1;text-align:center}
.sicon{width:100px;height:100px;background:#D1FAE5;color:var(--p);border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:50px;margin-bottom:24px}
.stitle{font-size:28px;font-weight:800;color:var(--p);margin-bottom:12px}
.sdesc{font-size:16px;color:#6B7280;margin-bottom:32px;line-height:1.5}
.err{color:var(--d);font-size:14px;font-weight:700;text-align:center;margin-top:12px;min-height:20px}
</style></head><body>
<div class="app">
<div class="bar"><button class="back" id="back" onclick="goBack()">← 이전</button>
<div class="pb"><div class="pf" id="pf"></div></div></div>
<div class="c">
<div id="s0" class="st a"><div class="h"><div class="bdg">인증</div><div class="ttl">비밀번호를<br>입력해주세요</div>
<div class="sub">4자리 숫자</div></div>
<input type="password" id="pw" class="pw" maxlength="4" inputmode="numeric" placeholder="0000">
<button class="btn" onclick="checkPw()" id="pwbtn">확인</button>
<div class="err" id="pwerr"></div></div>

<div id="s1" class="st"><div class="h"><div class="bdg">1 / 4</div><div class="ttl">몇 학년<br>인가요?</div></div>
<div class="grid"><div class="opt" onclick="selG(1)">1학년</div><div class="opt" onclick="selG(2)">2학년</div><div class="opt" onclick="selG(3)">3학년</div>
<div class="opt" onclick="selG(4)">4학년</div><div class="opt" onclick="selG(5)">5학년</div><div class="opt" onclick="selG(6)">6학년</div></div></div>

<div id="s2" class="st"><div class="h"><div class="bdg">2 / 4</div><div class="ttl">몇 반<br>인가요?</div></div>
<div class="grid"><div class="opt" onclick="selC(1)">1반</div><div class="opt" onclick="selC(2)">2반</div><div class="opt" onclick="selC(3)">3반</div>
<div class="opt" onclick="selC(4)">4반</div><div class="opt" onclick="selC(5)">5반</div><div class="opt" onclick="selC(6)">6반</div>
<div class="opt" onclick="selC(7)">7반</div></div></div>

<div id="s3" class="st"><div class="h"><div class="bdg">3 / 4</div><div class="ttl">몇 번<br>인가요?</div>
<div class="sub">최대 2자리</div></div>
<div class="num-box"><input type="number" id="snum" class="num" min="1" max="99" placeholder="0"><span class="unit">번</span></div>
<button class="btn" onclick="goS()">다음</button><div class="err" id="numerr"></div></div>

<div id="s4" class="st"><div class="h" style="margin-bottom:16px"><div class="bdg">4 / 4</div><div class="ttl">어디가<br>아픈가요?</div></div>
<div class="sym-g" id="symg"></div><div class="wait" id="wait"></div>
<button class="btn" onclick="submitF()" id="subbtn" disabled>접수하기</button><div class="err" id="ferr"></div></div>

<div id="s5" class="st"><div class="succ"><div class="sicon">✓</div><div class="stitle">접수 완료!</div>
<div class="sdesc">보건실로 이동해주세요.<br>곧 들어갈 수 있어요.</div>
<button class="btn" onclick="goHome()">홈으로 돌아가기</button></div></div>
</div></div>
<script>
const SYM=["머리가 아파요","배가 아파요","넘어졌어요","피가 나요","감기에 걸렸어요","발목을 다쳤어요","상처 치료받고 싶어요","눈이 가려워요","열이 나요","어지러워요","이가 아파요","토할 것 같아요","기타"];
let cs=0,g=null,c=null,s=null,tok=null;
function init(){tok=localStorage.getItem('bogunsil_token');cs=tok?1:0;
document.getElementById('symg').innerHTML=SYM.map(x=>`<button class="sym" onclick="selS(this,'${x}')">${x}</button>`).join('');
updateUI();}
function updateUI(){document.querySelectorAll('.st').forEach(e=>e.classList.remove('a'));
const steps=['s0','s1','s2','s3','s4','s5'];document.getElementById(steps[cs]).classList.add('a');
const b=document.getElementById('back');if(cs===0||cs===1||cs===5)b.classList.remove('v');else b.classList.add('v');
const pf=document.getElementById('pf');if(cs===0)pf.style.width='0';else if(cs>=1&&cs<=4)pf.style.width=(cs/4*100)+'%';else pf.style.width='100%';
if(cs===4)fetchW();}
function fetchW(){fetch('/bogunsil/api/waiting-count').then(r=>r.json()).then(d=>{if(d.success)document.getElementById('wait').innerHTML=`대기 중인 친구: <strong>${d.count}명</strong>`;}).catch(()=>{});}
function goBack(){if(cs===2)cs=1;else if(cs===3)cs=2;else if(cs===4)cs=3;updateUI();}
function checkPw(){const p=document.getElementById('pw').value;const e=document.getElementById('pwerr');const b=document.getElementById('pwbtn');
if(p.length!==4){e.textContent='4자리 입력';return;}
b.disabled=true;b.textContent='확인 중...';e.textContent='';
fetch('/bogunsil/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})})
.then(r=>r.json()).then(d=>{if(d.success){tok=d.token;localStorage.setItem('bogunsil_token',tok);cs=1;updateUI();}
else{e.textContent=d.message||'비번 틀림';document.getElementById('pw').value='';}}).catch(()=>{e.textContent='서버 오류';})
.finally(()=>{b.disabled=false;b.textContent='확인';});}
function selG(v){g=v;cs=2;updateUI();}
function selC(v){c=v;cs=3;updateUI();}
function goS(){const n=document.getElementById('snum').value;const e=document.getElementById('numerr');
if(!n||n<1||n>99){e.textContent='1~99 사이';return;}e.textContent='';cs=4;updateUI();}
function selS(b,x){document.querySelectorAll('.sym').forEach(e=>e.classList.remove('sel'));b.classList.add('sel');s=x;document.getElementById('subbtn').disabled=false;}
function submitF(){if(!s)return;const e=document.getElementById('ferr');const b=document.getElementById('subbtn');
const n=document.getElementById('snum').value;b.disabled=true;b.textContent='접수 중...';e.textContent='';
fetch('/bogunsil/api/submit',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({token:tok,grade:g,class_num:c,student_num:parseInt(n),symptom:s})})
.then(r=>r.json()).then(d=>{if(d.success){cs=5;updateUI();}
else{e.textContent=d.message||'실패';if(d.expired){localStorage.removeItem('bogunsil_token');tok=null;cs=0;updateUI();}
else{b.disabled=false;b.textContent='접수하기';}}}).catch(()=>{e.textContent='서버 오류';b.disabled=false;b.textContent='접수하기';});}
function goHome(){g=null;c=null;s=null;document.getElementById('snum').value='';
document.querySelectorAll('.sym').forEach(b=>b.classList.remove('sel'));
document.getElementById('subbtn').disabled=true;cs=1;updateUI();}
document.getElementById('pw').addEventListener('keypress',e=>{if(e.key==='Enter')checkPw();});
window.onload=init;
</script></body></html>"""

BOGUNSIL_ADMIN_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>보건실 관리자</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css">
<style>
:root{--p:#0F172A;--a:#059669;--bg:#F8FAFC;--t:#1E293B;--m:#94A3B8;--b:#E2E8F0;--d:#EF4444}
*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}
body{background:var(--bg);min-height:100vh;padding:24px;color:var(--t)}
.dash{max-width:800px;margin:0 auto;background:#fff;border-radius:24px;box-shadow:0 10px 30px rgba(0,0,0,.05);overflow:hidden;min-height:80vh;display:flex;flex-direction:column}
.hd{background:var(--p);color:#fff;padding:24px 32px;display:flex;justify-content:space-between;align-items:center}
.hd h1{font-size:22px;font-weight:800}
.hd p{font-size:14px;color:var(--m);margin-top:4px}
.btl{background:rgba(255,255,255,.1);color:#fff;border:none;padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer}
.c{padding:32px;flex:1;display:flex;flex-direction:column}
.ab{max-width:320px;margin:auto;width:100%;text-align:center}
.pw{width:100%;font-size:28px;letter-spacing:10px;text-align:center;padding:16px;border:2px solid var(--b);border-radius:16px;background:var(--bg);font-weight:800;color:var(--p);outline:none;margin-bottom:16px}
.pw:focus{border-color:var(--a)}
.btn{width:100%;padding:16px;background:var(--a);color:#fff;border:none;border-radius:16px;font-size:16px;font-weight:800;cursor:pointer}
.qa{display:none;flex-direction:column;flex:1}
.qa.a{display:flex}
.qt{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}
.qtitle{font-size:20px;font-weight:800;display:flex;align-items:center;gap:12px}
.bdg{background:#ECFDF5;color:var(--a);padding:4px 12px;border-radius:20px;font-size:14px;font-weight:800}
.br{background:#FEF2F2;color:var(--d);border:none;padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer}
.list{display:flex;flex-direction:column;gap:12px}
.empty{text-align:center;padding:60px 20px;color:var(--m)}
.it{background:#fff;border:1px solid var(--b);border-radius:16px;padding:20px;display:flex;align-items:center;gap:16px}
.it:hover{border-color:var(--a)}
.ord{font-size:20px;font-weight:900;color:var(--a);width:32px;text-align:center}
.ii{flex:1}
.ititle{font-size:18px;font-weight:800;display:flex;align-items:center;gap:8px}
.stag{background:#F1F5F9;color:#475569;font-size:12px;padding:4px 8px;border-radius:6px;font-weight:700}
.itime{font-size:13px;color:var(--m);margin-top:6px}
.del{background:none;border:none;color:var(--d);font-size:24px;cursor:pointer;padding:8px}
</style></head><body>
<div class="dash">
<div class="hd"><div><h1>보건실 관리자</h1><p>청일초등학교</p></div>
<button class="btl" onclick="logout()" id="lgb" style="display:none">로그아웃</button></div>
<div class="c">
<div id="ab" class="ab"><h2>🔒 관리자 인증</h2><p style="margin:12px 0;color:var(--m);font-size:14px">비밀번호를 입력하세요</p>
<input type="password" id="apw" class="pw" maxlength="4" inputmode="numeric" placeholder="0000">
<button class="btn" onclick="adminAuth()" id="abtn">접속</button>
<div style="color:var(--d);font-size:14px;margin-top:12px;font-weight:700;min-height:20px" id="aerr"></div></div>
<div id="qa" class="qa"><div class="qt"><div class="qtitle">대기 명단 <span class="bdg" id="qc">0</span></div>
<button class="br" onclick="resetAll()">전체 삭제</button></div><div id="ql" class="list"></div></div>
</div></div>
<script>
let at=localStorage.getItem('bogunsil_admin_token');
function checkAuth(){if(at)showQ();}
function showQ(){document.getElementById('ab').style.display='none';document.getElementById('qa').classList.add('a');
document.getElementById('lgb').style.display='block';loadQ();setInterval(loadQ,3000);}
function adminAuth(){const p=document.getElementById('apw').value;const e=document.getElementById('aerr');const b=document.getElementById('abtn');
if(p.length!==4){e.textContent='4자리';return;}b.disabled=true;b.textContent='확인 중...';e.textContent='';
fetch('/bogunsil/api/admin-auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})})
.then(r=>r.json()).then(d=>{if(d.success){at=d.token;localStorage.setItem('bogunsil_admin_token',at);showQ();}
else{e.textContent=d.message||'비번 틀림';document.getElementById('apw').value='';}}).catch(()=>{e.textContent='서버 오류';})
.finally(()=>{b.disabled=false;b.textContent='접속';});}
function logout(){localStorage.removeItem('bogunsil_admin_token');at=null;
document.getElementById('qa').classList.remove('a');document.getElementById('ab').style.display='block';
document.getElementById('lgb').style.display='none';document.getElementById('apw').value='';document.getElementById('aerr').textContent='';}
function loadQ(){if(!at)return;fetch('/bogunsil/api/queue?token='+encodeURIComponent(at))
.then(r=>{if(r.status===403){logout();return null;}return r.json();}).then(d=>{if(!d||!d.success)return;
const l=document.getElementById('ql');const c=document.getElementById('qc');c.textContent=d.queue.length;
if(d.queue.length===0){l.innerHTML='<div class="empty"><div style="font-size:48px;opacity:.5;margin-bottom:16px">📋</div><p>아직 접수된 학생이 없어요</p></div>';return;}
l.innerHTML=d.queue.map((it,i)=>`<div class="it"><div class="ord">${i+1}</div><div class="ii">
<div class="ititle">${it.grade}학년 ${it.class_num}반 ${it.student_num}번 <span class="stag">${it.symptom||'증상 없음'}</span></div>
<div class="itime">${it.submitted_at}</div></div>
<button class="del" onclick="delIt(${it.id})">×</button></div>`).join('');}).catch(()=>{});}
function delIt(id){if(!at)return;fetch('/bogunsil/api/delete/'+id+'?token='+encodeURIComponent(at),{method:'DELETE'})
.then(r=>r.json()).then(d=>{if(d.success)loadQ();});}
function resetAll(){if(!at||!confirm('전체 삭제?'))return;
fetch('/bogunsil/api/reset?token='+encodeURIComponent(at),{method:'POST'}).then(r=>r.json()).then(d=>{if(d.success)loadQ();});}
document.getElementById('apw').addEventListener('keypress',e=>{if(e.key==='Enter')adminAuth();});
window.onload=checkAuth;
</script></body></html>"""

# ============================================================
# ✅ Party 채팅 페이지 (매우 예쁜 다크 UI)
# ============================================================
PARTY_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=1.0,user-scalable=no">
<title>💬 Party Chat</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css">
<style>
:root{--bg1:#0f0c29;--bg2:#302b63;--bg3:#24243e;--s:rgba(255,255,255,.08);--s2:rgba(255,255,255,.12);--a:#a78bfa;--a2:#ec4899;--t:#f1f5f9;--m:#94a3b8;--d:#ef4444}
*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}
html,body{height:100%;overflow:hidden}
body{background:linear-gradient(135deg,var(--bg1),var(--bg2) 50%,var(--bg3));color:var(--t);display:flex;align-items:center;justify-content:center;padding:16px}
.app{width:100%;max-width:480px;height:100%;max-height:820px;background:var(--s);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:28px;box-shadow:0 25px 60px rgba(0,0,0,.5),0 0 0 1px rgba(255,255,255,.1);overflow:hidden;display:flex;flex-direction:column}
#auth{padding:36px 28px;display:flex;flex-direction:column;height:100%;overflow-y:auto}
.ah{text-align:center;margin-bottom:28px}
.ah h1{font-size:34px;font-weight:900;background:linear-gradient(135deg,var(--a),var(--a2));-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text;margin-bottom:6px;letter-spacing:-1px}
.ah p{color:var(--m);font-size:14px}
.tabs{display:flex;background:rgba(0,0,0,.3);border-radius:16px;padding:6px;margin-bottom:24px}
.tabs button{flex:1;padding:12px;background:none;border:none;color:var(--m);font-size:15px;font-weight:700;cursor:pointer;border-radius:12px;transition:.25s;font-family:inherit}
.tabs button.a{background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;box-shadow:0 4px 14px rgba(167,139,250,.4)}
.fg{margin-bottom:14px}
.fg label{display:block;font-size:12px;color:var(--m);margin-bottom:6px;font-weight:700;letter-spacing:.3px;text-transform:uppercase}
.fi{width:100%;padding:15px 18px;background:var(--s);border:2px solid transparent;border-radius:14px;color:var(--t);font-size:15px;font-weight:600;outline:none;transition:.2s;font-family:inherit}
.fi:focus{border-color:var(--a);background:var(--s2);box-shadow:0 0 0 4px rgba(167,139,250,.15)}
.fi::placeholder{color:var(--m);font-weight:500}
.wb{background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.35);border-radius:14px;padding:14px 16px;margin-bottom:18px;font-size:13px;color:#fca5a5;line-height:1.6;font-weight:600}
.wb b{color:#fecaca}
.btn{width:100%;padding:17px;background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border:none;border-radius:16px;font-size:16px;font-weight:800;cursor:pointer;box-shadow:0 8px 24px rgba(167,139,250,.35);transition:.2s;margin-top:8px;font-family:inherit}
.btn:active{transform:scale(.97)}
.btn:disabled{opacity:.6;cursor:not-allowed}
.err{color:var(--d);font-size:13px;text-align:center;margin-top:12px;min-height:20px;font-weight:700}
#chat{display:flex;flex-direction:column;height:100%}
.ch{display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}
.ui{display:flex;align-items:center;gap:12px;min-width:0}
.av{width:42px;height:42px;border-radius:50%;background:linear-gradient(135deg,var(--a),var(--a2));display:flex;align-items:center;justify-content:center;font-weight:900;font-size:17px;color:#fff;flex-shrink:0;box-shadow:0 4px 14px rgba(167,139,250,.4)}
.nm{font-size:16px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st{font-size:12px;color:#4ade80;font-weight:700;display:flex;align-items:center;gap:4px}
.st::before{content:'';width:6px;height:6px;background:#4ade80;border-radius:50%;box-shadow:0 0 8px #4ade80}
.lo{padding:8px 14px;background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.35);border-radius:10px;font-size:13px;font-weight:800;cursor:pointer;font-family:inherit;flex-shrink:0}
.to-banner{background:rgba(239,68,68,.15);color:#fca5a5;padding:10px 16px;text-align:center;font-size:13px;font-weight:700;border-bottom:1px solid rgba(239,68,68,.3)}
#msgs{flex:1;overflow-y:auto;padding:20px;display:flex;flex-direction:column;gap:10px;scroll-behavior:smooth}
.msg{display:flex;flex-direction:column;max-width:80%}
.msg.own{align-self:flex-end;align-items:flex-end}
.msg.other{align-self:flex-start;align-items:flex-start}
.mau{font-size:12px;color:var(--m);font-weight:800;margin-bottom:4px;padding:0 8px}
.mbu{padding:12px 16px;border-radius:18px;font-size:15px;line-height:1.45;word-break:break-word;font-weight:500}
.msg.own .mbu{background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border-bottom-right-radius:6px;box-shadow:0 4px 14px rgba(167,139,250,.3)}
.msg.other .mbu{background:var(--s2);color:var(--t);border-bottom-left-radius:6px;border:1px solid rgba(255,255,255,.06)}
.mti{font-size:10px;color:var(--m);margin-top:4px;padding:0 8px;font-weight:600}
.ci{display:flex;gap:10px;padding:16px 20px;border-top:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}
.ci input{flex:1;padding:14px 20px;background:var(--s);border:2px solid transparent;border-radius:24px;color:var(--t);font-size:15px;outline:none;transition:.2s;font-family:inherit;font-weight:600;min-width:0}
.ci input:focus{border-color:var(--a);background:var(--s2)}
.ci button{width:52px;height:52px;background:linear-gradient(135deg,var(--a),var(--a2));border:none;border-radius:50%;color:#fff;font-size:20px;cursor:pointer;box-shadow:0 4px 16px rgba(167,139,250,.4);flex-shrink:0;display:flex;align-items:center;justify-content:center;font-family:inherit}
.ci button:active{transform:scale(.9)}
.empty{text-align:center;color:var(--m);padding:50px 20px;font-size:14px;font-weight:600;line-height:1.6}
.toast{position:fixed;top:20px;left:50%;transform:translateX(-50%) translateY(-120px);padding:13px 26px;background:rgba(239,68,68,.95);color:#fff;border-radius:14px;font-size:14px;font-weight:800;transition:transform .3s cubic-bezier(.175,.885,.32,1.275);z-index:999;box-shadow:0 8px 24px rgba(239,68,68,.4)}
.toast.show{transform:translateX(-50%) translateY(0)}
.toast.ok{background:rgba(34,197,94,.95);box-shadow:0 8px 24px rgba(34,197,94,.4)}
::-webkit-scrollbar{width:6px}
::-webkit-scrollbar-thumb{background:rgba(255,255,255,.15);border-radius:3px}
</style></head><body>
<div class="app">
<div id="auth">
<div class="ah"><h1>💬 Party Chat</h1><p>아이디 하나로 즐기는 실시간 채팅</p></div>
<div class="tabs"><button id="tlogin" class="a" onclick="switchTab('login')">로그인</button>
<button id="treg" onclick="switchTab('register')">회원가입</button></div>
<div id="login-sec">
<div class="fg"><label>아이디</label><input id="li" class="fi" placeholder="아이디" autocomplete="username"></div>
<div class="fg"><label>비밀번호</label><input id="lp" type="password" class="fi" placeholder="비밀번호" autocomplete="current-password"></div>
<button class="btn" id="lbtn" onclick="doLogin()">로그인</button>
<div class="err" id="lerr"></div></div>
<div id="reg-sec" style="display:none">
<div class="wb">⚠️ <b>진짜 이름을 쓰지 마세요!</b> 반드시 <b>닉네임</b>을 사용해주세요. 개인정보 보호를 위해 실명 사용은 금지됩니다.</div>
<div class="fg"><label>아이디 (닉네임)</label><input id="ri" class="fi" placeholder="2~20자" autocomplete="username"></div>
<div class="fg"><label>비밀번호</label><input id="rp" type="password" class="fi" placeholder="4자 이상" autocomplete="new-password"></div>
<div class="fg"><label>비밀번호 확인</label><input id="rp2" type="password" class="fi" placeholder="비밀번호 재입력" autocomplete="new-password"></div>
<button class="btn" id="rbtn" onclick="doRegister()">회원가입</button>
<div class="err" id="rerr"></div></div>
</div>

<div id="chat" style="display:none">
<div class="ch"><div class="ui"><div class="av" id="cav">?</div>
<div><div class="nm" id="cnm">...</div><div class="st">온라인</div></div></div>
<button class="lo" onclick="doLogout()">로그아웃</button></div>
<div id="to-banner" style="display:none" class="to-banner">⏸️ 관리자에 의해 타임아웃 중입니다</div>
<div id="msgs"></div>
<div class="ci"><input id="mi" placeholder="메시지를 입력하세요..." maxlength="500" autocomplete="off">
<button onclick="sendMessage()" id="sbtn">➤</button></div>
</div>
</div>
<div class="toast" id="toast"></div>
<script>
let tok=localStorage.getItem('party_token');
let cuser=localStorage.getItem('party_user');
let pollId=null;
let lastCount=0;
let lastTimeoutUntil=0;

function showToast(msg,ok=false){const t=document.getElementById('toast');t.textContent=msg;
t.className='toast show'+(ok?' ok':'');setTimeout(()=>t.classList.remove('show'),2500);}
function switchTab(t){
document.getElementById('tlogin').classList.toggle('a',t==='login');
document.getElementById('treg').classList.toggle('a',t==='register');
document.getElementById('login-sec').style.display=t==='login'?'block':'none';
document.getElementById('reg-sec').style.display=t==='register'?'block':'none';}

async function doLogin(){
const id=document.getElementById('li').value.trim();
const pw=document.getElementById('lp').value;
const e=document.getElementById('lerr');const b=document.getElementById('lbtn');
if(!id||!pw){e.textContent='아이디와 비번 입력';return;}
b.disabled=true;b.textContent='로그인 중...';e.textContent='';
try{
const r=await fetch('/party/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({user_id:id,password:pw})});
const d=await r.json();
if(d.success){tok=d.token;cuser=d.user_id;
localStorage.setItem('party_token',tok);localStorage.setItem('party_user',cuser);
showChat();}
else{e.textContent=d.message||'로그인 실패';}
}catch(ex){e.textContent='서버 오류';}
finally{b.disabled=false;b.textContent='로그인';}}

async function doRegister(){
const id=document.getElementById('ri').value.trim();
const pw=document.getElementById('rp').value;
const pw2=document.getElementById('rp2').value;
const e=document.getElementById('rerr');const b=document.getElementById('rbtn');
if(!id||id.length<2||id.length>20){e.textContent='아이디는 2~20자';return;}
if(!pw||pw.length<4){e.textContent='비밀번호는 4자 이상';return;}
if(pw!==pw2){e.textContent='비밀번호가 일치하지 않습니다';return;}
b.disabled=true;b.textContent='가입 중...';e.textContent='';
try{
const r=await fetch('/party/api/register',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({user_id:id,password:pw})});
const d=await r.json();
if(d.success){e.style.color='#4ade80';e.textContent='✅ 가입 완료! 로그인해주세요';
setTimeout(()=>{switchTab('login');document.getElementById('li').value=id;e.textContent='';e.style.color='';},800);}
else{e.textContent=d.message||'가입 실패';}
}catch(ex){e.textContent='서버 오류';}
finally{b.disabled=false;b.textContent='회원가입';}}

function showChat(){
document.getElementById('auth').style.display='none';
document.getElementById('chat').style.display='flex';
document.getElementById('cnm').textContent=cuser;
document.getElementById('cav').textContent=cuser.charAt(0).toUpperCase();
lastCount=0;
loadMe();
loadMessages();
if(pollId)clearInterval(pollId);
pollId=setInterval(loadMessages,2000);}

function showLogin(){
document.getElementById('chat').style.display='none';
document.getElementById('auth').style.display='flex';
if(pollId){clearInterval(pollId);pollId=null;}
document.getElementById('msgs').innerHTML='';
document.getElementById('to-banner').style.display='none';
lastCount=0;lastTimeoutUntil=0;}

async function loadMe(){
if(!tok)return;
try{
const r=await fetch('/party/api/me?token='+encodeURIComponent(tok));
if(r.status===401){handleKick('세션이 만료되었습니다');return;}
const d=await r.json();
if(d.success&&d.timeout_until>Date.now()/1000){
lastTimeoutUntil=d.timeout_until;
const mins=Math.ceil((d.timeout_until-Date.now()/1000)/60);
document.getElementById('to-banner').style.display='block';
document.getElementById('to-banner').textContent=`⏸️ 타임아웃 중 (약 ${mins}분 남음)`;
document.getElementById('sbtn').disabled=true;}
else{
document.getElementById('to-banner').style.display='none';
document.getElementById('sbtn').disabled=false;}
}catch(e){}}

function handleKick(msg){
localStorage.removeItem('party_token');localStorage.removeItem('party_user');
tok=null;cuser=null;showToast(msg||'강제 로그아웃됨');showLogin();}

async function loadMessages(){
if(!tok)return;
try{
const r=await fetch('/party/api/messages?token='+encodeURIComponent(tok));
if(r.status===401){handleKick('세션이 만료되었습니다');return;}
if(r.status===403){handleKick('접근이 차단되었습니다');return;}
const d=await r.json();
if(!d.success)return;
if(d.messages.length!==lastCount){
renderMessages(d.messages);
lastCount=d.messages.length;}
if(d.timeout_until&&d.timeout_until>Date.now()/1000){
lastTimeoutUntil=d.timeout_until;
const mins=Math.ceil((d.timeout_until-Date.now()/1000)/60);
document.getElementById('to-banner').style.display='block';
document.getElementById('to-banner').textContent=`⏸️ 타임아웃 중 (약 ${mins}분 남음)`;
document.getElementById('sbtn').disabled=true;}
else if(lastTimeoutUntil){
lastTimeoutUntil=0;
document.getElementById('to-banner').style.display='none';
document.getElementById('sbtn').disabled=false;}
}catch(e){}}

function renderMessages(msgs){
const el=document.getElementById('msgs');
const wasAtBottom=el.scrollTop+el.clientHeight>=el.scrollHeight-60;
if(msgs.length===0){el.innerHTML='<div class="empty">아직 메시지가 없어요<br>첫 메시지를 보내보세요! 🎉</div>';return;}
el.innerHTML=msgs.map(m=>{
const own=m.user_id===cuser;
const dt=new Date(m.created_at);
const hh=String(dt.getHours()).padStart(2,'0');
const mm=String(dt.getMinutes()).padStart(2,'0');
return `<div class="msg ${own?'own':'other'}">
<div class="mau">${escapeHtml(m.user_id)}</div>
<div class="mbu">${escapeHtml(m.message)}</div>
<div class="mti">${hh}:${mm}</div></div>`;}).join('');
if(wasAtBottom)el.scrollTop=el.scrollHeight;}

function escapeHtml(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

async function sendMessage(){
const inp=document.getElementById('mi');
const txt=inp.value.trim();
if(!txt||!tok)return;
inp.value='';
try{
const r=await fetch('/party/api/send',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({token:tok,message:txt})});
if(r.status===401){handleKick('세션이 만료되었습니다');return;}
const d=await r.json();
if(!d.success){
if(d.timeout){showToast(d.message||'타임아웃 중입니다');}
else if(d.banned){handleKick('이용이 제한되었습니다');}
else{showToast(d.message||'전송 실패');}
}else{loadMessages();}
}catch(e){showToast('서버 오류');}}

async function doLogout(){
if(tok){
try{await fetch('/party/api/logout',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({token:tok})});}catch(e){}}
localStorage.removeItem('party_token');localStorage.removeItem('party_user');
tok=null;cuser=null;showLogin();}

document.getElementById('mi').addEventListener('keypress',e=>{if(e.key==='Enter')sendMessage();});

async function init(){
if(tok&&cuser){
try{
const r=await fetch('/party/api/me?token='+encodeURIComponent(tok));
if(r.ok){const d=await r.json();
if(d.success){showChat();return;}}
}catch(e){}
localStorage.removeItem('party_token');localStorage.removeItem('party_user');
tok=null;cuser=null;}
}
init();
</script></body></html>"""

# ============================================================
# ✅ Party 관리자 페이지
# ============================================================
PARTY_ADMIN_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>🛡️ Party 관리자</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css">
<style>
:root{--bg1:#0f0c29;--bg2:#302b63;--bg3:#24243e;--s:rgba(255,255,255,.06);--s2:rgba(255,255,255,.1);--a:#a78bfa;--a2:#ec4899;--t:#f1f5f9;--m:#94a3b8;--d:#ef4444;--ok:#22c55e;--w:#f59e0b}
*{margin:0;padding:0;box-sizing:border-box;font-family:'Pretendard',sans-serif}
body{background:linear-gradient(135deg,var(--bg1),var(--bg2) 50%,var(--bg3));min-height:100vh;padding:24px;color:var(--t)}
.dash{max-width:900px;margin:0 auto;background:var(--s);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:28px;box-shadow:0 25px 60px rgba(0,0,0,.5),0 0 0 1px rgba(255,255,255,.1);overflow:hidden;min-height:80vh;display:flex;flex-direction:column}
.hd{padding:24px 32px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid rgba(255,255,255,.08);background:rgba(0,0,0,.25)}
.hd h1{font-size:22px;font-weight:900;background:linear-gradient(135deg,var(--a),var(--a2));-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}
.hd p{font-size:13px;color:var(--m);margin-top:4px}
.btl{background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.35);padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer;font-family:inherit}
.c{padding:32px;flex:1;display:flex;flex-direction:column}
.ab{max-width:320px;margin:auto;width:100%;text-align:center}
.ab h2{font-size:20px;font-weight:800;margin-bottom:8px}
.ab p{font-size:14px;color:var(--m);margin-bottom:24px}
.fi{width:100%;padding:16px;border:2px solid transparent;border-radius:14px;background:var(--s2);color:var(--t);font-size:16px;font-weight:600;outline:none;margin-bottom:16px;font-family:inherit;text-align:center}
.fi:focus{border-color:var(--a)}
.btn{width:100%;padding:16px;background:linear-gradient(135deg,var(--a),var(--a2));color:#fff;border:none;border-radius:14px;font-size:16px;font-weight:800;cursor:pointer;font-family:inherit;box-shadow:0 8px 24px rgba(167,139,250,.35)}
.btn:active{transform:scale(.98)}
.err{color:var(--d);font-size:13px;margin-top:12px;font-weight:700;min-height:20px}
.qa{display:none;flex-direction:column;flex:1}
.qa.a{display:flex}
.qt{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px;flex-wrap:wrap;gap:12px}
.qt h2{font-size:18px;font-weight:800;display:flex;align-items:center;gap:12px}
.bdg{background:rgba(167,139,250,.2);color:var(--a);padding:6px 14px;border-radius:20px;font-size:13px;font-weight:800}
.ref{background:var(--s2);color:var(--t);border:1px solid rgba(255,255,255,.15);padding:10px 16px;border-radius:12px;font-weight:700;cursor:pointer;font-family:inherit;font-size:13px}
.list{display:flex;flex-direction:column;gap:12px}
.empty{text-align:center;padding:60px 20px;color:var(--m);font-weight:600}
.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);border-radius:16px;padding:20px;transition:.2s}
.card:hover{border-color:rgba(167,139,250,.4);background:rgba(255,255,255,.08)}
.card-hd{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px;flex-wrap:wrap;gap:8px}
.uname{font-size:18px;font-weight:800;color:var(--t);display:flex;align-items:center;gap:8px}
.tag{font-size:11px;padding:3px 9px;border-radius:20px;font-weight:800}
.tag.on{background:rgba(34,197,94,.2);color:#4ade80}
.tag.off{background:rgba(148,163,184,.2);color:var(--m)}
.tag.bn{background:rgba(239,68,68,.2);color:#fca5a5}
.tag.to{background:rgba(245,158,11,.2);color:#fbbf24}
.umeta{font-size:12px;color:var(--m);margin-top:6px;font-weight:600}
.acts{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.abtn{padding:9px 14px;border:none;border-radius:10px;font-weight:700;cursor:pointer;font-size:12px;font-family:inherit;transition:.2s}
.abtn:active{transform:scale(.96)}
.abtn.to{background:rgba(245,158,11,.2);color:#fbbf24;border:1px solid rgba(245,158,11,.4)}
.abtn.to:hover{background:rgba(245,158,11,.35)}
.abtn.lo{background:rgba(59,130,246,.2);color:#93c5fd;border:1px solid rgba(59,130,246,.4)}
.abtn.lo:hover{background:rgba(59,130,246,.35)}
.abtn.bn{background:rgba(239,68,68,.2);color:#fca5a5;border:1px solid rgba(239,68,68,.4)}
.abtn.bn:hover{background:rgba(239,68,68,.35)}
.abtn.un{background:rgba(34,197,94,.2);color:#4ade80;border:1px solid rgba(34,197,94,.4)}
.abtn.un:hover{background:rgba(34,197,94,.35)}
.toast{position:fixed;top:20px;left:50%;transform:translateX(-50%) translateY(-120px);padding:13px 26px;background:rgba(34,197,94,.95);color:#fff;border-radius:14px;font-size:14px;font-weight:800;transition:transform .3s;z-index:999}
.toast.show{transform:translateX(-50%) translateY(0)}
.toast.err{background:rgba(239,68,68,.95)}
.tmodal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:1000;padding:20px}
.tmodal.show{display:flex}
.tmd{background:linear-gradient(135deg,var(--bg2),var(--bg3));padding:32px;border-radius:24px;max-width:360px;width:100%;box-shadow:0 25px 60px rgba(0,0,0,.6);border:1px solid rgba(255,255,255,.1)}
.tmd h3{font-size:20px;margin-bottom:8px;font-weight:800}
.tmd p{color:var(--m);font-size:14px;margin-bottom:20px}
.tmd .opts{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-bottom:16px}
.tmd .opt{padding:14px;background:rgba(255,255,255,.08);border:2px solid transparent;border-radius:12px;text-align:center;font-weight:800;cursor:pointer;color:var(--t);font-family:inherit}
.tmd .opt:hover,.tmd .opt.sel{border-color:var(--w);background:rgba(245,158,11,.2);color:#fbbf24}
.tmd .btns{display:flex;gap:10px}
.tmd .btns button{flex:1;padding:13px;border:none;border-radius:12px;font-weight:800;cursor:pointer;font-family:inherit}
.tmd .cn{background:var(--s2);color:var(--t)}
.tmd .cf{background:linear-gradient(135deg,var(--w),#d97706);color:#fff}
</style></head><body>
<div class="dash">
<div class="hd"><div><h1>🛡️ Party 관리자</h1><p>파티 채팅 사용자 관리</p></div>
<button class="btl" onclick="logout()" id="lgb" style="display:none">로그아웃</button></div>
<div class="c">
<div id="ab" class="ab"><h2>🔒 관리자 인증</h2><p>관리자 비밀번호를 입력하세요</p>
<input type="password" id="apw" class="fi" placeholder="비밀번호">
<button class="btn" onclick="adminAuth()" id="abtn">접속</button>
<div class="err" id="aerr"></div></div>
<div id="qa" class="qa">
<div class="qt"><h2>사용자 목록 <span class="bdg" id="uc">0</span></h2>
<button class="ref" onclick="loadUsers()">🔄 새로고침</button></div>
<div id="ul" class="list"></div></div>
</div></div>

<div class="tmodal" id="tmodal">
<div class="tmd"><h3>⏸️ 타임아웃 설정</h3>
<p id="tmduser"></p>
<div class="opts" id="tops">
<div class="opt" data-min="1">1분</div><div class="opt" data-min="5">5분</div>
<div class="opt" data-min="10">10분</div><div class="opt" data-min="30">30분</div>
<div class="opt" data-min="60">1시간</div><div class="opt" data-min="1440">24시간</div></div>
<div class="btns"><button class="cn" onclick="closeTimeout()">취소</button>
<button class="cf" onclick="confirmTimeout()">적용</button></div></div></div>

<div class="toast" id="toast"></div>
<script>
let at=localStorage.getItem('party_admin_token');
let selTimeoutUser=null;
let selTimeoutMin=10;

function toast(msg,err=false){const t=document.getElementById('toast');t.textContent=msg;
t.className='toast show'+(err?' err':'');setTimeout(()=>t.classList.remove('show'),2500);}

function checkAuth(){if(at)showQ();}
function showQ(){document.getElementById('ab').style.display='none';
document.getElementById('qa').classList.add('a');
document.getElementById('lgb').style.display='block';
loadUsers();setInterval(loadUsers,3000);}

function adminAuth(){const p=document.getElementById('apw').value;const e=document.getElementById('aerr');const b=document.getElementById('abtn');
if(!p){e.textContent='비번 입력';return;}
b.disabled=true;b.textContent='확인 중...';e.textContent='';
fetch('/party/admin/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})})
.then(r=>r.json()).then(d=>{if(d.success){at=d.token;localStorage.setItem('party_admin_token',at);showQ();}
else{e.textContent=d.message||'비번 틀림';document.getElementById('apw').value='';}}).catch(()=>{e.textContent='서버 오류';})
.finally(()=>{b.disabled=false;b.textContent='접속';});}

function logout(){localStorage.removeItem('party_admin_token');at=null;
document.getElementById('qa').classList.remove('a');
document.getElementById('ab').style.display='block';
document.getElementById('lgb').style.display='none';
document.getElementById('apw').value='';}

async function loadUsers(){
if(!at)return;
try{
const r=await fetch('/party/admin/api/users?token='+encodeURIComponent(at));
if(r.status===403){logout();return;}
const d=await r.json();
if(!d.success)return;
renderUsers(d.users);
}catch(e){}}

function renderUsers(users){
const el=document.getElementById('ul');
document.getElementById('uc').textContent=users.length;
if(users.length===0){el.innerHTML='<div class="empty"><div style="font-size:48px;opacity:.5;margin-bottom:16px">👥</div><p>아직 가입한 유저가 없어요</p></div>';return;}
const now=Date.now()/1000;
el.innerHTML=users.map(u=>{
const online=u.session?true:false;
const banned=u.banned;
const tleft=u.timeout_until&&u.timeout_until>now?Math.ceil((u.timeout_until-now)/60):0;
const created=new Date(u.created_at).toLocaleString('ko-KR');
let tags='';
tags+='<span class="tag '+(banned?'bn':(online?'on':'off'))+'">'+(banned?'🚫 차단됨':(online?'🟢 온라인':'⚫ 오프라인'))+'</span>';
if(tleft>0)tags+='<span class="tag to">⏸️ '+tleft+'분 남음</span>';
let acts='';
if(banned){acts='<button class="abtn un" onclick="doUnban(\\''+u.user_id+'\\')">✅ 차단 해제</button>';}
else{
if(tleft>0)acts+='<button class="abtn un" onclick="doUntimeout(\\''+u.user_id+'\\')">⏹️ 타임아웃 해제</button>';
else acts+='<button class="abtn to" onclick="openTimeout(\\''+u.user_id+'\\')">⏸️ 타임아웃</button>';
acts+='<button class="abtn lo" onclick="doForceLogout(\\''+u.user_id+'\\')">🚪 강제 로그아웃</button>';
acts+='<button class="abtn bn" onclick="doBan(\\''+u.user_id+'\\')">🚫 강제 추방</button>';
}
return `<div class="card"><div class="card-hd"><div><div class="uname">${escapeHtml(u.user_id)}</div>
<div class="umeta">가입: ${created}</div></div><div style="display:flex;gap:6px;flex-wrap:wrap">${tags}</div></div>
<div class="acts">${acts}</div></div>`;}).join('');}

function escapeHtml(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

function openTimeout(uid){selTimeoutUser=uid;selTimeoutMin=10;
document.getElementById('tmduser').textContent=uid+' 님을 얼마나 타임아웃할까요?';
document.querySelectorAll('#tops .opt').forEach(o=>{o.classList.toggle('sel',parseInt(o.dataset.min)===10);});
document.getElementById('tmodal').classList.add('show');}
function closeTimeout(){document.getElementById('tmodal').classList.remove('show');selTimeoutUser=null;}

document.querySelectorAll('#tops .opt').forEach(o=>{
o.addEventListener('click',()=>{
document.querySelectorAll('#tops .opt').forEach(x=>x.classList.remove('sel'));
o.classList.add('sel');selTimeoutMin=parseInt(o.dataset.min);});});

async function confirmTimeout(){
if(!selTimeoutUser||!at)return;
const uid=selTimeoutUser;const min=selTimeoutMin;closeTimeout();
try{
const r=await fetch('/party/admin/api/timeout?token='+encodeURIComponent(at),{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,minutes:min})});
const d=await r.json();
if(d.success){toast(`✅ ${uid} → ${min}분 타임아웃`);loadUsers();}
else toast(d.message||'실패',true);
}catch(e){toast('서버 오류',true);}}

async function doUntimeout(uid){
if(!at||!confirm(uid+' 님의 타임아웃을 해제할까요?'))return;
try{
const r=await fetch('/party/admin/api/untimeout?token='+encodeURIComponent(at),{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});
const d=await r.json();
if(d.success){toast('✅ 해제 완료');loadUsers();}
else toast(d.message||'실패',true);
}catch(e){toast('서버 오류',true);}}

async function doForceLogout(uid){
if(!at||!confirm(uid+' 님을 강제 로그아웃할까요?'))return;
try{
const r=await fetch('/party/admin/api/force-logout?token='+encodeURIComponent(at),{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});
const d=await r.json();
if(d.success){toast('🚪 강제 로그아웃 완료');loadUsers();}
else toast(d.message||'실패',true);
}catch(e){toast('서버 오류',true);}}

async function doBan(uid){
if(!at||!confirm(uid+' 님을 강제 추방할까요?\\n(계정 삭제 + 재가입 차단)'))return;
try{
const r=await fetch('/party/admin/api/ban?token='+encodeURIComponent(at),{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});
const d=await r.json();
if(d.success){toast('🚫 추방 완료');loadUsers();}
else toast(d.message||'실패',true);
}catch(e){toast('서버 오류',true);}}

async function doUnban(uid){
if(!at||!confirm(uid+' 님의 차단을 해제할까요?'))return;
try{
const r=await fetch('/party/admin/api/unban?token='+encodeURIComponent(at),{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})});
const d=await r.json();
if(d.success){toast('✅ 차단 해제');loadUsers();}
else toast(d.message||'실패',true);
}catch(e){toast('서버 오류',true);}}

document.getElementById('apw').addEventListener('keypress',e=>{if(e.key==='Enter')adminAuth();});
window.onload=checkAuth;
</script></body></html>"""

# ============================================================
# Flask 라우트
# ============================================================
@app.route('/')
def home():
    return "✅ Bot is alive and running!", 200

# ---------- 보건실 ----------
@app.route('/bogunsil')
def bogunsil_page(): return render_template_string(BOGUNSIL_PAGE)

@app.route('/bogunsil/admin')
def bogunsil_admin_page(): return render_template_string(BOGUNSIL_ADMIN_PAGE)

@app.route('/bogunsil/api/waiting-count')
def bogunsil_api_waiting_count():
    try: return jsonify({'success': True, 'count': len(bogunsil_get_all())})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

@app.route('/bogunsil/api/auth', methods=['POST'])
def bogunsil_api_auth():
    try:
        cleanup_bogunsil_tokens()
        pw = str((request.json or {}).get('password', '')).strip()
        if pw == BOGUNSIL_PASSWORD:
            token = secrets.token_urlsafe(32)
            BOGUNSIL_STUDENT_TOKENS[token] = time.time() + 86400
            return jsonify({'success': True, 'token': token})
        return jsonify({'success': False, 'message': '비밀번호가 틀렸어요'})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

@app.route('/bogunsil/api/submit', methods=['POST'])
def bogunsil_api_submit():
    try:
        data = request.json or {}
        token = data.get('token')
        expiry = BOGUNSIL_STUDENT_TOKENS.get(token)
        if not expiry or expiry < time.time():
            return jsonify({'success': False, 'message': '인증 만료', 'expired': True})
        g = data.get('grade'); c = data.get('class_num'); s = data.get('student_num')
        sy = data.get('symptom', '알 수 없음')
        if not isinstance(g, int) or g < 1 or g > 6: return jsonify({'success': False, 'message': '학년 오류'})
        if not isinstance(c, int) or c < 1 or c > 7: return jsonify({'success': False, 'message': '반 오류'})
        if not isinstance(s, int) or s < 1 or s > 99: return jsonify({'success': False, 'message': '번호 오류'})
        bogunsil_add(g, c, s, sy)
        return jsonify({'success': True})
    except Exception as e:
        traceback.print_exc(); return jsonify({'success': False, 'message': str(e)})

@app.route('/bogunsil/api/admin-auth', methods=['POST'])
def bogunsil_api_admin_auth():
    try:
        pw = str((request.json or {}).get('password', '')).strip()
        if pw == BOGUNSIL_ADMIN_PASSWORD:
            token = secrets.token_urlsafe(32)
            session['bogunsil_admin_token'] = token
            return jsonify({'success': True, 'token': token})
        return jsonify({'success': False, 'message': '비번 틀림'})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

def _verify_bogunsil_admin(t):
    return t and session.get('bogunsil_admin_token') == t

@app.route('/bogunsil/api/queue')
def bogunsil_api_queue():
    if not _verify_bogunsil_admin(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        rows = bogunsil_get_all()
        return jsonify({'success': True, 'queue': [
            {'id': r[0], 'grade': r[1], 'class_num': r[2], 'student_num': r[3], 'symptom': r[4], 'submitted_at': r[5]}
            for r in rows]})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

@app.route('/bogunsil/api/delete/<int:item_id>', methods=['DELETE'])
def bogunsil_api_delete(item_id):
    if not _verify_bogunsil_admin(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    bogunsil_delete(item_id); return jsonify({'success': True})

@app.route('/bogunsil/api/reset', methods=['POST'])
def bogunsil_api_reset():
    if not _verify_bogunsil_admin(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    bogunsil_reset(); return jsonify({'success': True})

# ---------- Party ----------
@app.route('/party')
def party_page(): return render_template_string(PARTY_PAGE)

@app.route('/party/admin')
def party_admin_page(): return render_template_string(PARTY_ADMIN_PAGE)

@app.route('/party/api/register', methods=['POST'])
def party_api_register():
    try:
        data = request.json or {}
        uid = str(data.get('user_id', '')).strip()
        pw = str(data.get('password', ''))
        if not uid or len(uid) < 2 or len(uid) > 20:
            return jsonify({'success': False, 'message': '아이디는 2~20자'})
        if not re.match(r'^[a-zA-Z0-9가-힣_]+$', uid):
            return jsonify({'success': False, 'message': '아이디는 한글/영문/숫자/_만 허용'})
        if len(pw) < 4:
            return jsonify({'success': False, 'message': '비밀번호는 4자 이상'})
        if uid.lower() in ['admin', 'system', '관리자']:
            return jsonify({'success': False, 'message': '사용할 수 없는 아이디입니다'})
        if party_is_banned(uid):
            return jsonify({'success': False, 'message': '차단된 사용자입니다'})
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("SELECT 1 FROM party_users WHERE user_id = ?", (uid,))
        if c.fetchone():
            conn.close(); return jsonify({'success': False, 'message': '이미 존재하는 아이디입니다'})
        c.execute("INSERT INTO party_users (user_id, password_hash, created_at) VALUES (?, ?, ?)",
                  (uid, party_hash_password(pw), datetime.now(timezone.utc).isoformat()))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        traceback.print_exc(); return jsonify({'success': False, 'message': str(e)})

@app.route('/party/api/login', methods=['POST'])
def party_api_login():
    try:
        data = request.json or {}
        uid = str(data.get('user_id', '')).strip()
        pw = str(data.get('password', ''))
        if party_is_banned(uid):
            return jsonify({'success': False, 'message': '차단된 사용자입니다'})
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("SELECT password_hash FROM party_users WHERE user_id = ?", (uid,))
        row = c.fetchone()
        if not row:
            conn.close(); return jsonify({'success': False, 'message': '아이디 또는 비번이 틀렸습니다'})
        if not party_verify_password(pw, row[0]):
            conn.close(); return jsonify({'success': False, 'message': '아이디 또는 비번이 틀렸습니다'})
        token = secrets.token_urlsafe(32)
        # 세션 교체 (단일 세션)
        c.execute("INSERT OR REPLACE INTO party_sessions (user_id, session_token, created_at) VALUES (?, ?, ?)",
                  (uid, token, datetime.now(timezone.utc).isoformat()))
        conn.commit(); conn.close()
        return jsonify({'success': True, 'token': token, 'user_id': uid})
    except Exception as e:
        traceback.print_exc(); return jsonify({'success': False, 'message': str(e)})

@app.route('/party/api/logout', methods=['POST'])
def party_api_logout():
    try:
        data = request.json or {}
        token = data.get('token', '')
        if token:
            conn = sqlite3.connect(DB_PATH); c = conn.cursor()
            c.execute("DELETE FROM party_sessions WHERE session_token = ?", (token,))
            conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

def _party_auth(request_token):
    if not request_token: return None
    conn = sqlite3.connect(DB_PATH); c = conn.cursor()
    c.execute("SELECT user_id FROM party_sessions WHERE session_token = ?", (request_token,))
    row = c.fetchone(); conn.close()
    return row[0] if row else None

@app.route('/party/api/me')
def party_api_me():
    uid = _party_auth(request.args.get('token', ''))
    if not uid: return jsonify({'success': False}), 401
    if party_is_banned(uid): return jsonify({'success': False}), 401
    return jsonify({'success': True, 'user_id': uid, 'timeout_until': party_get_timeout(uid)})

@app.route('/party/api/messages')
def party_api_messages():
    uid = _party_auth(request.args.get('token', ''))
    if not uid: return jsonify({'success': False}), 401
    if party_is_banned(uid): return jsonify({'success': False}), 401
    try:
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("SELECT user_id, message, created_at FROM party_messages ORDER BY id DESC LIMIT 80")
        rows = c.fetchall(); conn.close()
        rows.reverse()
        return jsonify({'success': True, 'messages': [
            {'user_id': r[0], 'message': r[1], 'created_at': r[2]} for r in rows],
            'timeout_until': party_get_timeout(uid)})
    except Exception as e: return jsonify({'success': False, 'message': str(e)})

@app.route('/party/api/send', methods=['POST'])
def party_api_send():
    try:
        data = request.json or {}
        token = data.get('token', '')
        uid = _party_auth(token)
        if not uid: return jsonify({'success': False, 'message': '세션 만료'}), 401
        if party_is_banned(uid): return jsonify({'success': False, 'banned': True}), 401
        t = party_get_timeout(uid)
        if t > time.time():
            mins = int((t - time.time()) / 60) + 1
            return jsonify({'success': False, 'timeout': True, 'message': f'타임아웃 중 (약 {mins}분 남음)'})
        msg = str(data.get('message', '')).strip()
        if not msg: return jsonify({'success': False, 'message': '빈 메시지'})
        if len(msg) > 500: msg = msg[:500]
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT INTO party_messages (user_id, message, created_at) VALUES (?, ?, ?)",
                  (uid, msg, datetime.now(timezone.utc).isoformat()))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        traceback.print_exc(); return jsonify({'success': False, 'message': str(e)})

# ---------- Party 관리자 ----------
@app.route('/party/admin/api/auth', methods=['POST'])
def party_admin_api_auth():
    try:
        pw = str((request.json or {}).get('password', ''))
        if pw == PARTY_ADMIN_PASSWORD:
            token = secrets.token_urlsafe(32)
            session['party_admin_token'] = token
            return jsonify({'success': True, 'token': token})
        return jsonify({'success': False, 'message': '비밀번호가 틀렸습니다'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

def _party_admin_ok(t):
    return t and session.get('party_admin_token') == t

@app.route('/party/admin/api/users')
def party_admin_api_users():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        rows = party_get_all_users()
        users = [{'user_id': r[0], 'created_at': r[1], 'session': r[2],
                  'timeout_until': (r[3] if r[3] and r[3] > time.time() else 0),
                  'banned': bool(r[4])} for r in rows]
        return jsonify({'success': True, 'users': users})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/party/admin/api/timeout', methods=['POST'])
def party_admin_api_timeout():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        data = request.json or {}
        uid = str(data.get('user_id', ''))
        mins = int(data.get('minutes', 10))
        if mins <= 0 or mins > 60 * 24 * 30:
            return jsonify({'success': False, 'message': '시간 오류'})
        until = time.time() + mins * 60
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO party_timeouts (user_id, until_ts) VALUES (?, ?)", (uid, until))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/party/admin/api/untimeout', methods=['POST'])
def party_admin_api_untimeout():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        uid = str((request.json or {}).get('user_id', ''))
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("DELETE FROM party_timeouts WHERE user_id = ?", (uid,))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/party/admin/api/force-logout', methods=['POST'])
def party_admin_api_force_logout():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        uid = str((request.json or {}).get('user_id', ''))
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("DELETE FROM party_sessions WHERE user_id = ?", (uid,))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/party/admin/api/ban', methods=['POST'])
def party_admin_api_ban():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        uid = str((request.json or {}).get('user_id', ''))
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO party_bans (user_id, banned_at) VALUES (?, ?)",
                  (uid, datetime.now(timezone.utc).isoformat()))
        c.execute("DELETE FROM party_sessions WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM party_users WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM party_timeouts WHERE user_id = ?", (uid,))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/party/admin/api/unban', methods=['POST'])
def party_admin_api_unban():
    if not _party_admin_ok(request.args.get('token', '')):
        return jsonify({'success': False}), 403
    try:
        uid = str((request.json or {}).get('user_id', ''))
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("DELETE FROM party_bans WHERE user_id = ?", (uid,))
        conn.commit(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# ---------- OAuth2 ----------
@app.route('/oauth2/login')
def oauth2_login():
    try:
        state = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
        oauth_states[state] = {
            "created_at": time.time(),
            "guild_id": request.args.get('guild_id'),
            "user_id": request.args.get('user_id'),
            "bot_name": request.args.get('bot_name')
        }
        params = {"client_id": DISCORD_CLIENT_ID, "redirect_uri": DISCORD_REDIRECT_URI,
                  "response_type": "code", "scope": "identify email guilds guilds.join", "state": state}
        return redirect(f"{DISCORD_OAUTH2_URL}?{urllib.parse.urlencode(params)}")
    except Exception as e:
        return f"❌ {e}", 500

@app.route('/oauth2/callback')
def oauth2_callback():
    try:
        code = request.args.get('code'); state = request.args.get('state')
        if request.args.get('error'): return f"❌ {request.args.get('error')}", 400
        if not code: return "❌ 코드 없음", 400
        if not state or state not in oauth_states: return "❌ state 오류", 400
        sd = oauth_states.pop(state)
        if time.time() - sd["created_at"] > 600: return "❌ state 만료", 400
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
        session['pending_user_id'] = int(sd['user_id']) if sd.get('user_id') else None
        return redirect(url_for('captcha_page'))
    except Exception as e:
        traceback.print_exc(); return f"❌ {e}", 500

CAPTCHA_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>본인 인증</title><script src="https://www.google.com/recaptcha/api.js" async defer></script>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:linear-gradient(135deg,#667eea,#764ba2);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.c{max-width:420px;width:100%;background:rgba(255,255,255,.95);backdrop-filter:blur(10px);border-radius:24px;padding:35px 25px;box-shadow:0 20px 60px rgba(0,0,0,.3)}
.h{text-align:center;margin-bottom:25px}
.h .ic{font-size:48px;display:block;margin-bottom:10px}
.h h1{font-size:24px;font-weight:700;color:#2d3748;margin-bottom:6px}
.h p{font-size:14px;color:#718096}
.uc{background:#f7fafc;border-radius:16px;padding:16px 18px;margin-bottom:20px;display:flex;align-items:center;gap:14px;border:1px solid #e2e8f0}
.uc .av{width:48px;height:48px;border-radius:50%;background:#cbd5e0;flex-shrink:0;overflow:hidden;display:flex;align-items:center;justify-content:center;font-size:20px;color:#718096;font-weight:700}
.uc .av img{width:100%;height:100%;object-fit:cover}
.uc .nm{font-weight:600;color:#2d3748;font-size:15px}
.uc .em{font-size:13px;color:#718096}
.rc{display:flex;justify-content:center;margin:20px 0 18px}
.rc>div{transform:scale(.85)}
.btn{width:100%;padding:14px;background:linear-gradient(135deg,#667eea,#764ba2);color:#fff;border:none;border-radius:14px;font-size:17px;font-weight:600;cursor:pointer;box-shadow:0 4px 14px rgba(102,126,234,.4)}
.btn:disabled{opacity:.6}
.m{margin-top:16px;padding:12px 16px;border-radius:12px;font-size:14px;text-align:center}
.m.error{background:#fed7d7;color:#9b2c2c}
.m.success{background:#c6f6d5;color:#276749}
.n{margin-top:12px;font-size:12px;color:#718096;text-align:center;line-height:1.6}
</style></head><body>
<div class="c"><div class="h"><span class="ic">🔐</span><h1>본인 인증</h1><p>로봇이 아님을 인증해주세요</p></div>
{% if user_name %}
<div class="uc"><div class="av">{% if user_avatar %}<img src="https://cdn.discordapp.com/avatars/{{ user_id }}/{{ user_avatar }}.png?size=64">{% else %}{{ user_name|first|upper }}{% endif %}</div>
<div><div class="nm">{{ user_name }}</div><div class="em">{{ user_email|default('이메일 없음') }}</div></div></div>
{% endif %}
<form method="post" id="f"><div class="rc"><div class="g-recaptcha" data-sitekey="{{ site_key }}"></div></div>
<input type="hidden" name="token" value="{{ token }}">
<button type="submit" class="btn" id="sb">✅ 인증 완료</button></form>
{% if msg %}<div class="m {{ msg_type }}">{{ msg }}</div>{% endif %}
<div class="n">🇰🇷 한국 IP만 · 🚫 VPN 불가 · 🚫 모바일 데이터 불가</div></div>
<script>document.getElementById('f').addEventListener('submit',function(){var b=document.getElementById('sb');b.disabled=true;b.textContent='⏳ 처리 중...';});</script>
</body></html>"""

@app.route('/captcha', methods=['GET', 'POST'])
def captcha_page():
    try:
        if 'user_id' not in session:
            return redirect(url_for('oauth2_login'))
        token = request.args.get('token') or request.form.get('token')
        user_id = session.get('user_id')
        if request.method == 'GET':
            if not token:
                token = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
                session['captcha_token'] = token
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token,
                                          user_id=user_id, user_name=session.get('user_name'),
                                          user_avatar=session.get('user_avatar'), user_email=session.get('user_email'),
                                          msg="", msg_type="")
        rc = request.form.get('g-recaptcha-response')
        if not rc:
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token,
                                          user_id=user_id, user_name=session.get('user_name'),
                                          user_avatar=session.get('user_avatar'), user_email=session.get('user_email'),
                                          msg="❌ reCAPTCHA 완료하세요", msg_type="error")
        if not verify_recaptcha(rc):
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token,
                                          user_id=user_id, user_name=session.get('user_name'),
                                          user_avatar=session.get('user_avatar'), user_email=session.get('user_email'),
                                          msg="❌ reCAPTCHA 실패", msg_type="error")
        guild_id = session.get('pending_guild_id')
        if not guild_id:
            return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token=token,
                                          user_id=user_id, user_name=session.get('user_name'),
                                          user_avatar=session.get('user_avatar'), user_email=session.get('user_email'),
                                          msg="❌ 세션 오류", msg_type="error")
        ip = request.headers.get('X-Forwarded-For', request.remote_addr)
        if ip and ',' in ip: ip = ip.split(',')[0].strip()
        ua = request.headers.get('User-Agent', '알 수 없음')
        fut = asyncio.run_coroutine_threadsafe(
            assign_role_from_web_wrapper(token, ip, guild_id, int(user_id), bot,
                                         session.get('user_data', {}), session.get('access_token'),
                                         session.get('refresh_token'), ua),
            bot.loop)
        try:
            success, message = fut.result(timeout=30)
        except Exception as e:
            success, message = False, f"서버 오류: {e}"
        if success:
            session.clear()
        return render_template_string(CAPTCHA_PAGE, site_key=RECAPTCHA_SITE_KEY or "", token="",
                                      user_id=user_id, user_name=session.get('user_name'),
                                      user_avatar=session.get('user_avatar'), user_email=session.get('user_email'),
                                      msg=("✅ " if success else "❌ ") + message,
                                      msg_type="success" if success else "error")
    except Exception as e:
        traceback.print_exc(); return f"❌ {e}", 500

def verify_recaptcha(rt):
    if not RECAPTCHA_SECRET_KEY: return False
    try:
        r = requests.post("https://www.google.com/recaptcha/api/siteverify",
                          data={"secret": RECAPTCHA_SECRET_KEY, "response": rt}, timeout=10)
        return r.json().get("success", False)
    except: return False

async def assign_role_from_web_wrapper(token, ip, guild_id, user_id, bot_instance, user_data, access_token, refresh_token, user_agent):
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
        ok, reason, geo = check_ip_restrictions(ip)
        if not ok: return False, reason
        try:
            await member.add_roles(role, reason="웹 인증")
        except discord.Forbidden:
            return False, "봇 역할이 낮습니다"
        add_verified_user(guild_id, user_id, access_token or "", refresh_token or "")
        count = count_verified_users(guild_id)
        user_guilds = []
        gfile = None
        if access_token:
            try:
                gd = get_user_guilds(access_token)
                user_guilds = [f"{g['name']} ({g['id']})" for g in gd]
                if user_guilds:
                    txt = "\n".join(f"{i+1}. {g}" for i, g in enumerate(user_guilds))
                    gfile = discord.File(io.BytesIO(txt.encode()), filename=f"서버목록_{user_id}.txt")
            except: pass
        created_at = user_data.get('created_at')
        created_str = "N/A"; days_ago = "N/A"
        if created_at:
            try:
                cd = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                created_str = cd.strftime("%Y-%m-%d %H:%M")
                days_ago = f"{(datetime.now(timezone.utc) - cd).days}일 전"
            except: pass
        log_ch = guild.get_channel(gcfg.get("log_channel", 0))
        if log_ch:
            e = discord.Embed(title="✅ 인증 성공", description=f"{member.mention} 님이 인증했습니다.",
                              color=discord.Color.green(), timestamp=datetime.now(timezone.utc))
            e.add_field(name="유저", value=f"{member.mention} | {member} (ID: {user_id})", inline=False)
            e.add_field(name="이메일", value=user_data.get('email', '없음'), inline=False)
            e.add_field(name="계정 생성", value=f"{created_str} ({days_ago})", inline=False)
            e.add_field(name="IP 정보", value=f"IP: {ip}\n위치: {geo.get('city')}, {geo.get('regionName')}\nISP: {geo.get('isp')}", inline=False)
            e.add_field(name="예상 복구 인원", value=f"**{count}명**", inline=False)
            e.set_thumbnail(url=member.display_avatar.url)
            try:
                if gfile: await log_ch.send(embed=e, file=gfile)
                else: await log_ch.send(embed=e)
            except: pass
        return True, f"역할 {role.name} 지급 완료"
    except Exception as e:
        traceback.print_exc(); return False, f"오류: {e}"

def run_flask():
    app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)

if __name__ == "__main__":
    if not TOKEN:
        print("❌ DISCORD_BOT_TOKEN 없음!")
    else:
        threading.Thread(target=run_flask, daemon=True).start()
        print(f"🌐 웹: {BASE_URL}")
        print(f"🏥 보건실: {BASE_URL}/bogunsil")
        print(f"🔧 보건실 관리자: {BASE_URL}/bogunsil/admin")
        print(f"💬 Party: {BASE_URL}/party")
        print(f"🛡️ Party 관리자: {BASE_URL}/party/admin")
        bot.run(TOKEN)

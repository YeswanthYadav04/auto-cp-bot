# bot.py
# Fully automatic Discord bot: LeetCode daily/random + Codeforces contests tracking + leaderboard
# Requirements: discord.py==2.x, aiohttp, python-dotenv
# Author: ChatGPT

import os
import json
import asyncio
import aiohttp
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# --------------- CONFIG ---------------
DATA_PATH = os.getenv("DATA_PATH", "data.json")
DEFAULT_DAILY_POST_TIME_UTC = os.getenv("DAILY_POST_TIME_UTC", "09:00")     # 24h format "HH:MM" UTC
DEFAULT_RANDOM_POST_TIME_UTC = os.getenv("RANDOM_POST_TIME_UTC", "14:00")   # 24h format "HH:MM" UTC
LEADERBOARD_POST_TIME_UTC   = os.getenv("LEADERBOARD_POST_TIME_UTC", "23:59")
DAILY_POINTS = int(os.getenv("DAILY_POINTS", "5"))
RANDOM_POINTS = int(os.getenv("RANDOM_POINTS", "3"))
CONTEST_POINTS = int(os.getenv("CONTEST_POINTS", "10"))
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "600"))     # 10 min
# --------------------------------------

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
INTENTS = discord.Intents.default()
INTENTS.message_content = False  # Not needed; we use slash commands and DMs via interactions.
INTENTS.members = True
BOT = commands.Bot(command_prefix="!", intents=INTENTS)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("auto-cp-bot")

# ----------------- STORAGE -----------------
def load_data() -> Dict[str, Any]:
    if not os.path.exists(DATA_PATH):
        return {"guilds": {}}
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)

def save_data(data: Dict[str, Any]) -> None:
    tmp = DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, DATA_PATH)

data = load_data()

def guild_record(guild_id: int) -> Dict[str, Any]:
    g = data["guilds"].setdefault(str(guild_id), {
        "channels": {},    # daily, random, contest, leaderboard, announce
        "users": {},       # discord_id -> {"leetcode": "...", "codeforces": "..."}
        "points": {},      # discord_id -> int
        "current_daily": {},  # {"titleSlug": "...", "date": "YYYY-MM-DD"}
        "current_random": {}  # {"titleSlug": "...", "posted_at": ISO}
    })
    return g

# --------------- HELPERS ---------------
async def fetch_json(session: aiohttp.ClientSession, url: str, method: str = "GET", **kwargs) -> Optional[dict]:
    try:
        async with session.request(method, url, **kwargs) as resp:
            if resp.status != 200:
                logger.warning("HTTP %s to %s -> %s", method, url, resp.status)
                return None
            return await resp.json()
    except Exception as e:
        logger.exception("fetch_json error: %s", e)
        return None

def time_hhmm_utc_now():
    now = datetime.now(timezone.utc)
    return now.strftime("%H:%M")

def is_time_hhmm(now_hhmm: str, target_hhmm: str) -> bool:
    return now_hhmm == target_hhmm

def add_points(guild: Dict[str, Any], discord_id: int, pts: int):
    pts_map = guild["points"]
    pts_map[str(discord_id)] = pts_map.get(str(discord_id), 0) + pts

def points_table_embed(guild: discord.Guild, pts_map: Dict[str, int]) -> discord.Embed:
    # Sort by points desc
    rows = sorted(((int(uid), p) for uid, p in pts_map.items()), key=lambda x: x[1], reverse=True)
    desc = []
    rank = 1
    for uid, p in rows[:20]:
        member = guild.get_member(uid)
        name = member.display_name if member else f"User {uid}"
        desc.append(f"**#{rank}** — {name}: **{p}** pts")
        rank += 1
    if not desc:
        desc = ["No points yet. Solve the daily to get started!"]
    embed = discord.Embed(title="🏆 Server Leaderboard", description="\n".join(desc), color=0xFFD700)
    embed.set_footer(text="Auto-updated")
    return embed

# --------------- LEETCODE ---------------
LEETCODE_GRAPHQL = "https://leetcode.com/graphql"

LC_QUERY_DAILY = {
    "query": "query questionOfToday { activeDailyCodingChallengeQuestion { date question { title titleSlug difficulty } } }"
}

def lc_recent_submissions_query(username: str) -> dict:
    return {
        "query": "query recentAcSubmissions($username: String!, $limit: Int!) { recentAcSubmissionList(username: $username, limit: $limit) { id title titleSlug timestamp } }",
        "variables": {"username": username, "limit": 20},
        "operationName": "recentAcSubmissions"
    }

async def lc_get_daily(session: aiohttp.ClientSession) -> Optional[dict]:
    headers = {"Content-Type": "application/json"}
    resp = await fetch_json(session, LEETCODE_GRAPHQL, method="POST", json=LC_QUERY_DAILY, headers=headers)
    if not resp:
        return None
    try:
        node = resp["data"]["activeDailyCodingChallengeQuestion"]
        q = node["question"]
        return {"date": node["date"], "title": q["title"], "titleSlug": q["titleSlug"], "difficulty": q["difficulty"]}
    except Exception:
        logger.exception("Failed to parse LeetCode daily response")
        return None

async def lc_user_solved_slug(session: aiohttp.ClientSession, username: str, slug: str, earliest_ts: Optional[int]=None) -> bool:
    headers = {"Content-Type": "application/json"}
    payload = lc_recent_submissions_query(username)
    resp = await fetch_json(session, LEETCODE_GRAPHQL, method="POST", json=payload, headers=headers)
    if not resp or "data" not in resp:
        return False
    subs = resp["data"]["recentAcSubmissionList"] or []
    for s in subs:
        if s.get("titleSlug") == slug:
            if earliest_ts:
                # Only count if submission happened after we posted
                if int(s.get("timestamp", 0)) >= earliest_ts:
                    return True
            else:
                return True
    return False

# --------------- CODEFORCES ---------------
CF_API = "https://codeforces.com/api"

async def cf_user_solved_in_contest(session: aiohttp.ClientSession, handle: str, contest_id: int, after_ts: Optional[int]=None) -> int:
    """Return number of problems solved (OK verdict) by handle for given contest_id after_ts"""
    url = f"{CF_API}/user.status?handle={handle}"
    resp = await fetch_json(session, url)
    if not resp or resp.get("status") != "OK":
        return 0
    solved = 0
    for sub in resp["result"]:
        prob = sub.get("problem", {})
        cont = prob.get("contestId")
        if cont != contest_id:
            continue
        if sub.get("verdict") == "OK":
            if after_ts and sub.get("creationTimeSeconds", 0) < after_ts:
                continue
            solved += 1
    return solved

# --------------- BOT EVENTS & COMMANDS ---------------
@BOT.event
async def on_ready():
    try:
        await BOT.tree.sync()
        logger.info("Slash commands synced.")
    except Exception as e:
        logger.exception("Slash sync failed: %s", e)
    logger.info(f"Logged in as {BOT.user}")

    if not background_tick.is_running():
        background_tick.start()

# Utility: get or set guild channels
def get_channel_id(g: Dict[str, Any], key: str) -> Optional[int]:
    cid = g["channels"].get(key)
    return int(cid) if cid else None

async def send_to_channel(guild: discord.Guild, channel_key: str, content: Optional[str]=None, embed: Optional[discord.Embed]=None):
    g = guild_record(guild.id)
    cid = get_channel_id(g, channel_key)
    if not cid:
        return
    ch = guild.get_channel(cid)
    if ch:
        try:
            await ch.send(content=content, embed=embed)
        except Exception as e:
            logger.warning("Failed to send to %s: %s", channel_key, e)

# ---------------- Slash Commands ----------------
@BOT.tree.command(description="Link your LeetCode username to be tracked.")
@app_commands.describe(username="Your LeetCode username")
async def link_leetcode(interaction: discord.Interaction, username: str):
    g = guild_record(interaction.guild_id)
    users = g["users"].setdefault(str(interaction.user.id), {})
    users["leetcode"] = username.strip()
    save_data(data)
    await interaction.response.send_message(f"Linked LeetCode user **{username}** ✅", ephemeral=True)

@BOT.tree.command(description="Link your Codeforces handle to be tracked.")
@app_commands.describe(handle="Your Codeforces handle")
async def link_codeforces(interaction: discord.Interaction, handle: str):
    g = guild_record(interaction.guild_id)
    users = g["users"].setdefault(str(interaction.user.id), {})
    users["codeforces"] = handle.strip()
    save_data(data)
    await interaction.response.send_message(f"Linked Codeforces handle **{handle}** ✅", ephemeral=True)

@BOT.tree.command(description="Set the channel for Daily LeetCode posts.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Channel to receive Daily Problem")
async def set_daily_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    g = guild_record(interaction.guild_id)
    g["channels"]["daily"] = channel.id
    save_data(data)
    await interaction.response.send_message(f"Daily problem channel set to {channel.mention} ✅", ephemeral=True)

@BOT.tree.command(description="Set the channel for Random LeetCode posts.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Channel to receive Random Problem")
async def set_random_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    g = guild_record(interaction.guild_id)
    g["channels"]["random"] = channel.id
    save_data(data)
    await interaction.response.send_message(f"Random problem channel set to {channel.mention} ✅", ephemeral=True)

@BOT.tree.command(description="Set the channel for Contest updates (Codeforces).")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Contest feed channel")
async def set_contest_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    g = guild_record(interaction.guild_id)
    g["channels"]["contest"] = channel.id
    save_data(data)
    await interaction.response.send_message(f"Contest channel set to {channel.mention} ✅", ephemeral=True)

@BOT.tree.command(description="Set the channel for Leaderboard.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Leaderboard channel")
async def set_leaderboard_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    g = guild_record(interaction.guild_id)
    g["channels"]["leaderboard"] = channel.id
    save_data(data)
    await interaction.response.send_message(f"Leaderboard channel set to {channel.mention} ✅", ephemeral=True)

@BOT.tree.command(description="Show current bot config for this server.")
async def show_config(interaction: discord.Interaction):
    g = guild_record(interaction.guild_id)
    ch = g.get("channels", {})
    users = g.get("users", {})
    emb = discord.Embed(title="Server Config", color=0x2b90d9)
    def ch_fmt(key): 
        cid = ch.get(key)
        return f"<#{cid}>" if cid else "Not set"
    emb.add_field(name="Daily", value=ch_fmt("daily"), inline=True)
    emb.add_field(name="Random", value=ch_fmt("random"), inline=True)
    emb.add_field(name="Contest", value=ch_fmt("contest"), inline=True)
    emb.add_field(name="Leaderboard", value=ch_fmt("leaderboard"), inline=True)
    emb.add_field(name="Linked Users", value=str(len(users)), inline=True)
    await interaction.response.send_message(embed=emb, ephemeral=True)

@BOT.tree.command(description="Force an immediate check for solves and refresh the leaderboard (admin).")
@app_commands.checks.has_permissions(administrator=True)
async def force_check(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    await run_checks_and_updates()
    await interaction.followup.send("Manual check complete ✅", ephemeral=True)

# --------------- BACKGROUND LOOP ---------------
@tasks.loop(seconds=CHECK_INTERVAL_SECONDS)
async def background_tick():
    now_hhmm = time_hhmm_utc_now()
    # For each guild, handle timed posts and periodic checks
    async with aiohttp.ClientSession() as session:
        for guild in BOT.guilds:
            g = guild_record(guild.id)

            # 1) Post Daily LeetCode at configured time
            if is_time_hhmm(now_hhmm, DEFAULT_DAILY_POST_TIME_UTC):
                await post_daily_problem(guild, g, session)

            # 2) Post Random LeetCode at configured time
            if is_time_hhmm(now_hhmm, DEFAULT_RANDOM_POST_TIME_UTC):
                await post_random_problem(guild, g, session)

            # 3) Post Leaderboard summary at end of day
            if is_time_hhmm(now_hhmm, LEADERBOARD_POST_TIME_UTC):
                await post_leaderboard(guild, g)

    # 4) Frequent check for solves and point awards
    await run_checks_and_updates()

@background_tick.before_loop
async def before_tick():
    await BOT.wait_until_ready()

# --------------- CORE ACTIONS ---------------
async def post_daily_problem(guild: discord.Guild, g: Dict[str, Any], session: aiohttp.ClientSession):
    daily_ch = get_channel_id(g, "daily")
    if not daily_ch:
        return
    q = await lc_get_daily(session)
    if not q:
        return
    g["current_daily"] = {"titleSlug": q["titleSlug"], "date": q["date"], "posted_ts": int(datetime.now(timezone.utc).timestamp())}
    save_data(data)
    url = f"https://leetcode.com/problems/{q['titleSlug']}/"
    embed = discord.Embed(title=f"🧠 LeetCode Daily: {q['title']} [{q['difficulty']}]", url=url, color=0x00b8a3)
    embed.description = "Solve it today to earn points! Reply on LeetCode; the bot will detect your AC automatically."
    await send_to_channel(guild, "daily", embed=embed)

async def post_random_problem(guild: discord.Guild, g: Dict[str, Any], session: aiohttp.ClientSession):
    # Simple random: re-use daily for demo or fetch from a curated list (extend here if you maintain your own bank)
    # We'll fetch the daily again as a placeholder but mark separately; you can replace with your own selector.
    q = await lc_get_daily(session)
    if not q:
        return
    g["current_random"] = {"titleSlug": q["titleSlug"], "posted_ts": int(datetime.now(timezone.utc).timestamp())}
    save_data(data)
    url = f"https://leetcode.com/problems/{q['titleSlug']}/"
    embed = discord.Embed(title=f"🎯 Random Practice: {q['title']} [{q['difficulty']}]", url=url, color=0x5865F2)
    embed.description = "Solve within 24h to earn random-practice points."
    await send_to_channel(guild, "random", embed=embed)

async def post_leaderboard(guild: discord.Guild, g: Dict[str, Any]):
    lb_ch = get_channel_id(g, "leaderboard")
    if not lb_ch:
        return
    embed = points_table_embed(guild, g["points"])
    await send_to_channel(guild, "leaderboard", embed=embed)

async def run_checks_and_updates():
    async with aiohttp.ClientSession() as session:
        for guild in BOT.guilds:
            g = guild_record(guild.id)
            users = g.get("users", {})
            pts_before = g["points"].copy()

            # LeetCode: daily
            daily = g.get("current_daily", {})
            if daily:
                d_slug = daily.get("titleSlug")
                d_ts = daily.get("posted_ts")
                for uid, accs in users.items():
                    lc_user = accs.get("leetcode")
                    if not lc_user: 
                        continue
                    solved = await lc_user_solved_slug(session, lc_user, d_slug, earliest_ts=d_ts)
                    if solved:
                        # award once
                        key = f"daily:{daily.get('date')}:{d_slug}:{uid}"
                        flags = g.setdefault("awards", {})
                        if not flags.get(key):
                            add_points(g, int(uid), DAILY_POINTS)
                            flags[key] = True
                            save_data(data)
                            # announce
                            await announce_solve(guild, g, int(uid), f"Daily — {d_slug}", DAILY_POINTS)

            # LeetCode: random (within 24h)
            rnd = g.get("current_random", {})
            if rnd:
                r_slug = rnd.get("titleSlug")
                r_ts = rnd.get("posted_ts")
                deadline = (r_ts or 0) + 24*3600
                for uid, accs in users.items():
                    lc_user = accs.get("leetcode")
                    if not lc_user:
                        continue
                    solved = await lc_user_solved_slug(session, lc_user, r_slug, earliest_ts=r_ts)
                    if solved:
                        key = f"random:{r_slug}:{uid}"
                        flags = g.setdefault("awards", {})
                        if not flags.get(key) and int(datetime.now(timezone.utc).timestamp()) <= deadline:
                            add_points(g, int(uid), RANDOM_POINTS)
                            flags[key] = True
                            save_data(data)
                            await announce_solve(guild, g, int(uid), f"Random — {r_slug}", RANDOM_POINTS)

            # (Optional) Codeforces contest tracking placeholder:
            # You can populate g["active_contest"] = {"contest_id": 1976, "start_ts": ..., "end_ts": ...}
            # Then check each user's solves during the window and award CONTEST_POINTS per OK solution.
            active = g.get("active_contest")
            if active:
                cid = active.get("contest_id")
                start_ts = active.get("start_ts")
                end_ts = active.get("end_ts")
                if start_ts and end_ts and start_ts <= int(datetime.now(timezone.utc).timestamp()) <= end_ts:
                    for uid, accs in users.items():
                        cf_handle = accs.get("codeforces")
                        if not cf_handle:
                            continue
                        n = await cf_user_solved_in_contest(session, cf_handle, cid, after_ts=start_ts)
                        if n > 0:
                            key = f"cf:{cid}:{uid}"
                            flags = g.setdefault("awards", {})
                            if not flags.get(key):
                                add_points(g, int(uid), CONTEST_POINTS * n)
                                flags[key] = True
                                save_data(data)
                                await announce_solve(guild, g, int(uid), f"CF Contest {cid} — {n} solved", CONTEST_POINTS * n)

            # If points changed, refresh the leaderboard message immediately
            if g["points"] != pts_before:
                await post_leaderboard(guild, g)

async def announce_solve(guild: discord.Guild, g: Dict[str, Any], user_id: int, label: str, pts: int):
    member = guild.get_member(user_id)
    name = member.display_name if member else f"User {user_id}"
    msg = f"✅ **{name}** solved **{label}** (+{pts} pts)"
    # Prefer 'leaderboard' channel for announcements if 'announce' not set
    ch_key = "announce" if g["channels"].get("announce") else "leaderboard"
    await send_to_channel(guild, ch_key, content=msg)

@BOT.tree.command(description="Show the current leaderboard")
async def leaderboard(interaction: discord.Interaction):
    g = guild_record(interaction.guild_id)
    embed = points_table_embed(interaction.guild, g["points"])
    await interaction.response.send_message(embed=embed)

# --------------- MAIN ---------------
def main():
    if not TOKEN:
        raise SystemExit("Missing DISCORD_TOKEN in environment or .env")
    BOT.run(TOKEN)

if __name__ == "__main__":
    main()

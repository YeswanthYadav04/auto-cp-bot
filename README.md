# Auto CP Bot (LeetCode + Codeforces + Leaderboard)

This Discord bot automatically:
- Posts **LeetCode Daily** and **Random** problems at set times.
- Tracks whether linked users solved the problems (via LeetCode GraphQL).
- (Optional) Tracks **Codeforces** contest solves.
- Awards points and posts a **leaderboard**.

## Quick Start
1. Create a Discord bot at https://discord.com/developers/applications, add a Bot, copy its token.
2. Clone/copy this folder and create a `.env` file from `.env.example`:
   ```
   DISCORD_TOKEN=YOUR_TOKEN_HERE
   ```
3. Install deps:
   ```bash
   pip install -r requirements.txt
   ```
4. Run the bot:
   ```bash
   python bot.py
   ```
5. In your Discord server (as admin), run these slash commands:
   - `/set_daily_channel #daily-random`
   - `/set_random_channel #daily-fundamentals` (or any other)
   - `/set_leaderboard_channel #leaderboard`
   - (Optional) `/set_contest_channel #weekly-contests`

6. Each member should link their accounts:
   - `/link_leetcode <username>`
   - `/link_codeforces <handle>` (optional)

The bot will post at the configured UTC times and auto-track solves every 10 minutes.

## How tracking works
- **LeetCode:** Uses public GraphQL endpoint to fetch the **Daily Challenge** and each user's **recent accepted submissions**. If a submission matches the problem's `titleSlug` and was submitted *after the bot posted*, points are awarded.
- **Random:** Currently re-uses the daily question as an example. You can extend `post_random_problem` to pull from your own curated list or public sources.
- **Codeforces:** Fill `active_contest` in `data.json` with `{contest_id, start_ts, end_ts}` to award points for OK submissions during that window.

## Customizing
- Edit point values and post times via environment variables in `.env`.
- Data persists in `data.json` by default.

## Notes
- Keep the bot hosted 24/7 (Railway, Fly.io, a VPS, etc.).
- LeetCode endpoints may rate-limit; the bot checks modestly every 10 minutes by default.

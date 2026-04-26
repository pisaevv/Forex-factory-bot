# 📊 ForexFactory Discord Bot (500+ users)

Real-time forex economic calendar bot for Discord. Color-coded embed alerts for high-impact news events, with automatic proximity notifications before releases.

**Used across 2 trading Discord servers by 500+ members.**

![Bot in action](screenshots/daily_events.png)

---

## What it does

- Sends **embed-styled event cards** color-coded by impact (🔴 High / 🟡 Medium) with forecast & previous values
- **Alerts 5 minutes before** high-impact events automatically — no manual checking needed
- Daily & weekly event digests on command
- Admins choose which channels get alerts via `!subscribe`
- Smart caching with 6h TTL and fallback on API failure
- DST-aware scheduling — works correctly through timezone transitions

## Commands

| Command | What it does |
|---------|-------------|
| `!dailyevents` | Today's high & medium impact events |
| `!weeklyevents` | Full week overview |
| `!subscribe` | Subscribe channel to auto-alerts |
| `!unsubscribe` | Remove channel from auto-alerts |
| `!refresh` | Force-refresh event data |
| `!testalert` | Test embed styling |

## Quick Start

```bash
git clone https://github.com/pisaevv/forex-factory-bot.git
cd forex-factory-bot
pip install -r requirements.txt
echo "BOT_TOKEN=your_token_here" > .env
python3 bot.py
```

Before running, create a bot at the [Discord Developer Portal](https://discord.com/developers/applications) and enable **Message Content Intent**.

## Tech

Python 3.11+, discord.py, aiohttp, pytz. Data from ForexFactory JSON API.

## Deployment

Requires a **long-running process** (not serverless). Works on Oracle Cloud Free Tier, Fly.io, or Railway.

---

Built by [Bislan Pisaev](https://github.com/pisaevv)

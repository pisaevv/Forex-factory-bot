import json
import os
import tempfile
import fcntl
from pathlib import Path
from datetime import datetime, timedelta, timezone
import discord
from discord.ext import commands, tasks
import asyncio
from flask import Flask
from threading import Thread
import pytz
from dateutil import parser as date_parser
import aiohttp
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

CACHE_FILE = Path(__file__).parent / "cached_events.json"
CACHE_DURATION_HOURS = 6  # Cache expires after 6 hours

# Channel configuration file - stores channel IDs where bot should post
CHANNEL_CONFIG_FILE = Path(__file__).parent / "channel_config.json"

# Initialize the Discord Bot with intents
intents = discord.Intents.default()
intents.guilds = True
intents.messages = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Get bot token from environment variable
BOT_TOKEN = os.getenv("BOT_TOKEN")


def get_port():
    """Parse PORT with error handling."""
    port_str = os.getenv("PORT", "5000")
    try:
        return int(port_str)
    except ValueError:
        print(f"WARNING: Invalid PORT '{port_str}', using default 5000")
        return 5000


PORT = get_port()

# Define the timezone for scheduling (when the bot runs the daily task)
TIMEZONE = 'America/New_York'  # Change this to your desired timezone

# Define the timezone for displaying events to users
DISPLAY_TIMEZONE = 'Europe/Moscow'  # UTC+3 - Change this to your desired display timezone

# Scheduled task configuration
SCHEDULED_HOUR = 6
SCHEDULED_MINUTE = 10

# Proximity alert configuration
ALERT_MINUTES_BEFORE = 5  # Fire alert this many minutes before an event
ALERT_CHECK_INTERVAL = 60  # How often to scan for upcoming events (seconds)

# Impact -> embed color mapping (Discord uses integer RGB)
IMPACT_COLORS = {
    "High": 0xE74C3C,    # red
    "Medium": 0xF39C12,  # orange
    "Low": 0x95A5A6,     # gray
}

# Currency -> flag emoji for visual anchoring
CURRENCY_FLAGS = {
    "USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵",
    "AUD": "🇦🇺", "CAD": "🇨🇦", "CHF": "🇨🇭", "NZD": "🇳🇿",
    "CNY": "🇨🇳",
}


def impact_emoji(impact):
    return {"High": "🔴", "Medium": "🟡", "Low": "⚪"}.get(impact, "⚪")


def build_event_embed(event, display_tz, alert_prefix=None):
    """Build a Discord embed card for a single event.

    Args:
        event: event dict from ForexFactory
        display_tz: pytz timezone to show times in
        alert_prefix: optional string like 'Occurring in 5 minutes' shown in description
    """
    # Parse + convert event time to display timezone
    event_date = date_parser.parse(event['date'])
    if event_date.tzinfo is None:
        event_date = pytz.UTC.localize(event_date)
    local_date = event_date.astimezone(display_tz)

    currency = event.get('country') or "???"
    flag = CURRENCY_FLAGS.get(currency, "🏳️")
    impact = event.get('impact') or "Low"
    color = IMPACT_COLORS.get(impact, IMPACT_COLORS["Low"])

    # Title: flag + currency + event name
    title = f"{flag} {currency} — {event.get('title', 'Unknown Event')}"

    # Description: alert line (if any) + formatted time
    time_str = local_date.strftime('%A, %b %d · %H:%M')
    description_lines = []
    if alert_prefix:
        description_lines.append(f"⏰ **{alert_prefix}**")
    description_lines.append(f"🕒 {time_str}")
    description_lines.append(f"{impact_emoji(impact)} Impact: **{impact}**")

    embed = discord.Embed(
        title=title,
        description="\n".join(description_lines),
        color=color,
        timestamp=local_date,
    )

    # Forecast / Previous as inline fields if present
    forecast = event.get('forecast')
    previous = event.get('previous')
    if forecast:
        embed.add_field(name="Forecast", value=f"`{forecast}`", inline=True)
    if previous:
        embed.add_field(name="Previous", value=f"`{previous}`", inline=True)

    embed.set_footer(text=f"ForexFactory · times in {DISPLAY_TIMEZONE}")
    return embed


@bot.event
async def on_ready():
    print(f"Bot is online as {bot.user}!")
    # Start the scheduled daily fetch task
    daily_scheduled_fetch.start()
    # Start the proximity alert task (scans every minute for upcoming events)
    proximity_alert_task.start()


def is_cache_valid():
    """Check if cache exists and is not expired."""
    if not CACHE_FILE.exists():
        return False

    try:
        # Check cache file age
        cache_mtime = datetime.fromtimestamp(CACHE_FILE.stat().st_mtime)
        cache_age = datetime.now() - cache_mtime

        if cache_age > timedelta(hours=CACHE_DURATION_HOURS):
            return False

        return True
    except OSError:
        return False


def write_cache_atomic(data):
    """Write cache atomically using temp file + rename to prevent corruption."""
    temp_fd = None
    temp_path = None
    try:
        temp_fd, temp_path = tempfile.mkstemp(
            dir=CACHE_FILE.parent,
            suffix='.tmp',
            prefix='cache_'
        )
        with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
            temp_fd = None  # fdopen takes ownership
            json.dump(data, f, indent=2)
        os.replace(temp_path, CACHE_FILE)  # Atomic on POSIX
        temp_path = None  # Success, don't delete
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


# Function to fetch ForexFactory events from the JSON endpoint or cache
async def fetch_forex_factory_events(force_refresh=False):
    """Fetch ForexFactory events from cache or API.

    Args:
        force_refresh: If True, bypass cache and fetch fresh data
    """
    # Check cache first (unless force refresh requested)
    if not force_refresh and is_cache_valid():
        try:
            with open(CACHE_FILE, 'r', encoding='utf-8') as f:
                cached_data = f.read()
                print("Using cached events data")
                return json.loads(cached_data)
        except (json.JSONDecodeError, IOError) as e:
            print(f"Cache read error, fetching fresh data: {e}")

    # Fetch fresh data using aiohttp (non-blocking)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:

                if response.status == 429:
                    print("Rate limit exceeded. Please try again later.")
                    raise aiohttp.ClientResponseError(
                        response.request_info,
                        response.history,
                        status=429,
                        message="Rate limit exceeded"
                    )

                if response.status != 200:
                    print(f"Failed to fetch data, status code: {response.status}")
                    raise aiohttp.ClientResponseError(
                        response.request_info,
                        response.history,
                        status=response.status,
                        message=f"HTTP {response.status}"
                    )

                try:
                    data = await response.json()
                except (aiohttp.ContentTypeError, json.JSONDecodeError) as e:
                    raise aiohttp.ClientError(f"Invalid JSON response: {e}")

        events = []
        for event in data:
            events.append({
                'title': event.get('title'),
                'country': event.get('country'),
                'date': event.get('date'),
                'time': event.get('time'),
                'impact': event.get('impact'),
                'forecast': event.get('forecast'),
                'previous': event.get('previous')
            })

        # Cache the data atomically
        write_cache_atomic(events)

        print("Fetched and cached fresh events data")
        return events

    except (aiohttp.ClientError, aiohttp.ClientResponseError, asyncio.TimeoutError) as error:
        print(f"Error fetching ForexFactory events: {error}")
        # Try to return stale cache if available
        if CACHE_FILE.exists():
            try:
                print("Returning stale cache due to fetch error")
                with open(CACHE_FILE, 'r', encoding='utf-8') as f:
                    return json.loads(f.read())
            except (json.JSONDecodeError, IOError) as cache_error:
                print(f"Stale cache also unreadable: {cache_error}")
        raise


# Channel configuration functions with file locking
def load_channel_config():
    """Load configured channel IDs from file (for read-only access)."""
    if not CHANNEL_CONFIG_FILE.exists():
        return {"channels": []}
    try:
        with open(CHANNEL_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {"channels": []}


def modify_channel_config(modifier_fn):
    """Thread-safe config modification with file locking.

    Args:
        modifier_fn: Function that takes config dict and returns a result.
                     The function should modify config in place.
    Returns:
        The return value of modifier_fn
    """
    # Ensure file exists
    CHANNEL_CONFIG_FILE.touch(exist_ok=True)

    with open(CHANNEL_CONFIG_FILE, 'r+', encoding='utf-8') as f:
        # Acquire exclusive lock
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            # Read current config
            f.seek(0)
            content = f.read()
            try:
                config = json.loads(content) if content.strip() else {"channels": []}
            except json.JSONDecodeError:
                config = {"channels": []}

            # Apply modification
            result = modifier_fn(config)

            # Write back atomically within lock
            f.seek(0)
            f.truncate()
            json.dump(config, f, indent=2)

            return result
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def add_channel_to_config(channel_id):
    """Add a channel ID to the broadcast list (thread-safe)."""
    def modifier(config):
        if "channels" not in config:
            config["channels"] = []
        if channel_id not in config["channels"]:
            config["channels"].append(channel_id)
            return True
        return False
    return modify_channel_config(modifier)


def remove_channel_from_config(channel_id):
    """Remove a channel ID from the broadcast list (thread-safe)."""
    def modifier(config):
        if "channels" not in config:
            config["channels"] = []
            return False
        if channel_id in config["channels"]:
            config["channels"].remove(channel_id)
            return True
        return False
    return modify_channel_config(modifier)


def get_next_scheduled_time(tz, hour, minute):
    """Calculate next occurrence of HH:MM in timezone, handling DST correctly.

    Args:
        tz: pytz timezone object
        hour: Hour (0-23)
        minute: Minute (0-59)

    Returns:
        Timezone-aware datetime for the next occurrence
    """
    now = datetime.now(tz)

    # Build naive datetime for target time today
    today_naive = datetime(now.year, now.month, now.day, hour, minute, 0)

    # Localize properly with DST handling
    try:
        today_target = tz.localize(today_naive, is_dst=None)
    except pytz.AmbiguousTimeError:
        # During fall-back, prefer the later (DST=False) occurrence
        today_target = tz.localize(today_naive, is_dst=False)
    except pytz.NonExistentTimeError:
        # During spring-forward, this time doesn't exist
        # Shift forward by the DST offset (typically 1 hour)
        today_target = tz.localize(today_naive, is_dst=False)

    if now >= today_target:
        # Calculate tomorrow's scheduled time
        tomorrow = now.date() + timedelta(days=1)
        tomorrow_naive = datetime(tomorrow.year, tomorrow.month, tomorrow.day, hour, minute, 0)
        try:
            return tz.localize(tomorrow_naive, is_dst=None)
        except pytz.AmbiguousTimeError:
            return tz.localize(tomorrow_naive, is_dst=False)
        except pytz.NonExistentTimeError:
            return tz.localize(tomorrow_naive, is_dst=False)

    return today_target


def get_seconds_until_next_run():
    """Calculate seconds until the next scheduled run time.

    Returns:
        Tuple of (seconds_to_wait, next_run_datetime)
    """
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)
    next_run = get_next_scheduled_time(tz, SCHEDULED_HOUR, SCHEDULED_MINUTE)
    return (next_run - now).total_seconds(), next_run


# Track which events have already been alerted (event date string -> set)
# Prevents duplicate alerts if the task runs multiple times within the alert window.
_alerted_events = set()


def _event_key(event):
    """Stable key for dedup: event title + date."""
    return f"{event.get('title')}|{event.get('date')}"


@tasks.loop(seconds=ALERT_CHECK_INTERVAL)
async def proximity_alert_task():
    """Scan cached events every minute and fire alerts N minutes before each one."""
    try:
        events = await fetch_forex_factory_events()
    except Exception as e:
        print(f"proximity_alert_task: could not fetch events: {e}")
        return

    if not events:
        return

    # Prune: keep only keys for events still present in the cache (past events drop off)
    current_keys = {_event_key(e) for e in events}
    _alerted_events.intersection_update(current_keys)

    display_tz = pytz.timezone(DISPLAY_TIMEZONE)
    now_utc = datetime.now(pytz.UTC)
    window_start = now_utc + timedelta(minutes=ALERT_MINUTES_BEFORE - 1)
    window_end = now_utc + timedelta(minutes=ALERT_MINUTES_BEFORE)

    due = []
    for event in events:
        # Only alert for High and Medium (EUR/USD) — same filter as rest of bot
        impact = event.get('impact')
        country = event.get('country')
        is_high = impact == "High"
        is_medium_major = impact == "Medium" and country in ("EUR", "USD")
        if not (is_high or is_medium_major):
            continue

        key = _event_key(event)
        if key in _alerted_events:
            continue

        try:
            event_date = date_parser.parse(event['date'])
            if event_date.tzinfo is None:
                event_date = pytz.UTC.localize(event_date)
        except Exception:
            continue

        if window_start <= event_date <= window_end:
            due.append(event)
            _alerted_events.add(key)

    if not due:
        return

    # Broadcast alerts to subscribed channels
    config = load_channel_config()
    if not config.get("channels"):
        return

    for channel_id in config["channels"]:
        channel = bot.get_channel(channel_id)
        if channel is None:
            continue
        try:
            perms = channel.permissions_for(channel.guild.me)
            if not perms.send_messages:
                continue
            for event in due:
                embed = build_event_embed(
                    event,
                    display_tz,
                    alert_prefix=f"Occurring in {ALERT_MINUTES_BEFORE} minutes",
                )
                await channel.send(embed=embed)
        except Exception as e:
            print(f"proximity_alert_task: failed for channel {channel_id}: {e}")


@proximity_alert_task.before_loop
async def before_proximity_alert():
    await bot.wait_until_ready()


# Use loop(count=1) to run once, then we manually loop with recalculated timing
@tasks.loop(count=1)
async def daily_scheduled_fetch():
    """Daily scheduled task - runs indefinitely, recalculating schedule for DST correctness."""
    tz = pytz.timezone(TIMEZONE)

    while True:
        now = datetime.now(tz)
        print(f"Running daily scheduled fetch at {now.strftime('%Y-%m-%d %H:%M:%S %Z')}")

        try:
            # Force refresh the cache for the daily scheduled task
            events = await fetch_forex_factory_events(force_refresh=True)
            if len(events) > 0:
                print("Fetched and cached daily events.")
                await send_weekly_events_to_configured_channels(events)
            else:
                print("No events found.")
        except Exception as error:
            print(f"Error during scheduled fetch: {error}")

        # Recalculate next run time (handles DST transitions correctly)
        wait_seconds, next_run = get_seconds_until_next_run()
        print(f"Next scheduled fetch: {next_run.strftime('%Y-%m-%d %H:%M:%S %Z')} "
              f"(waiting {wait_seconds / 3600:.2f} hours)")
        await asyncio.sleep(wait_seconds)


@daily_scheduled_fetch.before_loop
async def before_daily_fetch():
    """Wait until the first scheduled time before starting."""
    await bot.wait_until_ready()

    wait_seconds, next_run = get_seconds_until_next_run()
    print(f"Daily fetch scheduled. First run at {next_run.strftime('%Y-%m-%d %H:%M:%S %Z')} "
          f"(waiting {wait_seconds / 3600:.2f} hours)")
    await asyncio.sleep(wait_seconds)


# Function to handle the command and output events for the entire week
async def send_weekly_events(channel, events):
    """Send weekly events to a channel."""
    try:
        display_tz = pytz.timezone(DISPLAY_TIMEZONE)

        # Use DISPLAY_TIMEZONE for week boundaries so users see events for "their" week
        now_local = datetime.now(display_tz)

        # Calculate start of week (Monday 00:00:00) in display timezone
        days_since_monday = now_local.weekday()  # 0=Monday, 6=Sunday
        start_of_week_naive = datetime(
            now_local.year, now_local.month, now_local.day, 0, 0, 0
        ) - timedelta(days=days_since_monday)

        try:
            start_of_week = display_tz.localize(start_of_week_naive, is_dst=None)
        except pytz.AmbiguousTimeError:
            start_of_week = display_tz.localize(start_of_week_naive, is_dst=False)
        except pytz.NonExistentTimeError:
            start_of_week = display_tz.localize(start_of_week_naive, is_dst=True)

        # End of week is Sunday 23:59:59.999999
        end_of_week = start_of_week + timedelta(days=7) - timedelta(microseconds=1)

        # Filter events for the current week with specific impact and currency conditions
        weekly_events = []
        for event in events:
            try:
                # Parse the event date (API returns UTC times)
                event_date = date_parser.parse(event['date'])
                # Make it timezone aware if it isn't
                if event_date.tzinfo is None:
                    event_date = pytz.UTC.localize(event_date)

                # Convert to display timezone for comparison
                event_local = event_date.astimezone(display_tz)

                is_within_week = start_of_week <= event_local <= end_of_week
                is_high_impact = event['impact'] == "High"
                is_medium_impact_eur_or_usd = (
                    event['impact'] == "Medium" and
                    (event['country'] == "EUR" or event['country'] == "USD")
                )

                if is_within_week and (is_high_impact or is_medium_impact_eur_or_usd):
                    weekly_events.append(event)
            except Exception:
                continue

        if len(weekly_events) > 0:
            # Header message
            await channel.send(
                f"📅 **This Week's Medium & High Impact Events** "
                f"({len(weekly_events)} total · times in {DISPLAY_TIMEZONE})"
            )

            # Build embeds and send in batches of 10 (Discord's per-message limit)
            embeds = [build_event_embed(ev, display_tz) for ev in weekly_events]
            for i in range(0, len(embeds), 10):
                await channel.send(embeds=embeds[i:i + 10])
        else:
            await channel.send("No Medium or High impact events found for this week.")

    except Exception as error:
        print(f"Error fetching weekly events: {error}")
        await channel.send("An error occurred while fetching the events.")


# Function to handle the command and output events for the current day
async def send_daily_events(channel):
    """Send daily events to a channel."""
    try:
        events = await fetch_forex_factory_events()
        display_tz = pytz.timezone(DISPLAY_TIMEZONE)

        # Use DISPLAY_TIMEZONE for "today" so users see events for their local day
        now_local = datetime.now(display_tz)

        # Calculate today's boundaries in display timezone
        today_start_naive = datetime(now_local.year, now_local.month, now_local.day, 0, 0, 0)
        try:
            today_start = display_tz.localize(today_start_naive, is_dst=None)
        except pytz.AmbiguousTimeError:
            today_start = display_tz.localize(today_start_naive, is_dst=False)
        except pytz.NonExistentTimeError:
            today_start = display_tz.localize(today_start_naive, is_dst=True)

        today_end = today_start + timedelta(days=1)

        # Filter events for the current day with specific impact and currency conditions
        daily_events = []
        for event in events:
            try:
                # Parse event date
                event_date = date_parser.parse(event['date'])
                if event_date.tzinfo is None:
                    event_date = pytz.UTC.localize(event_date)

                # Convert to display timezone for comparison
                event_local = event_date.astimezone(display_tz)

                is_today = today_start <= event_local < today_end
                is_high_impact = event['impact'] == "High"
                is_medium_impact_eur_or_usd = (
                    event['impact'] == "Medium" and
                    (event['country'] == "EUR" or event['country'] == "USD")
                )

                if is_today and (is_high_impact or is_medium_impact_eur_or_usd):
                    daily_events.append(event)
            except Exception:
                continue

        if len(daily_events) > 0:
            await channel.send(
                f"📅 **Today's Medium & High Impact Events** "
                f"({len(daily_events)} total · times in {DISPLAY_TIMEZONE})"
            )
            embeds = [build_event_embed(ev, display_tz) for ev in daily_events]
            for i in range(0, len(embeds), 10):
                await channel.send(embeds=embeds[i:i + 10])
        else:
            await channel.send("No Medium or High impact events found for today.")

    except Exception as error:
        print(f"Error fetching daily events: {error}")
        await channel.send("An error occurred while fetching the events.")


# Handle message commands
@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if message.content == "!weeklyevents":
        events = await fetch_forex_factory_events()
        await send_weekly_events(message.channel, events)
    elif message.content == "!dailyevents":
        await send_daily_events(message.channel)
    elif message.content == "!subscribe":
        # Check if user has manage_channels permission
        if not message.author.guild_permissions.manage_channels:
            await message.channel.send("You need 'Manage Channels' permission to use this command.")
            return

        if add_channel_to_config(message.channel.id):
            await message.channel.send(f"This channel has been subscribed to daily forex event updates!")
        else:
            await message.channel.send("This channel is already subscribed.")
    elif message.content == "!unsubscribe":
        # Check if user has manage_channels permission
        if not message.author.guild_permissions.manage_channels:
            await message.channel.send("You need 'Manage Channels' permission to use this command.")
            return

        if remove_channel_from_config(message.channel.id):
            await message.channel.send("This channel has been unsubscribed from daily forex event updates.")
        else:
            await message.channel.send("This channel is not subscribed.")
    elif message.content == "!refresh":
        # Force refresh the cache
        await message.channel.send("Refreshing events data...")
        try:
            events = await fetch_forex_factory_events(force_refresh=True)
            await message.channel.send(f"Successfully refreshed! Found {len(events)} events.")
        except Exception as e:
            await message.channel.send(f"Error refreshing data: {e}")
    elif message.content == "!testalert":
        # Quick visual test of the embed style with a fake event
        display_tz = pytz.timezone(DISPLAY_TIMEZONE)
        fake_event = {
            'title': 'ISM Manufacturing PMI',
            'country': 'USD',
            'date': (datetime.now(pytz.UTC) + timedelta(minutes=5)).isoformat(),
            'impact': 'High',
            'forecast': '50.2',
            'previous': '49.8',
        }
        embed = build_event_embed(
            fake_event, display_tz,
            alert_prefix=f"Occurring in {ALERT_MINUTES_BEFORE} minutes",
        )
        await message.channel.send(embed=embed)

    # Process other commands
    await bot.process_commands(message)


async def send_weekly_events_to_configured_channels(events):
    """Send weekly events only to configured channels"""
    config = load_channel_config()

    if not config["channels"]:
        print("No channels configured for daily broadcasts. Use !subscribe to add channels.")
        return

    for channel_id in config["channels"]:
        try:
            channel = bot.get_channel(channel_id)
            if channel is None:
                print(f"Channel {channel_id} not found, skipping...")
                continue

            # Check if bot has permission to send messages
            permissions = channel.permissions_for(channel.guild.me)
            if permissions.send_messages:
                await send_weekly_events(channel, events)
                print(f"Sent events to channel: {channel.name} ({channel_id})")
            else:
                print(f"No permission to send to channel: {channel_id}")
        except Exception as error:
            print(f"Error sending events to channel {channel_id}: {error}")


# Express server equivalent using Flask
app = Flask(__name__)

@app.route("/")
def home():
    return "Express on Vercel"


def run_flask():
    """Run Flask server in a separate thread"""
    app.run(host='0.0.0.0', port=PORT)


# Main execution
if __name__ == "__main__":
    # Validate BOT_TOKEN
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN environment variable is not set!")
        print("Please create a .env file with BOT_TOKEN=your_discord_bot_token")
        print("Or set the BOT_TOKEN environment variable directly.")
        exit(1)

    # Start Flask server in a separate thread
    flask_thread = Thread(target=run_flask)
    flask_thread.daemon = True
    flask_thread.start()

    print(f"Starting Forex Bot...")
    print(f"Schedule timezone: {TIMEZONE}")
    print(f"Display timezone: {DISPLAY_TIMEZONE}")
    print(f"Cache duration: {CACHE_DURATION_HOURS} hours")

    # Run the Discord bot
    bot.run(BOT_TOKEN)
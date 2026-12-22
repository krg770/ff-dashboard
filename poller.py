"""
Polls every active podcast's RSS feed for new episodes and inserts
them into the episodes table with status='new'. Run this on a
schedule (Windows Task Scheduler -> wsl.exe -d Ubuntu -e ...).

Usage:
    python poller.py
"""
import feedparser
from datetime import datetime, timedelta, timezone
from db import get_conn
import episode_filter
import run_history

# Days an episode stays worth transcribing, by show category.
MAX_AGE_DAYS = {"betting": 5, "fantasy": 7}


def content_week_for(published_at: datetime) -> datetime.date:
    """
    Bucket a publish timestamp into its content week, anchored to the
    Monday of that week. Window: Monday 00:00 through Sunday 10:59am.
    Anything Sunday 11am onward belongs to the *next* week.
    """
    dt = published_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    weekday = dt.weekday()  # Monday=0 ... Sunday=6
    if weekday == 6 and dt.hour >= 11:
        # Sunday after 11am -> belongs to the week that starts tomorrow
        monday = dt.date() + timedelta(days=1)
    else:
        monday = dt.date() - timedelta(days=weekday)
    return monday


def poll_all(podcast_id=None):
    """
    Check every active podcast's feed, or just `podcast_id` when given
    (used by the dev console's per-source "run" button).
    """
    conn = get_conn()
    cur = conn.cursor()

    if podcast_id is not None:
        cur.execute("SELECT id, name, rss_url, category FROM podcasts WHERE active = true AND id = %s", (podcast_id,))
    else:
        cur.execute("SELECT id, name, rss_url, category FROM podcasts WHERE active = true")
    podcasts = cur.fetchall()

    total_new = 0
    for podcast_id, name, rss_url, category in podcasts:
        print(f"Checking {name}...")
        try:
            feed = feedparser.parse(rss_url)
        except Exception as exc:  # one flaky/corrupt feed must not stop the rest of the poll
            print(f"  Could not read this feed ({type(exc).__name__}: {exc}); will retry next run")
            continue

        for entry in feed.entries:
            guid = entry.get("id") or entry.get("link")
            if not guid:
                continue

            cur.execute(
                "SELECT 1 FROM episodes WHERE podcast_id = %s AND guid = %s",
                (podcast_id, guid),
            )
            if cur.fetchone():
                continue  # already seen this episode

            title = entry.get("title", "")
            published_struct = entry.get("published_parsed")
            published_at = (
                datetime(*published_struct[:6], tzinfo=timezone.utc)
                if published_struct
                else datetime.now(timezone.utc)
            )

            audio_url = None
            for link in entry.get("links", []):
                if link.get("type", "").startswith("audio"):
                    audio_url = link.get("href")
                    break

            week = content_week_for(published_at)

            # Moving forward only: a newly added show's feed carries its whole back
            # catalog (hundreds of episodes). Betting talk goes stale within the
            # week, so anything older than the cutoff is recorded as skipped, not queued.
            max_age = MAX_AGE_DAYS.get(category, 7)
            if datetime.now(timezone.utc) - published_at > timedelta(days=max_age):
                cur.execute(
                    """
                    INSERT INTO episodes (podcast_id, guid, title, published_at, audio_url, status, content_week, error_message)
                    VALUES (%s, %s, %s, %s, %s, 'skipped', %s, %s)
                    """,
                    (podcast_id, guid, title, published_at, audio_url, week, f"skipped: older than {max_age} days"),
                )
                continue

            # Several betting shows cover every sport; don't spend an hour of
            # transcription on an episode that is clearly not about the NFL.
            reason = episode_filter.skip_reason(name, category, title)
            if reason:
                cur.execute(
                    """
                    INSERT INTO episodes (podcast_id, guid, title, published_at, audio_url, status, content_week, error_message)
                    VALUES (%s, %s, %s, %s, %s, 'skipped', %s, %s)
                    """,
                    (podcast_id, guid, title, published_at, audio_url, week, reason),
                )
                print(f"  Skipped ({reason}): {title}")
                continue

            cur.execute(
                """
                INSERT INTO episodes (podcast_id, guid, title, published_at, audio_url, status, content_week)
                VALUES (%s, %s, %s, %s, %s, 'new', %s)
                """,
                (podcast_id, guid, title, published_at, audio_url, week),
            )
            total_new += 1
            print(f"  New episode: {title}")

    cur.execute(
        "UPDATE pipeline_status SET last_poll_at = %s, last_poll_new_count = %s WHERE id = 1",
        (datetime.now(timezone.utc), total_new),
    )
    conn.commit()
    run_history.note_episodes_found(cur, conn, total_new)
    cur.close()
    conn.close()
    print(f"Done. {total_new} new episode(s) found.")


if __name__ == "__main__":
    poll_all()

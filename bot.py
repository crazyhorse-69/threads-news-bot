"""
Threads News Bot
----------------
1. Pulls headlines from several news RSS feeds.
2. Finds the most "trending" story (covered by the most outlets, most recent).
3. Asks Claude to write an original, punchy Threads post about it (facts only from the source).
4. Publishes to Threads via the official Threads API, with the source link attached.
5. Remembers what it posted (posted.json) so it never repeats a story.

Env vars:
  THREADS_USER_ID        your Threads user id
  THREADS_ACCESS_TOKEN   long-lived Threads access token
  ANTHROPIC_API_KEY      Claude API key
  CLAUDE_MODEL           optional, default claude-sonnet-5-5
  DRY_RUN=1              optional, print the post instead of publishing
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import anthropic
import feedparser
import requests

FEEDS = [
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://feeds.bbci.co.uk/news/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://feeds.npr.org/1001/rss.xml",
    "https://www.france24.com/en/rss",
    "https://feeds.skynews.com/feeds/rss/world.xml",
]

MAX_AGE_HOURS = 12          # ignore stories older than this
STATE_FILE = Path(__file__).parent / "posted.json"
THREADS_API = "https://graph.threads.net/v1.0"
MAX_CHARS = 500             # Threads text limit

STOPWORDS = set("""
a an the and or but of to in on at for with from by as is are was were be been has have had
it its this that these those after before over under into about amid says said say new will
would could can may might not no than then up down out more most what who why how when where
""".split())


# ---------------------------------------------------------------- news -----
def keywords(title: str) -> set[str]:
    words = re.findall(r"[a-zA-Z][a-zA-Z'-]{2,}", title.lower())
    return {w for w in words if w not in STOPWORDS}


def fetch_stories() -> list[dict]:
    stories = []
    now = time.time()
    for url in FEEDS:
        try:
            feed = feedparser.parse(url, request_headers={"User-Agent": "threads-news-bot/1.0"})
        except Exception as e:  # noqa: BLE001
            print(f"[warn] feed failed {url}: {e}")
            continue
        source = feed.feed.get("title", url)
        for e in feed.entries[:30]:
            ts = e.get("published_parsed") or e.get("updated_parsed")
            published = time.mktime(ts) if ts else now
            if now - published > MAX_AGE_HOURS * 3600:
                continue
            title = (e.get("title") or "").strip()
            if not title:
                continue
            summary = re.sub(r"<[^>]+>", "", e.get("summary", "")).strip()
            stories.append({
                "title": title,
                "summary": summary[:800],
                "link": e.get("link", ""),
                "source": source,
                "published": published,
                "kw": keywords(title),
            })
    print(f"[info] fetched {len(stories)} recent stories from {len(FEEDS)} feeds")
    return stories


def score_stories(stories: list[dict]) -> list[dict]:
    """Trending = how many *other outlets* run a similar headline, plus a recency bonus."""
    now = time.time()
    for s in stories:
        outlets = set()
        for o in stories:
            if o is s or o["source"] == s["source"]:
                continue
            overlap = len(s["kw"] & o["kw"])
            if overlap >= 2:
                outlets.add(o["source"])
        age_h = (now - s["published"]) / 3600
        s["coverage"] = len(outlets)
        s["score"] = len(outlets) * 10 + max(0, MAX_AGE_HOURS - age_h)
    return sorted(stories, key=lambda s: s["score"], reverse=True)


# ---------------------------------------------------------------- state ----
def load_state() -> list[dict]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text() or "[]")
    return []


def save_state(state: list[dict]) -> None:
    STATE_FILE.write_text(json.dumps(state[-300:], indent=2))


def already_posted(story: dict, state: list[dict]) -> bool:
    for p in state:
        if p["link"] == story["link"]:
            return True
        # same topic covered recently (keyword overlap with a post from the last 24h)
        if time.time() - p["ts"] < 24 * 3600 and len(story["kw"] & set(p["kw"])) >= 3:
            return True
    return False


# ---------------------------------------------------------------- writing --
PROMPT = """You write posts for a fast, trustworthy news account on Threads.

Write ONE Threads post about this story:

Headline: {title}
Source: {source}
Summary: {summary}

Rules:
- Use ONLY facts stated above. Never invent numbers, quotes, names or details. If unsure, stay general.
- Open with a strong hook line (breaking-news energy, but no clickbait lies).
- Then 1-3 short lines explaining what happened and why it matters.
- End with a short question to spark replies.
- Plain text, short lines, max 1 emoji, max 1 hashtag. No links (the link is attached separately).
- Under 400 characters total. Write in English.

Return only the post text."""


def write_post(story: dict) -> str:
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5"),
        max_tokens=1024,
        messages=[{"role": "user", "content": PROMPT.format(**story)}],
    )
    text = "".join(getattr(b, "text", "") for b in msg.content if b.type == "text").strip()
    if not text:
        print(f"[warn] Claude returned no text (stop_reason={msg.stop_reason}, "
              f"blocks={[b.type for b in msg.content]})")
    return text[:MAX_CHARS]


def check(r: requests.Response, step: str) -> dict:
    if not r.ok:
        print(f"[error] Threads {step} failed ({r.status_code}): {r.text}")
        r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- threads --
def publish(text: str, link: str) -> str:
    user_id = os.environ["THREADS_USER_ID"]
    token = os.environ["THREADS_ACCESS_TOKEN"]

    params = {"media_type": "TEXT", "text": text, "access_token": token}
    if link:
        params["link_attachment"] = link
    r = requests.post(f"{THREADS_API}/{user_id}/threads", data=params, timeout=30)
    creation_id = check(r, "create")["id"]

    time.sleep(5)  # Meta recommends a short wait before publishing
    r = requests.post(
        f"{THREADS_API}/{user_id}/threads_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=30,
    )
    return check(r, "publish")["id"]


# ---------------------------------------------------------------- main -----
def main() -> int:
    dry = os.getenv("DRY_RUN") == "1"
    state = load_state()
    ranked = score_stories(fetch_stories())
    candidates = [s for s in ranked if not already_posted(s, state)]
    if not candidates:
        print("[info] nothing new to post")
        return 0

    text, story = "", None
    for story in candidates[:3]:  # try up to 3 stories if Claude returns nothing
        print(f"[info] picked ({story['coverage']} outlets): {story['title']} — {story['source']}")
        text = write_post(story)
        if text:
            break
    if not text:
        print("[error] could not write a post for any story")
        return 1
    print("----- POST -----\n" + text + f"\n[link] {story['link']}\n----------------")

    if dry:
        print("[info] DRY_RUN=1, not publishing")
        return 0

    post_id = publish(text, story["link"])
    print(f"[info] published post {post_id}")
    state.append({
        "link": story["link"],
        "title": story["title"],
        "kw": sorted(story["kw"]),
        "ts": time.time(),
        "post_id": post_id,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())

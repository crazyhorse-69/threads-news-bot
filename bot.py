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
    # debate-friendly topics: tech, AI, money, sport, culture
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://www.theguardian.com/technology/rss",
    "https://www.theverge.com/rss/index.xml",
    "https://techcrunch.com/feed/",
    "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
    "https://feeds.bbci.co.uk/sport/rss.xml",
    "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml",
]

# Stories with these words spark opinions and replies -> boosted
DEBATE_WORDS = set("""
ai chatgpt openai anthropic claude google apple iphone microsoft meta tesla musk spacex nvidia
amazon netflix tiktok youtube spotify robot robots jobs job salary salaries wages layoffs
hiring remote work office rent housing prices price inflation taxes tax billionaire
billionaires crypto bitcoin ban banned bans law study scientists school students university
college phone phones social media kids sleep coffee diet health climate electric car cars
nfl nba fifa football soccer olympics messi ronaldo lebron oscars grammys movie film
music album taylor swift streaming games gaming nintendo playstation xbox privacy
""".split())

# Tragedies get views but few follows/replies -> pushed down
TRAGEDY_WORDS = set("""
killed kills killing dead death deaths die dies died shooting shot gunman stabbing stabbed
murder murdered attack attacks bombing bomb massacre victims victim injured wounded crash
injuring injures blast blasts explosion explosions explosive explosives deadly survivors
survivor fire fires earthquake flood floods disaster tragedy hostage hostages funeral mourn
""".split())

# Capitalised words that don't identify a story on their own
COMMON_NAMES = set("""
the a an breaking live watch video how why what who new after us uk eu un
monda tuesd wedne thurs frida satur sunda januar februa march april may june july august
septem octobe novemb decemb mr mrs ms dr
""".split())
COMMON_NAMES |= {w[:5] for w in COMMON_NAMES}

FRESH_HOURS = 2   # only stories younger than this may be called "BREAKING"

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
def names(title: str, summary: str = "") -> set[str]:
    """Proper nouns (places, people, companies), cut to 5 letters so Serbia == Serbian.
    The first word of each sentence is skipped (it's capitalised anyway), and Title-Case
    headlines (NYT style) are ignored because every word is capitalised there."""
    words = re.findall(r"[A-Za-z][a-zA-Z'-]+", title)
    title_case = words and sum(w[0].isupper() for w in words) / len(words) > 0.6
    texts = ([] if title_case else [title]) + [summary]
    out = set()
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            toks = re.findall(r"[A-Za-z][a-zA-Z'’-]+", sentence)
            for w in toks[1:]:
                if w[0].isupper() and len(w) > 2:
                    w = re.sub(r"['’]s$", "", w.lower())
                    if w[:5] not in COMMON_NAMES and w not in STOPWORDS:
                        out.add(w[:5])
    return out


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
                "names": names(title, summary),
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
        text_words = keywords(s["title"] + " " + s["summary"])
        debate = len(text_words & DEBATE_WORDS)
        tragedy = len(text_words & TRAGEDY_WORDS)
        s["coverage"] = len(outlets)
        s["age_h"] = age_h
        s["score"] = (
            min(len(outlets), 4) * 6          # trending across outlets (capped)
            + min(debate, 3) * 8              # sparks opinions
            - min(tragedy, 2) * 12            # tragedies pushed down
            + max(0, MAX_AGE_HOURS - age_h)   # freshness
        )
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
        age = time.time() - p["ts"]
        if age > 48 * 3600:
            continue
        shared_kw = len(story["kw"] & set(p["kw"]))
        p_names = set(p.get("names") or names(p.get("title", "")))
        shared_names = story["names"] & p_names
        # same story/topic in the last 48h: same people/places, or very similar headline
        if shared_kw >= 3 or (shared_names and shared_kw >= 1) or len(shared_names) >= 2:
            return True
        # in the last 24h, any shared place/person is enough (stops 5 posts on one event)
        if age < 24 * 3600 and shared_names:
            return True
    return False


# ---------------------------------------------------------------- writing --
PROMPT = """You write for @theaskdaily on Threads: an account that turns the day's news into
one sharp question people can't resist answering.

Story:
Headline: {title}
Source: {source}
Summary: {summary}
Published: {age} ago

Write ONE Threads post in this format:
1. FIRST LINE = the question. An opinion question with no right answer that almost anyone
   can reply to in a few words (e.g. "Would you...", "Is it fair that...", "Should..."). Not trivia,
   not a yes/no about facts. Make it specific to this story, not generic.
2. Blank line, then 1-3 short lines of context: what happened, in plain words.
3. Optionally a last short line inviting replies (vary it, don't always use the same phrase).

Rules:
- Use ONLY facts stated above. Never invent numbers, quotes, names or details. If unsure, stay general.
- {breaking_rule}
- If the story involves deaths or violence, keep the question respectful and serious; never flippant.
- Plain text, short lines, max 1 emoji, exactly 1 hashtag as a topic tag at the very end.
- No links (the link is attached separately).
- Under 400 characters total. Write in English.

Return only the post text."""


def prompt_for(story: dict) -> str:
    age_h = story.get("age_h", 99)
    age = f"{int(age_h * 60)} minutes" if age_h < 1 else f"{age_h:.0f} hours"
    if age_h < FRESH_HOURS:
        rule = 'This is fresh news: you MAY put "BREAKING:" at the start of the context line.'
    else:
        rule = 'This is NOT fresh: never use "BREAKING", "JUST IN" or similar urgency words.'
    return PROMPT.format(age=age, breaking_rule=rule, **story)


def write_post(story: dict) -> str:
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5"),
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt_for(story)}],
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
        "names": sorted(story["names"]),
        "ts": time.time(),
        "post_id": post_id,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())

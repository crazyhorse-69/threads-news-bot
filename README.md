# Threads News Bot

Posts the most-covered breaking news story to Threads every ~2 hours, with an original hook written by Claude and the source link attached. Runs free on GitHub Actions.

## How it picks stories
- Reads ~9 major news RSS feeds (BBC, Guardian, NYT, Al Jazeera, NPR, France 24, Sky).
- A story is "trending" when several different outlets run a similar headline. Fresher stories win ties.
- Never reposts the same link, or the same topic within 24h (tracked in `posted.json`).

## Setup (about 15 minutes)

1. **Create a Threads app**: go to developers.facebook.com → Create app → use case "Access the Threads API". Add permissions `threads_basic` and `threads_content_publish`. Add your Threads account as a tester and accept the invite in Threads (Settings → Account → Website permissions).
2. **Get a token**: in the app dashboard, generate a user token, then exchange it for a **long-lived token** (valid 60 days). Note your **Threads user ID** (call `https://graph.threads.net/v1.0/me?access_token=YOUR_TOKEN`).
3. **Get a Claude API key** at console.anthropic.com.
4. **Push this folder to a new GitHub repo** (private is fine).
5. In the repo: Settings → Secrets and variables → Actions → add:
   - `THREADS_USER_ID`
   - `THREADS_ACCESS_TOKEN`
   - `ANTHROPIC_API_KEY`
6. Go to the **Actions** tab → "Post to Threads" → **Run workflow** to test. After that it runs by itself.

## Test locally without posting
```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...
DRY_RUN=1 python bot.py
```

## Customize
- **Frequency**: edit the `cron` line in `.github/workflows/post.yml`.
- **Sources**: edit `FEEDS` in `bot.py` (any RSS feed works: tech, finance, sports, local news…).
- **Voice/style**: edit `PROMPT` in `bot.py`.
- **Language**: change "Write in English" in the prompt (e.g. "Write in French").

## Keep it running
- **Token expiry**: long-lived tokens last 60 days. Refresh before then:
  `https://graph.threads.net/refresh_access_token?grant_type=th_refresh_token&access_token=CURRENT_TOKEN`
  and paste the new token into the GitHub secret.
- GitHub pauses scheduled workflows after 60 days with no repo activity; the bot's own commits to `posted.json` keep it active.
- Cost: ~12 posts/day on Claude Sonnet is a few cents a day.

## Growth tips
- Reply to comments yourself in the first hour; Threads rewards conversation.
- Label the account as automated/news in your bio — it builds trust and keeps you clear of Meta's spam rules.

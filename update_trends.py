#!/usr/bin/env python3
"""Daily updater for the Kijamii Saudi Radar. Runs inside GitHub Actions."""
import json, os, re, sys, time, urllib.request, urllib.error, urllib.parse, xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from html import unescape
from email.utils import parsedate_to_datetime

# pytrends is optional — install via: pip install pytrends --break-system-packages
try:
    from pytrends.request import TrendReq as _TrendReq
    HAS_PYTRENDS = True
except ImportError:
    HAS_PYTRENDS = False

RIYADH = timezone(timedelta(hours=3))
NOW = datetime.now(RIYADH)
DAY_KEY = NOW.strftime("%Y-%m-%d")
DAY_LABEL = NOW.strftime("%a %d %b")
# The site refreshes hourly, so the banner has to carry the hour — a date-only
# stamp makes a 1-hour-old page and a 23-hour-old page look identical.
BANNER = NOW.strftime("%A, %d %B %Y · %H:%M") + " KSA"
NEWS_DATE = NOW.strftime("%d %b %Y")

# Keys that change on their own and must not count as "the content changed".
# lastUpdated is the stamp itself; _apify is scheduling bookkeeping.
VOLATILE_KEYS = ("lastUpdated", "lastUpdatedISO", "_apify")


def content_fingerprint(data):
    """Stable serialisation of everything a reader would actually see."""
    return json.dumps({k: v for k, v in data.items() if k not in VOLATILE_KEYS},
                      sort_keys=True, ensure_ascii=False)


UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"}
RANK_BONUS = {1: 10, 2: 8, 3: 6, 4: 4, 5: 3}
STREAK_DAYS = 3
STREAK_BONUS = 5

CYRILLIC = re.compile("[\\u0400-\\u04FF]")
ARABIC  = re.compile("[\\u0600-\\u06FF]")
PHONE   = re.compile(r"\d{7,}")

TIKTOK_GENERIC = {
    "fyp","foryou","foryoupage","foryourpage","viral","trending","duet","stitch",
    "meme","funny","tiktok","follow","like","explore","reels","shorts","goviral",
    "comedy","pov","fypage","explore","خليجي","للجميع","اكسبلور","ترند",
}

CATS = [
    # Before Football: Saudi Google carries many South Asian cricket searches,
    # and " vs " would otherwise file them all under Football.
    ("Cricket", ["cricket","wicket","innings","t20","odi ","ipl","test match","century",
                 "fifty","bowler","batter","كريكيت"]),
    ("Football", ["الاتحاد","الهلال","النصر","الاهلي","الحزم","برشلونة","ريال","ليفربول",
                  "تشيلسي","روما","نيوكاسل","فولهام","الدوري","مباراة","هدف","لاعب",
                  "سانشيز","الونسو","بيدرو","اربيلوا","مارتينيلي","بالمر","رافينها",
                  # Google Trends returns fixtures and club/player names, often in
                  # Latin script — " vs " alone catches most of them.
                  " vs ", "منتخب","كرة","مدريد","madrid","barcelona",
                  "liverpool","chelsea","arsenal","juventus","milan","psg","uefa",
                  "الكلاسيكو","ديربي","كأس","دوري"]),
    ("Politics / Diplomacy", ["محمد_بن_سلمان","الملك","الامير","الرييس","وزير","قمة","زياره",
                              "سوريا","اليمن","فلسطين","ايران","باريس","دبلوماسي",
                              "ولي عهد","ولي العهد","مرسوم","مجلس الوزراء"]),
    ("Education", ["مدارس","الدراسه","الطلاب","الجامعه","المعلم","التعليم"]),
    ("Esports", ["الرياضات_الالكترونيه","الرياضات الالكترونيه","EWC","قيمرز","الالكترونيه"]),
    ("Security", ["البحر الاحمر","هجوم","عسكري","الحوثي","صاروخ","امن"]),
    ("Finance / Royalty", ["الوليد","بن طلال","اسهم","الاقتصاد","استثمار","صندوق",
                           "النفط","نفط","أنابيب","انابيب","الخام","أرامكو","ارامكو",
                           "برميل","الطاقة","تداول","ريال سعودي"]),
    ("Culture / Society", ["خواطر","رمضان","العيد","فن","حفل","مهرجان","الوطني",
                           "اليوم_الوطني","التأسيس","التاسيس","موسم","الرياض_سيزون",
                           "تراث","الهجن","قهوة","عرضه"]),
]


def get(url, timeout=45):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def categorize(text):
    # Lowercased so Latin-script terms match too — Google Trends returns plenty
    # of them ("deportivo vs real madrid"), and they were all landing in General.
    t = (text or "").lower()
    for cat, keys in CATS:
        if any(k.lower() in t for k in keys):
            return cat
    return "General"


def is_spam(t):
    if CYRILLIC.search(t) and ARABIC.search(t):
        return True
    if PHONE.search(t):
        return True
    if len(t) < 2 or len(t) > 60:
        return True
    return False


class TrendScrapeError(RuntimeError):
    """getdaytrends could not be fetched or parsed this run."""


def scrape_trends(attempts=3):
    """Scrape X/Twitter Saudi trends. Raises TrendScrapeError so the caller can
    keep the previous reading rather than losing the whole run — at 24 runs a
    day a transient blip must not take the site's news refresh down with it."""
    html = None
    for n in range(1, attempts + 1):
        try:
            html = get("https://getdaytrends.com/saudi-arabia/")
            break
        except Exception as e:
            print(f"  getdaytrends attempt {n}/{attempts} failed: "
                  f"{type(e).__name__}: {str(e)[:70]}", file=sys.stderr)
            if n < attempts:
                time.sleep(5 * n)
    if html is None:
        raise TrendScrapeError(f"getdaytrends unreachable after {attempts} attempts")
    raw = re.findall(
        r'<a[^>]+href="/[a-z\-]+/trend/[^"]*"[^>]*>(.*?)</a>', html, re.S | re.I)
    trends, seen = [], set()
    for r in raw:
        t = unescape(re.sub(r"<[^>]+>", "", r)).strip()
        if not t or t in seen or is_spam(t):
            continue
        seen.add(t)
        trends.append(t)

    tags = []
    for m in re.finditer(
            r'<a[^>]+href="/[a-z\-]+/trend/[^"]*"[^>]*>\s*(#[^<]{2,60}?)\s*</a>'
            r'.{0,400}?<td[^>]*>\s*([\d,]{2,})\s*</td>', html, re.S | re.I):
        txt = unescape(m.group(1)).strip()
        try:
            sc = int(m.group(2).replace(",", ""))
        except ValueError:
            continue
        if is_spam(txt) or any(t["text"] == txt for t in tags):
            continue
        tags.append({"text": txt, "score": sc})
        if len(tags) >= 5:
            break

    if len(tags) < 3:
        hs = [t for t in trends if t.startswith("#")][:5]
        tags = [{"text": h, "score": 100 - i * 12} for i, h in enumerate(hs)]
        print(f"  hashtag volumes unparsed ({len(tags)} ranked from trends)",
              file=sys.stderr)

    if len(trends) < 10:
        print("=== PARSE FAILED - anchor sample ===", file=sys.stderr)
        for a in re.findall(r"<a[^>]+href=\"[^\"]*trend[^\"]*\"[^>]*>.{0,80}", html,
                            re.S | re.I)[:15]:
            print("  " + a.replace("\n", " "), file=sys.stderr)
        print(f"=== html length: {len(html)} ===", file=sys.stderr)
        raise TrendScrapeError(f"only {len(trends)} trends parsed "
                               f"(html length {len(html)})")
    return trends[:20], tags


def score(trends, prev_days):
    recent = [k for k in sorted(prev_days.keys()) if k < DAY_KEY][-(STREAK_DAYS - 1):]
    out, streaks = [], []
    for i, t in enumerate(trends, 1):
        pts = 4 + RANK_BONUS.get(i, 2 if i <= 10 else 0)
        run = 1
        for dk in reversed(recent):
            if any(x["text"] == t for x in prev_days[dk]["trends"]):
                run += 1
            else:
                break
        if run >= STREAK_DAYS:
            pts += STREAK_BONUS
            streaks.append((t, run))
        out.append({"rank": i, "text": t, "cat": categorize(t), "pts": pts})
    return out, streaks


def build_signals(trends):
    groups = {}
    for t in trends:
        groups.setdefault(categorize(t), []).append(t)
    icons = {"Football": "⚽", "Politics / Diplomacy": "🏛️", "Education": "📚",
             "Esports": "🎮", "Security": "🌊", "Finance / Royalty": "💰",
             "Culture / Society": "🎭", "General": "📌"}
    sigs = sorted(groups.items(), key=lambda kv: -len(kv[1]))[:5]
    return [{"icon": icons.get(k, "📌"), "label": f"{k} ({len(v)})",
             "items": " · ".join(v[:10])} for k, v in sigs]


# ── News feeds ─────────────────────────────────────────────────────────────────
GNEWS_EN = "https://news.google.com/rss/search?q={}&hl=en-US&gl=US&ceid=US:en"
GNEWS_AR = "https://news.google.com/rss/search?q={}&hl=ar&gl=SA&ceid=SA:ar"


def ar(q):
    # quote_plus encodes spaces as + and Arabic chars as %XX — what Google News expects
    return GNEWS_AR.format(urllib.parse.quote_plus(q))


def en(q):
    return GNEWS_EN.format(q)


# 10 slots reserved for English, 10 for Arabic — 20 items per section
EN_QUOTA = 10
AR_QUOTA = 10

DOMESTIC_EN = [
    en("Saudi+Arabia+when:2d"),
    en("site:arabnews.com+Saudi"),
    "https://www.arabnews.com/rss.xml",
    en("site:saudigazette.com.sa+Saudi"),
]

DOMESTIC_AR = [
    ar("المملكة العربية السعودية"),       # Saudi Arabia
    ar("السعودية اليوم"),                  # Saudi today
    ar("أخبار السعودية"),                  # Saudi news
    "https://www.alarabiya.net/tools/rss/section/saudi-arabia",
    "https://www.spa.gov.sa/rss/latest-news",
    "https://www.okaz.com.sa/rss/",
]

REGIONAL_EN = [
    en("Saudi+Arabia+Middle+East+when:3d"),
    en("site:alarabiya.net+Saudi"),
    "https://english.alarabiya.net/tools/rss/section/middle-east",
    en("site:middleeasteye.net+Saudi"),
]

REGIONAL_AR = [
    ar("السعودية الشرق الأوسط"),          # Saudi Arabia Middle East
    ar("محمد بن سلمان"),                   # MBS
    ar("الخليج العربي السعودية"),          # Gulf + Saudi
    "https://www.alarabiya.net/tools/rss/section/middle-east",
    "https://aawsat.com/feed",
]


def news_tag(text):
    t = text.lower()
    # Arabic: split into exact tokens so "هدف" doesn't fire inside "استهدفت"
    ar_tokens = set(re.split(r'[\s\،,\.؟\?!\-:]+', text))

    checks = [
        # Security FIRST — must outrank sports to catch military/geopolitical stories
        ("security", ["attack","missile","strike","military","security","drone",
                      "iran","tehran","weapon","war","bomb","nuclear","sanction"],
                     ["هجوم","صاروخ","عسكري","أمن","حوثي","دفاع","إيران",
                      "طهران","قواعد","استهداف","ضربة","سلاح","حرب","نووي"]),
        ("sports",   ["football","match","league","cup","club","goal","player",
                      "stadium","transfer","coach","referee"],
                     ["كرة","دوري","مباراة","ملعب","لاعب","بطولة","فريق",
                      "مدرب","تدريب","انتقال"]),
        ("economy",  ["billion","investment","fund","economy","trade","oil",
                      "deal","port","gdp","budget","inflation","revenue"],
                     ["استثمار","اقتصاد","نفط","صندوق","تجارة","ميناء",
                      "مليار","أسهم","ميزانية","إيرادات"]),
        ("education",["school","student","universit","educat","curriculum"],
                     ["مدرسة","طالب","جامعة","تعليم","دراسة","مناهج"]),
        ("tourism",  ["tourism","hotel","visitor","travel","resort","entertain"],
                     ["سياحة","فندق","سفر","زائر","منتجع","ترفيه"]),
        ("culture",  ["art","music","film","heritage","cultur","festival","cinema"],
                     ["فن","موسيقى","فيلم","تراث","مهرجان","ثقافة","سينما"]),
        ("housing",  ["housing","real estate","property","construction","neom"],
                     ["إسكان","عقار","بناء","مسكن","نيوم"]),
    ]

    for tag, en_keys, ar_keys in checks:
        if any(re.search(r'\b' + re.escape(k) + r'\b', t) for k in en_keys):
            return tag
        if any(k in ar_tokens for k in ar_keys):
            return tag
    return "politics"


def parse_feed(url, limit):
    try:
        root = ET.fromstring(get(url, timeout=30))
    except Exception as e:
        print(f"  feed miss: {type(e).__name__} - {str(e)[:60]}", file=sys.stderr)
        return []

    items = []
    for it in root.iter("item"):
        title = unescape((it.findtext("title") or "").strip())
        link  = (it.findtext("link") or "").strip()
        desc  = unescape(re.sub(r"<[^>]+>", " ", it.findtext("description") or "")).strip()
        desc  = re.sub(r"\s{2,}", " ", desc)
        pub   = (it.findtext("pubDate") or "")[5:16].strip()

        src = it.findtext("{http://search.yahoo.com/mrss/}source") or it.findtext("source")
        if not src and " - " in title:
            title, _, src = title.rpartition(" - ")
        src = (src or "News").strip()[:24]

        if not title or not link or len(title) < 5:
            continue
        if any(x["headline"] == title for x in items):
            continue
        items.append({"headline": title,
                      "summary": desc[:260] or title,
                      "source": src, "date": pub or NEWS_DATE,
                      "tag": news_tag(title + " " + desc), "url": link})
        if len(items) >= limit:
            break
    return items


def pull_from(feeds, quota, seen):
    """Collect up to `quota` unique items from a feed list, skipping seen headlines."""
    collected = []
    for url in feeds:
        if len(collected) >= quota:
            break
        for item in parse_feed(url, quota):
            if item["headline"] not in seen:
                seen.add(item["headline"])
                collected.append(item)
                if len(collected) >= quota:
                    break
    return collected


def fetch_news_bilingual(en_feeds, ar_feeds, en_quota, ar_quota, label):
    """
    Pull EN_QUOTA items from English feeds and AR_QUOTA from Arabic feeds.
    If Arabic feeds fall short, backfill from English to hit the total.
    """
    seen = set()
    en_items = pull_from(en_feeds, en_quota, seen)
    ar_items = pull_from(ar_feeds, ar_quota, seen)

    total = en_quota + ar_quota
    shortfall = total - len(en_items) - len(ar_items)
    if shortfall > 0:
        # Arabic feeds came up short — backfill from English
        extra = pull_from(en_feeds, shortfall, seen)
        en_items.extend(extra)

    merged = en_items + ar_items
    print(f"  {label}: {len(en_items)} EN + {len(ar_items)} AR = {len(merged)} items")
    return merged


GOOGLE_TRENDS_SA = "https://trends.google.com/trends/trendingsearches/daily/rss?geo=SA"


def scrape_google_trends_sa():
    """Google Trends Saudi Arabia – stable official RSS. Returns Arabic topics only."""
    results = []
    try:
        root = ET.fromstring(get(GOOGLE_TRENDS_SA, timeout=20))
        for it in root.iter("item"):
            title = unescape((it.findtext("title") or "").strip())
            # grab traffic volume from ht:approx_traffic
            traffic_raw = it.findtext("{https://trends.google.com/trends/trendingsearches/daily}approx_traffic") or "0"
            traffic = int(traffic_raw.replace(",","").replace("+","") or 0)
            if not title or not ARABIC.search(title):
                continue
            if is_spam(title):
                continue
            low = title.lstrip("#").lower()
            if low in TIKTOK_GENERIC:
                continue
            results.append({"text": title, "count": traffic,
                            "cat": categorize(title), "source": "google"})
            if len(results) >= 15:
                break
        print(f"  Google Trends SA: {len(results)} Arabic topics")
    except Exception as e:
        print(f"  Google Trends SA miss: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)
    return results


# ── AI brief ──────────────────────────────────────────────────────────────────
# One line per trend explaining what it actually refers to, so the dashboard is
# readable by somebody who does not already follow Saudi X.
#
# Deliberately knowledge-only: no news lookup, no web search. That plays to what
# the model is genuinely reliable at here — reading the Arabic, expanding the
# hashtag, naming the clubs and people involved — and away from what it cannot
# know, which is what broke in the last few hours. The prompt therefore asks for
# a confidence level and explicitly permits "I cannot tell", and the UI marks
# anything low-confidence rather than presenting every line as fact.
#
# Cost is controlled by caching, not by model choice: a brief is written once per
# trend and reused for as long as that trend keeps appearing, so a typical hourly
# run sends only the two or three terms that are actually new.
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
BRIEF_MODEL = (os.environ.get("BRIEF_MODEL") or "").strip() or "claude-opus-5"
# Re-brief a term after this long in case the story behind it has moved on.
BRIEF_MAX_AGE_DAYS = int(os.environ.get("BRIEF_MAX_AGE_DAYS", "7"))
# Hard ceiling on how many new terms one run will pay to explain.
BRIEF_BATCH_CAP = int(os.environ.get("BRIEF_BATCH_CAP", "30"))

BRIEF_SYSTEM = """You explain Saudi Arabian social media trends to media and \
marketing professionals who do not read Arabic and do not follow Saudi culture \
closely.

For each term you are given, write one or two plain-English sentences saying \
what it most likely refers to and why people would be posting about it.

Ground rules:
- Translate or transliterate the Arabic, and expand hashtags into readable words.
- Name the clubs, people, places or institutions involved when you recognise \
them, and say briefly who or what they are.
- You have NO access to current news. Do not invent a specific recent event, \
score, death, announcement or incident. If a term clearly points at something \
that happened recently, describe the KIND of event it indicates and set \
confidence to "low".
- If you genuinely cannot tell, say so plainly in the summary and use \
confidence "low". A frank "this appears to be a viral hashtag whose subject is \
not clear from the words alone" is far more useful than a confident guess.
- confidence: "high" only for durable, well-known subjects (a major club, a \
city, a public figure, a recurring national event). "medium" where the words \
are readable and the topic is clear but the specific occasion is not. "low" \
for anything you are reconstructing or guessing at.
- No preamble, no hedging phrases like "it appears that" in the summary itself \
— the confidence field carries the uncertainty."""


def _brief_key(term):
    return term.strip()


def briefs_due(data, terms):
    """Terms that have no usable cached brief yet."""
    cache = data.get("briefs") or {}
    due = []
    for t in terms:
        k = _brief_key(t)
        entry = cache.get(k)
        if not entry or not entry.get("summary"):
            due.append(t)
            continue
        try:
            age = (NOW - datetime.fromisoformat(entry["at"])).days
        except Exception:
            due.append(t)
            continue
        if age >= BRIEF_MAX_AGE_DAYS:
            due.append(t)
    return due[:BRIEF_BATCH_CAP]


def fetch_briefs(terms, context_terms):
    """One batched call for every term that needs explaining. Returns {} on any
    failure — a brief is a nice-to-have and must never take the run down."""
    if not terms:
        return {}
    if not ANTHROPIC_KEY:
        print("  Brief: ANTHROPIC_API_KEY not set — skipping (site still builds)")
        return {}
    try:
        import anthropic
    except ImportError:
        print("  Brief: anthropic SDK not installed — skipping", file=sys.stderr)
        return {}

    listed = "\n".join("- " + t for t in terms)
    alongside = ", ".join(context_terms[:20]) or "(none)"
    prompt = (f"Explain these {len(terms)} Saudi trending terms.\n\n{listed}\n\n"
              f"For context, the full trending board right now is: {alongside}\n"
              f"Today is {NOW:%d %B %Y}. Return one entry per term, in the same order.")

    schema = {
        "type": "object",
        "properties": {
            "briefs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "term": {"type": "string"},
                        "english": {"type": "string",
                                    "description": "The term translated or transliterated."},
                        "summary": {"type": "string",
                                    "description": "One or two sentences on what it refers to."},
                        "kind": {"type": "string",
                                 "enum": ["sport", "news", "politics", "religion",
                                          "entertainment", "business", "social", "other"]},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    },
                    "required": ["term", "english", "summary", "kind", "confidence"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["briefs"],
        "additionalProperties": False,
    }

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)
        resp = client.messages.create(
            model=BRIEF_MODEL,
            max_tokens=16000,
            system=BRIEF_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
    except Exception as e:
        print(f"  Brief: API call failed — {type(e).__name__}: {str(e)[:120]}",
              file=sys.stderr)
        return {}

    if getattr(resp, "stop_reason", None) == "refusal":
        print("  Brief: model declined this batch — skipping", file=sys.stderr)
        return {}

    try:
        text = next(b.text for b in resp.content if b.type == "text")
        rows = json.loads(text)["briefs"]
    except Exception as e:
        print(f"  Brief: unreadable response — {type(e).__name__}", file=sys.stderr)
        return {}

    out = {}
    for r in rows:
        term = (r.get("term") or "").strip()
        if not term or not r.get("summary"):
            continue
        out[_brief_key(term)] = {
            "english": r.get("english", ""),
            "summary": r["summary"],
            "kind": r.get("kind", "other"),
            "confidence": r.get("confidence", "low"),
            "at": NOW.isoformat(),
        }
    usage = getattr(resp, "usage", None)
    if usage:
        print(f"  Brief: {len(out)} written "
              f"({usage.input_tokens} in / {usage.output_tokens} out tokens)")
    return out


# ── Apify ─────────────────────────────────────────────────────────────────────
# Apify scrapes from its own infrastructure, not GitHub's, so TikTok and Google
# do not block it. This is the primary source for both tabs; the hand-pasted
# JSON files and the direct scrapers are fallbacks behind it.
APIFY_API   = "https://api.apify.com/v2"
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()
# `or` (not a get() default) — GitHub Actions passes "" for an unset repo var,
# which would otherwise blank the actor id out.
# TikTok: clockworks is the established TikTok scraper on Apify, 4.8★, and reads
# Creative Center hashtag trends directly.
APIFY_TIKTOK_ACTOR = (os.environ.get("APIFY_TIKTOK_ACTOR") or "").strip() \
                     or "clockworks~tiktok-trends-scraper"
# Google: every "trending now by country" actor on Apify is new and unrated —
# Apify's own 3.7★ actor only does keyword comparison, not trending-by-country.
# This one has clear input/output and costs ~$0.025 a run. Swap it with the
# APIFY_GOOGLE_ACTOR repo variable if a better one appears.
APIFY_GOOGLE_ACTOR = (os.environ.get("APIFY_GOOGLE_ACTOR") or "").strip() \
                     or "automation-lab~google-trends-scraper"
# Reuse a successful Apify run younger than this instead of paying for a new one.
# Raise the cadence by LOWERING this (e.g. 6 = four Apify pulls a day); it is read
# from the APIFY_MAX_AGE_HOURS repo variable so cost is tuned without a code change.
APIFY_MAX_AGE_H = int(os.environ.get("APIFY_MAX_AGE_HOURS", "20"))
# After a FAILED attempt, wait this long before paying to try again. Without this
# a source that never succeeds is retried on every single run — harmless at 3 runs
# a day, but 24 wasted actor starts a day once the schedule goes hourly.
APIFY_RETRY_H = int(os.environ.get("APIFY_RETRY_HOURS", "6"))
# How long to wait for an Apify run before giving up. GitHub jobs allow far more
# than the 300s cap that run-sync imposes, and a TikTok scrape can exceed it.
APIFY_RUN_BUDGET_S = int(os.environ.get("APIFY_RUN_BUDGET_SECONDS", "420"))


def _json_req(url, payload=None, timeout=90, method=None):
    body = json.dumps(payload).encode() if payload is not None else None
    hdrs = dict(UA)
    hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs,
                                 method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore") or "null")
    except urllib.error.HTTPError as e:
        # Apify puts the real reason in the body — "insufficient credit",
        # "actor requires rental", "invalid input". Without this it surfaces as
        # a bare "HTTP Error 402" and tells us nothing.
        try:
            detail = e.read().decode("utf-8", "ignore")[:400]
        except Exception:
            detail = ""
        raise RuntimeError(f"HTTP {e.code} — {detail or e.reason}") from None


def apify_items(actor, run_input, label):
    """
    Run `actor` with OUR input and return its dataset items.

    Deliberately does NOT reuse the account's last successful run: that run may
    have been a demo or a manual test with completely different settings, and
    reading it silently returns the wrong country's data. Throttling is handled
    by apify_due() against a timestamp we record in data.json instead.
    """
    if not APIFY_TOKEN:
        print(f"  Apify {label}: APIFY_TOKEN not set — skipping")
        return []

    # Start the run asynchronously and poll. run-sync-get-dataset-items is capped
    # at 300s by Apify and a TikTok scrape can exceed that — a timeout there looks
    # identical to "no data", which is how a silent TikTok failure went unnoticed.
    try:
        started = _json_req(f"{APIFY_API}/acts/{actor}/runs?token={APIFY_TOKEN}",
                            payload=run_input, timeout=60)
        run = (started or {}).get("data") or {}
        run_id = run.get("id")
        if not run_id:
            print(f"  Apify {label}: no run id returned — {str(started)[:200]}", file=sys.stderr)
            return []
        print(f"  Apify {label} ({actor}): run {run_id} started")
    except Exception as e:
        print(f"  Apify {label} could not start: {e}", file=sys.stderr)
        return []

    deadline = time.time() + APIFY_RUN_BUDGET_S
    status = "READY"
    while time.time() < deadline:
        time.sleep(6)
        try:
            info = _json_req(f"{APIFY_API}/actor-runs/{run_id}?token={APIFY_TOKEN}", timeout=40)
            status = ((info or {}).get("data") or {}).get("status", "")
        except Exception as e:
            print(f"  Apify {label} poll error: {e}", file=sys.stderr)
            continue
        if status in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break

    if status != "SUCCEEDED":
        print(f"  Apify {label}: run ended as {status or 'UNKNOWN'} "
              f"(budget {APIFY_RUN_BUDGET_S}s). Open the run in the Apify console "
              f"for the reason: https://console.apify.com/actors/runs/{run_id}",
              file=sys.stderr)
        return []

    try:
        items = _json_req(
            f"{APIFY_API}/actor-runs/{run_id}/dataset/items?token={APIFY_TOKEN}",
            timeout=90) or []
    except Exception as e:
        print(f"  Apify {label} could not read dataset: {e}", file=sys.stderr)
        return []

    print(f"  Apify {label}: {len(items)} items returned")
    if not items:
        print(f"  Apify {label}: run SUCCEEDED but the dataset is empty — the input "
              f"is probably wrong for this actor. Run: "
              f"https://console.apify.com/actors/runs/{run_id}", file=sys.stderr)
    return items


def _hours_since(data, key):
    """Hours since the timestamp stored under _apify[key], or None if unusable."""
    ts = (data.get("_apify") or {}).get(key)
    if not ts:
        return None
    try:
        return (NOW - datetime.fromisoformat(ts)).total_seconds() / 3600.0
    except Exception:
        return None


def apify_due(data, key):
    """True when we should spend an Apify run on `key` now.

    Two separate clocks: a success is reused for APIFY_MAX_AGE_H, and a failed
    attempt is backed off for APIFY_RETRY_H so a permanently broken source costs
    at most a handful of runs a day instead of one per schedule tick."""
    ok = _hours_since(data, key)
    if ok is not None and ok < APIFY_MAX_AGE_H:
        print(f"  Apify {key}: last pull {ok:.1f}h ago — reusing stored data (no charge)")
        return False

    tried = _hours_since(data, key + ":tried")
    if tried is not None and tried < APIFY_RETRY_H:
        print(f"  Apify {key}: last attempt failed {tried:.1f}h ago — "
              f"backing off for {APIFY_RETRY_H}h (no charge)")
        return False
    return True


def apify_fresh(data, key):
    """True when a successful Apify pull is still inside its reuse window.

    The hand-pasted fallback files stay valid for 30 days, so without this an old
    paste would overwrite good Apify data on every hourly run."""
    ok = _hours_since(data, key)
    return ok is not None and ok < APIFY_MAX_AGE_H


def apify_mark(data, key):
    """Record a successful pull, and clear the failure back-off for this source."""
    marks = data.setdefault("_apify", {})
    marks[key] = NOW.isoformat()
    marks.pop(key + ":tried", None)


def apify_mark_attempt(data, key):
    """Record that we are about to spend a run, before we know if it works."""
    data.setdefault("_apify", {})[key + ":tried"] = NOW.isoformat()


def _pick(item, names, default=""):
    """Read the first present field from `names`, tolerating case/space/underscore."""
    for n in names:
        if n in item and item[n] not in (None, ""):
            return item[n]
    low = {str(k).lower().replace(" ", "").replace("_", "").replace("#", ""): v
           for k, v in item.items()}
    for n in names:
        k = n.lower().replace(" ", "").replace("_", "").replace("#", "")
        if k in low and low[k] not in (None, ""):
            return low[k]
    return default


def _humanize(v):
    """1234567 -> '1.2M'. Passes through strings already formatted that way."""
    if isinstance(v, str):
        s = v.strip()
        if re.match(r"^[\d.,]+\s*[KMB]", s, re.I):
            return s.replace(" ", "").upper()
        try:
            v = float(s.replace(",", "").replace("+", ""))
        except ValueError:
            return s
    try:
        n = float(v)
    except (TypeError, ValueError):
        return ""
    if n <= 0:   return ""
    if n >= 1e9: return f"{n/1e9:.1f}B".replace(".0B", "B")
    if n >= 1e6: return f"{n/1e6:.1f}M".replace(".0M", "M")
    if n >= 1e3: return f"{n/1e3:.1f}K".replace(".0K", "K")
    return str(int(n))


def _to_int(v):
    """'100K+' -> 100000, '1.2M' -> 1200000, 50000 -> 50000, junk -> 0."""
    if isinstance(v, (int, float)):
        return int(v)
    mt = re.match(r"\s*([\d][\d.,]*)\s*([KMB])?", str(v), re.I)
    if not mt:
        return 0
    try:
        n = float(mt.group(1).replace(",", ""))
    except ValueError:
        return 0
    unit = (mt.group(2) or "").upper()
    return int(n * {"K": 1e3, "M": 1e6, "B": 1e9}.get(unit, 1))


def fetch_apify_tiktok():
    """Saudi TikTok trending hashtags via Apify (real Creative Center data)."""
    # Input schema for clockworks~tiktok-trends-scraper. resultsPerPage defaults
    # to 1 on that actor, which is why an unset value returns almost nothing.
    raw = apify_items(APIFY_TIKTOK_ACTOR,
                      {"adsScrapeHashtags": True,
                       "adsScrapeSounds":   False,
                       "adsScrapeCreators": False,
                       "adsScrapeVideos":   False,
                       "adsCountryCode":    "SA",
                       "adsTimeRange":      "7",
                       "resultsPerPage":    30,
                       # tolerated by the older khadinakbar actor as well
                       "country": "SA", "timePeriod": "7", "maxResults": 30},
                      "TikTok")
    items = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        name = str(_pick(it, ["hashtag_name", "hashtag", "name", "title", "text"])).strip()
        if not name:
            continue
        if not name.startswith("#"):
            name = "#" + name
        bare = name.lstrip("#")
        if is_spam(bare) or bare.lower() in TIKTOK_GENERIC:
            continue
        if any(x["text"] == name for x in items):
            continue
        items.append({
            "rank":   len(items) + 1,
            "text":   name,
            "posts":  _humanize(_pick(it, ["post_count", "publish_cnt", "posts",
                                           "postCount", "videoCount"], 0)),
            "views":  _humanize(_pick(it, ["video_views", "views", "viewCount",
                                           "view_count"], 0)),
            "trend":  "rising",
            "cat":    categorize(name),
            "source": "cc",
        })
        if len(items) >= 20:
            break
    return items


# ── TikTok Creative Center (direct) ───────────────────────────────────────────
# In Nov 2026 TikTok moved Creative Center to ads.tiktok.com/creative/creativeCenter
# and retired creative_radar_api. The new page loads its hashtag table from this
# endpoint with a plain JSON body — no login, no signature. Logged out, TikTok
# serves the top 3 hashtags per period (totalCount: 3, hasMore: false); we take
# what the public page shows for the 7- and 30-day views and do not page past it.
TIKTOK_CC_URL = "https://ads.tiktok.com/CreativeOne/KnowledgeAPI/GetHashtagList"
TIKTOK_CC_PERIODS = (7, 30)
# Free, but there is no point re-pulling every hour: views tick up constantly and
# each tick would otherwise be a commit. Tune with the TIKTOK_DIRECT_HOURS variable.
TIKTOK_DIRECT_H = float(os.environ.get("TIKTOK_DIRECT_HOURS") or "6")
# Quality gate for the logged-out list, which carries campaign and spam tags
# (e.g. a 4.9K-post tag led by a 36-follower account). A hashtag must show real
# volume, real reach per post, and at least one established creator.
TIKTOK_MIN_POSTS = int(os.environ.get("TIKTOK_MIN_POSTS") or "3000")
TIKTOK_MIN_VIEWS_PER_POST = int(os.environ.get("TIKTOK_MIN_VIEWS_PER_POST") or "2000")
TIKTOK_MIN_CREATOR_FOLLOWERS = int(os.environ.get("TIKTOK_MIN_CREATOR_FOLLOWERS") or "10000")


TIKTOK_DROPPED = set()   # filled by fetch_tiktok_cc_direct, purged from history


def tiktok_quality_reason(it):
    """None if the hashtag looks like genuine Saudi activity, else why not."""
    posts = _to_int(it.get("publishCnt") or 0)
    views = _to_int(it.get("vv") or 0)
    top = max([_to_int(c.get("followedCnt") or 0) for c in (it.get("topCreators") or [])
               if isinstance(c, dict)] or [0])
    if posts < TIKTOK_MIN_POSTS:
        return f"only {posts} posts"
    if posts and views / posts < TIKTOK_MIN_VIEWS_PER_POST:
        return f"{views // max(posts, 1)} views/post"
    if top < TIKTOK_MIN_CREATOR_FOLLOWERS:
        return f"biggest creator has {top} followers"
    return None


# TikTok's own top-level industry labels (read from the Creative Center bundle).
# Used when our keyword categoriser can only say "General".
TIKTOK_INDUSTRY = {
    "10": "Education", "11": "Vehicle & Transportation", "12": "Baby, Kids & Maternity",
    "13": "Financial Services", "14": "Beauty & Personal Care", "15": "Tech & Electronics",
    "16": "Appliances", "17": "Travel", "18": "Household Products", "19": "Pets",
    "20": "Apps", "21": "Home Improvement", "22": "Apparel & Accessories",
    "23": "News & Entertainment", "24": "Business Services", "25": "Games",
    "26": "Life Services", "27": "Food & Beverage", "28": "Sports & Outdoor",
    "29": "Health", "30": "E-Commerce (Non-app)",
}
LATIN = re.compile("[A-Za-z]")
# Accumulate every Saudi hashtag seen for this long. Logged out, TikTok gives
# ~6 a pull; the history is what makes Arabic-only / English-only views usable.
TIKTOK_HISTORY_DAYS = 14


def tiktok_lang(tag):
    """'ar' if the hashtag has Arabic script, 'en' if Latin, else 'other'."""
    if ARABIC.search(tag):
        return "ar"
    if LATIN.search(tag):
        return "en"
    return "other"


def _tiktok_cat(name, industry_ids):
    cat = categorize(name)
    if cat != "General":
        return cat
    for iid in industry_ids or []:
        label = TIKTOK_INDUSTRY.get(str(iid)[:2])
        if label:
            return label
    return cat


def update_tiktok_history(data, items):
    """Fold this pull into the 14-day rolling record of Saudi TikTok hashtags."""
    hist = data.setdefault("tiktok_history", {})
    for it in items or []:
        tag = it.get("text")
        if not tag:
            continue
        h = hist.get(tag) or {"text": tag, "first_seen": DAY_KEY, "days": []}
        if DAY_KEY not in h["days"]:
            h["days"].append(DAY_KEY)
        views_n = _to_int(it.get("views") or 0)
        h.update({
            "last_seen": DAY_KEY,
            "lang":      tiktok_lang(tag),
            "posts":     it.get("posts", ""),
            "views":     it.get("views", ""),
            "views_n":   views_n,
            "peak_views": max(views_n, h.get("peak_views", 0)),
            "best_rank": min(int(it.get("rank") or 99), h.get("best_rank", 99)),
            "trend":     it.get("trend", ""),
            "period":    it.get("period", h.get("period", "")),
            "cat":       it.get("cat") or categorize(tag),
            "source":    it.get("source", "cc"),
        })
        hist[tag] = h
    cutoff = (NOW - timedelta(days=TIKTOK_HISTORY_DAYS)).strftime("%Y-%m-%d")
    for tag in [t for t, h in hist.items() if h.get("last_seen", "") < cutoff]:
        del hist[tag]
    return hist


def _cc_trend(curve):
    """Read TikTok's 0-100 popularity curve: still climbing, at peak, or fading."""
    vals = [float(p.get("value") or 0) for p in (curve or []) if isinstance(p, dict)]
    if len(vals) < 2:
        return "rising"
    last, prev, peak = vals[-1], vals[-2], max(vals)
    if last >= prev and last >= 0.9 * peak:
        return "rising"
    if last >= 0.7 * peak:
        return "peaked"
    return "declining"


def fetch_tiktok_cc_direct():
    """Saudi trending hashtags straight from the public TikTok Creative Center."""
    items, seen = [], set()
    for period in TIKTOK_CC_PERIODS:
        hdrs = dict(UA)
        hdrs.update({
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "agw-js-conv": "str",
            "Referer": ("https://ads.tiktok.com/creative/creativeCenter/trends/hashtag"
                        f"?region=SA&period={period}"),
        })
        body = json.dumps({"timeRange": period, "countryCode": "SA",
                           "page": 1, "limit": 20}).encode()
        try:
            req = urllib.request.Request(TIKTOK_CC_URL, data=body, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = json.loads(r.read().decode("utf-8", "ignore") or "{}")
        except Exception as e:
            print(f"  TikTok CC direct ({period}d) miss: {type(e).__name__}: {str(e)[:80]}",
                  file=sys.stderr)
            continue
        status = (raw.get("BaseResp") or {}).get("StatusCode")
        rows = raw.get("items") or []
        if status not in (0, None) or not rows:
            print(f"  TikTok CC direct ({period}d): status {status}, {len(rows)} rows — "
                  f"{str(raw.get('BaseResp'))[:120]}", file=sys.stderr)
            continue
        # Saudi only. TikTok tags each hashtag's top creators with their country;
        # if none of them are Saudi, the endpoint ignored countryCode (e.g. fell
        # back to its US default) and the whole batch is thrown away.
        creator_countries = {str(c.get("countryCode") or "").upper()
                             for it in rows for c in (it.get("topCreators") or [])
                             if isinstance(c, dict)}
        if creator_countries and "SA" not in creator_countries:
            print(f"  TikTok CC direct ({period}d): response is not Saudi "
                  f"(creators from {sorted(creator_countries)}) — discarded", file=sys.stderr)
            continue
        for it in rows:
            bare = str(it.get("hashtagName") or "").strip().lstrip("#")
            if not bare or bare in seen:
                continue
            if is_spam(bare) or bare.lower() in TIKTOK_GENERIC:
                continue
            why = tiktok_quality_reason(it)
            if why:
                print(f"  TikTok CC direct: dropped #{bare} — {why}")
                TIKTOK_DROPPED.add("#" + bare)
                continue
            seen.add(bare)
            name = "#" + bare
            items.append({
                "rank":   len(items) + 1,
                "text":   name,
                "posts":  _humanize(it.get("publishCnt") or 0),
                "views":  _humanize(it.get("vv") or 0),
                "trend":  _cc_trend(it.get("popularityCurve")),
                "period": f"{period}d",
                "lang":   tiktok_lang(name),
                "cat":    _tiktok_cat(name, it.get("industryIDs")),
                "source": "cc",
            })
        print(f"  TikTok CC direct ({period}d): {len(rows)} rows")
    print(f"  TikTok CC direct: {len(items)} Saudi hashtags")
    return items


# ── Google Trends official RSS ────────────────────────────────────────────────
# Google's own "Trending now" feed for Saudi Arabia. Free, no key, and each trend
# carries the news story Google linked it to — that headline is what makes a
# term like "الرواتب" readable and checkable. ~10 newest trends per pull, so we
# accumulate a rolling window to give the tab breadth.
GOOGLE_RSS_URL = "https://trends.google.com/trending/rss?geo=SA"
GOOGLE_NS = {"ht": "https://trends.google.com/trending/rss"}
GOOGLE_WINDOW_H = int(os.environ.get("GOOGLE_WINDOW_HOURS") or "24")


def fetch_google_rss():
    """Saudi trending searches from Google's official RSS, newest first."""
    try:
        root = ET.fromstring(get(GOOGLE_RSS_URL, timeout=30))
    except Exception as e:
        print(f"  Google RSS miss: {type(e).__name__}: {str(e)[:80]}", file=sys.stderr)
        return []
    items = []
    for it in root.iter("item"):
        term = (it.findtext("title") or "").strip()
        if not term or is_spam(term):
            continue
        traffic = _to_int(it.findtext("ht:approx_traffic", namespaces=GOOGLE_NS) or "")
        try:
            started = parsedate_to_datetime(it.findtext("pubDate") or "").astimezone(RIYADH)
        except Exception:
            started = NOW
        news = None
        for n in it.findall("ht:news_item", GOOGLE_NS):
            title = unescape(n.findtext("ht:news_item_title", namespaces=GOOGLE_NS) or "").strip()
            if title:
                news = {"title": title,
                        "url": (n.findtext("ht:news_item_url", namespaces=GOOGLE_NS) or "").strip(),
                        "source": (n.findtext("ht:news_item_source", namespaces=GOOGLE_NS) or "").strip()}
                break
        items.append({
            "text": term, "count": traffic, "started": started.isoformat(),
            "lang": tiktok_lang(term) if not re.search("[\u0980-\u09FF\u0900-\u097F]", term) else "other",
            "cat": categorize(term + " " + (news or {}).get("title", "")),
            "news": news, "source": "google",
        })
    print(f"  Google RSS: {len(items)} Saudi trends")
    return items


def update_google_history(data, items):
    """Keep every trend Google listed for Saudi in the last GOOGLE_WINDOW_H hours."""
    hist = data.setdefault("google_history", {})
    for it in items:
        h = hist.get(it["text"]) or {"first_seen": NOW.isoformat()}
        h.update(it)
        h["last_seen"] = NOW.isoformat()
        h["peak"] = max(it.get("count", 0), h.get("peak", 0))
        hist[it["text"]] = h
    cutoff = NOW - timedelta(hours=GOOGLE_WINDOW_H)
    for k in [k for k, h in hist.items()
              if datetime.fromisoformat(h.get("started") or h["last_seen"]) < cutoff]:
        del hist[k]
    rows = sorted(hist.values(), key=lambda h: (-h.get("peak", 0), h.get("started", "")))
    out = []
    for i, h in enumerate(rows[:40], 1):
        r = {k: v for k, v in h.items() if k not in ("first_seen", "last_seen")}
        r["rank"], r["count"] = i, h.get("peak", 0)
        out.append(r)
    return out


# ── TikTok weekly upload ──────────────────────────────────────────────────────
# Logged in (free TikTok for Business account), Creative Center shows the full
# Saudi top-100 hashtags. Someone exports it weekly and uploads it to the repo as
# tiktok_upload.csv; the next run folds it in. See README → "Weekly TikTok upload".
TIKTOK_UPLOAD = "tiktok_upload.csv"
TIKTOK_UPLOAD_FRESH_DAYS = 7
_NUM = re.compile(r"^\s*\d[\d,]*(\.\d+)?\s*[KMB]?\s*$", re.I)


def _upload_rows(path):
    import csv
    raw = open(path, encoding="utf-8-sig", errors="ignore").read()
    try:
        dialect = csv.Sniffer().sniff(raw[:4000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return [[c.strip() for c in row] for row in csv.reader(raw.splitlines(), dialect)]


def parse_tiktok_upload(path):
    """Hashtags from a Creative Center export, clean CSV or a pasted table."""
    rows = [r for r in _upload_rows(path) if any(r)]
    if not rows:
        return []
    industries = {v.lower(): v for v in TIKTOK_INDUSTRY.values()}
    found = []

    head = [c.lower() for c in rows[0]]
    col = lambda *keys: next((i for i, h in enumerate(head) if any(k in h for k in keys)), None)
    c_tag, c_posts, c_views, c_ind = col("hashtag", "tag"), col("post"), col("view"), col("industr")
    if c_tag is not None:
        # Clean CSV with a header row.
        for r in rows[1:]:
            get_ = lambda i: r[i] if i is not None and i < len(r) else ""
            if get_(c_tag):
                found.append({"tag": get_(c_tag), "posts": get_(c_posts),
                              "views": get_(c_views), "industry": get_(c_ind)})
    else:
        # A table copied off the page: read it as one stream. Each "#tag" starts
        # a new hashtag; the next two numbers are its posts and views.
        cur = None
        for tok in (c for r in rows for c in r if c):
            if tok.startswith("#"):
                cur = {"tag": tok, "posts": "", "views": "", "industry": ""}
                found.append(cur)
            elif cur is None:
                continue
            elif tok.lower() in industries:
                cur["industry"] = industries[tok.lower()]
            elif _NUM.match(tok):
                if re.fullmatch(r"\d+", tok.strip()) and int(tok) <= 100:
                    continue          # a rank number, not a count
                if not cur["posts"]:
                    cur["posts"] = tok
                elif not cur["views"]:
                    cur["views"] = tok

    items, seen = [], set()
    for f in found:
        bare = f["tag"].strip().lstrip("#").strip()
        if not bare or bare in seen or is_spam(bare) or bare.lower() in TIKTOK_GENERIC:
            continue
        seen.add(bare)
        name = "#" + bare
        cat = categorize(name)
        if cat == "General" and f["industry"]:
            cat = industries.get(f["industry"].lower(), f["industry"])
        items.append({"rank": len(items) + 1, "text": name,
                      "posts": _humanize(f["posts"]) if f["posts"] else "",
                      "views": _humanize(f["views"]) if f["views"] else "",
                      "trend": "", "lang": tiktok_lang(name), "cat": cat,
                      "source": "export"})
    return items


def ingest_tiktok_upload(data):
    """Fold a newly uploaded export in once (tracked by content hash)."""
    if not os.path.exists(TIKTOK_UPLOAD):
        return
    import hashlib
    digest = hashlib.sha1(open(TIKTOK_UPLOAD, "rb").read()).hexdigest()
    marks = data.setdefault("_apify", {})
    if marks.get("tiktok_upload_hash") == digest:
        return
    try:
        items = parse_tiktok_upload(TIKTOK_UPLOAD)
    except Exception as e:
        print(f"  {TIKTOK_UPLOAD}: could not read — {type(e).__name__}: {e}", file=sys.stderr)
        return
    marks["tiktok_upload_hash"] = digest
    if not items:
        print(f"  {TIKTOK_UPLOAD}: no hashtags found — check the file format", file=sys.stderr)
        return
    data["tiktok_export"] = {"date": NEWS_DATE, "day": DAY_KEY, "items": items}
    update_tiktok_history(data, items)
    print(f"  {TIKTOK_UPLOAD}: {len(items)} hashtags imported "
          f"({sum(i['lang'] == 'ar' for i in items)} Arabic)")


# ── Editorial block list ──────────────────────────────────────────────────────
# blocklist.txt: terms the team never wants on the TikTok or Google tabs, however
# they arrive (automatic feed, Apify, weekly upload) and including the history.
BLOCKLIST_PATH = "blocklist.txt"


def _norm_term(t):
    return re.sub(r"[\s_#]+", "_", str(t or "").strip().lower()).strip("_")


def load_blocklist():
    try:
        lines = open(BLOCKLIST_PATH, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return []
    return [_norm_term(l) for l in lines if l.strip() and not l.strip().startswith("//")]


def apply_blocklist(data):
    blocked = load_blocklist()
    if not blocked:
        return
    hit = lambda term: any(b and b in _norm_term(term) for b in blocked)
    removed = set()
    for key in ("tiktok", "tiktok_export", "google"):
        sec = data.get(key) or {}
        if isinstance(sec.get("items"), list):
            keep = [i for i in sec["items"] if not hit(i.get("text"))]
            removed |= {i.get("text") for i in sec["items"] if hit(i.get("text"))}
            for n, i in enumerate(keep, 1):
                i["rank"] = n
            sec["items"] = keep
    for key in ("tiktok_history", "google_history"):
        hist = data.get(key) or {}
        for t in [t for t in hist if hit(t)]:
            removed.add(t)
            del hist[t]
    if removed:
        print(f"  Block list: removed {len(removed)} — {', '.join(sorted(removed))}")


def fetch_apify_google():
    """Saudi Google trending searches via Apify."""
    # mode/geo is the input both automation-lab and scrapesage document.
    # what_to_scrape/location is the older spelling — sending both is harmless
    # and means a swapped-in actor still gets Saudi Arabia rather than the
    # default US, which is what produced "bitcoin / ethereum" before.
    raw = apify_items(APIFY_GOOGLE_ACTOR,
                      {"mode": "trending", "geo": "SA",
                       "what_to_scrape": "trending", "location": "SA",
                       "language": "ar", "maxItems": 25},
                      "Google")
    items = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        term = str(_pick(it, ["keyword", "Trending search", "trendingSearch",
                              "title", "query", "term"])).strip()
        if not term or is_spam(term):
            continue
        if term.lstrip("#").lower() in TIKTOK_GENERIC:
            continue
        if any(x["text"] == term for x in items):
            continue
        traffic = _pick(it, ["approxTrafficNumber", "trafficNumber", "Traffic #",
                             "approxTraffic", "traffic", "Traffic",
                             "formattedTraffic", "searchVolume"], 0)
        cnt = _to_int(traffic)
        items.append({"text": term, "count": cnt,
                      "cat": categorize(term), "source": "google"})
        if len(items) >= 20:
            break
    return items


def read_manual_json(path, label, max_age_days=30):
    """
    Generic reader for a hand-pasted data file: {"date": "11 Sep 2026", "items": [...]}.
    Returns the dict (with stale_days attached) or None if missing / empty / too old.
    Used for google_manual.json — and the same shape tiktok_cc.json uses.
    """
    if not os.path.exists(path):
        print(f"  {path} not found — using auto-fallback")
        return None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        date_str = obj.get("date", "")
        if not date_str:
            return None
        d = datetime.strptime(date_str, "%d %b %Y").replace(tzinfo=RIYADH)
        age_days = (NOW - d).days
        if age_days > max_age_days:
            print(f"  {path} is {age_days}d old — too stale (>{max_age_days}d), using auto-fallback")
            return None
        items = obj.get("items") or []
        if not items:
            return None
        note = f" ⚠ {age_days}d old — refresh {path}" if age_days > 7 else ""
        print(f"  {path}: {len(items)} items (age {age_days}d) — manual {label} data live{note}")
        obj["stale_days"] = age_days if age_days > 7 else 0
        return obj
    except Exception as e:
        print(f"  {path} error: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)
        return None


def read_tiktok_cc_json():
    """
    Read tiktok_cc.json if it exists and is ≤30 days old.
    Returns the full dict {date, items, stale_days} or None to trigger fallback.
    The user pastes this file to GitHub after each Creative Center extraction.
    Real CC data — even if a few weeks old — is far better than the X-trends fallback.
    """
    CC_PATH = "tiktok_cc.json"
    if not os.path.exists(CC_PATH):
        print("  tiktok_cc.json not found — using auto-fallback")
        return None
    try:
        with open(CC_PATH, encoding="utf-8") as f:
            cc = json.load(f)
        date_str = cc.get("date", "")
        if not date_str:
            return None
        cc_date = datetime.strptime(date_str, "%d %b %Y").replace(tzinfo=RIYADH)
        age_days = (NOW - cc_date).days
        if age_days > 30:
            print(f"  tiktok_cc.json is {age_days}d old — too stale (>30d), using auto-fallback")
            return None
        items = cc.get("items") or []
        if not items:
            return None
        stale_note = f" ⚠ {age_days}d old — update tiktok_cc.json" if age_days > 7 else ""
        print(f"  tiktok_cc.json: {len(items)} items (age {age_days}d) — CC data live{stale_note}")
        # Attach stale_days so the frontend can show a freshness warning
        cc["stale_days"] = age_days if age_days > 7 else 0
        return cc
    except Exception as e:
        print(f"  tiktok_cc.json error: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)
        return None


def fetch_google_trends_tab():
    """
    Fetch Saudi Google Trends for the standalone Google Trends tab.
    Source 1: Google Trends daily JSON API (most reliable, no auth needed)
    Source 2: pytrends (requires: pip install pytrends --break-system-packages in Actions)
    Source 3: Google Trends daily RSS fallback
    Returns list of {text, count, cat, source} — both Arabic and English topics.
    """
    results = []

    # ── Source 1: Google Trends daily JSON API ────────────────────────────────
    try:
        import json as _json
        url = "https://trends.google.com/trending/api/dailytrends?hl=en-US&geo=SA&ns=15"
        raw = get(url, timeout=20)
        # Response starts with ")]}'\n" — strip it
        clean = raw.lstrip(")]}'\n").strip()
        obj = _json.loads(clean)
        topics = (obj.get("trendingSearchesDays") or [])
        for day in topics[:2]:
            for ts in (day.get("trendingSearches") or []):
                title = (ts.get("title") or {}).get("query", "").strip()
                traffic_raw = (ts.get("formattedTraffic") or "0").replace("+", "").replace("K", "000").replace("M", "000000").replace(",", "")
                try:
                    traffic = int(float(traffic_raw))
                except (ValueError, TypeError):
                    traffic = 0
                if not title or is_spam(title):
                    continue
                if title.lstrip("#").lower() in TIKTOK_GENERIC:
                    continue
                if any(r["text"] == title for r in results):
                    continue
                results.append({"text": title, "count": traffic,
                                "cat": categorize(title), "source": "google"})
                if len(results) >= 25:
                    break
            if len(results) >= 25:
                break
        print(f"  Google Trends JSON API: {len(results)} topics")
    except Exception as e:
        print(f"  Google Trends JSON API miss: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)

    # ── Source 2: pytrends ────────────────────────────────────────────────────
    if HAS_PYTRENDS and len(results) < 5:
        try:
            pt = _TrendReq(hl="ar", tz=180, timeout=(10, 30), retries=2, backoff_factor=0.5)
            df = pt.trending_searches(pn="saudi_arabia")
            for term in df[0].tolist()[:25]:
                term = str(term).strip()
                if not term or is_spam(term):
                    continue
                results.append({"text": term, "count": 0,
                                "cat": categorize(term), "source": "google"})
            print(f"  Google Trends (pytrends): {len(results)} topics")
        except Exception as e:
            print(f"  pytrends miss: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)

    # ── Source 3: Google Trends RSS ───────────────────────────────────────────
    if len(results) < 5:
        try:
            root = ET.fromstring(get(GOOGLE_TRENDS_SA, timeout=20))
            for it in root.iter("item"):
                title = unescape((it.findtext("title") or "").strip())
                traffic_raw = (
                    it.findtext("{https://trends.google.com/trends/trendingsearches/daily}approx_traffic")
                    or "0"
                )
                traffic = int(traffic_raw.replace(",", "").replace("+", "") or 0)
                if not title or is_spam(title):
                    continue
                low = title.lstrip("#").lower()
                if low in TIKTOK_GENERIC:
                    continue
                # avoid duplicates from pytrends
                if any(r["text"] == title for r in results):
                    continue
                results.append({"text": title, "count": traffic,
                                "cat": categorize(title), "source": "google"})
                if len(results) >= 25:
                    break
            print(f"  Google Trends RSS: {len(results)} topics total")
        except Exception as e:
            print(f"  Google Trends RSS miss: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)

    # ── Source 4: Google News "top stories in Saudi Arabia" ───────────────────
    # trends.google.com blocks datacenter IPs (GitHub Actions), but news.google.com
    # does NOT — the News tab proves it works. So when all three trend sources are
    # blocked, fall back to what Saudi Google News is surfacing, rather than an
    # empty tab. Marked source="gnews" so the UI can label it honestly.
    if len(results) < 5:
        try:
            url = "https://news.google.com/rss/headlines/section/geo/Saudi%20Arabia?hl=ar&gl=SA&ceid=SA:ar"
            root = ET.fromstring(get(url, timeout=25))
            for it in root.iter("item"):
                title = unescape((it.findtext("title") or "").strip())
                # Google News titles end in " - Publisher"; keep only the topic
                topic = title.rsplit(" - ", 1)[0].strip()
                if not topic or is_spam(topic):
                    continue
                if topic.lstrip("#").lower() in TIKTOK_GENERIC:
                    continue
                if any(r["text"] == topic for r in results):
                    continue
                results.append({"text": topic, "count": 0,
                                "cat": categorize(topic), "source": "gnews"})
                if len(results) >= 20:
                    break
            print(f"  Google News SA fallback: {len(results)} topics total")
        except Exception as e:
            print(f"  Google News SA miss: {type(e).__name__}: {str(e)[:70]}", file=sys.stderr)

    return results[:20]


def scrape_tiktok_sa(x_trends):
    """
    Saudi social-media trending topics for the TikTok tab.
    Source priority:
      1. (retired — see fetch_tiktok_cc_direct)
      2. Google Trends Saudi Arabia RSS (official, very stable, Arabic-first)
      3. Arabic-script X trends (already scraped, zero extra cost)
    Quality gates: Arabic script required, TIKTOK_GENERIC blocklist, no spam.
    """
    results = []

    # Source 1 used to be creative_radar_api, which TikTok retired in Nov 2026.
    # Its replacement, fetch_tiktok_cc_direct(), already ran earlier in main().

    # ── Source 2: Google Trends SA (stable fallback) ───────────────────────────
    if len(results) < 6:
        seen = {r["text"] for r in results}
        for item in scrape_google_trends_sa():
            if item["text"] not in seen:
                seen.add(item["text"])
                item["source"] = "google"
                results.append(item)

    # ── Source 3: Arabic X-trends cross-reference ──────────────────────────────
    if len(results) < 8:
        seen = {r["text"] for r in results}
        for t in x_trends:
            if not ARABIC.search(t):
                continue
            if t.lstrip("#").lower() in TIKTOK_GENERIC:
                continue
            if t not in seen:
                seen.add(t)
                results.append({"text": t, "count": 0,
                                "cat": categorize(t), "source": "x"})
        print(f"  TikTok: X Arabic supplement applied ({len(results)} total)")

    return results[:15]


def main():
    data = json.load(open("data.json", encoding="utf-8"))
    days, cumul = data["days"], data["cumul"]

    # Snapshot before any mutation, so we can tell a real content change from a
    # run that found nothing new. Hourly runs are mostly no-ops; committing on
    # every one would bury the genuine updates in the history.
    before_content = content_fingerprint(data)
    before_apify = json.dumps(data.get("_apify") or {}, sort_keys=True)

    trends, tags, streaks = None, None, []
    try:
        trends, tags = scrape_trends()
        print(f"Parsed {len(trends)} trends, {len(tags)} hashtags")
    except TrendScrapeError as e:
        # Do not abort: the news feeds and the Pages deploy still have work to do,
        # and today's stored reading stays on the site until the next run.
        print(f"::warning title=X trends unavailable::{e} — "
              f"keeping the stored reading for {DAY_KEY}")
        print(f"X trend scrape failed: {e}", file=sys.stderr)

    if trends:
        scored, streaks = score(trends, days)
        days[DAY_KEY] = {"label": DAY_LABEL, "trends": scored,
                         "hashtags": tags or days[max(days)]["hashtags"],
                         "signals": build_signals(trends)}

        cumul.clear()
        for dk in sorted(days):
            for t in days[dk]["trends"]:
                cumul[t["text"]] = cumul.get(t["text"], 0) + t["pts"]

    for old in sorted(days)[:-14]:
        del days[old]

    # Used only to seed the TikTok fallback scraper; fall back to the latest
    # stored day when this run could not read X.
    scored = (days.get(DAY_KEY) or days[max(days)])["trends"]

    # TikTok source order:
    #   1. Creative Center direct (free; TikTok's new public endpoint)
    #   2. Apify (paid; only if the direct pull failed — the clockworks actor
    #      returned empty datasets after TikTok's Nov 2026 Creative Center move)
    #   3. tiktok_cc.json, hand-pasted from Creative Center
    #   4. the old direct scraper (usually blocked from GitHub Actions)
    have_tiktok = len((data.get("tiktok") or {}).get("items") or []) >= 5
    got_tiktok = False
    direct_age = _hours_since(data, "tiktok_direct")
    if direct_age is not None and direct_age < TIKTOK_DIRECT_H:
        print(f"  TikTok CC direct: last pull {direct_age:.1f}h ago — keeping it")
        got_tiktok = True
    else:
        direct_items = fetch_tiktok_cc_direct()
        if direct_items:
            data["tiktok"] = {"date": NEWS_DATE, "items": direct_items}
            data.setdefault("_apify", {})["tiktok_direct"] = NOW.isoformat()
            update_tiktok_history(data, direct_items)
    # A tag the quality gate rejects also leaves the 14-day list, unless it came
    # from the curated weekly upload.
    for tag in TIKTOK_DROPPED:
        if (data.get("tiktok_history") or {}).get(tag, {}).get("source") != "export":
            (data.get("tiktok_history") or {}).pop(tag, None)
            got_tiktok = True

    if not got_tiktok and apify_due(data, "tiktok"):
        apify_mark_attempt(data, "tiktok")
        tiktok_items = fetch_apify_tiktok()
        if tiktok_items:
            data["tiktok"] = {"date": NEWS_DATE, "items": tiktok_items}
            apify_mark(data, "tiktok")
            update_tiktok_history(data, tiktok_items)
            got_tiktok = True

    if not got_tiktok and not apify_fresh(data, "tiktok"):
        # Reading the hand-pasted file is free, so it is honoured every run —
        # that keeps "paste a fresh export, see it live" working. It is skipped
        # while a recent Apify pull is still current, so the better source wins.
        cc_data = read_tiktok_cc_json()
        if cc_data:
            data["tiktok"] = cc_data
        elif not have_tiktok:
            # Direct scraping is usually blocked from Actions and is not worth
            # 24 attempts a day; only reach for it when the tab is actually empty.
            raw_x = [t["text"] for t in scored]
            scraped = scrape_tiktok_sa(raw_x)
            if scraped:
                data["tiktok"] = {"date": NEWS_DATE, "items": scraped}
            elif "tiktok" not in data:
                data["tiktok"] = {"date": NEWS_DATE, "items": []}

    ingest_tiktok_upload(data)

    # First run after the history was introduced: seed it from today's pull.
    if "tiktok_history" not in data and (data.get("tiktok") or {}).get("date") == NEWS_DATE:
        update_tiktok_history(data, data["tiktok"].get("items"))

    # Google source order: official RSS (free, with news context) → Apify (paid)
    # → hand-pasted google_manual.json → direct scrape
    have_google = len((data.get("google") or {}).get("items") or []) >= 5
    got_google = False
    rss = fetch_google_rss()
    if rss:
        data["google"] = {"date": NEWS_DATE, "source": "rss",
                          "items": update_google_history(data, rss)}
        got_google = True
    if not got_google and apify_due(data, "google"):
        apify_mark_attempt(data, "google")
        google_items = fetch_apify_google()
        if google_items:
            data["google"] = {"date": NEWS_DATE, "items": google_items}
            apify_mark(data, "google")
            got_google = True

    if not got_google and not apify_fresh(data, "google") and data.get("google", {}).get("source") != "rss":
        gm_data = read_manual_json("google_manual.json", "google")   # local, free
        if gm_data:
            data["google"] = gm_data
        elif not have_google:
            # pytrends rate-limits hard; only used when the tab would be empty.
            scraped = fetch_google_trends_tab()
            if scraped:
                data["google"] = {"date": NEWS_DATE, "items": scraped}
            elif "google" not in data:
                data["google"] = {"date": NEWS_DATE, "items": []}

    apply_blocklist(data)

    dom = fetch_news_bilingual(DOMESTIC_EN, DOMESTIC_AR, EN_QUOTA, AR_QUOTA, "domestic")
    reg = fetch_news_bilingual(REGIONAL_EN, REGIONAL_AR, EN_QUOTA, AR_QUOTA, "regional")
    reg = [r for r in reg if not any(d["headline"] == r["headline"] for d in dom)]

    if len(dom) >= 5 and len(reg) >= 5:
        for i, n in enumerate(dom, 1):
            n["rank"] = i
        for i, n in enumerate(reg, 21):
            n["rank"] = i
        data["news"] = {"date": NEWS_DATE, "domestic": dom, "regional": reg}
        print(f"News refreshed: {len(dom)} domestic + {len(reg)} regional")
    else:
        print(f"News feeds unavailable - kept stories from {data['news']['date']}",
              file=sys.stderr)

    # ── Briefs ────────────────────────────────────────────────────────────────
    # Everything a reader can see on the page gets explained: the X trends, the
    # TikTok hashtags and the Google terms all land in the same cache, so a term
    # appearing in two places is only ever paid for once.
    board = [t["text"] for t in scored]
    explainable = list(board)
    for item in (data.get("google") or {}).get("items") or []:
        if item.get("text"):
            explainable.append(item["text"])
    for item in (data.get("tiktok") or {}).get("items") or []:
        if item.get("text"):
            explainable.append(item["text"])

    seen_terms, unique = set(), []
    for t in explainable:
        k = _brief_key(t)
        if k and k not in seen_terms:
            seen_terms.add(k)
            unique.append(t)

    due = briefs_due(data, unique)
    if due:
        print(f"Briefing {len(due)} new term(s) of {len(unique)} on the board")
        fresh = fetch_briefs(due, board)
        if fresh:
            data.setdefault("briefs", {}).update(fresh)
    else:
        print(f"Briefs: all {len(unique)} terms already explained — no API call")

    # Drop briefs for terms that have fallen off every board, so the cache tracks
    # the 14-day window rather than growing without limit.
    if data.get("briefs"):
        live = set(seen_terms)
        for dk in data["days"]:
            for t in data["days"][dk].get("trends", []):
                live.add(_brief_key(t["text"]))
        data["briefs"] = {k: v for k, v in data["briefs"].items() if k in live}

    content_changed = content_fingerprint(data) != before_content
    apify_changed = json.dumps(data.get("_apify") or {}, sort_keys=True) != before_apify

    if content_changed:
        # Only a real change moves the stamp, so "Last updated" on the site means
        # "the numbers changed then", not "a cron job ran then".
        data["lastUpdated"] = BANNER
        data["lastUpdatedISO"] = NOW.isoformat()

    if content_changed or apify_changed:
        json.dump(data, open("data.json", "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("data.json rewritten "
              f"({'content updated' if content_changed else 'source schedule only'})")
    else:
        print("No change since the last run — data.json untouched, nothing to commit")

    print(f"\nUpdated {DAY_KEY} ({DAY_LABEL}) at {NOW:%H:%M} KSA")
    print("Top 3: " + " | ".join(f"{t['text']} ({t['pts']}pts)" for t in scored[:3]))
    print("STREAK BONUS: " + ", ".join(f"{t} ({r}d)" for t, r in streaks)
          if streaks else "No streak bonuses today")


if __name__ == "__main__":
    main()

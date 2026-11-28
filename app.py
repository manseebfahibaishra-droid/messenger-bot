"""
Messenger text-browsing bot (free tools only).

Needs 2 environment variables:  VERIFY_TOKEN, PAGE_TOKEN
Optional:                       GEMINI_API_KEY (turns on the AI), GEMINI_MODEL, GEMINI_SEARCH (1/0),
                                GEMINI_RPM, DEFAULT_CITY (default Sylhet), DEFAULT_TZ (default Asia/Dhaka),
                                GRAPH_VERSION (default v23.0)

Run with a SINGLE gunicorn worker (the default) because duplicate-message
protection and the "more" feature keep their memory inside the process.
"""
import os, re, ast, time, socket, ipaddress, threading, operator
from collections import OrderedDict
from datetime import datetime
from urllib.parse import quote, urlparse
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request
from bs4 import BeautifulSoup

app = Flask(__name__)

VERIFY_TOKEN = os.environ["VERIFY_TOKEN"]
PAGE_TOKEN = os.environ["PAGE_TOKEN"]
GRAPH = os.environ.get("GRAPH_VERSION", "v23.0")
DEFAULT_CITY = os.environ.get("DEFAULT_CITY", "Sylhet")
DEFAULT_TZ = os.environ.get("DEFAULT_TZ", "Asia/Dhaka")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
# Model names change often. If AI stops working, set GEMINI_MODEL in Render to a current free model.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_SEARCH = os.environ.get("GEMINI_SEARCH", "1") == "1"   # let Gemini use Google Search for fresh info
GEMINI_RPM = int(os.environ.get("GEMINI_RPM", "10"))          # stay under the free per-minute limit

HEADERS = {"User-Agent": "MyWebHelperBot/2.0 (personal use)"}
CHUNK = 1800        # Messenger limit is ~2000 characters per message
FIRST_BATCH = 3     # messages sent at once; the rest waits for "more"
BANGLA = re.compile(r"[\u0980-\u09FF]")

HELP = (
    "Here is what I can do:\n\n"
    "weather in Dhaka\n"
    "time in London\n"
    "news  |  news bangladesh  |  news cricket\n"
    "100 usd to bdt\n"
    "25*4+10\n"
    "define serendipity\n"
    "wiki: TCP congestion control\n"
    "fetch: https://example.com\n"
    "gemini: what is banana?\n"
    "or just type a fact, like: tallest building in the world\n\n"
    "Long answers: reply 'more' to get the next part.\n"
    "Type 'format' to see how to ask, with examples."
)

FORMAT = (
    "HOW TO ASK (with examples)\n\n"
    "1) Weather\n"
    "   weather in <city>\n"
    "   e.g. weather in Dhaka\n"
    "   (just 'weather' uses the default city)\n\n"
    "2) Time / date\n"
    "   time in <city>\n"
    "   e.g. time in London\n\n"
    "3) News\n"
    "   news  or  news <topic>\n"
    "   e.g. news bangladesh\n"
    "   e.g. news cricket\n\n"
    "4) Currency\n"
    "   <amount> <from> to <to>\n"
    "   e.g. 100 usd to bdt\n\n"
    "5) Math\n"
    "   e.g. 25*4+10\n"
    "   e.g. 2^10\n\n"
    "6) Word meaning\n"
    "   define <word>\n"
    "   e.g. define serendipity\n\n"
    "7) Facts (Wikipedia)\n"
    "   wiki: <topic>  or just type the topic\n"
    "   e.g. wiki: TCP congestion control\n"
    "   e.g. tallest building in the world\n"
    "   (Bangla works too)\n\n"
    "8) Read a web page\n"
    "   fetch: <link>\n"
    "   e.g. fetch: https://example.com\n\n"
    "9) Ask the AI (advice, how-to, anything)\n"
    "   gemini: <question>\n"
    "   e.g. gemini: what is banana?\n"
    "   e.g. gemini: how to learn python fast\n"
    "   Type: clear   to make the AI forget the chat\n\n"
    "10) Long answer? Reply: more\n\n"
    "Tip: everything above is free and instant. Use gemini: only when the others can't answer."
)

# ------------------------------------------------------------------ sending

def _post(payload):
    try:
        r = requests.post(
            f"https://graph.facebook.com/{GRAPH}/me/messages",
            params={"access_token": PAGE_TOKEN}, json=payload, timeout=15)
        if not r.ok:
            print("Send API error:", r.status_code, r.text[:300], flush=True)
    except Exception as e:
        print("Send API exception:", e, flush=True)


def typing(psid):
    _post({"recipient": {"id": psid}, "sender_action": "typing_on"})


def split_text(text, size=CHUNK):
    parts, text = [], text.strip()
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        parts.append(text)
    return parts


PENDING = {}                 # psid -> remaining chunks
PENDING_LOCK = threading.Lock()


def send_long(psid, text):
    parts = split_text(text or "(empty result)")
    now, rest = parts[:FIRST_BATCH], parts[FIRST_BATCH:]
    for p in now:
        _post({"recipient": {"id": psid}, "message": {"text": p}})
    with PENDING_LOCK:
        if rest:
            if len(PENDING) > 200:
                PENDING.pop(next(iter(PENDING)))
            PENDING[psid] = rest
        else:
            PENDING.pop(psid, None)
    if rest:
        _post({"recipient": {"id": psid}, "message": {
            "text": f"({len(rest)} more part(s). Reply 'more' to continue.)"}})


def send_more(psid):
    with PENDING_LOCK:
        rest = PENDING.pop(psid, None)
    if not rest:
        _post({"recipient": {"id": psid}, "message": {"text": "Nothing more to show."}})
        return
    now, rest = rest[:FIRST_BATCH], rest[FIRST_BATCH:]
    for p in now:
        _post({"recipient": {"id": psid}, "message": {"text": p}})
    if rest:
        with PENDING_LOCK:
            PENDING[psid] = rest
        _post({"recipient": {"id": psid}, "message": {
            "text": f"({len(rest)} more part(s). Reply 'more' to continue.)"}})

# ------------------------------------------------------------------ helpers

def get_json(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=15, **kw)
    r.raise_for_status()
    return r.json()


def geocode(name):
    name = name.split(",")[0].strip()
    data = get_json("https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": name, "count": 1, "language": "en"})
    res = data.get("results")
    return res[0] if res else None


def extract_place(low, keywords):
    m = re.search(r"\b(?:in|at|for|of|near)\s+([a-z\u0980-\u09ff .,'-]+)$", low)
    if m:
        place = m.group(1)
    else:
        place = re.sub(
            r"\b(" + "|".join(keywords) +
            r"|what|what's|whats|is|the|like|current|tell|me|how|hows|how's|a|it|going)\b",
            " ", low)
    place = re.sub(r"\b(today|now|tomorrow|tonight|right now|currently)\b", " ", place)
    return " ".join(place.split()).strip(" ?.!,")

# ------------------------------------------------------------------ weather

WMO = {
    0: "Clear sky", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain",
    65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow",
    73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Rain showers",
    81: "Rain showers", 82: "Violent rain showers", 85: "Snow showers",
    86: "Snow showers", 95: "Thunderstorm", 96: "Thunderstorm with hail",
    99: "Thunderstorm with hail",
}


def weather(place):
    place = place or DEFAULT_CITY
    g = geocode(place)
    if not g:
        return f"I couldn't find a place called '{place}'. Try the city name only."
    d = get_json("https://api.open-meteo.com/v1/forecast", params={
        "latitude": g["latitude"], "longitude": g["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "auto", "forecast_days": 3})
    c, dl = d["current"], d["daily"]
    where = ", ".join(x for x in (g["name"], g.get("admin1"), g.get("country")) if x)
    out = [f"Weather in {where}",
           f"Now: {c['temperature_2m']}°C (feels {c['apparent_temperature']}°C), "
           f"{WMO.get(c['weather_code'], 'Unknown')}",
           f"Humidity {c['relative_humidity_2m']}%, wind {c['wind_speed_10m']} km/h", ""]
    for i, day in enumerate(dl["time"]):
        label = datetime.fromisoformat(day).strftime("%a %d %b")
        rain = dl["precipitation_probability_max"][i]
        out.append(f"{label}: {dl['temperature_2m_min'][i]} to {dl['temperature_2m_max'][i]}°C, "
                   f"{WMO.get(dl['weather_code'][i], 'Unknown')}, rain chance {rain}%")
    return "\n".join(out)

# --------------------------------------------------------------------- time

def time_in(place):
    if place:
        g = geocode(place)
        if not g:
            return f"I couldn't find a place called '{place}'."
        tz = g.get("timezone")
        label = ", ".join(x for x in (g["name"], g.get("country")) if x)
    else:
        tz, label = DEFAULT_TZ, DEFAULT_CITY
    now = datetime.now(ZoneInfo(tz))
    return f"{label} ({tz})\n{now.strftime('%I:%M %p, %A %d %B %Y')}"

# --------------------------------------------------------------------- news

def rss_titles(url, n=8):
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    items = []
    for it in root.iter("item"):
        t = (it.findtext("title") or "").strip()
        if t:
            items.append(t)
        if len(items) >= n:
            break
    return items


def news(topic=""):
    topic = topic.strip()
    if topic:
        url = ("https://news.google.com/rss/search?q=" + quote(topic) +
               "&hl=en-BD&gl=BD&ceid=BD:en")
        head = f"Latest news: {topic}"
    else:
        url = "http://feeds.bbci.co.uk/news/rss.xml"
        head = "Top headlines (BBC)"
    items = rss_titles(url)
    if not items:
        return f"No news found for '{topic}'."
    return head + "\n\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(items, 1))

# ----------------------------------------------------------------- currency

def convert(amount, a, b):
    a, b = a.upper(), b.upper()
    data = get_json(f"https://open.er-api.com/v6/latest/{a}")
    if data.get("result") != "success":
        return f"I don't know the currency '{a}'."
    rate = data["rates"].get(b)
    if rate is None:
        return f"I don't know the currency '{b}'."
    updated = (data.get("time_last_update_utc") or "")[:16]
    return (f"{amount:,.2f} {a} = {amount * rate:,.2f} {b}\n"
            f"(1 {a} = {rate:,.4f} {b}, updated {updated} UTC)")

# --------------------------------------------------------------------- math

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: operator.pow,
       ast.FloorDiv: operator.floordiv, ast.USub: operator.neg, ast.UAdd: operator.pos}


def _eval(n):
    if isinstance(n, ast.Expression):
        return _eval(n.body)
    if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
        return n.value
    if isinstance(n, ast.BinOp) and type(n.op) in OPS:
        a, b = _eval(n.left), _eval(n.right)
        if isinstance(n.op, ast.Pow) and (abs(b) > 1000 or abs(a) > 1e6):
            raise ValueError("number too big")
        return OPS[type(n.op)](a, b)
    if isinstance(n, ast.UnaryOp) and type(n.op) in OPS:
        return OPS[type(n.op)](_eval(n.operand))
    raise ValueError("unsupported")


def try_math(low):
    expr = re.sub(r"^(calculate|calc|solve|what is|what's|whats)\s+", "", low)
    expr = expr.replace("×", "*").replace("÷", "/").replace("^", "**").replace(",", "")
    expr = re.sub(r"(?<=\d)\s*x\s*(?=\d)", "*", expr)
    if not re.fullmatch(r"[\d\s.+\-*/%()]+", expr):
        return None
    if not re.search(r"\d", expr) or not re.search(r"[+\-*/%]", expr):
        return None
    try:
        res = _eval(ast.parse(expr.strip(), mode="eval"))
    except ZeroDivisionError:
        return "You can't divide by zero."
    except Exception:
        return None
    if isinstance(res, float) and res.is_integer():
        res = int(res)
    return f"{expr.strip()} = {res if isinstance(res, int) else format(res, '.10g')}"

# --------------------------------------------------------------- dictionary

def define(word):
    r = requests.get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word)}",
                     headers=HEADERS, timeout=15)
    if r.status_code == 404:
        return f"No definition found for '{word}'."
    r.raise_for_status()
    entry = r.json()[0]
    lines = [entry.get("word", word)]
    for m in entry.get("meanings", [])[:3]:
        lines.append(f"({m.get('partOfSpeech', '')}) {m['definitions'][0]['definition']}")
    return "\n".join(lines)

# ---------------------------------------------------------------- wikipedia

def clean_question(q):
    q = q.strip().rstrip("?!. ")
    q = re.sub(r"^(please\s+)?(tell me about|tell me|what|who|where|when|which)\s+"
               r"((is|are|was|were)\s+)?((the|a|an)\s+)?", "", q, flags=re.I)
    return q.strip() or q


def wiki_ask(question):
    lang = "bn" if BANGLA.search(question) else "en"
    base = f"https://{lang}.wikipedia.org"
    q = clean_question(question)
    pages = get_json(f"{base}/w/rest.php/v1/search/page",
                     params={"q": q, "limit": 4}).get("pages", [])
    if not pages and q != question:
        pages = get_json(f"{base}/w/rest.php/v1/search/page",
                         params={"q": question, "limit": 4}).get("pages", [])
    if not pages:
        return ("I couldn't find an answer. Try fewer words, for example "
                "'tallest building' instead of a long sentence. Or ask the AI:  gemini: <question>")
    s = get_json(f"{base}/api/rest_v1/page/summary/{quote(pages[0]['key'], safe='')}")
    if s.get("type") == "disambiguation":
        titles = [p["title"] for p in pages[:4]]
        return (f"'{s.get('title', q)}' can mean many things. Try being more specific:\n- "
                + "\n- ".join(titles))
    out = f"{s.get('title', '')}\n\n{s.get('extract', 'No summary available.')}"
    link = s.get("content_urls", {}).get("desktop", {}).get("page")
    if link:
        out += f"\n\nMore: {link}"
    return out

# -------------------------------------------------------------- fetch a page

def is_safe_url(url):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        for info in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
    except Exception:
        return False
    return True


def page_to_text(url):
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not is_safe_url(url):
        return "That link isn't allowed or couldn't be found."
    r = requests.get(url, headers=HEADERS, timeout=15)
    if r.status_code in (401, 403, 429):
        return f"That site blocked me (error {r.status_code}). Try another site."
    if r.status_code >= 400:
        return f"The site returned error {r.status_code}."
    ctype = r.headers.get("content-type", "").lower()
    if "html" not in ctype and "text" not in ctype:
        return "I can only read web pages and plain text, not files or images."
    soup = BeautifulSoup(r.text, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else url
    for t in soup(["script", "style", "nav", "footer", "header", "aside",
                   "form", "noscript", "svg", "iframe"]):
        t.decompose()
    main = soup.find("article") or soup.find("main") or soup.body or soup
    lines = [" ".join(ln.split()) for ln in main.get_text("\n").splitlines()]
    body = "\n".join(ln for ln in lines if len(ln) > 1)[:12000]
    if len(body) < 50:
        return ("I couldn't extract readable text. This site probably needs "
                "JavaScript. Try another site.")
    return f"{title}\n\n{body}"

# ---------------------------------------------------------------- gemini AI

HISTORY = {}                  # psid -> last few messages, so follow-up questions work
HIST_LOCK = threading.Lock()
CALLS = []                    # timestamps of recent Gemini calls
CALLS_LOCK = threading.Lock()


def gemini_slot():
    """True if we are still under our own per-minute limit."""
    now = time.time()
    with CALLS_LOCK:
        while CALLS and now - CALLS[0] > 60:
            CALLS.pop(0)
        if len(CALLS) >= GEMINI_RPM:
            return False
        CALLS.append(now)
        return True


def plain(t):
    """Messenger shows plain text only, so remove markdown symbols."""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t, flags=re.S)
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s*[\*\-]\s+", "- ", t)
    t = re.sub(r"(?<!\w)\*(\S[^*\n]*?\S)\*(?!\w)", r"\1", t)
    return t.replace("`", "").strip()


def _gemini_call(contents, system, use_search):
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 1500, "temperature": 0.4},
    }
    if use_search:
        body["tools"] = [{"google_search": {}}]
    return requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
        json=body, timeout=40)


def ask_ai(question, psid=None):
    """Returns the AI's answer, or None if the AI is off, busy or failed."""
    if not GEMINI_KEY or not gemini_slot():
        return None
    today = datetime.now(ZoneInfo(DEFAULT_TZ)).strftime("%A %d %B %Y")
    system = (
        "You are a helpful assistant chatting over Facebook Messenger with a user in Bangladesh. "
        f"Today is {today}. Reply in plain text only: no markdown, no tables, no asterisks. "
        "Keep answers short (under about 150 words) unless the user asks for detail. "
        "Reply in the same language the user writes in (Bangla or English). "
        "If you are not sure about something, say so instead of guessing.")
    with HIST_LOCK:
        hist = list(HISTORY.get(psid, []))
    contents = hist + [{"role": "user", "parts": [{"text": question}]}]
    try:
        r = _gemini_call(contents, system, GEMINI_SEARCH)
        if r.status_code != 200 and GEMINI_SEARCH:
            r = _gemini_call(contents, system, False)      # retry without Google Search
        if r.status_code != 200:
            print("Gemini error:", r.status_code, r.text[:300], flush=True)
            return None
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = plain("".join(p.get("text", "") for p in parts if not p.get("thought")))
    except Exception as e:
        print("Gemini exception:", repr(e), flush=True)
        return None
    if not text:
        return None
    with HIST_LOCK:
        if len(HISTORY) > 200:
            HISTORY.pop(next(iter(HISTORY)))
        h = hist + [{"role": "user", "parts": [{"text": question}]},
                    {"role": "model", "parts": [{"text": text[:1500]}]}]
        HISTORY[psid] = h[-6:]
    return text

# ------------------------------------------------------------------- router

CANT_DO = ("I can't do advice, how-to or opinion questions on my own. "
           "Put  gemini:  in front to ask the AI, like:  gemini: how to learn python fast")


def answer(text, psid=None):
    low = text.lower().strip().rstrip("?!. ")

    if low in ("help", "hi", "hello", "hey", "start", "menu", "/help", "commands"):
        return HELP

    if low in ("format", "formats", "/format", "example", "examples", "usage", "how to use"):
        return FORMAT

    if low in ("clear", "reset", "new chat", "forget"):
        with HIST_LOCK:
            HISTORY.pop(psid, None)
        return "Done. I forgot our chat."

    if low.startswith(("gemini:", "ai:", "ask:")):
        q = text.split(":", 1)[1].strip()
        if not q:
            return "Type your question after gemini:  For example: gemini: what is banana?"
        if not GEMINI_KEY:
            return "The AI isn't switched on yet."
        return ask_ai(q, psid) or ("The AI is busy or unavailable right now. "
                                   "Try again in a minute, or use wiki: <topic>.")

    if low.startswith("wiki:"):
        return wiki_ask(text[5:].strip() or "wikipedia")
    if low.startswith("fetch:"):
        return page_to_text(text[6:])
    if re.match(r"^https?://\S+$", low):
        return page_to_text(text)

    m = (re.match(r"^(?:define|definition of|meaning of|what is the meaning of)\s*:?\s*(.+)$", low)
         or re.match(r"^what does (.+?) mean$", low))
    if m and " " not in m.group(1).strip():
        return define(m.group(1).strip())

    m = re.match(r"^(?:convert\s+)?([\d.,]+)\s*([a-z]{3})\s*(?:to|in|into|=)\s*([a-z]{3})$", low)
    if m:
        try:
            return convert(float(m.group(1).replace(",", "")), m.group(2), m.group(3))
        except ValueError:
            pass
    m = re.match(r"^([a-z]{3})\s*(?:to|in|into)\s*([a-z]{3})$", low)
    if m and m.group(1) not in ("how", "who", "why", "the"):
        return convert(1.0, m.group(1), m.group(2))

    res = try_math(low)
    if res:
        return res

    m = re.match(r"^(?:what(?:'s| is) )?(?:the )?(?:current |local )?(time|date|day)"
                 r"(?: now| today| right now)?(?: (?:in|at|of) (.+))?$", low)
    if m:
        return time_in((m.group(2) or "").strip())

    if re.search(r"\b(weather|forecast|temperature)\b", low):
        return weather(extract_place(low, ["weather", "forecast", "temperature"]))

    if re.search(r"\b(news|headlines)\b", low):
        topic = re.sub(r"\b(the|latest|top|breaking|news|headlines|about|on|of|for|today|"
                       r"give|me|show|tell|what|is|are|any)\b", " ", low)
        return news(" ".join(topic.split()))

    if re.search(r"\b(score|scores|live score|match result|who won|fixtures?)\b", low):
        topic = re.sub(r"\b(what|what's|is|the|live|give|me|show|tell)\b", " ", low)
        return ("I can't give live scores, but here are the latest related headlines:\n\n"
                + news(" ".join(topic.split()))
                + "\n\nFor a smarter answer, try:  gemini: " + text)

    if re.match(r"^(how (do|can|to|should)|should i|write|recommend|suggest|help me|"
                r"translate|can you|could you)\b", low):
        return CANT_DO

    return wiki_ask(text)

# ------------------------------------------------------------------ handler

def handle(psid, text):
    try:
        low = text.lower().strip()
        if low in ("more", "next", "continue", "m"):
            send_more(psid)
            return
        typing(psid)
        send_long(psid, answer(text, psid))
    except requests.Timeout:
        send_long(psid, "That took too long. Please try again.")
    except Exception as e:
        print("handle error:", repr(e), flush=True)
        send_long(psid, f"Sorry, something went wrong ({type(e).__name__}). Try again in a minute.")

# ------------------------------------------------------------------ webhook

SEEN = OrderedDict()          # message ids already handled (Meta may resend)
SEEN_LOCK = threading.Lock()


def already_seen(mid):
    if not mid:
        return False
    with SEEN_LOCK:
        if mid in SEEN:
            return True
        SEEN[mid] = True
        if len(SEEN) > 1000:
            SEEN.popitem(last=False)
    return False


@app.get("/")
def home():
    return "Bot is running.", 200


@app.get("/webhook")
def verify():
    if request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return request.args.get("hub.challenge", ""), 200
    return "bad token", 403


@app.post("/webhook")
def incoming():
    data = request.get_json(silent=True) or {}
    for entry in data.get("entry", []):
        for ev in entry.get("messaging", []):
            msg = ev.get("message")
            if not msg or msg.get("is_echo"):
                continue
            psid = ev.get("sender", {}).get("id")
            if not psid or already_seen(msg.get("mid")):
                continue
            text = msg.get("text")
            if text:
                threading.Thread(target=handle, args=(psid, text), daemon=True).start()
            else:
                threading.Thread(target=send_long, daemon=True, args=(
                    psid, "I only understand text messages. Type 'help' to see what I can do.")).start()
    return "ok", 200

import os, threading, requests
from flask import Flask, request
from bs4 import BeautifulSoup

app = Flask(__name__)
VERIFY_TOKEN = os.environ["VERIFY_TOKEN"]   # any secret word you invent
PAGE_TOKEN = os.environ["PAGE_TOKEN"]       # from Meta dashboard

def send(psid, text):
    for i in range(0, len(text), 1800):     # Messenger limit is ~2000 chars
        requests.post(
            "https://graph.facebook.com/v19.0/me/messages",
            params={"access_token": PAGE_TOKEN},
            json={"recipient": {"id": psid},
                  "message": {"text": text[i:i+1800]}})

def page_to_text(url):
    html = requests.get(url, timeout=15,
                        headers={"User-Agent": "Mozilla/5.0"}).text
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "nav", "footer", "header"]):
        t.decompose()
    return " ".join(soup.get_text(" ").split())[:6000]

def handle(psid, msg):
    try:
        if msg.lower().startswith("wiki:"):
            q = msg[5:].strip().replace(" ", "_")
            r = requests.get(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{q}",
                timeout=15).json()
            send(psid, r.get("extract", "Not found."))
        elif msg.lower().startswith("fetch:"):
            send(psid, page_to_text(msg[6:].strip()))
        else:
            send(psid, "Use  wiki: topic   or   fetch: https://site")
    except Exception as e:
        send(psid, f"Error: {e}")

@app.get("/webhook")
def verify():
    if request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return request.args.get("hub.challenge")
    return "bad token", 403

@app.post("/webhook")
def incoming():
    for entry in request.json.get("entry", []):
        for ev in entry.get("messaging", []):
            if "message" in ev and "text" in ev["message"]:
                threading.Thread(target=handle, args=(
                    ev["sender"]["id"], ev["message"]["text"])).start()
    return "ok", 200        # reply instantly so Meta is happy

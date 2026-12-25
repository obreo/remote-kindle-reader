"""Private reader for the Kindle browser.

Setup:   pip install flask markdown pypdf
Files:   put .md, .txt or .pdf files in a "docs" folder next to this script
Env:     READER_PASSWORD (long passphrase), SECRET_KEY (long random text)
Host it behind HTTPS only.
"""
import hmac, html, os, time
from datetime import timedelta
from pathlib import Path
import io, json
from urllib.request import Request, urlopen
import markdown
from flask import Flask, abort, redirect, render_template_string, request, session, url_for
from pypdf import PdfReader
from dotenv import load_dotenv

load_dotenv()

REPO = os.environ.get("GITHUB_REPO", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
TYPES = (".md", ".txt", ".pdf")
DOCS = Path(__file__).parent / "docs"
PASSWORD = os.environ["READER_PASSWORD"]
IDLE_SECONDS = 10 * 60

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(seconds=IDLE_SECONDS),
)

failures = []  # times of recent wrong passwords

PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reader</title>
<style>
body{font-family:serif;font-size:1.2em;line-height:1.5;margin:1em;color:#000;background:#fff}
a{color:#000} li{margin:.8em 0} input{font-size:1em;padding:.5em;margin:.3em 0}
pre{white-space:pre-wrap;font-family:serif}
</style>
{% if session.get('ok') %}<p><a href="/">All documents</a> | <a href="/logout">Lock</a></p>{% endif %}
{{ body|safe }}"""

LOGIN = """<h1>Sign in</h1>
<form method="post"><input type="password" name="password" autocomplete="off">
<input type="submit" value="Open"></form>"""

def github(url, accept):
    req = Request(url, headers={"Authorization": f"Bearer {TOKEN}",
                                "Accept": accept, "User-Agent": "reader"})
    with urlopen(req, timeout=30) as res:
        return res.read()


def github_documents():
    if not (REPO and TOKEN):
        return {}
    listing = json.loads(github(f"https://api.github.com/repos/{REPO}/contents/",
                                "application/vnd.github+json"))
    return {f["name"]: f["url"] for f in listing
            if f["type"] == "file" and f["name"].lower().endswith(TYPES)}

def page(body):
    return render_template_string(PAGE, body=body)


@app.before_request
def guard():
    if request.endpoint == "login":
        return
    if not session.get("ok") or time.time() - session.get("seen", 0) > IDLE_SECONDS:
        session.clear()
        return redirect(url_for("login"))
    session["seen"] = time.time()


@app.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return page(LOGIN)
    now = time.time()
    failures[:] = [t for t in failures if now - t < 300]
    if len(failures) >= 5:
        return page("<p>Too many tries. Wait 5 minutes.</p>"), 429
    if hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode()):
        session.clear()
        session.permanent = True
        session.update(ok=True, seen=now)
        return redirect("/")
    failures.append(now)
    return page("<p>Wrong password.</p>" + LOGIN), 401


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def local_documents():
    return {p.name: p for p in sorted(DOCS.glob("*"))
            if p.suffix.lower() in {".md", ".txt", ".pdf"}}

def documents():
    # if both have the same name, the local file wins
    return {**github_documents(), **local_documents()}

@app.route("/")
def index():
    items = "".join(
        f'<li><a href="{html.escape(url_for("read", name=n))}">{html.escape(n)}</a></li>'
        for n in documents())
    return page(f"<h1>Documents</h1><ul>{items or '<li>No files yet.</li>'}</ul>")


@app.route("/read/<name>")
def read(name):
    path = documents().get(name)  # only files listed in docs/
    if path is None:
        abort(404)
    kind = Path(name).suffix.lower()

    if isinstance(path, Path):
        data = path.read_bytes()
    else:
        data = github(path, "application/vnd.github.raw+json")
    if kind == ".md":
        body = markdown.markdown(data.decode("utf-8"), extensions=["tables"])
    elif kind == ".txt":
        body = f"<pre>{html.escape(data.decode("utf-8"))}</pre>"
    else:  # PDF: text only, so it reflows on the small screen
        text = "\n\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
        body = f"<pre>{html.escape(text)}</pre>"
    return page(body)


if __name__ == "__main__":
    app.run()  # local testing; use your host's HTTPS server for real use

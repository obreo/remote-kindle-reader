"""Private reader for the Kindle browser.

Setup:   pip install flask markdown pymupdf python-dotenv
Files:   put .md, .txt or .pdf files in a "docs" folder next to this script
Env:     READER_PASSWORD (long passphrase), SECRET_KEY (long random text)
Host it behind HTTPS only.
"""
import base64, hmac, html, os, time
from datetime import timedelta
from pathlib import Path
import io, json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import markdown
from flask import Flask, abort, redirect, render_template_string, request, session, url_for
import pymupdf
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

REPO = os.environ.get("GITHUB_REPO", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
TYPES = (".md", ".txt", ".pdf")
DOCS = Path(__file__).parent / "docs"
PASSWORD = os.environ["READER_PASSWORD"]
IDLE_SECONDS = 10 * 60
IMAGE_WIDTH = 1400  # pixels: sharp on Kindle and phone screens
HIGHLIGHTS = Path(__file__).parent / "highlights.json"
SYNC = os.environ.get("HIGHLIGHTS_TO_GITHUB", "1") == "1"  # token needs write access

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
body{max-width:40em;margin:0 auto;padding:.6em}
img{max-width:100%;height:auto}
.sheet{position:relative} .sheet img{display:block;width:100%}
.sheet button{position:absolute;background:transparent;border:0;padding:0;margin:0}
.sheet button.on{border:2px solid #000}
.bar a,.bar b{display:inline-block;padding:.5em .7em;border:1px solid #000;margin:0 .2em .4em 0}
</style>
{% if session.get('ok') %}<p><a href="/">All documents</a> | <a href="/logout">Lock</a></p>{% endif %}
{{ body|safe }}"""

LOGIN = """<h1>Sign in</h1>
<form method="post"><input type="password" name="password" autocomplete="off">
<input type="submit" value="Open"></form>"""

def github(url, accept, body=None):
    req = Request(url, data=body, method="PUT" if body else "GET",
                  headers={"Authorization": f"Bearer {TOKEN}",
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

HL_URL = f"https://api.github.com/repos/{REPO}/contents/highlights.json"


def load_highlights():
    """Returns (highlights, GitHub file version)."""
    if not SYNC:
        text = HIGHLIGHTS.read_text(encoding="utf-8") if HIGHLIGHTS.exists() else "{}"
        return json.loads(text), None
    try:
        info = json.loads(github(HL_URL, "application/vnd.github+json"))
    except HTTPError as e:
        if e.code == 404:
            return {}, None
        raise  # never overwrite saved highlights after a failed read
    return json.loads(base64.b64decode(info["content"])), info["sha"]


def save_highlights(marks, sha):
    text = json.dumps(marks)
    if not SYNC:
        HIGHLIGHTS.write_text(text, encoding="utf-8")
        return
    body = {"message": "Update highlights",
            "content": base64.b64encode(text.encode()).decode()}
    if sha:
        body["sha"] = sha
    github(HL_URL, "application/vnd.github+json", json.dumps(body).encode())


def pdf_view(name, data):
    n = request.args.get("p", 1, type=int)
    mode = request.args.get("mode", "")
    start = request.args.get("start", type=int)
    marks, sha = load_highlights()
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        total = doc.page_count
        n = min(max(n, 1), total)
        pg = doc[n - 1]
        pg.remove_rotation()  # keeps word positions and the image aligned
        saved = marks.get(name, {}).get(str(n), [])
        words = pg.get_text("words")

        def here(**extra):
            return url_for("read", name=name, p=n, **extra)

        if request.method == "POST":
            w = request.form.get("w", type=int)
            if w is None or w < 0:
                abort(400)
            if mode == "add" and w < len(words):
                if start is None:
                    return redirect(here(mode="add", start=w))
                a, b = sorted((start, w))
                lines = {}
                for x in words[max(a, 0):b + 1]:
                    key = (x[5], x[6])  # block, line
                    lines[key] = lines.get(key, pymupdf.Rect(x[:4])) | pymupdf.Rect(x[:4])
                saved.append([list(r) for r in lines.values()])
            elif mode == "del" and w < len(saved):
                saved.pop(w)
            else:
                abort(400)
            marks.setdefault(name, {})[str(n)] = saved
            save_highlights(marks, sha)
            return redirect(here(mode=mode))

        # crop the white margins
        area = pymupdf.Rect()
        for item in pg.get_bboxlog():
            area |= pymupdf.Rect(item[1])
        area &= pg.rect
        clip = pg.rect if area.is_empty else (area + (-6, -6, 6, 6)) & pg.rect

        for mark in saved:
            note = pg.add_highlight_annot([pymupdf.Rect(r) for r in mark])
            note.set_colors(stroke=(0.72, 0.72, 0.72))  # light gray for e-ink
            note.update()
        zoom = min(IMAGE_WIDTH / clip.width, 6)
        pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip,
                            colorspace=pymupdf.csGRAY)
        img = base64.b64encode(pix.tobytes("png")).decode()

    def button(rect, value, css=""):
        r = pymupdf.Rect(rect)
        return (f'<button name="w" value="{value}" class="{css}" style="'
                f'left:{(r.x0 - clip.x0) / clip.width * 100:.2f}%;'
                f'top:{(r.y0 - clip.y0) / clip.height * 100:.2f}%;'
                f'width:{r.width / clip.width * 100:.2f}%;'
                f'height:{r.height / clip.height * 100:.2f}%"></button>')

    buttons, hint = "", ""
    if mode == "add":
        buttons = "".join(button(x[:4], i, "on" if i == start else "")
                          for i, x in enumerate(words))
        hint = "Tap the first word." if start is None else "Now tap the last word."
        if not words:
            hint = "This page is a scan, so it has no words to highlight."
    elif mode == "del":
        buttons = "".join(button(r, i, "on") for i, mark in enumerate(saved) for r in mark)
        hint = "Tap a highlight to remove it." if saved else "No highlights on this page."

    def link(label, **args):
        return f'<a href="{html.escape(url_for("read", name=name, **args))}">{label}</a>'

    nav = ""
    if n > 1:
        nav += link("&lt; Prev", p=n - 1)
    nav += f"<b>{n}/{total}</b>"
    if n < total:
        nav += link("Next &gt;", p=n + 1)
    tools = (link("Done", p=n) if mode else
             link("Highlight", p=n, mode="add") + link("Remove", p=n, mode="del"))
    return page(f'<div class="bar">{nav}{tools}</div><p>{hint}</p>'
                f'<form method="post" class="sheet"><img alt="Page {n}" '
                f'src="data:image/png;base64,{img}">{buttons}</form>'
                f'<div class="bar">{nav}</div>')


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
    try:
        remote = github_documents()
    except URLError as e:
        app.logger.warning("GitHub unavailable: %s", e)
        remote = {}
    return {**remote, **local_documents()}

@app.route("/")
def index():
    items = "".join(
        f'<li><a href="{html.escape(url_for("read", name=n))}">{html.escape(n)}</a></li>'
        for n in documents())
    return page(f"<h1>Documents</h1><ul>{items or '<li>No files yet.</li>'}</ul>")


@app.route("/read/<name>", methods=["GET", "POST"])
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
        body = f"<pre>{html.escape(data.decode('utf-8'))}</pre>"
    else:
        return pdf_view(name, data)
    return page(body)


if __name__ == "__main__":
    app.run()  # local testing; use your host's HTTPS server for real use
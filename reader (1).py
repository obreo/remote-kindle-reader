"""Private reader for the Kindle browser.

Setup:   pip install flask markdown pymupdf python-dotenv
Files:   put .md, .txt or .pdf files in a "docs" folder next to this script
Env:     READER_PASSWORD (long passphrase), SECRET_KEY (long random text)
Host it behind HTTPS only.
"""
import base64, hmac, html, os, time
from datetime import timedelta
from functools import lru_cache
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
TYPES = (".md", ".txt", ".pdf", ".epub")
DOCS = Path(__file__).parent / "docs"
PASSWORD = os.environ["READER_PASSWORD"]
IDLE_SECONDS = 10 * 60
IMAGE_WIDTH = 1400  # pixels: sharp on Kindle and phone screens
HIGHLIGHTS = Path(__file__).parent / "highlights.json"
SYNC = os.environ.get("HIGHLIGHTS_TO_GITHUB") == "1"  # token needs write access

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
button.word{font:inherit;color:#000;background:transparent;border:0;padding:.1em;margin:0}
.hl{background:#bbb} button.word.hl{background:#bbb} button.word.on{outline:2px solid #000}
.sheet svg{display:block;width:100%;height:auto}
.sheet text{fill:#000;fill-opacity:0;white-space:pre;cursor:text}
.sheet text::selection{fill-opacity:0;background:rgba(0,0,0,.3)}
.sheet text.show{fill-opacity:1;font-family:serif}
.bar form{display:inline}
.bm{float:right} .bm button{font:inherit;padding:.4em .7em;border:1px solid #000;background:#fff;color:#000}
.bm button.saved{background:#000;color:#fff} .bar input[type=number]{width:4.5em}
.bar a,.bar b{display:inline-block;padding:.5em .7em;border:1px solid #000;margin:0 .2em .4em 0}
</style>
{% if session.get('ok') %}<p><a href="/">All documents</a> | <a href="/logout">Lock</a></p>{% endif %}
<div id="view">{{ body|safe }}</div>
<script>
(function(){
  var busy = false;
  document.addEventListener("click", function(e){
    var t = e.target, tap = t.tagName === "BUTTON" && t.name === "w";
    var link = t.tagName === "A" && t.hasAttribute("data-swap");
    if (!tap && !link) return;
    e.preventDefault();
    if (busy) return;
    busy = true;
    var url = tap ? t.form.getAttribute("action") : t.getAttribute("href");
    if (tap) t.className += " on";
    var x = new XMLHttpRequest();
    x.open(tap ? "POST" : "GET", url);
    if (tap) x.setRequestHeader("Content-Type", "application/x-www-form-urlencoded");
    x.onload = function(){
      var box = document.createElement("div");
      box.innerHTML = x.responseText;
      var fresh = box.querySelector("#view"), old = document.getElementById("view");
      if (!fresh || x.status !== 200) { location.reload(); return; }
      old.parentNode.replaceChild(fresh, old);
      if (link && window.history.replaceState) history.replaceState(null, "", url);
      if (link && t.hasAttribute("data-top")) window.scrollTo(0, 0);
      busy = false;
    };
    x.onerror = function(){ busy = false; };
    x.send(tap ? "w=" + t.value : null);
  });
})();
</script>"""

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


@lru_cache(maxsize=2)
def epub_to_pdf(data):
    """Lay the EPUB out on small pages, so it behaves like a PDF."""
    with pymupdf.open(stream=data, filetype="epub") as book:
        book.layout(rect=pymupdf.paper_rect("a6"), fontsize=12)
        return book.convert_to_pdf()


def pdf_view(name, data):
    args = request.args
    n = args.get("p", 1, type=int)
    start = args.get("start", type=int)
    mode = "hl" if args.get("mode") == "hl" else None
    view = "text" if args.get("view") == "text" else None
    marks, sha = load_highlights()
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        total = doc.page_count
        n = min(max(n, 1), total)
        pg = doc[n - 1]
        pg.remove_rotation()  # keeps word positions and the image aligned
        saved = marks.get(name, {}).get(str(n), [])
        words = pg.get_text("words")

        def address(**change):
            q = {"p": n, "mode": mode, "view": view, **change}
            return url_for("read", name=name, **{k: v for k, v in q.items() if v is not None})

        def marked(x):
            """Index of the highlight covering this word, or None."""
            mid = pymupdf.Point((x[0] + x[2]) / 2, (x[1] + x[3]) / 2)
            return next((i for i, m in enumerate(saved)
                         if any(mid in pymupdf.Rect(r) for r in m)), None)

        bookmarks = marks.get("_bookmarks", {}).get(name, [])

        if request.method == "POST" and request.form.get("w") == "bm":
            pages = sorted(set(bookmarks) ^ {n})  # add it, or remove it if present
            marks.setdefault("_bookmarks", {})[name] = pages
            save_highlights(marks, sha)
            return redirect(address(start=start))

        if request.method == "POST":
            w = request.form.get("w", type=int)
            if mode != "hl" or w is None or not 0 <= w < len(words):
                abort(400)
            if start is None and marked(words[w]) is not None:
                saved.pop(marked(words[w]))  # tapping a highlight removes it
            elif start is None:
                return redirect(address(start=w))
            else:
                a, b = sorted((start, w))
                lines = {}
                for x in words[max(a, 0):b + 1]:
                    key = (x[5], x[6])  # block, line
                    lines[key] = lines.get(key, pymupdf.Rect(x[:4])) | pymupdf.Rect(x[:4])
                saved.append([list(r) for r in lines.values()])
            marks.setdefault(name, {})[str(n)] = saved
            save_highlights(marks, sha)
            return redirect(address())

        area = pymupdf.Rect()  # crop the white margins
        for item in pg.get_bboxlog():
            area |= pymupdf.Rect(item[1])
        area &= pg.rect
        clip = pg.rect if area.is_empty else (area + (-6, -6, 6, 6)) & pg.rect
        if view == "text":  # keep pictures and lines, remove the printed letters
            pg.add_redact_annot(pg.rect, fill=False)
            pg.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        for mark in saved:
            note = pg.add_highlight_annot([pymupdf.Rect(r) for r in mark])
            note.set_colors(stroke=(0.72, 0.72, 0.72))  # light gray for e-ink
            note.update()
        zoom = min(IMAGE_WIDTH / clip.width, 6)
        pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip,
                            colorspace=pymupdf.csGRAY)
        img = base64.b64encode(pix.tobytes("png")).decode()

    buttons = ""
    for i, x in enumerate(words if mode else []):
        r = pymupdf.Rect(x[:4])
        buttons += (f'<button name="w" value="{i}" class="{"on" if i == start else ""}" style="'
                    f'left:{(r.x0 - clip.x0) / clip.width * 100:.2f}%;'
                    f'top:{(r.y0 - clip.y0) / clip.height * 100:.2f}%;'
                    f'width:{r.width / clip.width * 100:.2f}%;'
                    f'height:{r.height / clip.height * 100:.2f}%"></button>')
    src = f"data:image/png;base64,{img}"
    if mode and view != "text":
        content = f'<img alt="Page {n}" src="{src}">{buttons}'
    else:  # image with real text on top: visible in Text view, invisible otherwise
        show = "show" if view == "text" else ""
        layer = ""
        for x in words:
            h = x[3] - x[1]
            layer += (f'<text class="{show}" x="{x[0]:.1f}" y="{x[3] - 0.2 * h:.1f}" font-size="{h * 0.85:.1f}" '
                      f'textLength="{x[2] - x[0]:.1f}" lengthAdjust="spacingAndGlyphs">'
                      f'{html.escape(x[4])} </text>')
        content = (f'<svg viewBox="{clip.x0:.1f} {clip.y0:.1f} {clip.width:.1f} {clip.height:.1f}" '
                   f'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
                   f'<image x="{clip.x0:.1f}" y="{clip.y0:.1f}" width="{clip.width:.1f}" '
                   f'height="{clip.height:.1f}" xlink:href="{src}"/>{layer}</svg>{buttons}')

    def link(label, top=False, **change):
        extra = " data-top" if top else ""
        return f'<a data-swap{extra} href="{html.escape(address(**change))}">{label}</a>'

    nav = ""
    if n > 1:
        nav += link("&lt; Prev", True, p=n - 1)
    if n < total:
        nav += link("Next &gt;", True, p=n + 1)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{v}">'
                     for k, v in (("mode", mode), ("view", view)) if v)
    jump = (f'<form method="get" action="{html.escape(url_for("read", name=name))}">{hidden}'
            f'<input type="number" name="p" min="1" max="{total}" value="{n}"> / {total} '
            f'<input type="submit" value="Go"></form>')
    tools = link("Done", mode=None) if mode else link("Highlight", mode="hl")
    tools += link("Image view", view=None) if view else link("Text view", view="text")
    hint = ""
    if mode:
        hint = ("Now tap the last word." if start is not None else
                "Tap a first and last word. Tap a highlight to remove it.")
    sheet = ' class="sheet"'
    saved_here = n in bookmarks
    ribbon = (f'<form class="bm" method="post" action="{html.escape(address(start=start))}">'
              f'<button name="w" value="bm" class="{"saved" if saved_here else ""}">'
              f'{"&#9733; Saved" if saved_here else "&#9734; Bookmark"}</button></form>')
    return page(f'{ribbon}<div class="bar">{nav}{tools}</div><div class="bar">{jump}</div><p>{hint}</p>'
                f'<form method="post" action="{html.escape(address(start=start))}"{sheet}>'
                f'{content}</form><div class="bar">{nav}</div>')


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
            if p.suffix.lower() in TYPES}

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
    try:
        bookmarks = load_highlights()[0].get("_bookmarks", {})
    except (URLError, ValueError) as e:
        app.logger.warning("Bookmarks unavailable: %s", e)
        bookmarks = {}
    items = ""
    for name in documents():
        def link(label, **args):
            return f'<a href="{html.escape(url_for("read", name=name, **args))}">{label}</a>'
        saved = " ".join(link(f"p. {p}", p=p) for p in bookmarks.get(name, []))
        items += f"<li>{link(html.escape(name))}"
        items += f"<br>&#9733; {saved}</li>" if saved else "</li>"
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
        return pdf_view(name, epub_to_pdf(data) if kind == ".epub" else data)
    return page(body)


if __name__ == "__main__":
    app.run()  # local testing; use your host's HTTPS server for real use

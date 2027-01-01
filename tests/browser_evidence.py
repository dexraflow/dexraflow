"""What a browser test of the console leaves behind when it fails: for each open tab a picture, the page as text, its address, what is open as a dialog, what the
browser said and the last requests; and where the server's threads and its database stood. Once such a test failed in one run of many, and nothing was left that
could say why: the page, the server or the database had stood still for half a minute. Nothing here waits for long, because one of the three may still do.

The folder is the one that DEXRAFLOW_TEST_EVIDENCE names, or one in the test's own. All of it is made up. Headers are never kept, and of an address neither a code nor a token."""
import os
import re
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psycopg2

OPEN, KEPT, STOOD, SEEN = [], {}, deque(maxlen=20), {}          # the tabs, test -> its folder, when this program stood still, what `look` saw before the worker was told to end
WAIT = 3000                                                     # milliseconds for each question to a page
SECRET = re.compile(r"(?i)\b(code|state|nonce|code_challenge|code_verifier|[a-z_]*token|client_secret)=[^&#\s\"']+")
_beat = None


def plain(text):
    return SECRET.sub(r"\1=...", str(text))


def at(seconds):
    return datetime.fromtimestamp(seconds).strftime("%H:%M:%S.%f")[:-3]


def beat():
    """Notes when no thread of this program could run. An event, because the made-up HubSpot replaces `time.sleep`."""
    never, last = threading.Event(), time.time()
    while True:
        never.wait(0.25)
        if (now := time.time()) - last > 2:
            STOOD.append(f"{at(last)} to {at(now)}: this program stood still for {now - last:.1f} s")
        last = now


def watch(tab):
    """From now on `tab` notes what its page asks and what the browser says."""
    global _beat
    if _beat is None:
        _beat = threading.Thread(target=beat, daemon=True, name="evidence")
        _beat.start()
    tab.heard, tab.answers = deque(maxlen=200), {}
    tab.page.on("console", lambda m: tab.heard.append(f"{at(time.time())} {m.type}: {m.text}"))
    tab.page.on("pageerror", lambda e: tab.heard.append(f"{at(time.time())} error in the page: {e}"))
    tab.page.on("request", lambda r: tab.answers.setdefault(r, f"no answer yet (asked at {at(time.time())})"))
    tab.page.on("response", lambda r: tab.answers.update({r.request: str(r.status)}))
    tab.page.on("requestfailed", lambda r: tab.answers.update({r: f"failed: {r.failure}"}))
    OPEN.append(tab)


def asked(r, said):
    t = r.timing                                                # by the browser's own clock, and -1 for what has not happened
    begun = t["startTime"] / 1000 if t["startTime"] > 0 else 0
    took = f"{t['responseStart']:.0f} ms" if t["responseStart"] >= 0 else "-"
    return f"{at(begun) if begun else '?':12} {took:>9}  {said:14} {r.method} {plain(r.url)}"


def tried(ask):
    """An answer, or why there is none: a page that hangs is evidence too."""
    start = time.monotonic()
    try:
        return ask()
    except Exception as e:                                      # noqa: BLE001  whatever it is, the rest must still be kept
        return f"(no answer after {time.monotonic() - start:.1f} s: {str(e).splitlines()[0][:200]})"


def about(tab):
    page, body = tab.page, tab.page.locator("body")             # only through these two: `count` and `Page.evaluate` wait without an end for a page that hangs
    parts = {"address": plain(page.url),
             "open as a dialog": tried(lambda: body.evaluate("() => [...document.querySelectorAll('dialog')].map((x) => (x.open ? '' : '(not open) ') + x.innerText).join('\\n---\\n')", timeout=WAIT) or "nothing"),
             "the console": tried(lambda: body.evaluate("() => { const m = document.getElementById('main'); return m ? `shows ${m.dataset.at}, ${m.hasAttribute('aria-busy') ? 'and still reads' : 'and is ready'}` : 'is not this page'; }", timeout=WAIT)),
             "the last requests (begun, until the answer began, status)": "\n".join(asked(r, said) for r, said in list(tab.answers.items())[-60:]) or "none",
             "what the browser said": plain("\n".join(tab.heard)) or "nothing",
             "the page as text": plain(tried(lambda: body.inner_text(timeout=WAIT)))}
    return "\n\n".join(f"== {k}\n{v}" for k, v in parts.items()) + "\n"


def database(dsn):
    """What it is doing. Without the values in the statements: a sealed key can be among them."""
    out = []

    def ask():
        c = psycopg2.connect(dsn, connect_timeout=2, options="-c statement_timeout=2000")
        with c.cursor() as q:
            q.execute("select pid, usename, state, coalesce(wait_event_type || ' ' || wait_event, 'waits for nothing'), round(extract(epoch from clock_timestamp() - state_change)::numeric, 1), pg_blocking_pids(pid)::text, "
                      "left(regexp_replace(query, '''[^'']*(''|$)', '''...''', 'g'), 300) from pg_stat_activity where datname is not null and pid <> pg_backend_pid() order by state_change")
            out.extend(" | ".join(map(str, r)) for r in q.fetchall())
        c.close()
    t = threading.Thread(target=lambda: out.append(x) if (x := tried(ask)) else None, daemon=True)
    t.start()
    t.join(5)
    return "\n".join(out) or ("(it does not answer)" if t.is_alive() else "nobody asks it anything")


def look(w=None):
    """Where every thread of this program is at this moment, and what the database does."""
    names, frames = {t.ident: t.name for t in threading.enumerate()}, sys._current_frames()
    threads = "\n".join(f"-- {names.get(i, i)}\n{''.join(traceback.format_stack(f)[-14:])}" for i, f in frames.items() if names.get(i) != "evidence")
    return f"at {at(time.time())}\n\n== when this program stood still\n" + ("\n".join(STOOD) or "never for more than 2 s") + (f"\n\n== the database (pid | user | state | waits for | seconds | blocked by | statement)\n{database(w.pg.owner)}" if w else "") + f"\n\n== the threads\n{threads}"


@contextmanager
def before_it_ends(w):
    """Around a test's part with a worker: looks at the moment of the failure. Afterwards the worker is told to end, and waited for."""
    SEEN.clear()
    try:
        yield
    except BaseException:
        SEEN["then"] = tried(lambda: look(w))
        raise


def keep(test, when, own):
    """For the hook in conftest.py and for `closed`. Gives the folder."""
    if test in KEPT and when == "teardown" and not OPEN:
        return KEPT[test]
    name = re.sub(r"[^A-Za-z0-9]+", "-", test.split("::", 1)[-1]).strip("-")[:100]
    folder = KEPT[test] = KEPT.get(test) or (Path(os.environ["DEXRAFLOW_TEST_EVIDENCE"]) / name if os.environ.get("DEXRAFLOW_TEST_EVIDENCE") else Path(own) / "evidence")
    folder.mkdir(parents=True, exist_ok=True)
    text = "".join(f"######## {k}\n{v}\n" for k, v in SEEN.items()) + f"######## {when}\n{look(OPEN[0].w if OPEN else None)}"
    SEEN.clear()
    (folder / f"{when}-program.txt").write_text(text, encoding="utf-8")
    for n, tab in enumerate(OPEN, 1):
        to = folder / f"{when}-tab{n}{'-' + re.sub('[^a-z0-9]', '', str(tab.name).lower()) if getattr(tab, 'name', '') else ''}"
        to.with_suffix(".txt").write_text(tried(lambda t=tab: about(t)), encoding="utf-8")
        tried(lambda t=tab, f=to: t.page.screenshot(path=str(f.with_suffix(".png")), full_page=True, timeout=WAIT))
    return folder


@contextmanager
def closed(test, own):
    """For the fixture that gives out tabs: each is looked through at the end, and closed whatever comes of that."""
    made = []
    SEEN.clear()
    try:
        yield made
        for t in made:
            if t.page.url != "about:blank" or t.sent:           # one that was never opened has nothing to look through, and its error would only hide the first one
                t.good()
    except BaseException:
        tried(lambda: keep(test, "teardown", own))
        raise
    finally:
        for t in made:
            OPEN[:] = [x for x in OPEN if x is not t]
            t.context.close()

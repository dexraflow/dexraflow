"""The text of a policy in the console, in every order of what can happen to it: written, taken back, given another name, stored, answered, refused, no answer,
a colleague, another page and back, another login. What must hold is said once, in `END`, and by what a person sees, not by how the console keeps it."""
import os

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
from pg_server import owner_dsn  # noqa: E402
from test_server_console import browser, c, tab, w  # noqa: E402, F401

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")

WORLD = r"""
(first) => {
  const tick = () => new Promise((done) => { const c = new MessageChannel(); c.port1.onmessage = done; c.port2.postMessage(0); });
  const text = (name, more) => `policy: ${name}\n# ${more}\n`, said = (it, status = 200) => new Response(JSON.stringify(it), {status, headers: {"Content-Type": "application/json"}});
  const area = () => document.querySelector("#main textarea"), press = (name) => [...document.querySelectorAll("#main button")].find((b) => b.textContent === name);
  const names = (t) => (/^policy: (\S+)/m.exec(t) || [])[1];
  let s, held, asking = 0;
  window.fetch = async (path, {method = "GET", headers = {}, body} = {}) => {
    asking++;
    try {
      const what = body && JSON.parse(body), it = decodeURIComponent(path.split("/")[3] || "");
      if (path !== "/v1/session" && headers["X-Dexraflow-As"] !== s.who.as) return said({reason: "other_login"}, 409);
      if (path === "/v1/session") return said(s.who);
      if (path === "/v1/targets") return said({targets: []});
      if (path === "/v1/policies/check") return said({ok: true, name: names(what.text) || "none", problems: [], open_plans: 0});
      if (method === "POST") { asking--; try { return await new Promise((done, lost) => { held = {what, done, lost}; }); } finally { asking++; } }
      const all = s.stored[it];
      return all ? said({name: it, ...all[0], digest: "d", open_plans: 0, versions: all.map((v) => ({...v, digest: "d"}))}) : said({detail: "There is no such thing"}, 404);
    } finally { asking--; }
  };
  /** Until nothing is asked and the page of this address is there. Behind a request that has no answer yet everything else waits, so there it is enough that nothing moves. */
  const settle = async () => {
    const main = document.querySelector("#main"), end = Date.now() + 5000;
    for (let n = 0; n < 8; n++) {
      await tick();
      if (asking || !held && (main.dataset.at !== location.hash || main.hasAttribute("aria-busy"))) n = 0;
      if (Date.now() > end) throw new Error(`it does not come to rest at ${location.hash}: asking ${asking}, shows ${main.dataset.at}, busy ${main.hasAttribute("aria-busy")}`);
    }
  };
  const seen = (what, it) => new Promise((done) => it.addEventListener(what, done, {once: true}));
  const put = (name, t, by, enabled = true) => (s.stored[name] ||= []).unshift({version: ++s.n, text: t, enabled, by, at: "2026-12-01T10:00:00Z"});
  const arrive = ({text: t, instead_of}) => {                 // as `Store.stored_already` decides
    const name = names(t) || "none", now = (s.stored[name] || [])[0];
    if ((now ? now.version : 0) !== instead_of && !(now && now.enabled && now.text === t && now.by === "me")) return said({detail: "Another version", reason: "other_version"}, 409);
    if ((now ? now.version : 0) === instead_of) put(name, t, "me");
    return said({name, version: s.stored[name][0].version, digest: "d", enabled: true}, 201);
  };
  const visit = async (where) => { if (location.hash !== "#" + where) { const there = seen("hashchange", window); location.hash = where; await there; } await settle(); };
  const write = (t) => { const it = area(); it.value = t; it.dispatchEvent(new Event("input", {bubbles: true})); s.wrote = t; s.where = s.page; (s.at[s.page] ||= new Set()).add(t); };
  const here = () => location.hash === "#policies/" + s.page && area();
  const answer = (how) => { const h = held; held = null; how(h); };
  const marks = () => /This is your text as you left it|This policy was changed while you wrote/.test(document.querySelector("#main").textContent);
  const DO = {
    write: () => here() && !s.gone && write(text(s.page === "-new" ? "a" + s.n : s.page, "mine " + s.k++)),
    back: () => here() && !s.gone && s.wrote && s.wrote !== s.began && write(s.began),
    rename: () => here() && !s.gone && write(text("b", "mine " + s.k++)),
    store: async () => {
      if (!here() || held || s.gone || !area().value) return false;
      s.wrote = area().value; s.where = s.page; (s.at[s.page] ||= new Set()).add(s.wrote);
      press("Store it").click(); await settle();
      const it = document.querySelector("dialog"), closed = seen("close", it);
      it.querySelector("button[value=yes]").click();
      await closed; await settle();
    },
    ok: () => held && answer((h) => { const r = arrive(h.what); if (r.ok) { s.told.add(h.what.text); s.page = names(h.what.text); s.known[s.page] = h.what.text; } h.done(r); }),
    lost: () => held && answer((h) => { if (arrive(h.what).ok) s.known[names(h.what.text)] = h.what.text; h.lost(new TypeError("no answer")); }),
    never: () => held && answer((h) => h.lost(new TypeError("no answer"))),
    refused: () => held && answer((h) => h.done(said({detail: "No", reason: "forbidden"}, 403))),
    colleague: () => !s.jo && (s.jo = put("a", text("a", "of a colleague"), "Jo")),
    off: () => !s.jo && s.stored.a[0].enabled && (s.jo = put("a", s.stored.a[0].text, "Jo", false)),
    leave: async () => {
      if (held && s.page !== "-new") return false;            // every other page waits for the answer
      if (s.wrote === s.known[s.page]) s.wrote = null;        // the server has it, so nobody would miss it
      await visit("targets"); await visit("policies/" + s.page); if (!marks() && area().value === s.wrote) s.told.add(s.wrote); if (s.page !== "-new" && !press("Go on with my text")) s.known[s.page] = s.stored[s.page][0].text;
    },
    mine: () => { const b = press("Go on with my text"); if (!b) return false; if (!held) s.known[s.page] = s.stored[s.page][0].text; b.click(); },
    theirs: () => { const b = [...document.querySelectorAll("#main button")].find((x) => x.textContent.startsWith("Take version")); if (!b) return false; if (!held) s.wrote = null; b.click(); },
    other: async () => { if (s.gone) return false; s.who = {...s.who, as: "somebody-else", name: "Jo Other"}; s.gone = true; if (held) answer((h) => h.done(said({reason: "other_login"}, 409))); await settle(); await visit("targets"); },
  };
  const warns = () => !dispatchEvent(new Event("beforeunload", {cancelable: true}));
  /** What has to be true, whatever happened. Gives what is not. */
  const END = async () => {
    const wrong = [], before = warns();
    if (held) return before ? [] : ["nothing warns while the end is not known"];
    if (here() && s.where === s.page && s.wrote && s.wrote !== s.known[s.page] && !s.gone && area().value !== s.wrote && !s.told.has(s.wrote)) wrong.push("the field changed by itself");
    let any = false, kept = false;
    for (const name of ["a", "b", "-new"]) {
      if (name !== "-new" && !s.stored[name]) continue;
      await visit("targets"); await visit("policies/" + name);
      const now = name === "-new" ? {text: "", enabled: true} : s.stored[name][0], v = area().value, marked = marks();
      any ||= marked; kept ||= marked && v === s.wrote;
      if (!marked && v !== now.text) wrong.push(`${name}: the field has another text than the server, and nothing says so`);
      if (marked && v === now.text && now.enabled && name !== "-new") wrong.push(`${name}: what the server has is called not stored`);
      if (marked && !(s.at[name] || new Set()).has(v) && !(names(v) === name && [...Object.values(s.at)].some((x) => x.has(v))) && !(v === "" && s.at["-new"])) wrong.push(`${name}: called theirs, and never written for it`);
      if (s.gone && (marked || /mine \d/.test(v) && !s.stored[name]?.some((x) => x.text === v))) wrong.push(`${name}: the first person's text is there`);
    }
    if (any !== warns()) wrong.push(any ? "nothing warns" : "it warns of nothing");
    const there = Object.values(s.stored).some((x) => x[0].text === s.wrote) || s.told.has(s.wrote) || s.wrote === s.known[s.where];
    if (s.wrote && !s.gone && !kept && !there) wrong.push("what was written last is gone");
    return wrong;
  };
  window.play = async (start, steps) => {
    held = null;
    s = {n: 0, k: 0, who: {...first}, stored: {}, at: {}, told: new Set(), page: start, wrote: null, known: {}, gone: false};
    put("a", text("a", "the first"), "me"); s.known[start] = s.began = start === "-new" ? "" : s.stored.a[0].text;
    whose = ""; me = null; news = null; waiting.clear(); line = Promise.resolve(); (typeof texts === "undefined" ? drafts : texts).clear();
    if (typeof storing !== "undefined") storing.clear();
    location.hash = "targets"; await settle(); await route(); await visit("policies/" + start);
    try {
      for (const x of steps) { const did = await DO[x](); if (!did && did !== undefined) return null; await settle(); }
      return {wrong: await END()};
    } catch (e) {
      return {wrong: [e.message]};
    }
  };
  /** Every order of these steps, up to so many. One that cannot happen is not gone on with. */
  window.every = async (start, begin, words, depth) => {
    const bad = []; let n = 0;
    const go = async (steps) => {
      const end = await play(start, steps);
      if (!end) return;
      n++;
      if (end.wrong.length) { bad.push([steps.join(" "), ...end.wrong]); return; }
      if (steps.length - begin.length < depth) for (const x of words) await go([...steps, x]);
    };
    await go(begin);
    return {n, bad};
  };
}
"""
WORDS = ["write", "back", "rename", "store", "ok", "lost", "never", "refused", "colleague", "off", "leave", "mine", "theirs", "other"]


def every(tab, c, start, begin, depth):
    t = tab(c.admin)
    t.open("targets")
    t.page.evaluate(WORLD, t.page.evaluate("me"))
    t.page.set_default_timeout(0)
    return t.page.evaluate("([start, begin, words, depth]) => every(start, begin, words, depth)", [start, begin, WORDS, depth])


@pytest.mark.parametrize("start, begin, depth, least", [("a", [], 3, 200), ("a", ["write", "store"], 2, 90), ("a", ["rename", "store"], 2, 90), ("-new", ["rename", "store"], 2, 90), ("a", ["off", "store"], 2, 40)])
def test_no_text_is_lost_or_wrong_in_any_order(tab, w, c, start, begin, depth, least):
    said = every(tab, c, start, begin, depth)
    assert said["n"] >= least and not said["bad"], (said["n"], len(said["bad"]), said["bad"][:20])

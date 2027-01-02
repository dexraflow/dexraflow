"use strict";
/* The console. It is a program like any other: whatever it shows or does, it asks the API for, and it can do nothing that the API refuses.
   Three rules hold everywhere. What comes from the server goes into the page as text (`h` below), never as HTML. Nothing is kept in the
   browser: when the page is closed, all of it is gone. And it never approves: an approval is signed on the approver's own computer. */

// ------------------------------------------------------------ text, and the page
/** As `dexraflow.util.spelled`: a character that shows nothing, or changes how others are shown, is spelled out. \p{C} and \p{Z} are what Python's isprintable refuses. */
const NOTHING = /[\p{C}\p{Z}\u034F\u115F\u1160\u17B4\u17B5\u2800\u3164\uFFA0\u180B-\u180F\uFE00-\uFE0F\u{E0100}-\u{E01EF}]/gu;
const SHORT = {"\n": "\\n", "\r": "\\r", "\t": "\\t"};
function spelled(text) {
  return String(text).replace(NOTHING, (c) => {
    if (c === " " || SHORT[c]) return SHORT[c] || c;
    const n = c.codePointAt(0), hex = (size) => n.toString(16).padStart(size, "0");
    return n < 0x100 ? "\\x" + hex(2) : n < 0x10000 ? "\\u" + hex(4) : "\\U" + hex(8);
  });
}

/** An element with these properties, and inside of it other elements or text. There is no way to give it HTML. */
function h(tag, props, ...inside) {
  const it = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (typeof v === "function") it.addEventListener(k, v);
    else if (k === "value") it.value = v;
    else it.setAttribute(k, v === true ? "" : v);
  }
  it.append(...inside.flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false && x !== "").map((x) => x instanceof Node ? x : document.createTextNode(spelled(x))));
  return it;
}
const $ = (id) => document.getElementById(id);
const some = (rows, make) => rows && rows.length ? make(rows) : null;
const many = (n, one, more) => `${n} ${n === 1 ? one : more || one + "s"}`;
/** A value from outside. In an element of its own, so that letters that run from right to left cannot turn around what stands beside it. */
const val = (x, props) => h("bdi", props, x);
const code = (x) => h("code", {dir: "ltr"}, x);
const p = (...x) => h("p", null, ...x);
const note = (...x) => h("p", {class: "note"}, ...x);
const list = (rows) => h("ul", null, rows.map((x) => h("li", null, x)));
const section = (title, ...x) => h("section", null, h("h2", null, title), ...x);
const link = (to, word) => h("a", {href: "#" + to.split("/").map(encodeURIComponent).join("/")}, word || to.split("/").pop());
const time = (iso) => {
  const d = new Date(iso || "");
  return isNaN(d) ? "" : h("time", {datetime: d.toISOString()}, `${d.getUTCDate()} ${"Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ")[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${d.toISOString().slice(11, 16)} UTC`);
};
const facts = (rows) => h("dl", null, rows.filter(Boolean).filter(([, x]) => x !== null && x !== undefined && x !== "" && x !== false).map(([name, x]) => h("div", null, h("dt", null, name), h("dd", null, x instanceof Node || Array.isArray(x) ? x : val(x)))));
/** A table on a wide screen. On a narrow one each row is a block, and each cell says what it is. */
const table = (caption, heads, rows) => h("table", null, h("caption", {class: "hush"}, caption), h("thead", null, h("tr", null, heads.map((x) => h("th", {scope: "col"}, x)))),
  h("tbody", null, rows.map((row) => h("tr", null, row.map((x, i) => h("td", {"data-is": heads[i]}, h("div", null, x instanceof Node || Array.isArray(x) ? x : val(x ?? ""))))))));
const code12 = (x) => code((x || "").slice(0, 12));

let last = 0;
function say(...words) {                                    // for a screen reader, and for a moment at the edge of the page
  $("said").replaceChildren(...words);
  clearTimeout(last);
  last = setTimeout(() => $("said").replaceChildren(), 8000);
}

// ------------------------------------------------------------ asking the API
class Problem extends Error {
  constructor(said, status, id, certain = false) {          // `certain`: the server refused it. Otherwise it is not known whether it did it
    super(said.detail || "The server's answer cannot be read.");
    Object.assign(this, {status, said, certain, fix: said.fix || "", reason: said.reason || "", id: said.request_id || id || ""});
  }
}
class Gone extends Error {}                                 // the person has gone on to another page, so nobody waits for this answer

const TRIES = 3, LONGEST = 60, PATIENCE = 45;              // seconds. The server ends its own work long before that, so whatever takes longer is not going to answer
const waiting = new Map();                                  // what was sent and not answered for certain -> its Idempotency-Key. So the same thing sent again is the same request, also after a lost answer
let line = Promise.resolve();                               // one request after the other: the server takes only a few of one project at once
const pause = (s) => new Promise((done) => setTimeout(done, s * 1000));
const word = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");

function ask(path, method = "GET", body = undefined) {
  const at = shown, as = shows(), mine = line.then(() => send(path, method, body, at, as));       // whom the page showed when this was pressed, and not when its turn comes
  line = mine.catch(() => {});
  return mine;
}
const post = (path, body) => ask(path, "POST", body);

let last_as = "";                                           // while nobody knows yet who signed in instead, the page still shows this one
const shows = () => me ? me.as : last_as;

async function send(path, method, body, at, as = shows()) {
  const what = method === "GET" ? "" : JSON.stringify([method, path, body]);
  if (what && !waiting.has(what)) waiting.set(what, word());
  const headers = {"X-Dexraflow-Console": "1", Accept: "application/json", ...(body === undefined ? {} : {"Content-Type": "application/json"}), ...(what ? {"Idempotency-Key": waiting.get(what)} : {}), ...(as ? {"X-Dexraflow-As": as} : {})};
  for (let n = 1; ; n++) {
    if (method === "GET" && at !== shown) throw new Gone();
    const end = new AbortController(), clock = setTimeout(() => end.abort(), PATIENCE * 1000);
    let r, said;
    try {
      r = await fetch(path, {method, headers, body: body === undefined ? undefined : JSON.stringify(body), credentials: "same-origin", redirect: "error", cache: "no-store", signal: end.signal});
      said = await r.json().catch((e) => { if (e instanceof SyntaxError) return {}; throw e; });
    } catch {
      throw new Problem({detail: "The server did not answer, so it is not known whether it got this.", fix: "Check your connection, and try again."}, 0);
    } finally {
      clearTimeout(clock);
    }
    if ((r.status === 429 || r.status === 503) && said.reason !== "held" && n < TRIES) {
      const s = Math.min(LONGEST, Math.max(1, Number(r.headers.get("Retry-After")) || 2));
      say(`The server is busy. Trying again in ${many(s, "second")}.`);
      await pause(s);
      continue;
    }
    const certain = r.ok || (r.status < 500 && r.status !== 408 && r.status !== 429);
    if (certain) waiting.delete(what);                      // answered for certain. Whatever is sent next is something new
    if (r.ok) return said;
    if (said.reason === "other_login") {                     // another tab signed in as somebody else. Nothing was done, and this one starts anew
      last_as = shows();
      me = null;
      leaveQuestions();
      setTimeout(route);
      throw new Gone();
    }
    if (r.status === 401 && me && me.signed_in) {
      if (unstored() && what) throw new Problem({detail: "Your session is over, so nothing was done.", fix: "Your text is still here. Sign in in a new tab, come back to this one, and press the button again.", reason: "session_over"}, 401, "", certain);
      me = {signed_in: false, over: true, login: true};
      leaveQuestions();
      setTimeout(route);
      throw new Gone();
    }
    throw new Problem(said, r.status, r.headers.get("X-Request-Id"), certain);
  }
}

/** What went wrong, what to do, and the number by which the server's log has it. */
function wrong(e, again) {
  if (!(e instanceof Problem)) return h("div", {class: "box bad", role: "alert"}, h("h2", null, "This page has a problem"), p("Dexraflow's console could not show this. ", val(e && e.message)));
  return h("div", {class: "box bad", role: "alert"}, h("h2", null, e.status === 403 ? "This is not for you" : e.status === 404 ? "This is not there" : "This did not work"), p(val(e.message)), e.fix && p(val(e.fix)),
    some(e.said.problems, mistakes), e.reason === "session_over" && signInHere("Sign in in a new tab", true), e.id && note("Request ", code(e.id)), again && h("button", {type: "button", click: again}, "Try again"));
}
const mistakes = (rows) => h("ul", {class: "mistakes"}, rows.map((x) => h("li", null, x.line ? h("b", null, `Line ${x.line}: `) : "", x.field ? [code(x.field), " "] : "", val(x.message))));

/** A button that does one thing. While it runs it cannot be pressed again, and what goes wrong is said right below it. */
function button(name, run, kind = "") {
  const out = h("div", {class: "after"}), it = h("button", {type: "button", class: kind, click: () => busy(it, out, run)}, name);
  return h("div", {class: "do"}, it, out);
}
async function busy(it, out, run) {
  if (it.getAttribute("aria-disabled")) return;
  it.setAttribute("aria-disabled", "true");                 // not `disabled`: the keyboard's place on the page would be lost
  out.replaceChildren();
  say();                                                    // what is there still was about something before
  try {
    await run();
  } catch (e) {
    if (!(e instanceof Gone)) out.replaceChildren(wrong(e));
  } finally {
    it.removeAttribute("aria-disabled");
  }
}
function form(fields, name, run, kind = "main") {
  const out = h("div", {class: "after"}), go = h("button", {type: "submit", class: kind}, name);
  const it = h("form", {submit: (e) => { e.preventDefault(); busy(go, out, () => run(it)); }}, fields, h("div", {class: "do"}, go, out));
  return it;
}
let fields = 0;
function field(label, props, help) {
  const id = `f${++fields}`, {tag = "input", inside = [], ...more} = props;
  return h("div", {class: "field"}, h("label", {for: id}, label), help && h("p", {class: "note", id: id + "h"}, help), h(tag, {id, "aria-describedby": help && id + "h", autocomplete: "off", spellcheck: "false", ...more}, inside));
}
const of = (it, name) => it.elements[name].value.trim();

/** Ask before something that cannot be taken back. Gives what was written, or null. */
function sure(title, inside, yes, why = "") {
  return new Promise((done) => {
    const note = why && field(why, {tag: "textarea", name: "why", rows: 3, maxlength: 300});
    const it = h("dialog", {"aria-labelledby": "sure", close: () => { it.remove(); done(it.returnValue === "yes" ? (note ? note.querySelector("textarea").value.trim() : "") : null); }},
      h("form", {method: "dialog"}, h("h2", {id: "sure"}, title), inside, note, h("div", {class: "row"}, h("button", {value: "no"}, "Go back"), h("button", {value: "yes", class: "danger"}, yes))));
    document.body.append(it);
    it.showModal();
  });
}
/** What was asked about one person's project must not be answered for another's: as if "Go back" had been pressed. */
const leaveQuestions = () => { for (const it of document.querySelectorAll("dialog")) it.close(); };
function copied(text, name = "Copy") {
  const it = h("button", {type: "button", click: async () => {
    try { await navigator.clipboard.writeText(text); say("Copied."); } catch { getSelection().selectAllChildren(it.previousElementSibling); say("Select it and copy it by hand."); }
  }}, name);
  return h("div", {class: "copy"}, code(text), it);
}

// ------------------------------------------------------------ words
const STANDS = {awaiting_approval: ["waiting for a decision", "wait"], approved: ["approved", "wait"], applying: ["sent, not verified yet", "look"], recovered: ["recovered", "good"], not_needed: ["was done already", "good"],
  failed: ["failed", "bad"], unresolved: ["uncertain", "bad"], rejected: ["rejected", ""], cancelled: ["cancelled", ""], expired: ["expired", ""], invalidated: ["no longer fit", "look"],
  complete: ["complete", "good"], not_due: ["not due", "good"], invalid_data: ["with invalid data", "look"], conflict: ["in conflict", "look"], unknown: ["not known", "look"], recoverable: ["can be recovered", "wait"]};
const RUNS = {queued: ["waits for a worker", "wait"], running: ["running", "wait"], waiting: ["waits for its next turn", "wait"], finished: ["finished", ""], failed: ["failed", "bad"], cancelled: ["cancelled", ""]};
const KINDS = {inspect: "look at an execution", plan: "make a plan", apply: "apply what was approved", close: "close what was interrupted", detect: "look for failed executions", check: "check a connection", revoke: "withdraw a login at HubSpot"};
const LEFT = {decided: "a person decided about it, or about one of its leads, before, so another plan is made only on request", unsettled: "not everything could be read, or a write may still be on its way", in_use: "a plan for it is being applied, or was made a moment ago"};
const SERVICES = {n8n: "n8n", hubspot: "HubSpot", lemlist: "lemlist", slack: "Slack"};
const FOR_A_PERSON = {unresolved: "Nobody knows whether this was written. Look at the services yourself before anything else is done.", failed: "This was not written, or not all of it. Look at why, and correct it by hand or ask for a new plan.",
  applying: "This was sent, and is not verified yet. If no job works on it, apply it again: Dexraflow then only looks what became of it, or goes on."};
/** A server for customers writes nothing until its security requirements were shown. Then nobody has to approve, and nothing here may ask for it. */
const writesNothing = (...more) => h("div", {class: "box look"}, h("h2", null, "This server writes nothing yet"), p("Dexraflow looks for failed executions and makes plans here. It does not write to any service, and it takes no approval. Whoever runs this server switches that on, after its security requirements were shown."), ...more);
const RAN_OUT = () => ["The approval ran out before it was applied, so nothing was written. ", link("look", "Ask for a new plan"), "."];
const CLOSED = () => ["It was closed before it was applied. Open it to see why. When the leads are still not right, ", link("look", "ask for a new plan"), ". When nobody had approved it and nothing has to be done, an approver can put it away there."];
const badge = ([name, tone]) => h("span", {class: "badge " + tone}, name);
const stands = (x) => badge(STANDS[x] || [x, ""]);
const counted = (rows) => { const n = {}; for (const x of rows) n[x] = (n[x] || 0) + 1; return n; };
const counts = (n) => h("ul", {class: "counts"}, Object.entries(n).map(([x, k]) => h("li", null, h("b", null, k), " ", stands(x))));
const may = (role) => (me.roles || []).includes(role);
const only = (role, what) => note(`Only ${role === "viewer" ? "a member" : /^[aeo]/.test(role) ? "an " + role : "a " + role} of this project can ${what}.`);
const rows = (said, name) => said[name] || Object.values(said).find(Array.isArray) || [];

// ------------------------------------------------------------ the screens: each gives what to show
let me = null, shown = 0, timer = 0;
let whose = "", news = null;                                // whom this page showed last, and what the next screen says first
let touched = Date.now();                                  // when a person last did something here
for (const x of ["keydown", "pointerdown", "pointermove"]) addEventListener(x, () => { touched = Date.now(); }, {passive: true});
/** The texts of policies that were opened here: name -> `text`, as it is in the field, `base` and `version`, what the server is known to have and what the text began from, and `sent`, what
    somebody asked to store and the server neither took nor refused as far as is known (`going`: it is on its way). They are kept as long as this page is open, and nowhere else. */
const texts = new Map(), NEW = "-new";                     // no policy can have this name
const draft = (it) => Boolean(it) && (it.text !== it.base || it.sent !== null), unstored = () => [...texts.values()].some(draft);
/** Nothing is decided about a text that is on its way. */
const still = (it, run) => async () => it.going ? say("This text is on its way to the server. Wait for the answer.") : run();
const back = (it) => Object.assign(it, {text: it.base, sent: null});
let leaving = false;
addEventListener("beforeunload", (e) => { if (unstored() && !leaving) e.preventDefault(); });
const later = (s, run) => { const at = shown; timer = setTimeout(() => at === shown && run(), s * 1000); };
/** With a button for the page after this one. */
function paged(first, get, make) {
  const it = h("div", null, make(first)), more = (next) => next && button("Show older ones", async () => {
    const said = await get(next);
    it.lastChild.remove();
    it.append(make(said), more(said.next) || "");
  });
  it.append(more(first.next) || "");
  return it;
}

const signInHere = (name, apart) => h("a", {class: "button" + (apart ? "" : " main"), href: "/auth/login?back=" + encodeURIComponent("/console/" + location.hash), target: apart && "_blank"}, name);
function signIn() {
  if (unstored()) return [h("div", {class: "box look"}, p("Your session is over. The text of your policy is not stored, and it is still here as long as this tab is open."), p("Sign in in a new tab. Then come back to this one, and go on.")),
    h("div", {class: "row"}, signInHere("Sign in in a new tab", true), button("I have signed in", start, "main"))];
  return [me.over && h("div", {class: "box look"}, p("Your session is over. Sign in again to go on.")), p("Dexraflow finds what a failed workflow left undone, and proposes the exact correction. A person approves it, and only then it is written."),
    me.login ? signInHere("Sign in") : h("div", {class: "box"}, p("This server has no login for the console. It can be used with the command line: "), code("dexraflow login" + (me.api ? ` --server ${me.api}` : "")))];
}

function newProject() {
  if (me.may_create === "off") return [p("You are signed in, ", val(me.name), ". You are not in a project, and projects cannot be made here."), note("Ask an admin of your project, or whoever runs this server, to add you.")];
  return [p("You are signed in, ", val(me.name), ". You are not in a project yet. Whoever makes one is its admin."), form([
    field("Name of the project", {name: "name", required: true, maxlength: 80}, "Such as the name of your company. Others in the project see it."),
    me.may_create === "invite" && field("Invite code", {name: "invite", required: true, maxlength: 200}, "Whoever runs this server gave it to you. It counts once.")], "Create the project", async (it) => {
    let had = false;
    try {
      await post("/v1/projects", {name: of(it, "name"), ...(me.may_create === "invite" ? {invite: of(it, "invite")} : {})});
    } catch (e) {
      if (e.reason !== "has_project") throw e;
      had = true;                                           // made before, and the answer was lost on its way or came to another tab
    }
    whose = "";                                             // the same person, who has a project now
    known(await ask("/v1/session"));                        // and not the whole page as it stands: the overview would ask a dozen things first, one after the other
    if (had && me.project) news = h("div", {class: "box look"}, p("This login is in the project ", val(me.project.name), " already."));
    if (location.hash === "#connections") await route(); else location.hash = "connections";
    if (!had) say("The project is there.");
  })];
}

const onlyLooks = (mode) => Boolean(mode) && mode !== "approval_required";
const OPEN = ["awaiting_approval", "approved", "applying"];
const overdue = (x) => x.expired && ["awaiting_approval", "approved"].includes(x.status);        // the server notes that the time is over only when somebody tries
const standing = (x) => overdue(x) ? "expired" : x.status;
const until = (x) => onlyLooks(x.mode) ? "no, the policy only looks" : x.expired ? "the time is over" : x.expires_at ? ["until ", time(x.expires_at)] : "";
const batchRows = (said) => table("Recovery plans by batch", ["Batch", "Workflow", "Leads", "Stands at", "Made", "Can be approved"], said.batches.map((b) => [link("recovery/" + b.id), [val(b.workflow), h("br"), h("small", null, "execution ", code(b.execution))], String(b.leads), counts(b.progress), time(b.created_at), b.waiting || onlyLooks(b.mode) && b.progress.awaiting_approval ? until(b) : ""]));
const planRows = (said) => table("Recovery plans for one lead", ["Plan", "Policy", "Execution", "Stands at", "Made", "Can be approved"], rows(said, "plans").map((x) => [link("recovery/" + x.id), x.policy, code(x.execution), stands(standing(x)), time(x.created_at), x.status === "awaiting_approval" ? until(x) : ""]));

async function overview() {
  const project = await ask("/v1/project"), {policies} = await ask("/v1/policies"), {connections} = await ask("/v1/connections"), batches = await ask("/v1/recovery/batches?waiting=true"), single = await ask("/v1/recovery/plans?status=awaiting_approval&alone=true");
  single.plans = single.plans.filter((x) => !x.expired && !onlyLooks(x.mode));
  const ready = {}, needs = new Map();                      // one row for a batch, or a plan of its own, and each way in which its plans need somebody
  let further = false;
  for (const [status, limit] of [["unresolved", 50], ["failed", 50], ["applying", 50], ["approved", 200], ["expired", 200], ["invalidated", 200]]) {
    let next = "";
    for (let pages = status === "invalidated" ? 5 : 1; pages && next !== null; pages--) {        // each new version of a policy closes all that waits, so these can be many, and most of them need nobody
      const said = await ask(`/v1/recovery/plans?status=${status}&limit=${limit}${status === "expired" ? "&approved=true" : ""}${next && "&before=" + next}`);        // a proposal that nobody approved in time needs nobody
      next = said.next;
      for (const x of said.plans) {
        const to = x.batch || x.id, now = standing(x), row = to + " " + now;
        if (now === "approved") (ready[to] ||= []).push(x); else if (!x.settled) needs.set(row, [...needs.get(row) || [], x]);
      }
    }
    further ||= next !== null;
  }
  const approvers = Array.isArray(project.approvers) ? project.approvers.length : Number(project.approvers || 0), n = batches.batches.length + single.plans.length, not = connections.filter((c) => !c.confirmed);
  const begun = connections.some((c) => c.service === "n8n") && connections.some((c) => c.service === "hubspot") && policies.length;
  return [
    !project.writes && writesNothing(),
    project.paused && h("div", {class: "box look"}, h("h2", null, "This project is paused"), p("Nothing is looked for and nothing is written until whoever runs this server ends the pause.")),
    !approvers && h("div", {class: "box look"}, h("h2", null, "This project has no approver yet"), p("Plans can be made, and nobody can approve them. Whoever runs this server adds an approver, with the key that the approver signs with. An admin cannot do it here, so that nobody who takes over an admin's login can approve.")),
    !begun && section("First steps", h("ol", {class: "steps"}, [["connections", "Connect n8n", connections.some((c) => c.service === "n8n")], ["connections", "Connect HubSpot", connections.some((c) => c.service === "hubspot")], ["policies/" + NEW, "Store a policy", policies.length]].map(([to, name, done]) => h("li", null, done ? [name, " ", badge(["done", "good"])] : link(to, name))))),
    section(project.writes ? "Waits for a decision" : "Proposed", !n && p(project.writes ? "Nothing waits." : "There is no open plan."), some(batches.batches, () => batchRows(batches)), some(single.plans, () => planRows(single)), (batches.next || single.next) && p("There are more. ", link("recovery", "See all plans"))),
    some(Object.entries(ready), (x) => section("Approved, and not applied yet", p(!project.writes ? "Nothing of it is written, because this server writes nothing yet." : project.paused ? "Nothing is written while the project is paused." : may("operator") ? "Nothing is written until somebody applies it. Open it to do that." : "Nothing is written until an operator of this project applies it."),
      table("Plans that are approved", ["Plan or batch", "Approved", "Counts"], x.map(([to, y]) => [link("recovery/" + to), many(y.length, "plan"), ["until ", time(y.map((z) => z.expires_at).sort()[0])]])))),
    section("Needs a person", !needs.size && !not.length && !further && p("Nothing."),
      some([...needs.values()].map((y) => [[link("recovery/" + (y[0].batch || y[0].id)), y[0].batch && `, ${many(y.length, "plan")}`, y[0].batch && !y[1] && [": ", link("recovery/" + y[0].id)]], stands(standing(y[0])), ({expired: RAN_OUT, invalidated: CLOSED}[standing(y[0])] || (() => FOR_A_PERSON[y[0].status]))()]),
        (x) => [table("Plans that need a person", ["Plan", "Stands at", "What to do"], x), note("When it was corrected since, it leaves this list after the next look at its execution, if the policy still covers that change. ", may("operator") && link("look", "Look at an execution"))]),
      further && p("There are more. ", link("recovery", "See all plans")),
      some(not, (x) => list(x.map((c) => [link("connections", SERVICES[c.service] || c.service), " was not opened with its key yet. Check the connection."])))),
    section("The last look of each policy", policies.length ? policies.map(lastLook) : p("There is no policy yet. ", may("admin") ? link("policies/" + NEW, "Store one") : "An admin stores one.")),
  ];
}

function lastLook(x) {
  const l = x.last_look;
  return h("article", null, h("h3", null, link("policies/" + x.name, x.name), " ", x.enabled ? "" : badge(["switched off", ""])),
    !x.enabled ? p("Dexraflow does not look for failed executions of this workflow.") : !l ? p("Dexraflow has not looked yet.") : [
      l.looked_at && p("Looked ", time(l.looked_at), "."),
      l.problem && h("div", {class: "box bad"}, p(h("b", null, "The look had a problem. "), val(l.problem)), p("So it is not known whether something has to be recovered.")),
      didItRun(l), found(l)]);
}
const didItRun = (l) => l.quiet && h("div", {class: "box look"}, p(h("b", null, "Did it run? "), val(l.quiet)));
/** What a look found. That nothing was found is only said when each list that could say otherwise is there, and empty: what is not known must not look like "all is well". */
function found(l) {
  const about = (e) => ["Execution ", code(e.execution), ": "], where = (e) => [about(e), "step ", val(e.step), ", ", many(e.leads, "lead")];
  const nothing = !l.problem && !l.quiet && l.looked_at && !["waiting", "for_a_person", "failed_elsewhere", "left", "refused_before_the_list", "missing_fields"].some((k) => (l[k] || []).length);
  const full = l.only_seen && l.failed_elsewhere;
  return [nothing && !full && p("What this look found was not noted in full. The next look says it."), nothing && full && !l.only_seen.length && p("Nothing that this policy covers was found undone."),
      some(l.only_seen, (y) => [p(h("b", null, "Found undone. This policy only looks, so no plan was made:")), list(y.map(where)), p(link("look", "Look at an execution"), " to see each lead. To have it corrected, set ", code("mode: approval_required"), " in the policy.")]),
      some(l.waiting, (y) => p("Waited for a decision then: ", y.map((t) => [link("recovery/" + t), " "]))),
      l.unfinished > 0 && p(many(l.unfinished, "execution"), l.unfinished === 1 ? " was still running." : " were still running."),
      some(l.for_a_person, (y) => [p(h("b", null, "Cannot be corrected by a plan. Look at it yourself:")), list(y.map((e) => [where(e), ", ", {CONFLICTED: "in conflict", UNKNOWN: "not known", VERIFIED_INCOMPLETE: "not done"}[e.state] || val(e.state)]))]),
      some(l.failed_elsewhere, (y) => [p(h("b", null, "Failed in n8n, and the policy does not cover it:")), list(y.map((e) => [where(e), ". n8n says: ", val(e.error)]))]),
      some(l.missing_fields, (y) => [p(h("b", null, "Left out, because the step in n8n did not give the field at all:")), list(y.map((e) => [about(e), val(e.field), ", ", many(e.leads, "lead"), ". ", val(e.why), "."]))]),
      some(l.left, (y) => [p(h("b", null, "Got no plan now:")), list(y.map((e) => [about(e), LEFT[e.why] || val(e.why)]))]),
      some(l.refused_before_the_list, (y) => [p(h("b", null, "Refused before the list of leads was made, so nobody knows more about them:")), list(y.map((e) => [about(e), many(e.items, "item"), " at step ", val(e.step)]))])];
}

// -- connections
async function connections() {
  const said = await ask("/v1/connections"), {connectors} = await ask("/v1/connectors/capabilities");
  let pending = null;
  if (may("admin")) try {
    pending = confirmAccount(await ask("/v1/connections/hubspot/pending"));
  } catch (e) {
    if (e instanceof Gone) throw e;
    if (e.status !== 404) pending = wrong(e);                // it is said, and the rest of the page is there all the same
  }
  const have = Object.fromEntries(said.connections.map((c) => [c.service, c]));
  return [p("Dexraflow reads from these services, and writes only where it may and only what a person approved. A key is sealed when it arrives, and is never shown again."),
    pending, !may("admin") && only("admin", "connect or disconnect a service"),
    ...connectors.map(({service, reads, writes}) => section(SERVICES[service] || service, note(`Reads ${reads.join(", ").replaceAll("_", " ")}. ${writes.length ? `Can ${writes.join(", ").replaceAll("_", " ")}.` : "Writes nothing."}`),
      have[service] ? connected(have[service]) : p("Not connected."), may("admin") && connect(service, have[service])))];
}
function connected(c) {
  return h("div", null, facts([[c.service === "n8n" ? "Address" : "Account", c.address], ["Opened with this key", c.confirmed ? badge(["yes", "good"]) : badge(["not yet", "look"])], ["Connected by", c.by], ["Connected at", time(c.at)]]),
    c.broken && h("div", {class: "box bad"}, p("The service does not accept this login any more. Connect it again.")),
    some(c.missing, (y) => h("div", {class: "box look"}, p("The login does not allow all that Dexraflow needs. Missing:"), list(y.map((s) => code(s))))),
    may("admin") && h("div", {class: "row"}, button("Check it now", async () => jobPage(await post(`/v1/connections/${encodeURIComponent(c.service)}/check`))),
      button("Disconnect", async () => {
        if (await sure(`Disconnect ${SERVICES[c.service] || c.service}?`, p("Dexraflow forgets the key. Until it is connected again, nothing of this project is looked for or written there."), "Disconnect") === null) return;
        await ask(`/v1/connections/${encodeURIComponent(c.service)}`, "DELETE");
        await route();
        say("Disconnected.");
      }, "danger")));
}
function confirmAccount(x) {
  return h("section", {class: "box look"}, h("h2", null, "Is this your HubSpot account?"), p("HubSpot opened this account. Nothing is connected until you say that it is the right one."),
    facts([["Account", x.account], ["Shown as", x.shown], ["May", some(x.scopes, (y) => list(y.map((s) => code(s))))], ["Missing", some(x.missing, (y) => list(y.map((s) => code(s))))], ["Wait until", time(x.ends_at)]]),
    button("Yes, connect this account", async () => { await post("/v1/connections/hubspot/confirm", {account: x.account}); await route(); say("HubSpot is connected."); }, "main"), note("If it is not the right one, do nothing here, and connect again with the right account."));
}
const ADDRESS = {n8n: ["Address of its API", "It looks like https://n8n.example.com/api/v1"], hubspot: ["Number of the account", "HubSpot shows it beside the name of the account. It is also called Hub ID."], lemlist: ["Id of the team", "It begins with tea_"], slack: ["Id of the workspace", "It begins with T"]};
function connect(service, before) {
  const [label, help] = ADDRESS[service] || ["Address", ""], withKey = () => form([field(label, {name: "address", required: true, maxlength: 300, inputmode: service === "hubspot" ? "numeric" : undefined}, help),
    field("Key", {name: "key", type: "password", required: true, minlength: 16, maxlength: 4000, autocomplete: "new-password"}), service === "hubspot" && field("Second key, for writing only (not needed)", {name: "write_key", type: "password", maxlength: 4000, autocomplete: "new-password"}, "With two keys, the first one is only ever used to read.")],
  before ? "Replace the connection" : `Connect ${SERVICES[service] || service}`, async (it) => {
    const second = it.elements.write_key && of(it, "write_key");
    await post("/v1/connections", {service, address: of(it, "address"), key: of(it, "key"), ...(second ? {write_key: second} : {})});
    it.reset();
    await route();
    say("Stored. Check it now, to see whether the key opens the account.");
  });
  const open = (name, inside) => h("details", null, h("summary", null, name), inside);
  if (service !== "hubspot") return before ? open("Replace the address or the key", withKey()) : withKey();
  const key = open("Connect with a key instead", withKey());
  return h("div", null, button(before ? "Connect again with HubSpot's login" : "Connect with HubSpot's login", async () => {
    let to;
    try {
      to = new URL((await post("/v1/connections/hubspot/login")).go);
    } catch (e) {
      if (!(e instanceof Problem) || ![404, 409].includes(e.status)) throw e;
      key.open = true;
      key.querySelector("input").focus();
      throw new Problem({...e.said, detail: "This server has no login at HubSpot.", fix: "Connect with a key below."}, e.status, e.id);
    }
    if (to.protocol !== "https:" || !/^app(-[a-z0-9]+)?\.hubspot\.com$/.test(to.hostname)) throw new Problem({detail: "The server named another address than HubSpot's login, so it was not opened.", fix: "Tell whoever runs this server."});
    location.assign(to);
  }, before ? "" : "main"), key);
}

async function targets() {
  const said = rows(await ask("/v1/targets"), "targets");
  return [p("Dexraflow writes only to these accounts, campaigns and channels, whatever a policy or a plan says. The operator of this server sets them. Nobody can change them here, also not an admin."),
    said.length ? table("Where Dexraflow may write", ["Service", "Account, campaign or channel"], said.map((t) => [SERVICES[t.service] || t.service, code(t.target)])) : p("Nowhere yet. Until the operator adds an account, nothing can be written.")];
}

// -- policies
async function policies(name) {
  if (name === NEW) return editPolicy(textOf(NEW), null);
  if (name) return onePolicy(await ask("/v1/policies/" + encodeURIComponent(name)));
  const said = await ask("/v1/policies");
  return [p("A policy says which correction may be proposed for which workflow, and from which value. It is data, and holds no code."), may("admin") ? h("a", {class: "button main", href: "#policies/" + NEW}, "Write a new policy") : only("admin", "store a policy"),
    said.policies.length ? table("Policies", ["Name", "Stands at", "Version", "Stored by", "Stored"], said.policies.map((x) => [link("policies/" + x.name), x.enabled ? badge(["switched on", "good"]) : badge(["switched off", ""]), String(x.version), x.by, time(x.at)])) : p("There is no policy yet.")];
}
/** Somebody stored another version, or switched the policy off, while this text was written. Whoever wrote it decides, after they saw that. */
function meanwhile(x, it) {
  const now = x.versions[0];
  return h("div", {class: "box look", role: "alert"}, h("h2", null, "This policy was changed while you wrote"), p(`Your text began from version ${it.version}. `, val(now.by), now.enabled ? " stored" : " switched it off, which made", ` version ${x.version} at `, time(now.at), ". Your text is below, and is not stored."),
    h("details", null, h("summary", null, `The text of version ${x.version}`), shownText(x.text)),
    h("div", {class: "row"}, button(`Take version ${x.version}`, still(it, async () => { back(it); await route(); })), button("Go on with my text", still(it, async () => { Object.assign(it, {version: x.version, base: asField(x.text), sent: null}); await route(); say(`When you store it, it takes the place of version ${x.version}.`); }))));
}
const shownText = (text) => h("pre", {tabindex: 0}, text.split("\n").flatMap((t) => [t, h("br")]));
function onePolicy(x) {
  const it = may("admin") && textOf(x.name, x);
  return [it && it.version !== x.version && meanwhile(x, it), h("div", null, facts([["Stands at", x.enabled ? badge(["switched on", "good"]) : badge(["switched off", ""])], ["Version", String(x.version)], ["Open plans", String(x.open_plans)], ["Digest", code12(x.digest)]])),
    may("admin") && x.enabled && button("Switch it off", async () => {
      if (await sure(`Switch ${x.name} off?`, [p("Dexraflow stops looking for failed executions of this workflow. Its proposals that were closed before, and that nobody had approved, leave the overview."), x.open_plans > 0 && p(h("b", null, `${many(x.open_plans, "open plan")} will be closed.`), " They cannot be opened again, and the overview does not list their leads: note down which of them still need somebody.")], "Switch it off") === null) return;
      const done = await post(`/v1/policies/${encodeURIComponent(x.name)}/disable`), [, before] = (await ask("/v1/policies/" + encodeURIComponent(x.name))).versions;
      if (before && before.version === it.version) it.version = done.version;        // it was this person who switched it off, and no colleague stored a version just before
      await route();
      say("Switched off.");
    }, "danger"),
    may("admin") ? editPolicy(it, x) : section("Text", shownText(x.text)),
    section("Versions", table("Versions", ["Version", "Stands at", "Stored by", "Stored", "Digest"], x.versions.map((v) => [String(v.version), v.enabled ? "switched on" : "switched off", v.by, time(v.at), code12(v.digest)])))];
}
/** Characters that do not show in the field, by line. The server refuses or keeps them, and either way whoever stores the text has to know. */
const hidden = (text) => text.split(/\r?\n/).flatMap((t, i) => spelled(t.replaceAll("\t", " ")) === t.replaceAll("\t", " ") ? [] : [{line: i + 1, field: "", message: "holds a character that does not show: " + spelled(t).slice(0, 200)}]);
const asField = (text) => text.replace(/\r\n?/g, "\n");        // as the field gives it back
/** The state of this text, after what the server has now (`x`) was read. Always the same object: a field that is still on the page writes into it. */
function textOf(name, x = {version: 0, text: "", enabled: false}) {
  const now = {version: x.version, base: asField(x.text)};
  if (!texts.has(name)) texts.set(name, {...now, text: now.base, sent: null, going: false});
  const it = texts.get(name);
  if (name === NEW) return it;                              // nothing was read
  if (it.sent !== null && x.enabled && it.sent === now.base) Object.assign(it, now, {sent: null});         // the answer was lost, and it arrived
  else if (it.version === x.version) it.sent = null;        // it did not
  if (!draft(it) || it.text === now.base && (x.enabled || it.sent === null)) Object.assign(it, now, {text: now.base, sent: null});         // there is nothing that the server does not have
  return it;
}
/** The field for one text. Whether something of it is not stored is said by its state alone, see `draft`, whatever page draws it and whatever is on its way. */
function editPolicy(it, before) {
  const key = before ? before.name : NEW, area = field("Text of the policy", {tag: "textarea", name: "text", rows: 28, wrap: "off", required: true, value: it.text, input: (e) => { it.text = e.target.value; }}, "YAML. The guide of Dexraflow has examples for a start.");
  const out = h("div", {"aria-live": "polite"}), read = () => area.querySelector("textarea").value;
  const store = async (mine, name) => {                     // under another name it is a new policy, wherever its text came from
    const had = it.sent, same = name === key;
    Object.assign(it, {sent: mine, going: true});
    try {
      return await post("/v1/policies", {text: mine, instead_of: same ? it.version : 0});
    } catch (e) {
      out.replaceChildren();                                // what the check said before does not belong beside what went wrong
      if (same && e.reason === "other_version") {           // the page says who changed what, and has the text all the same
        await route();
        throw new Gone();
      }
      if (e.certain || e instanceof Gone) it.sent = had;
      throw e;
    } finally {
      it.going = false;
    }
  };
  const check = async () => {
    out.replaceChildren();
    const mine = read(), said = await post("/v1/policies/check", {text: mine}), odd = hidden(mine);
    out.replaceChildren(said.ok ? h("div", {class: "box good"}, p("This text is a policy, with the name ", code(said.name), ". Nothing was stored."), said.open_plans > 0 && p(h("b", null, `To store it closes ${many(said.open_plans, "open plan")}.`))) : h("div", {class: "box bad"}, p("This is not a policy yet:"), mistakes(said.problems)),
      odd.length ? h("div", {class: "box look"}, p("This text has characters that do not show:"), mistakes(odd)) : "");
    if (!said.ok && said.problems[0] && said.problems[0].line) toLine(area.querySelector("textarea"), said.problems[0].line);
    return said;
  };
  return h("section", null, h("h2", null, before ? "Text" : "A new policy"), draft(it) && (!before || it.version === before.version) && h("div", {class: "box"}, p("This is your text as you left it. ", it.sent === null ? "It is not stored." : "It is not known yet whether it is stored."), button("Throw it away", still(it, async () => { back(it); await route(); }))), form([area, h("div", {class: "row"}, button("Check it", check))], "Store it", still(it, async () => {
    const mine = read(), said = await check();
    if (!said.ok) return;
    const other = !before || said.name !== before.name;
    if (await sure(other ? `Store ${said.name}?` : `Store a new version of ${said.name}?`, [p("From then on Dexraflow looks for failed executions of this workflow. With ", code("mode: read_only"), " it only says what it finds, and otherwise it proposes plans. It writes nothing without an approval."),
      hidden(mine).length > 0 && p(h("b", null, "It holds characters that do not show. Look at them first.")),
      said.open_plans > 0 && p(h("b", null, `This closes ${many(said.open_plans, "open plan")}`), " that the version before led to. They cannot be opened again. The next look proposes anew what failed in the last 24 hours and nobody decided about. The rest stands on the overview under \"Needs a person\" as far as this version covers it, until somebody asks for a new plan or puts it away.")], "Store it") === null) return;
    const done = await store(mine, said.name), stored = {version: done.version, base: mine, sent: null}, there = texts.get(done.name);
    if (texts.get(key) !== it) throw new Gone();            // somebody else signed in
    if (done.name === key) Object.assign(it, stored);
    else {                                                  // what was written since goes along, but stays here if it is for another policy, or if another text waits there
      it.sent = null;
      const goes = it.text === mine || (named(it.text) || (before ? key : done.name)) === done.name;
      if (goes && (it.text === mine || !draft(there))) {
        if (!draft(there)) texts.set(done.name, {...stored, text: it.text, going: false});
        back(it);
      }
    }
    if (location.hash === "#policies/" + done.name) await route(); else location.hash = "policies/" + done.name;
    say(`Version ${done.version} is stored.`, done.name !== key && draft(it) ? ` What you wrote since is not, and is still at "${before ? key : "Write a new policy"}".` : "");
  })), out);
}
const named = (text) => (/^policy:[ \t]*["']?([^\s"'#]+)/m.exec(text) || [])[1];
function toLine(area, n) {
  const lines = area.value.split("\n"), start = lines.slice(0, n - 1).join("\n").length + (n > 1 ? 1 : 0);
  area.focus();
  area.setSelectionRange(start, start + (lines[n - 1] || "").length);
  area.scrollTop = Math.max(0, n - 4) * parseFloat(getComputedStyle(area).lineHeight);
}

// -- recovery plans
async function recovery(target) {
  if (target && !/^R[PB]-\d+$/.test(target)) throw new Problem({detail: "This is not the number of a plan or a batch.", fix: "It looks like RP-5 or RB-7."}, 404);
  if (target) return target.startsWith("RB-") ? oneBatch(target) : onePlan(target);
  const batches = await ask("/v1/recovery/batches"), single = await ask("/v1/recovery/plans?alone=true&limit=50");
  return [p("Each plan says exactly what would be written for one lead. The plans of one execution belong together in a batch. ", may("operator") && link("look", "Look at an execution")),
    section("Batches", batches.batches.length ? paged(batches, (n) => ask("/v1/recovery/batches?before=" + n), batchRows) : p("There is no batch yet.")),
    section("Plans for one lead", single.plans.length || single.next ? paged(single, (n) => ask("/v1/recovery/plans?alone=true&limit=50&before=" + n), planRows) : p("There is none."))];
}

/** Why there is no button to approve, wherever somebody looks for one. */
function howToApprove(target, view, plans, policy, fourEyes, writes) {
  if (!writes) return writesNothing(p("The plan shows what would be written. There is nothing to approve."));
  if (onlyLooks(policy.mode)) return h("section", {class: "box"}, h("h2", null, "This cannot be approved"), p("The policy ", link("policies/" + policy.name, policy.name), " only looks. To have this corrected, an admin sets ", code("mode: approval_required"), " in it. Then ", link("look", "ask for a new plan"), "."));
  if (view.expired) return h("section", {class: "box"}, h("h2", null, "It is too late to approve this"), p("It waited longer than it may, and the values can have changed. ", link("look", "Ask for a new plan"), "."));
  return h("section", {class: "box wait"}, h("h2", null, "To approve this"), p("An approver of this project runs this command on their own computer", view.expires_at && [", until ", time(view.expires_at)], ":"), copied(`dexraflow recovery approve ${target} --remote`),
    me.api && [p("Whoever is not logged in on that computer runs this one first:"), copied(`dexraflow login --server ${me.api}`, "Copy the login")], fourEyes && p("In this project two people are needed: whoever asked for a plan cannot approve it, nor the one that Dexraflow made in its place."),
    p("It cannot be approved on this page. An approval is signed with a key that is only on the approver's computer, so nobody who gets into this page or this server can approve in their name. The command shows every value again. What it shows is what gets signed, so check it there."),
    p(`Code of exactly ${plans === 1 ? "this plan" : `these ${plans} plans`}: `, code12(view.code), ". The command works it out by itself. With another code, something has changed since you opened this page."));
}

/** Closed before anybody approved it, and not put away yet. */
const unseen = (x) => x.can_be_put_away;
function decide(target, plans, writes) {
  const now = counted(plans.filter((x) => !overdue(x)).map((x) => x.status)), out = [], sent = now.applying || 0, ready = now.approved || 0, wait = now.awaiting_approval || 0, go = writes ? ready : 0;
  if (go || sent) out.push(may("operator") ? button(go ? "Apply what was approved" : "Look what became of it", async () => {
    if (go && await sure(`Apply ${target}?`, [p(`This writes the changes of ${many(ready, "approved plan")}. Right before each one everything is read again, and any difference stops it.`)], "Apply") === null) return;
    jobPage(await post(`/v1/recovery/${target.startsWith("RP") ? "plans" : "batches"}/${target}/apply`));
  }, "main") : only("operator", "apply it"));
  const away = plans.filter(unseen).length, close = async (title, inside, name) => {
    const why = await sure(title, inside, name, "Why (others see it)");
    if (why === null) return;
    const said = await post(`/v1/recovery/${target.startsWith("RP") ? "plans" : "batches"}/${target}/reject`, {why});
    if (said.kind) return jobPage(said);
    await route();
    say(`${target} is closed.`);
  };
  if (wait || ready || sent) out.push(may("approver") ? button(wait ? "Reject" : ready ? "Cancel the approval" : "Close it as uncertain", () => close(`${wait ? "Reject" : ready ? "Cancel" : "Close"} ${target}?`, [p("Nothing more of it is written, and it cannot be opened again."), away > 0 && p(`${many(away, "plan")} of it that nobody approved ${away === 1 ? "was" : "were"} closed before. ${away === 1 ? "It is" : "They are"} put away too.`),
      sent > 0 && p(h("b", null, `${many(sent, "plan was", "plans were")} sent and never verified.`), " Look at the services first. It stays noted as uncertain, because nobody knows whether it was written.")], wait ? "Reject" : ready ? "Cancel it" : "Close it"), "danger") : only("approver", "reject it"));
  else if (away) out.push(may("approver") ? button("Put it away", () => close(`Put ${target} away?`, [p(`It was closed before anybody approved it, so nothing of ${away === 1 ? "it" : `these ${away} plans`} was written. It leaves "Needs a person", and is noted as rejected. Dexraflow proposes the same again only when somebody asks for it.`),
    p("An older plan that somebody had approved, or whose end nobody knows, stays listed.")], "Put it away")) : only("approver", "put it away"));
  return out.length ? h("div", {class: "row"}, out) : null;
}

/** Exactly what is written: old value, new value, each in a place of its own. */
function change(x, whole) {
  return h("div", {class: "change"}, h("h4", null, x.label), x.fields.length ? table("The exact change", ["Field", "Before", "After"], x.fields.map((f) => [code(f.field), f.before ? h("del", null, val(f.before)) : h("i", null, "empty"), h("ins", null, val(f.after))]))
    : h("div", {class: "writes"}, x.writes.map((line) => h("p", {class: /^ /.test(line) ? "in" : ""}, val(line.trim(), {dir: "ltr"})))),
    facts([x.only_when && ["For this lead", val(x.only_when)], ["Why", x.why + "."], ["What went wrong", x.cause + "."], ["Evidence", some(x.evidence, (y) => list(y.map((e) => val(e))))], whole && ["Side effects", x.side_effects], whole && ["Can be undone", x.reversible]]));
}
const outcomes = (x) => some(x.actions.filter((a) => a.outcome), (y) => h("ul", null, y.map((a) => h("li", null, a.label, ": ", val(a.outcome.replaceAll("_", " "))))));
const labelled = (title, rows) => some(rows, (y) => h("div", {class: "box look"}, h("h4", null, title), list(y.map((r) => [val(r.label), ": ", val(r.why)]))));
const notFixed = (x) => [labelled("Not fixed by this plan", x.review.not_fixed), labelled("Not due for this lead, so not done", x.review.not_due)];
const PURGED = () => p(h("i", null, "The values of this plan were removed, because it is long over. What was done is still known, so nothing is done twice."));
const outcome = (x) => [x.why && p(h("b", null, "Outcome: "), val(x.why)), FOR_A_PERSON[x.status] && h("p", {class: "todo"}, FOR_A_PERSON[x.status]), outcomes(x)];
const approval = (x) => x.approval && note("Approved by ", val(x.approval.by), " at ", time(x.approval.at), ", valid until ", time(x.approval.expires_at), ".");

const good = (r) => [section("Why this is considered safe", p(r.safe), some(r.requires, (y) => p("It also requires: ", y.map((t, i) => [i ? ", " : "", val(t)]), "."))),
  section("To fix in n8n for good", list(r.fix_in_n8n.map((x) => x + ".")), note("Until this is fixed, the same can happen again with the next lead.")), section("What is written to", p(r.scope))];
const jobsOf = (said) => some(said.jobs, (x) => section("Jobs", jobRows(x)));

async function onePlan(id) {
  const x = await ask("/v1/recovery/plans/" + id), jobs = await ask(`/v1/jobs?limit=10&target=${id}`), r = x.review, waits = x.status === "awaiting_approval", {four_eyes, writes} = OPEN.includes(x.status) ? await ask("/v1/project") : {writes: true};
  if (r.purged) return [p(stands(x.status)), PURGED(), outcome(x), jobsOf(jobs)];
  return [p(stands(standing(x))), outcome(x), overdue(x) && !waits && h("p", {class: "todo"}, RAN_OUT()), approval(x), h("div", null, facts([["Workflow", r.workflow], ["Record", r.record], ["Policy", r.policy], ["Made", time(x.created_at)], ["Asked for by", x.planned_by]])), some(r.refused_before_the_list, (y) => h("div", {class: "box look"}, list(y.map((t) => val(t))))),
    waits ? howToApprove(id, x, 1, x.body.policy, four_eyes, writes) : !writes && writesNothing(), decide(id, [x], writes),
    section("The exact change", r.changes.map((c) => change(c, true)), notFixed(x), some(r.not_covered, (y) => h("div", {class: "box look"}, list(y.map((t) => val(t)))))),
    section("What already worked, and is not repeated", r.worked.length ? list(r.worked.map((t) => val(t))) : p("Nothing.")), good(r), jobsOf(jobs)];
}

async function oneBatch(id) {
  const b = await ask("/v1/recovery/batches/" + id), jobs = await ask(`/v1/jobs?limit=10&target=${id}`), r = b.review, others = r.not_recovered, {four_eyes, writes} = b.plans.some((x) => OPEN.includes(x.status)) ? await ask("/v1/project") : {writes: true};
  return [counts(counted(b.plans.map(standing))), h("div", null, facts([["Workflow", r.workflow], ["Account", r.account], ["Policy", b.policy], ["Leads", `${b.leads}, and plans for ${b.plans.length} of them`], ["When planned", r.when_planned], ["Now", r.now], ["Made", time(b.created_at)], ["Asked for by", (b.plans[0] || {}).planned_by]])),
    some(r.refused_before_the_list, (y) => h("div", {class: "box look"}, list(y.map((t) => val(t))))),
    b.waiting.length > 0 ? howToApprove(id, b, b.waiting.length, b.plans[0].body.policy, four_eyes, writes) : !writes && writesNothing(), decide(id, b.plans, writes),
    section("The exact change, lead by lead", b.plans.map((x) => h("article", {id: x.id}, h("h3", null, `Lead ${x.lead ?? "?"} `, h("small", null, "contact ", code(x.body.record.id), ", ", link("recovery/" + x.id)), " ", stands(standing(x))), x.review.purged ? PURGED() : null, outcome(x), overdue(x) && x.status === "approved" && h("p", {class: "todo"}, RAN_OUT()), approval(x), x.review.changes.map((c) => change(c, false)), notFixed(x),
      some(r.written_all_the_same[x.id], (y) => p(h("b", null, "Written all the same: "), val(y.join(", "))))))),
    others.length > 0 && section("Leads without a plan, and why", table("Leads without a plan", ["Lead", "Contact", "Stands at", "Why"], others.map((x) => [String(x.lead ?? "?"), x.contact ? code(x.contact) : "none", x.state, x.why || "Not noted."]))),
    some(r.not_covered, (y) => section("Not fixed by these plans", list(y.map((t) => val(t))))),
    some(r.kinds, (y) => section("What each kind of change can set off", table("Side effects", ["Change", "Side effects", "Can be undone"], y.map((k) => [k.label, k.side_effects, k.reversible])))),
    r.safe && good(r), jobsOf(jobs)];
}

async function look() {
  const said = await ask("/v1/policies"), on = said.policies.filter((x) => x.enabled);
  if (!may("operator")) return [only("operator", "look at an execution")];
  if (!on.length) return [p("There is no policy that is switched on, so Dexraflow does not know what has to be true after an execution. "), link("policies", "Policies")];
  const one = (path) => async (it) => jobPage(await post(path, {policy: it.elements.policy.value, execution: of(it, "execution")}));
  const it = form([p("Dexraflow reads the execution in n8n and the records in the other services. Neither of the two writes anything there."),
    field("Policy", {tag: "select", name: "policy", inside: on.map((x) => h("option", {value: x.name}, x.name))}), field("Number of the execution in n8n", {name: "execution", required: true, pattern: "[A-Za-z0-9_\\-]{1,64}", maxlength: 64}, "The last part of its address in n8n."),
    h("div", {class: "row"}, button("Only look", async () => it.reportValidity() && one("/v1/recovery/inspect")(it)))], "Look, and make a plan", one("/v1/recovery/plans"));
  return [it];
}

// -- jobs
const jobPage = (j) => { location.hash = "jobs/" + j.id; };
const aboutJob = (j) => { const r = j.request || {}; return r.target ? link("recovery/" + r.target) : [r.policy && link("policies/" + r.policy), r.execution && [", execution ", code(r.execution)], r.service && val(SERVICES[r.service] || r.service)]; };
const jobRows = (x) => table("Jobs", ["Job", "What", "About", "Stands at", "Started by", "Started"], x.map((j) => [link("jobs/" + j.id, String(j.id)), KINDS[j.kind] || j.kind, aboutJob(j), badge(RUNS[j.status] || [j.status, ""]), j.started_by, time(j.created_at)]));
const OVER = ["finished", "failed", "cancelled"], IDLE = 15;

async function jobs(number) {
  if (!number) {
    const first = await ask("/v1/jobs");
    return [p("What was asked for, and what the worker does by itself."), first.jobs.length ? paged(first, (n) => ask("/v1/jobs?before=" + n), (said) => jobRows(said.jobs)) : p("There is no job yet.")];
  }
  if (!/^\d+$/.test(number)) throw new Problem({detail: "This is not the number of a job."}, 404);
  const box = h("section"), stop = h("div"), rest = h("section"), get = () => ask("/v1/jobs/" + number);
  let j = await get(), before = "", every = 1.5;
  /** Each time the page asks, the session lasts longer. So it stops when nobody is there, and never waits for the look of a policy, which comes back for ever. */
  const goOn = () => {
    const over = OVER.includes(j.status), looks = j.kind === "detect";
    if (!over && !looks && Date.now() - touched < IDLE * 60000) { rest.replaceChildren(note("This page looks again by itself. You can leave it, and the job goes on.")); return later(every, again); }
    rest.replaceChildren(...(over ? [] : [note("Read ", time(new Date().toISOString()), ". ", looks ? "This job comes back by itself as long as the policy is switched on." : `Nobody did anything here for ${IDLE} minutes, so this page stopped looking. The job goes on.`), button("Look again", async () => { touched = Date.now(); every = 1.5; await again(); })]));
  };
  const fill = () => {
    if (JSON.stringify(j) === before) return;
    if (before) say(h("span", null, `Job ${number}: ${(RUNS[j.status] || [j.status])[0]}`));
    before = JSON.stringify(j);
    box.replaceChildren(...oneJob(j).flat(Infinity).filter(Boolean));
    if (OVER.includes(j.status) || j.kind === "detect") stop.replaceChildren();
  };
  const again = async () => {
    try { j = await get(); } catch (e) { if (!(e instanceof Gone)) { rest.replaceChildren(); stop.replaceChildren(wrong(e, route)); } return; }
    fill();
    every = Math.min(every * 1.3, 10);
    goOn();
  };
  if (!OVER.includes(j.status) && !["detect", "revoke"].includes(j.kind) && (may("operator") || may("approver"))) stop.append(button("Stop it", async () => { j = await post(`/v1/jobs/${number}/cancel`); fill(); clearTimeout(timer); goOn(); say("It stops after the lead it is at."); }, "danger"));
  fill();
  goOn();
  return [box, rest, stop];
}

function oneJob(j) {
  const r = j.result || {};
  return [h("div", null, facts([["What", KINDS[j.kind] || j.kind], ["About", aboutJob(j)], ["Stands at", badge(RUNS[j.status] || [j.status, ""])], ["Started by", j.started_by], ["Started", time(j.created_at)], ["Ended", time(j.finished_at)], ["Asked to stop by", j.stop_asked_by]])),
    j.status === "failed" && h("div", {class: "box bad"}, h("h2", null, "The job failed"), p(val(r.why || "The reason is not noted.")), r.fix && p(val(r.fix)), r.code && note("Code ", code(r.code))),
    j.status === "cancelled" && h("div", {class: "box look"}, p("The job ended before it was done. ", val(r.why))),
    r.problem && h("div", {class: "box look"}, p(h("b", null, "Problem: "), val(r.problem))), r.stopped && h("div", {class: "box look"}, p(h("b", null, "Stopped: "), val(r.stopped))),
    some(r.problems, (x) => h("div", {class: "box look"}, h("h2", null, "What went wrong"), list(x.map((y) => [link("recovery/" + y.plan), ": ", val(y.why)])))),
    j.kind === "apply" && section("How the leads stand", counts(counted((j.leads || []).map((x) => x.status))), p(h("b", null, "That a job is finished does not mean that every lead is recovered.")), some(j.leads, (x) => table("Each lead", ["Lead", "Contact", "Plan", "Stands at", "Why"], x.map((l) => [String(l.lead ?? "1"), l.contact ? code(l.contact) : "none", l.plan ? link("recovery/" + l.plan) : "none", stands(l.status), [val(l.why), FOR_A_PERSON[l.status] && h("p", {class: "todo"}, FOR_A_PERSON[l.status])]])))),
    j.kind === "plan" && j.status === "finished" && section("What was found", r.approve_with ? p(r.new === false ? "This waits already: " : "This is proposed: ", link("recovery/" + r.approve_with)) : p("There is nothing that a plan can correct."),
      some(r.held, (x) => h("div", {class: "box look"}, list(x.map((y) => val(y))))), some(r.without_plan, (x) => table("Leads without a plan", ["Lead", "Stands at", "Why"], x.map((l) => [String(l.position ?? "1"), stands(l.state), l.why])))),
    j.kind === "inspect" && j.status === "finished" && section("What was found", p("Nothing was proposed. ", link("look", "Make a plan of it")), (r.leads || []).map((l) => h("article", null, h("h3", null, l.lead ? `Lead ${l.lead} of ${l.of} ` : "One lead ", l.contact && h("small", null, "contact ", code(l.contact)), " ", l.state && stands(l.state)),
      table("What was looked at", ["Step", "n8n says", "The service shows", "Why"], l.operations.map((o) => [o.step, FOUND[o.execution_state] || o.execution_state, FOUND[o.verification] || o.verification, [val(o.reason), o.only_when && p("Only when ", o.only_when.all.map((x, i) => [i ? " and " : "", val(x.value), " ", val(x.rule), " (here: ", x.saw ? val(x.saw) : "no value", ")"]), "."), (o.left_out || []).map((x) => p("Left out: ", val(x.field), ". ", val(x.why), "."))]])), some(l.failed_elsewhere, (y) => [p("Failed in n8n, and the policy does not cover it:"), list(y.map((e) => [val(e.step), ". n8n says: ", val(e.error)]))]),
      some((l.not_covered || []).filter((n) => !(l.failed_elsewhere || []).some((e) => e.step === n)), (y) => p("Did not run, or not to its end, and the policy does not cover it: ", val(y.join(", "))))))),
    j.kind === "detect" && r.looked_at && !r.problem && section("What was found", p("Looked ", time(r.looked_at), "."), didItRun(r), found(r)),
    j.kind === "check" && j.status === "finished" && !r.problem && h("div", {class: "box good"}, p("The key opened the account. ", link("connections", "Connections"))),
    j.kind === "close" && some(r.closed, (x) => p("Closed as uncertain: ", x.map((y) => [link("recovery/" + y), " "])))];
}
const FOUND = {NOT_EXECUTED: "did not run", EXECUTION_REPORTED_SUCCESS: "says it worked", FAILED: "failed", UNKNOWN: "not known", VERIFIED_COMPLETE: "it is there", VERIFIED_INCOMPLETE: "it is missing", CONFLICTED: "somebody changed it", OUT_OF_SCOPE: "not looked at", NOT_DUE: "not due for this lead"};

// -- people and keys
const ROLES = {viewer: "Read everything in this project", operator: "Look at executions, make plans, and apply what a person approved", events: "Only say that an execution ended"};
async function keys() {
  const people = rows(await ask("/v1/people"), "people"), mine = [section("People", table("People", ["Name", "Roles"], people.map((x) => [[val(x.name), x.off_at && [" ", badge(["turned off", ""])]], [(x.roles || []).join(", ") || "none", x.signing_key === false && !x.off_at && (x.roles || []).includes("approver") && [" ", badge(["no signing key yet, so cannot approve", "look"])]]])), note("Whoever runs this server adds people and changes their roles. This project has the number ", code(String(me.project.customer)), " there."))];
  if (!may("admin")) return [...mine, section("API keys", only("admin", "see and make API keys"))];
  const said = await ask("/v1/keys"), once = h("div"), own = (r) => h("label", {class: "check"}, h("input", {type: "checkbox", name: "role", value: r, checked: r === "viewer"}), h("span", null, h("b", null, r), " ", ROLES[r]));
  return [...mine, section("API keys", p("A program uses a key. It never can approve, and never can do more than you."), me.api && p("Programs use the address ", code(me.api), " and not that of this page."), once,
    said.keys.length ? table("API keys", ["Name", "Roles", "Made", "Ends", ""], said.keys.map((k) => [k.name, (k.roles || []).join(", "), time(k.created_at), k.off_at ? ["turned off ", time(k.off_at)] : time(k.expires_at), k.off_at ? "" : button("Turn it off", async () => {
      if (await sure(`Turn the key ${k.name} off?`, p("Every program that uses it is refused from now on. It cannot be turned on again."), "Turn it off") === null) return;
      await ask("/v1/keys/" + encodeURIComponent(k.id), "DELETE");
      await route();
      say("The key is turned off.");
    }, "danger")])) : h("p", {id: "no-key"}, "There is no key yet.")),
  section("Make a key", form([field("Name", {name: "name", required: true, maxlength: 80}, "What it is for, so that you know later which one to turn off."), h("fieldset", null, h("legend", null, "What it may do"), Object.keys(ROLES).filter((r) => r === "events" || may(r)).map(own)), field("Days until it ends", {name: "days", type: "number", min: 1, max: 365, value: "90", required: true})], "Make the key", async (it) => {
    const roles = [...it.querySelectorAll("[name=role]:checked")].map((x) => x.value);
    if (!roles.length) throw new Problem({detail: "Choose what the key may do."});
    const made = await post("/v1/keys", {name: of(it, "name"), roles, days: Number(of(it, "days"))});
    it.elements.name.value = "";
    document.getElementById("no-key")?.remove();
    once.replaceChildren(h("div", {class: "box good", tabindex: -1}, h("h3", null, "Copy the key now"), p("It is shown this one time. Dexraflow does not keep it, only a fingerprint of it."), copied(made.key), button("I have it", async () => { once.replaceChildren(); await route(); })));
    once.firstChild.focus();
  }))];
}

// -- what happened
const EVENT = ["id", "at", "plan", "batch", "operation", "event", "by", "why"];
async function history() {
  const get = (n) => ask("/v1/recovery/history?limit=50" + (n ? "&before=" + n : "")), make = (said) => table("History of recovery", ["When", "What", "About", "By", "More"], said.events.map((e) => [time(e.at), e.event.replaceAll("_", " "), e.plan ? link("recovery/RP-" + e.plan) : e.batch ? link("recovery/RB-" + e.batch) : "", e.by || "", [e.why && [val(e.why), " "], Object.entries(e).filter(([k, v]) => !EVENT.includes(k) && v !== null && v !== "").map(([k, v]) => h("small", null, k.replaceAll("_", " "), ": ", k === "digest" ? code12(v) : val(typeof v === "object" ? Object.values(v).map((y) => typeof y === "object" ? JSON.stringify(y) : String(y).replaceAll("_", " ")).join(", ") : v), " "))]]));
  const first = await get();
  return [p("What Dexraflow and people did with recovery plans, the newest first. It cannot be changed here. ", link("audit", "Audit log")), first.events.length ? paged(first, get, make) : p("Nothing has happened yet.")];
}
async function audit() {
  if (!may("admin")) return [only("admin", "read the audit log")];
  const get = (n) => ask("/v1/audit" + (n ? "?before=" + n : "")), make = (said) => table("Audit log", ["When", "Who", "What", "About"], rows(said, "events").map((e) => [time(e.at), e.who, (e.what || "").replaceAll("_", " "), e.about])), first = await get();
  return [p("Who asked for what in this project, the newest first. It holds no value of a lead. ", link("history", "History of recovery")), rows(first, "events").length ? paged(first, get, make) : p("Nothing has happened yet.")];
}

// ------------------------------------------------------------ which screen
const SCREENS = {overview: ["Overview", overview], recovery: ["Recovery plans", recovery], look: ["Look at an execution", look], jobs: ["Jobs", jobs], policies: ["Policies", policies], connections: ["Connections", connections], targets: ["Where Dexraflow may write", targets], keys: ["People and keys", keys], history: ["History", history], audit: ["Audit log", audit]};
const TITLE = {recovery: (x) => x, jobs: (x) => "Job " + x, policies: (x) => x === NEW ? "Write a policy" : x};

function frame(now) {
  const inside = me && me.signed_in && me.project;
  $("who").replaceChildren(...(me && me.signed_in ? [me.project ? val(me.project.name) : "", h("span", null, val(me.name)), h("button", {type: "button", class: "quiet", click: async () => {
    $("who").replaceChildren(h("span", null, "Signing out..."));
    try { await send("/auth/logout", "POST", undefined, shown); } catch (e) { if (!(e instanceof Gone) && e.status !== 401) { frame(now); return say("You could not be signed out. Try again, or close the browser."); } }        // not in the line: one request without an answer must not keep anybody signed in
    leaving = true;
    location.replace("/console/");
  }}, "Sign out")] : []));
  $("menu").hidden = $("nav").hidden = !inside;
  $("nav").replaceChildren(...(inside ? Object.entries(SCREENS).map(([k, [name]]) => h("a", {href: "#" + k, "aria-current": k === now && "page"}, name)) : []));
  menu(false);
}
const menu = (open) => { $("menu").setAttribute("aria-expanded", open); $("nav").classList.toggle("open", open); };

/** Whom this page shows from now on. What somebody else wrote here, or sent and got no answer to, is gone. */
function known(said) {
  if (whose && said.as && said.as !== whose) {
    texts.clear();
    waiting.clear();
    leaveQuestions();
    $("main").dataset.at = "";
    $("main").replaceChildren(h("p", {class: "loading"}, "Reading..."));       // its buttons go now, and not when the new page is there: that can take a while, or belong to a later route
    news = h("div", {class: "box look", role: "alert"}, h("h2", null, "You are signed in as somebody else now"), p("Another tab of this browser signed in as ", val(said.name), said.project && [", in the project ", val(said.project.name)], ". This tab shows that from now on. What you did here last was not done."));
  }
  if (whose && !said.signed_in) said.over = true;
  whose = said.as || whose;
  me = said;
}

async function route(first) {
  const at = ++shown, had = $("main").contains(document.activeElement);
  clearTimeout(timer);
  let [name, part] = location.hash.slice(1).split("/").map((x) => { try { return decodeURIComponent(x); } catch { return ""; } });
  if (!me) try { known(await ask("/v1/session")); } catch (e) { if (at === shown) $("main").replaceChildren(h("h1", null, "Dexraflow"), wrong(e, () => route())); return; }
  if (at !== shown) return;
  if (!Object.hasOwn(SCREENS, name)) name = "overview";
  let [title, draw] = SCREENS[name];
  if (!me.signed_in) [title, draw, name, part] = ["Sign in", signIn, "", ""];
  else if (!me.project) [title, draw, name, part] = ["Create a project", newProject, "", ""];
  else if (part && TITLE[name]) title = TITLE[name](part);
  const head = h("h1", {tabindex: -1}, title), same = $("main").dataset.at === location.hash && !first;
  frame(name);
  document.title = `${spelled(title)} - Dexraflow`;
  if (!same) $("main").replaceChildren(head, h("p", {class: "loading"}, "Reading..."));         // the same page again keeps what it shows until the new answer is there
  $("main").dataset.at = location.hash;
  $("main").setAttribute("aria-busy", "true");
  if (first !== true && (!same || had)) head.focus();
  let inside;
  try { inside = [await draw(part)].flat(Infinity).filter(Boolean); } catch (e) { inside = e instanceof Gone ? null : [wrong(e, () => route())]; }
  if (at !== shown || !inside) return;
  $("main").replaceChildren(head, ...(news ? [news] : []), ...inside);
  news = null;
  $("main").removeAttribute("aria-busy");
  if (first !== true && (!same || had)) head.focus();
  if (!same) scrollTo(0, 0);
}
async function start() { me = null; await route(); }

$("menu").addEventListener("click", () => menu($("menu").getAttribute("aria-expanded") !== "true"));
$("skip").addEventListener("click", (e) => { e.preventDefault(); $("main").focus(); });
addEventListener("hashchange", () => route());
route(true);

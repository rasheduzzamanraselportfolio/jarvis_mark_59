"""
plugins/supplier_monitor.py — supplier monitoring and follow-up (CR-Hive tracker).

Works on the CR-Hive progress export kept in memory/supplier_monitor/hive_progress.json:
153 suppliers across ten workstreams (SCT, Higg FEM, b-Hive, TCs, PPWR, CmiA, Scope
Certificates, SSCF, SBT and the top-priority list). Per supplier and workstream the
status is 0 = not started, 1 = in progress, 2 = done (the export's own coding).

Follow-ups you log (who, when, what was said, when to chase again) live beside it in
followups.json, so re-importing a fresh export never loses them.

Spoken replies are short; the full lists go to the panel under the head.
"""
from __future__ import annotations

import difflib
import html
import json
import os
import re
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from core.paths import memory_dir

PLUGIN = {
    "name": "supplier_monitor",
    "description": (
        "Monitor suppliers and manage follow-ups from the CR-Hive progress tracker "
        "(Higg FEM, SCT, b-Hive, Transaction Certificates/TC, PPWR, CmiA, Scope "
        "Certificates, SSCF, SBT). Use for: 'supplier status', 'what is pending for "
        "Higg', 'who has not sent TCs', 'tell me about Tusuka', 'mark Amber Denim "
        "Higg done', 'log a follow-up with Graphics Textiles', 'what follow-ups are "
        "due', 'which suppliers have gone quiet', 'what are my priorities today', "
        "'draft a reminder email to Islam Knit', 'supplier report', 'import the new "
        "CR-Hive export'. Not for general web research and not for the reminder tool "
        "(use reminder for plain time-based reminders)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "status | pending | supplier | update | followup | due | stale | "
                    "priorities | draft | report | import. "
                    "status = progress per workstream (or one, with category); "
                    "pending = open suppliers for a workstream; "
                    "supplier = everything about one supplier; "
                    "update = set a supplier's status in a workstream; "
                    "followup = log that the supplier was contacted and when to chase again; "
                    "due = follow-ups due or overdue; stale = open items not touched for "
                    "N days; priorities = what to chase today; draft = write a follow-up "
                    "email; report = save a full markdown report; import = load a newer "
                    "CR-Hive export file."
                ),
            },
            "supplier": {"type": "STRING", "description": "Supplier name, as spoken (fuzzy matched)"},
            "category": {"type": "STRING",
                         "description": "Workstream: sct, higg/fem, bhive, tc, ppwr, cmia/pack, scope, sscf, sbt"},
            "status": {"type": "STRING",
                       "description": "For update: done | in progress | not started. For pending: open | in progress | not started"},
            "note": {"type": "STRING", "description": "What was said or done (for update / followup / draft)"},
            "channel": {"type": "STRING", "description": "followup: email, phone, whatsapp, visit…"},
            "next_due": {"type": "STRING",
                         "description": "followup: when to chase again — YYYY-MM-DD, 'tomorrow', 'in 3 days', 'next week'"},
            "days": {"type": "INTEGER", "description": "stale: quiet for this many days (default 7); due: look ahead this many days"},
            "risk": {"type": "STRING", "description": "pending: only High / Medium / Low risk"},
            "limit": {"type": "INTEGER", "description": "Most rows to show (default 25)"},
            "path": {"type": "STRING", "description": "import: path to the exported JSON file"},
        },
        "required": ["action"],
    },
}

_DIR = memory_dir() / "supplier_monitor"
_DATA = _DIR / "hive_progress.json"
_FUP = _DIR / "followups.json"
_INBOX = _DIR / "inbox"          # drop a new CR-Hive export here
_PLUGIN_DIR = Path(__file__).resolve().parent   # …or straight into plugins/


def _dropped() -> list:
    """Export files waiting to be imported: anything in the inbox, or a
    *hive*progress*.json lying in the plugins folder itself."""
    out = []
    try:
        if _INBOX.is_dir():
            out += [f for f in _INBOX.glob("*.json") if f.is_file()]
        out += [f for f in _PLUGIN_DIR.glob("*hive*progress*.json") if f.is_file()]
    except Exception:
        pass
    return out
_LOCK = threading.RLock()

_ST_NAME = {0: "not started", 1: "in progress", 2: "done"}
_ST_ICON = {0: "○", 1: "◐", 2: "●"}
_RISK_W = {"high": 3, "medium": 2, "low": 1}
_DEFAULT_CHASE_DAYS = 3
_TOP = "top-priority-task-for-today"      # a to-do list, not a workstream

_ALIASES = {
    "sct": "sct", "supply chain": "sct", "transparency": "sct",
    "higg": "higg", "fem": "higg", "higg fem": "higg", "higgfem": "higg",
    "bhive": "bhive", "b hive": "bhive", "b-hive": "bhive", "hive": "bhive",
    "tc": "tc", "tcs": "tc", "transaction certificate": "tc", "transaction certificates": "tc",
    "ppwr": "ppwr", "packaging": "ppwr", "tds": "ppwr",
    "pack": "pack", "cmia": "pack", "cotton made in africa": "pack",
    "scope": "scope", "scope certificate": "scope", "scope certificates": "scope",
    "sscf": "sustainable-supply-chain-finance-sscf-program", "finance": "sustainable-supply-chain-finance-sscf-program",
    "sbt": "sbt", "science based targets": "sbt",
    "top priority": "top-priority-task-for-today", "priority": "top-priority-task-for-today",
}


# ── storage ──────────────────────────────────────────────────────────────────
def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception:
        return default


def _write(path: Path, obj) -> None:
    """Atomic: a crash mid-write must never leave half a tracker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load() -> dict | None:
    d = _read(_DATA, None)
    if not isinstance(d, dict) or "vendors" not in d:
        return None
    d.setdefault("state", {})
    d.setdefault("assignments", {})
    d.setdefault("history", [])
    d.setdefault("overview", {})
    d.setdefault("categories", [])
    return d


def _fups() -> list:
    v = _read(_FUP, [])
    return v if isinstance(v, list) else []


# ── small helpers ────────────────────────────────────────────────────────────
def _plain(s: str, n: int = 0) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"\s+", " ", html.unescape(s).replace("\xa0", " ")).strip()
    return s[:n].rstrip() + "…" if n and len(s) > n else s


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_ts(s: str):
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except Exception:
        return None


def _parse_due(text: str, default_days: int = _DEFAULT_CHASE_DAYS) -> date:
    t = (text or "").strip().lower()
    today = date.today()
    if not t:
        return today + timedelta(days=default_days)
    if t in ("today", "now"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t in ("next week", "in a week"):
        return today + timedelta(days=7)
    m = re.search(r"(\d+)\s*(day|week)", t)
    if m:
        return today + timedelta(days=int(m.group(1)) * (7 if m.group(2) == "week" else 1))
    try:
        return date.fromisoformat(t[:10])
    except Exception:
        return today + timedelta(days=default_days)


def _category(d: dict, text: str) -> str | None:
    t = re.sub(r"[^a-z0-9 -]", " ", (text or "").lower()).strip()
    if not t:
        return None
    keys = {c["key"] for c in d["categories"]} | set(d["assignments"])
    if t in keys:
        return t
    if t in _ALIASES and _ALIASES[t] in keys:
        return _ALIASES[t]
    for c in d["categories"]:
        if t in c["label"].lower():
            return c["key"]
    for a, k in sorted(_ALIASES.items(), key=lambda x: -len(x[0])):
        if re.search(rf"\b{re.escape(a)}\b", t) and k in keys:
            return k
    return None


def _label(d: dict, key: str) -> str:
    for c in d["categories"]:
        if c["key"] == key:
            return c["label"]
    return key


_NOISE = re.compile(r"\b(ltd|limited|pvt|private|co|company|bd|bangladesh|unit|and|the)\b|[^a-z0-9 ]|\d+")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", _NOISE.sub(" ", (s or "").lower())).strip()


def _find_vendor(d: dict, text: str):
    """(vendor, None) or (None, [candidates]) or (None, [])."""
    q = _norm(text)
    if not q:
        return None, []
    exact = [v for v in d["vendors"] if v["id"] == text.strip().lower() or v["name"].lower() == text.strip().lower()]
    if len(exact) == 1:
        return exact[0], None
    scored = []
    qt = set(q.split())
    for v in d["vendors"]:
        n = _norm(v["name"])
        if not n:
            continue
        nt = set(n.split())
        if q == n:
            s = 1.0
        elif q in n or n in q:
            s = 0.9
        elif qt and qt <= nt:
            s = 0.85
        else:
            s = difflib.SequenceMatcher(None, q, n).ratio() * 0.8
            if qt & nt:
                s = max(s, 0.5 + 0.3 * len(qt & nt) / max(len(qt), len(nt)))
        scored.append((s, v))
    scored.sort(key=lambda x: -x[0])
    good = [(s, v) for s, v in scored if s >= 0.6]
    if not good:
        return None, []
    top = good[0][0]
    ties = [v for s, v in good if s >= top - 0.05]
    if len(ties) == 1 or top >= 1.0:
        return ties[0], None
    return None, ties[:5]


def _status(d: dict, vid: str, cat: str) -> int:
    try:
        return int(d["state"].get(vid, {}).get(cat, 0) or 0)
    except Exception:
        return 0


def _tasks_of(d: dict, vid: str) -> list:
    """Workstreams a supplier is assigned to, plus any it has a status in."""
    out = [c for c in d["assignments"] if vid in d["assignments"][c]]
    out += [c for c in d["state"].get(vid, {}) if c not in out]
    return out


def _info(v: dict, cat: str | None = None) -> dict:
    """Contact details for a supplier — for the category asked, else the first that has any."""
    dd = v.get("d", {})
    if cat and cat in dd:
        return dd[cat]
    for c in dd.values():
        if c.get("email") or c.get("contact"):
            return c
    return next(iter(dd.values()), {})


def _risk_of(d: dict, v: dict, cat: str) -> str:
    r = (v.get("d", {}).get(cat, {}).get("risk") or "").strip()
    return r or (d["overview"].get(cat, {}).get("risk") or "")


def _last_touch(d: dict, vid: str, cat: str, fups: list):
    best = None
    for h in d["history"]:
        if h.get("v") == vid and h.get("c") == cat:
            t = _parse_ts(h.get("t"))
            if t and (best is None or t > best):
                best = t
    for f in fups:
        if f.get("v") == vid and f.get("c") in (cat, "", None):
            t = _parse_ts(f.get("t"))
            if t and (best is None or t > best):
                best = t
    return best


def _open_items(d: dict, cat: str | None = None):
    cats = [cat] if cat else list(d["assignments"])
    vmap = {v["id"]: v for v in d["vendors"]}
    for c in cats:
        for vid in d["assignments"].get(c, []):
            v = vmap.get(vid)
            if v is None:
                v = {"id": vid, "name": vid}
            yield c, v, _status(d, vid, c)


def _show(player, title: str, text: str) -> None:
    if player:
        try:
            player.show_content(title, text)
        except Exception:
            pass


def _log(player, text: str) -> None:
    if player:
        try:
            player.write_log(f"JARVIS: {text}")
        except Exception:
            pass


def _names(items, n=5) -> str:
    names = [x for x in items]
    s = ", ".join(names[:n])
    return s + (f" and {len(names) - n} more" if len(names) > n else "")


# ── actions ──────────────────────────────────────────────────────────────────
def _a_status(d, p, player):
    cat = _category(d, p.get("category", ""))
    if p.get("category") and not cat:
        return f"Sir, I don't recognise the workstream '{p['category']}'."
    cats = [cat] if cat else [c["key"] for c in d["categories"]
                              if c["key"] in d["assignments"] and c["key"] != _TOP]
    rows, td, tt = [], 0, 0
    for c in cats:
        items = list(_open_items(d, c))
        n = len(items)
        if not n:
            continue
        cnt = [0, 0, 0]
        for _, _, s in items:
            cnt[s if s in (0, 1, 2) else 0] += 1
        td += cnt[2]; tt += n
        risk = d["overview"].get(c, {}).get("risk", "")
        rows.append((c, n, cnt, risk))
    lines = [f"{'WORKSTREAM':<34}{'DONE':>5}{'WIP':>5}{'TODO':>6}{'%':>5}  RISK"]
    for c, n, cnt, risk in rows:
        lines.append(f"{_label(d, c)[:33]:<34}{cnt[2]:>5}{cnt[1]:>5}{cnt[0]:>6}{round(100*cnt[2]/n):>5}  {risk}")
    if cat:
        note = _plain(d["overview"].get(cat, {}).get("notes", ""), 600)
        if note:
            lines += ["", "Dashboard note:", note]
        allst = [_status(d, vid, cat) for vid in d["state"] if cat in d["state"][vid]]
        if len(allst) > rows[0][1] if rows else False:
            lines += ["", f"Across every supplier with {cat} data: {allst.count(2)} of {len(allst)} done."]
    _show(player, "SUPPLIER STATUS", "\n".join(lines))
    if cat and rows:
        c, n, cnt, risk = rows[0]
        return (f"{_label(d, c)}: {cnt[2]} of {n} suppliers done, {cnt[1]} in progress, "
                f"{cnt[0]} not started." + (f" Risk is {risk}." if risk else ""))
    worst = sorted(rows, key=lambda r: (r[2][2] / r[1], -_RISK_W.get(r[3].lower(), 0)))[:3]
    return (f"{td} of {tt} supplier tasks are done, {round(100*td/max(tt,1))} percent. "
            f"Furthest behind: {_names([_label(d, r[0]) for r in worst], 3)}.")


def _a_pending(d, p, player):
    cat = _category(d, p.get("category", ""))
    if p.get("category") and not cat:
        return f"Sir, I don't recognise the workstream '{p['category']}'."
    want = (p.get("status") or "open").lower()
    risk = (p.get("risk") or "").lower()
    keep = {"in progress": {1}, "started": {1}, "not started": {0}, "todo": {0}}.get(want, {0, 1})
    limit = int(p.get("limit") or 25)
    fups = _fups()
    rows = []
    for c, v, s in _open_items(d, cat):
        if s not in keep:
            continue
        r = _risk_of(d, v, c)
        if risk and r.lower() != risk:
            continue
        rows.append((c, v, s, r))
    rows.sort(key=lambda x: (-_RISK_W.get(x[3].lower(), 0), x[1]["name"].lower()))
    if not rows:
        return "Nothing is pending there, sir." if cat else "Nothing is pending."
    lines = []
    for c, v, s, r in rows[:limit]:
        tag = f"[{_label(d, c)[:18]}] " if not cat else ""
        lines.append(f"{_ST_ICON[s]} {tag}{v['name']}  — {_ST_NAME[s]}" + (f"  · {r} risk" if r else ""))
    if len(rows) > limit:
        lines.append(f"… and {len(rows) - limit} more")
    _show(player, "PENDING SUPPLIERS" + (f" — {_label(d, cat)}"[:30] if cat else ""), "\n".join(lines))
    what = _label(d, cat) if cat else "all workstreams"
    return f"{len(rows)} open in {what}. First: {_names([r[1]['name'] for r in rows], 4)}."


def _a_supplier(d, p, player):
    v, cands = _find_vendor(d, p.get("supplier", ""))
    if v is None:
        return (f"Which one, sir: {_names([c['name'] for c in cands], 5)}?" if cands
                else f"I can't find a supplier like '{p.get('supplier','')}'.")
    fups = _fups()
    lines = [v["name"], ""]
    info = _info(v)
    for k, lab in (("contact", "Contact"), ("phone", "Phone"), ("email", "Email"), ("location", "Location"), ("audit", "Last audit")):
        if info.get(k):
            lines.append(f"{lab}: {info[k]}")
    lines.append("")
    open_n = 0
    tasks = _tasks_of(d, v["id"])
    for c in tasks:
        if True:
            s = _status(d, v["id"], c)
            open_n += s != 2
            lt = _last_touch(d, v["id"], c, fups)
            lines.append(f"{_ST_ICON[s]} {_label(d, c)} — {_ST_NAME[s]}" + (f" (last touched {lt.date()})" if lt else ""))
            n = _plain(v.get("d", {}).get(c, {}).get("notes", ""), 160)
            if n and s != 2:
                lines.append(f"    {n}")
    mine = [f for f in fups if f.get("v") == v["id"] and not f.get("closed")]
    for f in mine:
        lines.append(f"↻ follow up {f['next_due']} ({f.get('channel') or 'n/a'}): {f.get('note','')[:80]}")
    _show(player, v["name"][:40].upper(), "\n".join(lines))
    if not tasks:
        return f"{v['name']} has no tasks assigned."
    out = f"{v['name']}: {len(tasks) - open_n} of {len(tasks)} tasks done."
    if open_n:
        out += " Open: " + _names([_label(d, c) for c in tasks if _status(d, v['id'], c) != 2], 4) + "."
    if mine:
        out += f" Next follow-up {mine[0]['next_due']}."
    return out


def _resolve_pair(d, p):
    v, cands = _find_vendor(d, p.get("supplier", ""))
    if v is None:
        return None, None, (f"Which one, sir: {_names([c['name'] for c in cands], 5)}?" if cands
                            else f"I can't find a supplier like '{p.get('supplier','')}'.")
    cat = _category(d, p.get("category", "")) if p.get("category") else None
    if p.get("category") and not cat:
        return None, None, f"Sir, I don't recognise the workstream '{p['category']}'."
    return v, cat, None


def _a_update(d, p, player):
    v, cat, err = _resolve_pair(d, p)
    if err:
        return err
    if not cat:
        mine = _tasks_of(d, v["id"])
        if len(mine) == 1:
            cat = mine[0]
        else:
            return "Which workstream, sir? " + _names([_label(d, c) for c in mine], 6) if mine else "No workstream given."
    w = (p.get("status") or "").lower().strip()
    if re.search(r"not|todo|reset|zero|none|pending", w) and "progress" not in w:
        new = 0
    elif re.search(r"done|complete|finish|receiv|submit|closed|verified", w):
        new = 2
    elif re.search(r"progress|start|ongoing|working|partial|wip", w):
        new = 1
    else:
        return "Sir, is it done, in progress or not started?"
    old = _status(d, v["id"], cat)
    with _LOCK:
        d["state"].setdefault(v["id"], {})
        if new == 0:
            d["state"][v["id"]].pop(cat, None)
        else:
            d["state"][v["id"]][cat] = str(new)
        added = v["id"] not in d["assignments"].setdefault(cat, [])
        if added:
            d["assignments"][cat].append(v["id"])
        d["history"].append({"t": _now(), "v": v["id"], "c": cat, "from": str(old), "to": str(new),
                             "by": "JARVIS", "note": p.get("note", "")})
        d["savedAt"] = _now()
        _write(_DATA, d)
    msg = f"{v['name']}, {_label(d, cat)}: {_ST_NAME[old]} to {_ST_NAME[new]}."
    if added:
        msg += " I added it to that workstream."
    _log(player, msg)
    return msg


def _a_followup(d, p, player):
    v, cat, err = _resolve_pair(d, p)
    if err:
        return err
    due = _parse_due(p.get("next_due", ""))
    rec = {"id": datetime.now().strftime("%Y%m%d%H%M%S%f"), "t": _now(), "v": v["id"], "name": v["name"],
           "c": cat or "", "channel": (p.get("channel") or "").lower(), "note": p.get("note", ""),
           "next_due": due.isoformat(), "closed": False}
    with _LOCK:
        f = _fups()
        for x in f:                     # a new contact replaces the older open chase
            if x.get("v") == v["id"] and x.get("c", "") == rec["c"] and not x.get("closed"):
                x["closed"] = True
        f.append(rec)
        _write(_FUP, f)
    msg = f"Logged. I'll flag {v['name']}" + (f" ({_label(d, cat)})" if cat else "") + f" for follow-up on {due:%a %d %b}."
    _log(player, msg)
    return msg


def _a_due(d, p, player):
    ahead = int(p.get("days") or 0)
    horizon = date.today() + timedelta(days=ahead)
    rows = [f for f in _fups() if not f.get("closed") and _parse_due(f.get("next_due", "")) <= horizon]
    rows.sort(key=lambda f: f["next_due"])
    if not rows:
        return "No follow-ups are due, sir."
    today = date.today()
    lines = []
    for f in rows:
        late = (today - date.fromisoformat(f["next_due"])).days
        flag = f"OVERDUE {late}d" if late > 0 else ("today" if late == 0 else f"in {-late}d")
        cat = f" · {_label(d, f['c'])}" if f.get("c") else ""
        lines.append(f"[{flag}] {f.get('name', f['v'])}{cat}\n    {f.get('channel') or ''} {f.get('note','')[:90]}")
    _show(player, "FOLLOW-UPS DUE", "\n".join(lines))
    overdue = sum(1 for f in rows if f["next_due"] < today.isoformat())
    return (f"{len(rows)} follow-ups due" + (f", {overdue} overdue" if overdue else "") +
            f". First: {_names([f.get('name', f['v']) for f in rows], 3)}.")


def _a_stale(d, p, player):
    days = int(p.get("days") or 7)
    cat = _category(d, p.get("category", ""))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    fups = _fups()
    quiet, never = [], []
    for c, v, s in _open_items(d, cat):
        if s == 2:
            continue
        lt = _last_touch(d, v["id"], c, fups)
        (never if lt is None else quiet if lt < cutoff else []).append((c, v, s, lt))
    limit = int(p.get("limit") or 25)
    lines = []
    for c, v, s, lt in sorted(quiet, key=lambda x: x[3])[:limit]:
        lines.append(f"{v['name']} — {_label(d, c)} ({_ST_NAME[s]}), quiet since {lt.date()}")
    if never:
        lines += ["", f"Never contacted through JARVIS ({len(never)}):"]
        for c, v, s, _ in sorted(never, key=lambda x: (-x[2], x[1]['name']))[:limit]:
            lines.append(f"{v['name']} — {_label(d, c)} ({_ST_NAME[s]})")
    if not lines:
        return f"Everything open has been touched in the last {days} days."
    _show(player, f"QUIET {days}+ DAYS", "\n".join(lines))
    return (f"{len(quiet)} open items quiet for over {days} days and {len(never)} never chased. "
            f"Oldest: {_names([x[1]['name'] for x in sorted(quiet, key=lambda x: x[3])], 3)}." if quiet
            else f"{len(never)} open items have never been chased through me.")


def _a_priorities(d, p, player):
    fups = _fups()
    today = date.today()
    flagged = set(d["assignments"].get("top-priority-task-for-today", []))
    due_map = {}
    for f in fups:
        if not f.get("closed") and date.fromisoformat(f["next_due"]) <= today:
            due_map[(f["v"], f.get("c", ""))] = (today - date.fromisoformat(f["next_due"])).days
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    rows = []
    for c, v, s in _open_items(d):
        if s == 2 or c == "top-priority-task-for-today":
            continue
        score, why = 0.0, []
        r = _risk_of(d, v, c).lower()
        score += 2 * _RISK_W.get(r, 1)
        if r in ("high", "medium"):
            why.append(f"{r} risk")
        if s == 1:
            score += 2; why.append("in progress — close it out")
        k = (v["id"], c) in due_map or (v["id"], "") in due_map
        if k:
            late = due_map.get((v["id"], c), due_map.get((v["id"], ""), 0))
            score += 5 + min(late, 5); why.append("follow-up due" + (f" ({late}d late)" if late else ""))
        lt = _last_touch(d, v["id"], c, fups)
        if lt is not None and lt < cutoff:
            score += 1.5; why.append("quiet 7d+")
        if v["id"] in flagged:
            score += 3; why.append("on your top-priority list")
        a = _info(v, c).get("audit")
        if a:
            try:
                if (date.fromisoformat(a[:10]) - today).days < 0 and s != 2:
                    score += 0.5
            except Exception:
                pass
        rows.append((score, c, v, s, why))
    rows.sort(key=lambda x: (-x[0], x[2]["name"]))
    limit = min(int(p.get("limit") or 10), 15)
    top = rows[:limit]
    if not top:
        return "Nothing open, sir. Everything is done."
    lines = [f"{i}. {v['name']} — {_label(d, c)} ({_ST_NAME[s]})\n     {', '.join(w)}" for i, (_, c, v, s, w) in enumerate(top, 1)]
    _show(player, "TODAY'S PRIORITIES", "\n".join(lines))
    return "Top priorities: " + "; ".join(f"{v['name']} for {_label(d, c).split(' (')[0]}" for _, c, v, s, w in top[:3]) + ". Full list is on screen."


def _fallback_email(v, label, status, info, note):
    greet = info.get("contact") or "Team"
    return (f"Subject: Follow-up — {label}\n\nDear {greet},\n\n"
            f"I hope you are well. I am following up on {label} for {v['name']}"
            f"{' (currently ' + status + ')' if status else ''}."
            f"{(' ' + note) if note else ''}\n\n"
            "Could you please share an update and the expected completion date? "
            "If anything is blocking you, let us know and we will help.\n\n"
            "Thank you for your cooperation.\n\nBest regards,\n[Your Name]")


def _a_draft(d, p, player):
    v, cat, err = _resolve_pair(d, p)
    if err:
        return err
    if not cat:
        mine = [c for c in _tasks_of(d, v["id"]) if _status(d, v["id"], c) != 2]
        if not mine:
            return f"{v['name']} has nothing open, sir."
        cat = mine[0]
    s = _status(d, v["id"], cat)
    info = _info(v, cat)
    label = _label(d, cat)
    note = p.get("note", "")
    ctx = _plain(info.get("notes", ""), 500)
    fl = [f for f in _fups() if f.get("v") == v["id"] and not f.get("closed")]
    prompt = (
        "Write a short, polite, firm follow-up email from a sustainability/compliance coordinator "
        f"to a garment-industry supplier.\nSupplier: {v['name']}\nContact: {info.get('contact','')}\n"
        f"Workstream: {label}\nCurrent status: {_ST_NAME[s]}\nDashboard notes: {ctx}\n"
        f"Extra context from user: {note}\nLast follow-up: {fl[0]['note'] if fl else 'none logged'}\n"
        "Ask for a specific update and a completion date. Under 120 words. "
        "Start with 'Subject:' line. Sign off 'Best regards, [Your Name]'. Plain text only.")

    def work():
        txt = None
        try:
            from core import gemini
            txt = gemini.text(prompt, tier=gemini.FAST)
        except Exception:
            txt = None
        txt = (txt or "").strip() or _fallback_email(v, label, _ST_NAME[s], info, note)
        to = info.get("email", "")
        _show(player, f"DRAFT — {v['name']}"[:48], (f"To: {to}\n" if to else "") + txt)
        _log(player, f"Draft ready for {v['name']}.")
        return txt

    if player is None:
        work()
        return "Draft written."
    threading.Thread(target=work, daemon=True).start()
    return f"Drafting the {label.split(' (')[0]} follow-up to {v['name']}. It will appear on screen shortly."


def _a_report(d, p, player):
    fups = _fups()
    out = [f"# Supplier progress report — {date.today():%d %b %Y}", ""]
    out += ["| Workstream | Done | In progress | Not started | % done | Risk |", "|---|---|---|---|---|---|"]
    for c in d["categories"]:
        items = list(_open_items(d, c["key"]))
        if not items or c["key"] == _TOP:
            continue
        cnt = [0, 0, 0]
        for _, _, s in items:
            cnt[s if s in (0, 1, 2) else 0] += 1
        out.append(f"| {c['label']} | {cnt[2]} | {cnt[1]} | {cnt[0]} | {round(100*cnt[2]/len(items))}% | {d['overview'].get(c['key'],{}).get('risk','')} |")
    for c in d["categories"]:
        op = [(v, s) for _, v, s in _open_items(d, c["key"]) if s != 2]
        if not op:
            continue
        out += ["", f"## {c['label']} — open ({len(op)})", ""]
        for v, s in sorted(op, key=lambda x: (-x[1], x[0]["name"])):
            out.append(f"- {v['name']} — {_ST_NAME[s]}")
    due = [f for f in fups if not f.get("closed")]
    if due:
        out += ["", "## Open follow-ups", ""]
        for f in sorted(due, key=lambda f: f["next_due"]):
            out.append(f"- {f['next_due']} · {f.get('name')} · {f.get('channel','')} · {f.get('note','')}")
    path = _DIR / "reports" / f"supplier_report_{date.today():%Y%m%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")
    _log(player, f"Report saved: {path}")
    return f"Report saved to {path.name} in memory/supplier_monitor/reports."


def _valid_export(obj) -> bool:
    return isinstance(obj, dict) and all(k in obj for k in ("vendors", "state", "assignments"))


def _newest_export():
    """Newest valid CR-Hive export in the inbox folder, then Downloads / Desktop."""
    homes = [Path.home() / "Downloads", Path.home() / "Desktop"]
    found = []
    for folder, pattern in [(_INBOX, "*.json"), (_PLUGIN_DIR, "*hive*progress*.json")] + [(h, "*hive*progress*.json") for h in homes]:
        try:
            found += [f for f in folder.glob(pattern) if f.is_file()]
        except Exception:
            pass
    for f in sorted(found, key=lambda f: f.stat().st_mtime, reverse=True):
        if _valid_export(_read(f, None)):
            return f
    return None


def _a_import(d, p, player):
    if p.get("path"):
        src = Path(os.path.expanduser(p["path"]))
    else:
        src = _newest_export()
        if src is None:
            return ("Sir, I found no export. Drop the CR-Hive JSON into memory/supplier_monitor/inbox "
                    "or your Downloads folder, or tell me its path.")
    if not src.is_file():
        return f"I can't find the file {src}."
    new = _read(src, None)
    if not _valid_export(new):
        return "That file is not a CR-Hive progress export."
    if d and src.resolve() == _DATA.resolve():
        return "That is the file already in use."
    changed = 0
    if d:
        for vid, st in new["state"].items():
            for c, s in st.items():
                if str(d["state"].get(vid, {}).get(c, "0")) != str(s):
                    changed += 1
        _DIR.mkdir(parents=True, exist_ok=True)
        (_DIR / f"hive_progress.{datetime.now():%Y%m%d%H%M%S}.bak.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
    with _LOCK:
        _write(_DATA, new)
    if src.parent in (_INBOX, _PLUGIN_DIR):   # filed away so it is not imported twice
        try:
            (_INBOX / "done").mkdir(parents=True, exist_ok=True)
            os.replace(src, _INBOX / "done" / src.name)
        except Exception:
            pass
    msg = f"Imported {len(new['vendors'])} suppliers from {src.name}." + (f" {changed} statuses differ from before. Old copy kept as a backup." if d else "")
    _log(player, msg)
    return msg


_ACTIONS = {"status": _a_status, "pending": _a_pending, "supplier": _a_supplier, "update": _a_update,
            "followup": _a_followup, "due": _a_due, "stale": _a_stale, "priorities": _a_priorities,
            "draft": _a_draft, "report": _a_report, "import": _a_import}
_ALIAS_ACT = {"follow_up": "followup", "log": "followup", "chase": "followup", "set": "update", "mark": "update",
              "priority": "priorities", "today": "priorities", "overdue": "due", "quiet": "stale",
              "lookup": "supplier", "info": "supplier", "list": "pending", "summary": "status", "email": "draft"}


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        act = str(parameters.get("action", "") or "status").strip().lower().replace(" ", "_")
        act = _ALIAS_ACT.get(act, act)
        fn = _ACTIONS.get(act)
        if fn is None:
            return "Sir, I can do: " + ", ".join(_ACTIONS) + "."
        with _LOCK:
            d = _load()
            note = ""
            if act != "import":
                if _dropped():
                    note = _a_import(d, {"path": ""}, player) + " "
                    d = _load()
        if d is None and act != "import":
            return ("Sir, the supplier tracker file is missing. Put the CR-Hive export at "
                    "memory/supplier_monitor/hive_progress.json or ask me to import it.")
        return note + fn(d, parameters, player)
    except Exception as e:
        return f"Sir, the supplier monitor hit a problem: {e}"

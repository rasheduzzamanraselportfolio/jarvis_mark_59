"""
plugins/tc_update.py — refresh Transaction Certificate (TC) data in CR-Hive progress JSON.

Reads a TRANSACTION_CERTIFICATES_EXPORT_*.xlsx and rebuilds each TC supplier's table
(certification x check status x delivery month) plus the TC summary line.

It updates the supplier tracker (memory/supplier_monitor/hive_progress.json) and the
newest *hive*progress*.json in Downloads/Desktop. Each file is patched separately, so
nothing else in it changes. A backup is kept in memory/tc_update/backups.

Done / in-progress statuses are the team's judgement and are never changed here.

Automatic: while JARVIS runs, a new export in Downloads, Desktop or memory/tc_update
is applied within about a minute, and one monthly progress file per supplier is written
to Downloads/JARVIS Uploads/TC Monthly Progress.
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path

from core.paths import memory_dir
from core.user_dirs import find as user_folder

PLUGIN = {
    "name": "tc_update",
    "description": (
        "Update Transaction Certificate (TC) data in the CR-Hive progress JSON from the "
        "TRANSACTION_CERTIFICATES_EXPORT Excel file. Use for: 'update TC', 'update TC data', "
        "'refresh transaction certificates', 'apply the new TC export', 'preview TC changes'. "
        "ALSO use it (action=pending) for 'how many TCs are pending', 'pending TC list', "
        "'complete TC list', 'TC list supplier wise', 'monthly pending TC list' or 'supplier and month wise list' (group=month). 'supplier wise separate files' or 'monthly progress files' (action=files). It reads the export itself, so never "
        "ask the user to upload the file. For follow-ups and emails use supplier_monitor."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "update (default) | preview (change nothing) | pending (list pending TCs by supplier) | files (save one monthly progress file per supplier)"},
            "supplier": {"type": "STRING", "description": "pending / files: only this supplier"},
            "group": {"type": "STRING", "description": "pending: supplier (default) | month (by delivery month)"},
            "excel_path": {"type": "STRING", "description": "Optional path to the TC export .xlsx"},
            "json_path": {"type": "STRING", "description": "Optional path to a CR-Hive progress .json"},
        },
    },
}

_DIR = memory_dir() / "tc_update"
_STATE = _DIR / "state.json"
_TRACKER = memory_dir() / "supplier_monitor" / "hive_progress.json"
_UPLOADS = Path.home() / "Downloads" / "JARVIS Uploads"   # same folder the dashboard uses
_PROGRESS = _UPLOADS / "TC Monthly Progress"
_EXCEL_GLOB = "*TRANSACTION_CERTIFICATES*.xlsx"
_JSON_GLOB = "*hive*progress*.json"
_WATCH_SECONDS = 60
_LOCK = threading.RLock()

# Export suppliers that belong in another supplier's table: normalised name -> vendor id.
_GROUPED = {"apex textile printing": "apex-lingerie-limited"}

_TEAL, _RED = "rgb(63, 232, 201)", "rgb(255, 107, 107)"
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


# ── finding files ────────────────────────────────────────────────────────────
def _newest(folders, pattern):
    found = [f for d in folders if d and d.is_dir() for f in d.glob(pattern)
             if f.is_file() and not f.name.startswith("~$")]
    # The date in the file name wins over the modified time.
    def key(f):
        m = re.search(r"\d{4}-\d{2}-\d{2}", f.name)
        return (m.group() if m else date.fromtimestamp(f.stat().st_mtime).isoformat(),
                f.stat().st_mtime)
    return max(found, key=key) if found else None


def _find_excel():
    return _newest([user_folder("downloads"), user_folder("desktop"), _UPLOADS, _DIR], _EXCEL_GLOB)


def _find_jsons():
    other = _newest([user_folder("downloads"), user_folder("desktop")], _JSON_GLOB)
    return [f for f in (_TRACKER if _TRACKER.is_file() else None, other) if f]


def _export_date(path: Path) -> str:
    m = re.search(r"\d{4}-\d{2}-\d{2}", path.name)
    return m.group() if m else date.fromtimestamp(path.stat().st_mtime).isoformat()


# ── reading the export ───────────────────────────────────────────────────────
def _norm(name: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", str(name or "").lower())
    s = re.sub(r"\b(ltd|limited|pvt|private|bd|bangladesh|sourcing|manufacturing|industries|mills)\b", " ", s)
    return " ".join(s.split())


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(value).strip()[:10], fmt).date()
        except ValueError:
            pass
    return None


def _read_export(path: Path) -> dict:
    """{supplier name: [(certification, check status, delivery date), ...]}"""
    from openpyxl import load_workbook

    need = ["Supplier Name", "Certification Icon", "Certification", "Delivery date"]
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            ws.reset_dimensions()
            rows = ws.iter_rows(values_only=True)
            col = None
            for i, row in enumerate(rows):
                if all(n in row for n in need):
                    col = [row.index(n) for n in need]
                    break
                if i >= 10:
                    break
            if col is None:
                continue
            out: dict = {}
            for row in rows:
                name, status, cert, when = (row[c] if c < len(row) else None for c in col)
                if name:
                    out.setdefault(str(name).strip(), []).append(
                        (str(cert or "(blank)").strip(), str(status or "(blank)").strip(), _as_date(when)))
            if out:
                return out
    finally:
        wb.close()
    raise ValueError("no sheet has the columns " + ", ".join(need))


# ── building the table ───────────────────────────────────────────────────────
def _cell(value="", color=None):
    text = html.escape(str(value), quote=False) if value not in (0, "") else ""
    if color and text:
        text = f'<span style="color:{color}">{text}</span>'
    return f'<td style="font-size:11pt">{text}</td>'


def _table(groups: list) -> str:
    """groups = [(supplier name, rows), ...] in the same layout the JSON already uses."""
    every = [r for _, rows in groups for r in rows]
    certs: dict = {}
    for cert, status, _ in every:
        certs.setdefault(cert, set()).add(status)
    certs = {c: sorted(s) for c, s in sorted(certs.items())}
    many_years = len({d.year for *_, d in every if d}) > 1

    def period(d):
        if not d:
            return (9999, 99), "(no date)"
        return (d.year, d.month), _MONTHS[d.month - 1] + (f" {d.year}" if many_years else "")

    def line(label, rows, color=None):
        n = Counter((c, s) for c, s, _ in rows)
        cells = [_cell(label, color)]
        for cert, statuses in certs.items():
            cells += [_cell(n[cert, s], color) for s in statuses]
            cells.append(_cell(sum(n[cert, s] for s in statuses), color))
        cells.append(_cell(len(rows), color))
        return "<tr>" + "".join(cells) + "</tr>"

    top, sub = [_cell()], [_cell("Row Labels", _TEAL)]
    for cert, statuses in certs.items():
        top += [_cell(cert, _TEAL)] + [_cell()] * (len(statuses) - 1) + [_cell(f"{cert} Total", _TEAL)]
        sub += [_cell(s, _TEAL) for s in statuses] + [_cell()]
    top.append(_cell("Grand Total", _TEAL))
    sub.append(_cell())

    body = ["<tr>" + "".join(top) + "</tr>", "<tr>" + "".join(sub) + "</tr>"]
    for name, rows in groups:
        body.append(line(name, rows, _RED))
        months: dict = {}
        for r in rows:
            months.setdefault(period(r[2]), []).append(r)
        body += [line(label, months[key, label]) for key, label in sorted(months)]
    body.append(line("Grand Total", every))
    return '<table style="font-size:medium"><tbody>' + "".join(body) + "</tbody></table>"


# ── updating one JSON file ───────────────────────────────────────────────────
def _write_json(path: Path, obj, indent) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=indent,
                      separators=None if indent else (",", ":"))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _update_json(path: Path, export: dict, as_of: str, dry: bool) -> dict:
    raw = path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not all(k in data for k in ("vendors", "state", "assignments")):
        raise ValueError("not a CR-Hive progress file")

    vendors = {v["id"]: v for v in data["vendors"]}
    assigned = [i for i in data["assignments"].get("tc", []) if i in vendors]
    by_name = {_norm(vendors[i]["name"]): i for i in assigned}

    groups: dict = {}
    unmatched = []
    for name, rows in export.items():
        key = _norm(name)
        vid = by_name.get(key) or _GROUPED.get(key)
        if vid in assigned:
            groups.setdefault(vid, []).append((name, rows))
        else:
            unmatched.append(name)
    if not groups:
        raise ValueError("no supplier in the export matches a TC supplier")

    changed = []
    for vid, group in groups.items():
        # The supplier's own rows first, grouped ones after.
        group.sort(key=lambda g: (by_name.get(_norm(g[0])) != vid, g[0]))
        info = vendors[vid].setdefault("d", {}).setdefault("tc", {})
        table = _table(group)
        if info.get("notes") != table:
            info["notes"] = table
            changed.append(vendors[vid]["name"])

    done = sum(str(data["state"].get(i, {}).get("tc")) == "2" for i in assigned)
    day = date.fromisoformat(as_of)
    summary = (f"<span>&nbsp;{done} out of {len(assigned)} suppliers have completed TC "
               f"as of {day.day} {day:%B %Y}.</span>")
    overview = data.setdefault("overview", {}).setdefault("tc", {})
    summary_changed = overview.get("notes") != summary
    overview["notes"] = summary

    if (changed or summary_changed) and not dry:
        backups = _DIR / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backups / f"{path.stem}.{datetime.now():%Y%m%d%H%M%S%f}.json")
        data["savedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        indent = re.match(r"\{\r?\n( +)", raw)
        _write_json(path, data, len(indent.group(1)) if indent else None)

    return {"changed": changed, "summary_changed": summary_changed, "unmatched": unmatched,
            "no_rows": [vendors[i]["name"] for i in assigned if i not in groups],
            "done": done, "total": len(assigned)}


def _apply(excel: Path, jsons: list, dry: bool = False) -> list:
    export = _read_export(excel)
    as_of = _export_date(excel)
    # Share supplier_monitor's lock so the two never write the tracker together.
    other = sys.modules.get("plugins.supplier_monitor")
    with _LOCK, getattr(other, "_LOCK", None) or nullcontext():
        results = [(j, _update_json(j, export, as_of, dry)) for j in jsons]
        if not dry:
            _DIR.mkdir(parents=True, exist_ok=True)
            _STATE.write_text(json.dumps({"export_date": as_of, "export": excel.name}), encoding="utf-8")
    return results


# ── automatic mode ───────────────────────────────────────────────────────────
def _stamp(path: Path):
    s = path.stat()
    return str(path), s.st_mtime_ns, s.st_size


def _watch():
    seen = filed = None
    while True:
        time.sleep(_WATCH_SECONDS)
        try:
            from memory.config_manager import get_plugin_enabled
            if not get_plugin_enabled(PLUGIN["name"]):
                continue
            excel = _find_excel()
            if not excel:
                continue
            jsons = _find_jsons()
            now = [_stamp(f) for f in [excel, *jsons]]
            if now == seen and _PROGRESS.is_dir():
                continue
            try:
                last = json.loads(_STATE.read_text(encoding="utf-8"))["export_date"]
            except Exception:
                last = ""
            if _export_date(excel) >= last:        # never go back to an older export
                if now[0] != filed or not _PROGRESS.is_dir():
                    print(f"[TC Update] {_supplier_files(excel)} supplier files -> {_PROGRESS}")
                    filed = now[0]
                for path, r in _apply(excel, jsons) if jsons else []:
                    if r["changed"] or r["summary_changed"]:
                        print(f"[TC Update] {excel.name} -> {path}: {len(r['changed'])} suppliers")
            seen = [_stamp(f) for f in [excel, *jsons]]
        except Exception as e:                      # e.g. half-downloaded: retry next round
            print(f"[TC Update] {e}")


if not any(t.name == "tc_update_watch" for t in threading.enumerate()):
    threading.Thread(target=_watch, name="tc_update_watch", daemon=True).start()


# ── opening the result ───────────────────────────────────────────────────────
def _open_file(path: Path) -> bool:
    """Open in the system's spreadsheet app. False when that did not work."""
    try:
        if os.name == "nt":
            os.startfile(path)
            return True
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        return subprocess.run([opener, str(path)], capture_output=True, timeout=5).returncode == 0
    except Exception as e:
        print(f"[TC Update] could not open {path.name}: {e}")
        return False


# ── one monthly progress file per supplier ───────────────────────────────────
def _pivot_sheet(ws, name: str, months: dict, mine: list) -> None:
    """Check status over certification, by delivery month: the export's pivot layout."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    def key(r):
        return (str(r.get("Certification Icon") or "(blank)").strip(),
                str(r.get("Certification") or "(blank)").strip())

    groups: dict = {}
    for status, cert in sorted({key(r) for r in mine}):
        groups.setdefault(status, []).append(cert)

    top, sub = [None], ["Row Labels"]
    for status, certs in groups.items():
        top += [status] + [None] * (len(certs) - 1) + [f"{status} Total"]
        sub += [*certs, None]
    ws.append(top + ["Grand Total"])
    ws.append(sub + [None])

    def add(label, rows):
        n = Counter(map(key, rows))
        line = [label]
        for status, certs in groups.items():
            line += [n[status, c] or None for c in certs]
            line.append(sum(n[status, c] for c in certs) or None)
        ws.append(line + [len(rows)])

    many_years = len({y for y, _ in months if y != 9999}) > 1
    add(name, mine)
    for y, m in sorted(months):
        label = "(no date)" if y == 9999 else _MONTHS[m - 1] + (f" {y}" if many_years else "")
        add(label, months[y, m])
    add("Grand Total", mine)

    col = 2
    for certs in groups.values():
        if len(certs) > 1:
            ws.merge_cells(start_row=1, start_column=col, end_row=1, end_column=col + len(certs) - 1)
        col += len(certs) + 1

    edge = Side(style="thin", color="B4C6E7")
    shade = PatternFill("solid", fgColor="D9E1F2")
    for row in ws.iter_rows():
        for c in row:
            c.border = Border(left=edge, right=edge, top=edge, bottom=edge)
            if c.column > 1:
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if c.row in (1, 2, ws.max_row):
                c.fill = shade
            if c.row in (1, 2, 3, ws.max_row):
                c.font = Font(bold=True)
    ws.column_dimensions["A"].width = max(16, len(name) + 2)
    for i in range(2, ws.max_column + 1):
        ws.column_dimensions[ws.cell(2, i).column_letter].width = 18
    ws.freeze_panes = "B3"


def _read_rows(excel: Path):
    """(header, [row as dict]) from the sheet holding the raw certificate lines."""
    from openpyxl import load_workbook

    wb = load_workbook(excel, read_only=True, data_only=True)
    header, rows = None, []
    try:
        for ws in wb.worksheets:
            ws.reset_dimensions()
            for row in ws.iter_rows(values_only=True):
                if header:
                    rows.append(dict(zip(header, row)))
                elif "Supplier Name" in row and "Certification Icon" in row:
                    header = list(row)
            if header:
                break
    finally:
        wb.close()
    if not header or not {"Date of Certification Upload", "Delivery date"} <= set(header):
        raise ValueError("the export lacks the supplier, delivery date or upload date columns")
    return header, rows


def _supplier_files(excel: Path, supplier: str = "") -> int:
    """Write <supplier>.xlsx for each supplier. Returns how many were written."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    header, rows = _read_rows(excel)
    as_of = date.fromisoformat(_export_date(excel))
    want = _norm(supplier)
    by_name: dict = {}
    for r in rows:
        name = str(r.get("Supplier Name") or "").strip()
        if name and (not want or want in _norm(name)):
            by_name.setdefault(name, []).append(r)

    def rejected(r):
        return "REJECTED" in str(r.get("Certification Icon"))

    def done(r):
        return bool(r.get("Date of Certification Upload")) and not rejected(r)

    _PROGRESS.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        for name, mine in by_name.items():
            months: dict = {}
            for r in mine:
                d = _as_date(r.get("Delivery date"))
                months.setdefault((d.year, d.month) if d else (9999, 99), []).append(r)

            book = Workbook()
            book.active.title = "Certificate by month"
            _pivot_sheet(book.active, name, months, mine)
            ws = book.create_sheet("Monthly progress")
            ws.append([name])
            ws.append([f"As of {as_of}, by delivery month"])
            ws.append(["Month", "Total lines", "Uploaded", "Pending", "Past delivery date",
                       "Rejected", "Progress"])

            def add(label, group):
                up = sum(map(done, group))
                late = sum(1 for r in group if not done(r)
                           and (_as_date(r.get("Delivery date")) or date.max) < as_of)
                ws.append([label, len(group), up, len(group) - up, late,
                           sum(map(rejected, group)), up / len(group)])
                ws.cell(ws.max_row, 7).number_format = "0%"

            for k in sorted(months):
                add(f"{_MONTHS[k[1] - 1]} {k[0]}" if k[0] != 9999 else "No date", months[k])
            add("Total", mine)
            for c in [ws["A1"], *ws[3], *ws[ws.max_row]]:
                c.font = Font(bold=True)
            for letter, width in zip("ABCDEFG", (14, 12, 11, 10, 20, 10, 10)):
                ws.column_dimensions[letter].width = width

            detail = book.create_sheet("Pending lines")
            detail.append(header)
            for r in sorted(mine, key=lambda r: _as_date(r.get("Delivery date")) or date.max):
                if not done(r):
                    detail.append([r.get(h) for h in header])
            detail.freeze_panes = "A2"
            for i in range(len(header)):
                detail.column_dimensions[detail.cell(1, i + 1).column_letter].width = 18

            safe = re.sub(r'[<>:"/\\|?*]', "-", name).strip(" .")
            book.save(_PROGRESS / f"{safe}.xlsx")
    return len(by_name)


# ── pending list ─────────────────────────────────────────────────────────────
def _pending(excel: Path, supplier: str, player, monthly: bool = False) -> str:
    """Pending = no certificate uploaded yet, or the upload was rejected."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    header, rows = _read_rows(excel)

    want = _norm(supplier)
    as_of = date.fromisoformat(_export_date(excel))
    table: dict = {}
    detail = []
    for r in rows:
        name = str(r.get("Supplier Name") or "").strip()
        if not name or (want and want not in _norm(name)):
            continue
        rejected = "REJECTED" in str(r.get("Certification Icon"))
        if r.get("Date of Certification Upload") and not rejected:
            continue
        due = _as_date(r.get("Delivery date"))
        n = table.setdefault(name, [0, 0, 0])        # pending, past delivery, rejected
        n[0] += 1
        n[1] += bool(due and due < as_of)
        n[2] += rejected
        detail.append(r)
    if not table:
        return f"No pending TCs found{' for ' + supplier if supplier else ''}, sir."

    ranked = sorted(table.items(), key=lambda x: x[0].lower())
    total = [sum(v[i] for v in table.values()) for i in range(3)]

    out = Workbook()
    first = out.active
    first.title = "By supplier"
    first.append(["Supplier", "Pending lines", "Past delivery date", "Rejected"])
    for name, n in ranked:
        first.append([name, *n])
    first.append(["Total", *total])
    second = out.create_sheet("All pending lines")
    second.append(header)
    for r in sorted(detail, key=lambda r: (str(r["Supplier Name"]), _as_date(r.get("Delivery date")) or date.max)):
        second.append([r.get(h) for h in header])
    def month_key(r):
        d = _as_date(r.get("Delivery date"))
        return (d.year, d.month) if d else (9999, 99)

    def month_name(k):
        return f"{_MONTHS[k[1] - 1]} {k[0]}" if k[0] != 9999 else "No date"

    cells = Counter((str(r["Supplier Name"]).strip(), month_key(r)) for r in detail)
    months = sorted({k for _, k in cells})
    per_month = [(month_name(k), sum(cells[n, k] for n, _ in ranked)) for k in months]
    third = out.create_sheet("By month", 1)
    third.append(["Supplier", *[m for m, _ in per_month], "Total"])
    for name, n in ranked:
        third.append([name, *[cells[name, k] or None for k in months], n[0]])
    third.append(["Total", *[c for _, c in per_month], total[0]])

    widths_month = (40,) + (11,) * (len(months) + 1)
    for ws, widths in ((first, (40, 16, 20, 12)), (second, (18,) * len(header)), (third, widths_month)):
        ws.freeze_panes = "A2"
        for i, w in enumerate(widths):
            ws.column_dimensions[ws.cell(1, i + 1).column_letter].width = w
    saved = (user_folder("downloads") or _DIR) / f"TC_pending_{as_of}{'_' + want.replace(' ', '_') if want else ''}.xlsx"
    saved.parent.mkdir(parents=True, exist_ok=True)
    if monthly:                              # the table opens on its own sheet
        out.move_sheet("By month", offset=-1)
        out.active = 0
    for c in [*third[1], *third[third.max_row]]:
        c.font = Font(bold=True)
    third.freeze_panes = "B2"
    out.save(saved)

    lines = [f"Pending TC lines as of {as_of} (past delivery / rejected)", ""]
    lines += [f"{i}. {name}: {n[0]}  ({n[1]} / {n[2]})" for i, (name, n) in enumerate(ranked, 1)]
    lines += ["", f"Total: {total[0]}  ({total[1]} / {total[2]})", f"Full list: {saved}"]
    if monthly:
        lines = [f"Pending TC lines by supplier and delivery month, as of {as_of}"]
        for name, n in ranked:
            lines += ["", f"{name}  (total {n[0]})",
                      "    " + " | ".join(f"{month_name(k)}: {cells[name, k]}" for k in months if cells[name, k])]
        lines += ["", f"Total: {total[0]}", f"Table: {saved}"]
    if player:
        try:
            player.show_content("PENDING TCs", "\n".join(lines))
        except Exception:
            pass
    if monthly:
        by_month = "; ".join(f"{m} {c}" for m, c in per_month)
        opened = player is not None and _open_file(saved)
        where = "I opened the supplier by month table" if opened else "The supplier by month table is saved"
        return (f"{total[0]} TC lines are pending. By delivery month: {by_month}. "
                f"{where}: {saved.name}.")
    listing = "; ".join(f"{name} {n[0]}" for name, n in ranked)
    return (f"{total[0]} TC lines are pending across {len(ranked)} suppliers, {total[1]} past "
            f"delivery date. By supplier: {listing}. The full list is saved as {saved.name}.")


# ── entry point ──────────────────────────────────────────────────────────────
def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        dry = str(parameters.get("action") or "").lower().startswith("preview")
        given_x, given_j = parameters.get("excel_path"), parameters.get("json_path")
        excel = Path(given_x).expanduser() if given_x else _find_excel()
        jsons = [Path(given_j).expanduser()] if given_j else _find_jsons()
        if not excel or not excel.is_file():
            return "Sir, I found no TC export. Put the Excel file in Downloads and ask again."
        if "file" in str(parameters.get("action") or "").lower():
            count = _supplier_files(excel, str(parameters.get("supplier") or ""))
            if not count:
                return "Sir, I found no supplier by that name in the export."
            _open_file(_PROGRESS)
            return f"Saved {count} supplier file{'s' if count != 1 else ''} in JARVIS Uploads, TC Monthly Progress."
        if re.search("pending|list", str(parameters.get("action") or "").lower()):
            monthly = "month" in f"{parameters.get('group')} {parameters.get('action')}".lower()
            return _pending(excel, str(parameters.get("supplier") or ""), player, monthly)
        if not jsons or not all(j.is_file() for j in jsons):
            return "Sir, I found no CR-Hive progress file. Put it in Downloads or give me its path."

        results = _apply(excel, jsons, dry)
        if not dry:
            _supplier_files(excel)
        lines = [f"Export: {excel.name}" + ("   (PREVIEW, nothing saved)" if dry else "")]
        for path, r in results:
            lines += ["", str(path), f"  Tables {'to change' if dry else 'updated'}: {len(r['changed'])}",
                      f"  TC done: {r['done']} of {r['total']}"]
            if r["no_rows"]:
                lines.append("  Not in export (left as is): " + ", ".join(r["no_rows"]))
            if r["unmatched"]:
                lines.append("  In export but not on the TC list: " + ", ".join(r["unmatched"]))
        if player:
            try:
                player.show_content("TC UPDATE", "\n".join(lines))
                player.write_log(f"JARVIS: TC {'preview' if dry else 'update'} from {excel.name}")
            except Exception:
                pass

        most = max(len(r["changed"]) for _, r in results)
        if not most and not any(r["summary_changed"] for _, r in results):
            return "The TC data is already up to date, sir."
        verb = "would change" if dry else "updated"
        out = f"TC data {verb} for {most} suppliers in {len(results)} file(s)."
        missing = sum(len(r["unmatched"]) for _, r in results)
        return out + (" Some suppliers did not match, see the screen." if missing else "")
    except PermissionError:
        return "Sir, a file is locked. Close it in Excel and ask again."
    except Exception as e:
        return f"Sir, the TC update failed: {e}"

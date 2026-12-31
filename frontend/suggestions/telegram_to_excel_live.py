"""
HDFC SKY Telegram channel -> Excel (automatic).

Usage:
  python telegram_to_excel_live.py            -> LIVE: update Excel on new message
  python telegram_to_excel_live.py --check    -> Compare Telegram and Excel
  python telegram_to_excel_live.py --fix      -> Fill empty cells from "Update Text"
  python telegram_to_excel_live.py result.json -> Build Excel from old Telegram export

Install:  python -m pip install openpyxl telethon
"""
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

VERSION = "v8 (pending + auto-check + HDFC SKY->HS)"

# ================= CONFIG =================
API_ID = 33714392
API_HASH = "your_api_hash_here"
CHANNEL = "HDFC SKY"
EXCEL_FILE = "fo_trades.xlsx"
BACKFILL_LAST = 5000
CHECK_LAST = 5000
# ==========================================

_hash_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_hash.txt")
if os.path.exists(_hash_file):
    with open(_hash_file, encoding="utf-8") as _f:
        API_HASH = _f.read().strip()

HEADERS = [
    "Message Date",
    "Idea", "Contract", "Buy", "Target", "Potential Returns", "Stoploss", "Valid upto",
    "Update", "Update Contract", "Book profit", "Yielding a return of",
    "Idea Msg ID", "Update Msg ID",
    "Call Issued On", "Call Issued At",
    "Update Text",
]
WIDTHS = [18, 28, 38, 9, 9, 18, 10, 13, 26, 38, 12, 20, 13, 13, 16, 14, 90]
COL = {h: i + 1 for i, h in enumerate(HEADERS)}

SEP = r"[•·|]"
CONTRACT_RE = re.compile(
    rf"\b(?P<index>[A-Z][A-Z0-9&\-]*)\s*{SEP}\s*(?P<expiry>\d{{1,2}}\s+\w{{3}}\s+\d{{4}})\s*{SEP}\s*"
    rf"(?:(?P<strike>\d+(?:\.\d+)?)\s*{SEP}\s*(?P<type>CALL|PUT|CE|PE)|(?P<fut>FUT(?:URES?)?))\b", re.I)
IDEA_RE = re.compile(
    rf"(?:Buy|Sell)\s+(?P<contract>{CONTRACT_RE.pattern})\s+at\s+₹?\s*(?P<buy>[\d,.]+)\s*{SEP}?\s*"
    rf"Target:\s*₹?\s*(?P<target>[\d,.]+)\s*{SEP}?\s*"
    rf"Potential Returns:\s*(?:Upto\s*)?(?P<ret>[\d,.]+)\s*%\s*{SEP}?\s*"
    rf"Stoploss:\s*₹?\s*(?P<sl>[\d,.]+)"
    rf"(?:\s*{SEP}?\s*Valid upto:\s*(?P<valid>\d{{1,2}}-\d{{1,2}}-\d{{4}}))?", re.I)
MTF_RE = re.compile(
    r"(?P<title>\b[\w&]+\s+Book\s+Profit)\s+in\s+(?P<stock>.+?)\s+Book\s+Profit\s+at\s*₹?\s*(?P<bp>[\d,.]+)\s*"
    r"Yielding\s+a\s+return\s+of\s*:?\s*(?P<y>[\d,.]+)\s*%", re.I)
UPDATE_TITLE_RE = re.compile(r"(F&O Update:?\s*[^\n•]*)", re.I)
BOOK_RE = re.compile(
    r"Book(?:ed)?\s*profit(?:s)?\s*(?:at|@|:|-)\s*(?:₹|Rs\.?|INR)?\s*(?P<v>\d[\d,]*(?:\.\d+)?)", re.I)
ISSUED_RE = re.compile(
    r"Issued\s+on\s+(?P<on>\d{1,2}-\d{1,2}-\d{4})\s+at\s*(?:₹|Rs\.?)?\s*(?P<at>\d[\d,]*(?:\.\d+)?)", re.I)
YIELD_RE = re.compile(r"Yielding\s+a\s+return\s+of\s*:?\s*(?P<v>[\d,.]+)\s*%", re.I)
TRADE_WORDS = re.compile(r"book\s*profit|buy\s|sell\s|target|stoploss|stop\s*loss|f&o|mtf|idea of the day|update|intraday", re.I)


def clean_hdfc(val):
    """Replace HDFC SKY (case-insensitive) with HS in any string."""
    if isinstance(val, str):
        return re.sub(r"HDFC\s*SKY", "HS", val, flags=re.I)
    return val


def num(s):
    return float(s.replace(",", "").rstrip("."))


def flatten(text):
    if isinstance(text, str):
        return text
    return "".join(p if isinstance(p, str) else p.get("text", "") for p in (text or []))


def to_local(d):
    if d is None:
        return None
    if isinstance(d, str):
        try:
            d = datetime.fromisoformat(d)
        except ValueError:
            return None
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


def contract_str(m):
    head = f"{m.group('index').strip().upper()} • {' '.join(m.group('expiry').split())}"
    if m.group("fut"):
        return f"{head} • FUT"
    return f"{head} • {m.group('strike')} • {m.group('type').upper()}"


def first_line(text):
    for ln in text.splitlines():
        ln = re.sub(r"[^\x00-\x7F₹•]", "", ln).strip()
        if ln:
            return ln
    return ""


def clean_text(text):
    t = re.sub(r"https?://\S+", "", text or "")
    return " ".join(t.split())[:400]


VALID_ANY_RE = re.compile(r"Valid\s*upto\s*:?\s*(?P<d>\d{1,2}[-/ .][A-Za-z0-9]{1,9}[-/ .]\d{2,4})", re.I)


def parse_valid(t):
    m = VALID_ANY_RE.search(t)
    if not m:
        return None
    raw = re.sub(r"[/. ]", "-", m.group("d").strip())
    for fmt in ("%d-%m-%Y", "%d-%m-%y", "%d-%b-%Y", "%d-%B-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def parse(text):
    t = " ".join((text or "").split())
    m = IDEA_RE.search(t)
    if m:
        c = CONTRACT_RE.search(m.group("contract"))
        fl = first_line(text)
        title = fl if (fl and len(fl) <= 60 and not re.match(r"(?i)(buy|sell)\b", fl)) else "Expert F&O idea of the day"
        return "idea", {
            "Idea": clean_hdfc(title),
            "Contract": clean_hdfc(contract_str(c)),
            "Buy": num(m.group("buy")), "Target": num(m.group("target")),
            "Potential Returns": num(m.group("ret")), "Stoploss": num(m.group("sl")),
            "Valid upto": parse_valid(t),
        }

    iss = ISSUED_RE.search(t)
    issued = {
        "Call Issued On": datetime.strptime(iss.group("on"), "%d-%m-%Y") if iss else None,
        "Call Issued At": num(iss.group("at")) if iss else None,
    }
    mt = MTF_RE.search(t)
    if mt:
        return "update", {
            "Update": clean_hdfc(" ".join(mt.group("title").split()).upper().replace("BOOK PROFIT", "Book Profit")),
            "Update Contract": clean_hdfc(" ".join(mt.group("stock").split())),
            "Book profit": num(mt.group("bp")),
            "Yielding a return of": num(mt.group("y")) / 100,
            "Update Text": clean_hdfc(clean_text(text)), **issued,
        }
    ut = UPDATE_TITLE_RE.search(text or "")
    if ut:
        c = CONTRACT_RE.search(t)
        bp = None
        if c:
            m2 = re.match(r"\s*at\s*(?:₹|Rs\.?)?\s*(\d[\d,]*(?:\.\d+)?)", t[c.end():], re.I)
            if m2:
                bp = num(m2.group(1))
        if bp is None:
            b = BOOK_RE.search(t)
            bp = num(b.group("v")) if b else None
        y = YIELD_RE.search(t)
        return "update", {
            "Update": clean_hdfc(" ".join(ut.group(1).split())),
            "Update Contract": clean_hdfc(contract_str(c) if c else ""),
            "Book profit": bp,
            "Yielding a return of": num(y.group("v")) / 100 if y else None,
            "Update Text": clean_hdfc(clean_text(text)), **issued,
        }
    return None


def apply_widths(ws):
    for i, w in enumerate(WIDTHS, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w


def style_header(c):
    c.font = Font(bold=True)
    c.fill = PatternFill("solid", fgColor="FFE699")


def open_wb():
    if os.path.exists(EXCEL_FILE):
        wb = load_workbook(EXCEL_FILE)
        ws = wb.active
        if ws.cell(1, 1).value != "Message Date":
            ws.insert_cols(1)
            ws.cell(1, 1).value = "Message Date"
            style_header(ws.cell(1, 1))
        for i, h in enumerate(HEADERS, 1):
            if ws.cell(1, i).value is None:
                ws.cell(1, i).value = h
                style_header(ws.cell(1, i))
        apply_widths(ws)
        return wb
    wb = Workbook()
    ws = wb.active
    ws.title = "F&O"
    ws.append(HEADERS)
    for c in ws[1]:
        style_header(c)
    ws.freeze_panes = "A2"
    apply_widths(ws)
    return wb


def save_wb(wb):
    for _ in range(5):
        try:
            wb.save(EXCEL_FILE)
            return True
        except PermissionError:
            print("Excel file is open, close it... retrying in 5 sec")
            time.sleep(5)
    print("Save failed (file was open).")
    return False


def style_row(ws, r):
    ws.cell(r, COL["Message Date"]).number_format = "DD-MM-YYYY HH:MM"
    ws.cell(r, COL["Valid upto"]).number_format = "DD-MM-YYYY"
    ws.cell(r, COL["Yielding a return of"]).number_format = "0.00%"
    ws.cell(r, COL["Call Issued On"]).number_format = "DD-MM-YYYY"


def header_col(ws, name):
    for c in ws[1]:
        if c.value == name:
            return c.column
    return COL[name]


def known_msg_ids(ws):
    a, b = header_col(ws, "Idea Msg ID"), header_col(ws, "Update Msg ID")
    ids = set()
    for row in ws.iter_rows(min_row=2, values_only=True):
        for k in (a, b):
            if k - 1 < len(row) and row[k - 1] is not None:
                ids.add(row[k - 1])
    return ids


def row_of(ws, msg_id):
    for r in range(ws.max_row, 1, -1):
        if ws.cell(r, COL["Idea Msg ID"]).value == msg_id or ws.cell(r, COL["Update Msg ID"]).value == msg_id:
            return r
    return None


def fill_blanks(ws, r, d):
    changed = False
    for k, v in d.items():
        if v is not None and v != "" and ws.cell(r, COL[k]).value in (None, ""):
            ws.cell(r, COL[k]).value = v
            changed = True
    if changed:
        style_row(ws, r)
    return changed


def apply(ws, kind, d, msg_id, reply_to, msg_date):
    if kind == "idea":
        ws.append([None] * len(HEADERS))
        r = ws.max_row
        for k, v in d.items():
            ws.cell(r, COL[k]).value = v
        ws.cell(r, COL["Message Date"]).value = msg_date
        ws.cell(r, COL["Idea Msg ID"]).value = msg_id
        style_row(ws, r)
        return f"New idea: {d['Contract']} Buy {d['Buy']:g}"

    target = None
    rows = range(ws.max_row, 1, -1)
    if reply_to:
        target = next((r for r in rows if ws.cell(r, COL["Idea Msg ID"]).value == reply_to), None)
    if target is None and d.get("Update Contract"):
        target = next((r for r in rows
                       if ws.cell(r, COL["Contract"]).value == d["Update Contract"]
                       and ws.cell(r, COL["Update Msg ID"]).value is None), None)
    if target is None:
        ws.append([None] * len(HEADERS))
        target = ws.max_row
        ws.cell(target, COL["Message Date"]).value = msg_date
    for k, v in d.items():
        ws.cell(target, COL[k]).value = v
    ws.cell(target, COL["Update Msg ID"]).value = msg_id
    style_row(ws, target)
    return f"Update: {d['Update']} (row {target})"


def handle_one(ws, known, kind, d, msg_id, reply_to, msg_date):
    if msg_id in known:
        r = row_of(ws, msg_id)
        changed = False
        if r:
            if kind == "update":
                changed |= fill_blanks(ws, r, d)
            idea_id = ws.cell(r, COL["Idea Msg ID"]).value
            if (idea_id == msg_id or idea_id in (None, "")) and msg_date and ws.cell(r, COL["Message Date"]).value in (None, ""):
                ws.cell(r, COL["Message Date"]).value = msg_date
                style_row(ws, r)
                changed = True
        return f"Row {r} empty cells filled" if changed else None
    info = apply(ws, kind, d, msg_id, reply_to, msg_date)
    known.add(msg_id)
    return info


def process(text, msg_id, reply_to, msg_date=None, wb=None, known=None):
    parsed = parse(text or "")
    if not parsed:
        return None
    kind, d = parsed
    msg_date = to_local(msg_date)
    if wb is not None:
        ws = wb.active
        return handle_one(ws, known if known is not None else known_msg_ids(ws), kind, d, msg_id, reply_to, msg_date)
    for _ in range(5):
        try:
            wb = open_wb()
            ws = wb.active
            info = handle_one(ws, known_msg_ids(ws), kind, d, msg_id, reply_to, msg_date)
            if info:
                wb.save(EXCEL_FILE)
            return info
        except PermissionError:
            print("Excel file is open, close it... retrying in 5 sec")
            time.sleep(5)
    print("Save failed (file was open), message id:", msg_id)
    return None


def run_batch(items):
    for _ in range(5):
        try:
            wb = open_wb()
            break
        except PermissionError:
            print("Excel file is open, close it... retrying in 5 sec")
            time.sleep(5)
    else:
        print("Excel file is open, nothing done.")
        return 0
    ws = wb.active
    known = known_msg_ids(ws)
    n = 0
    for text, mid, reply_to, date in items:
        if process(text, mid, reply_to, date, wb=wb, known=known):
            n += 1
    save_wb(wb)
    return n


def fix_excel():
    wb = open_wb()
    ws = wb.active
    n = 0
    for r in range(2, ws.max_row + 1):
        text = ws.cell(r, COL["Update Text"]).value
        parsed = parse(text) if text else None
        if parsed and parsed[0] == "update" and fill_blanks(ws, r, parsed[1]):
            n += 1
    if save_wb(wb):
        print(f"Done: {n} rows filled -> {EXCEL_FILE}")


def compare_messages(messages, known_ids):
    res = {"ok": [], "missing": [], "unparsed": [], "other": [], "notext": 0}
    for mid, date, text in messages:
        if not text:
            res["notext"] += 1
            continue
        parsed = parse(text)
        row = (mid, date, parsed[0] if parsed else "", clean_text(text))
        if parsed:
            (res["ok"] if mid in known_ids else res["missing"]).append(row)
        elif TRADE_WORDS.search(text):
            res["unparsed"].append(row)
        else:
            res["other"].append(row)
    return res


def write_report(res, path="check_report.xlsx"):
    wb = Workbook()
    first = True
    for key, title in (("missing", "Missing from Excel"), ("unparsed", "Unparsed"), ("other", "Other (not a trade)")):
        ws = wb.active if first else wb.create_sheet()
        first = False
        ws.title = title
        ws.append(["Message ID", "Date", "Type", "Text"])
        for c in ws[1]:
            c.font = Font(bold=True)
        for mid, date, kind, text in res[key]:
            ws.append([mid, to_local(date), kind, text])
        for letter, w in zip("ABCD", [12, 20, 10, 150]):
            ws.column_dimensions[letter].width = w
    wb.save(path)


def read_known_ids_safe():
    import shutil
    import tempfile
    if not os.path.exists(EXCEL_FILE):
        return set()
    tmp = os.path.join(tempfile.gettempdir(), "fo_trades_check_copy.xlsx")
    for _ in range(3):
        try:
            shutil.copyfile(EXCEL_FILE, tmp)
            wb = load_workbook(tmp, read_only=True)
            rows = wb.active.iter_rows(values_only=True)
            header = next(rows, ())
            idx = [i for i, h in enumerate(header) if h in ("Idea Msg ID", "Update Msg ID")]
            ids = set()
            for r in rows:
                ids.update(r[i] for i in idx if i < len(r) and r[i] is not None)
            wb.close()
            return ids
        except PermissionError:
            time.sleep(3)
    print("Could not read fo_trades.xlsx (file is open or OneDrive syncing).")
    print("Close Excel, wait 1 minute, and run again.")
    return None


def from_json(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    chats = [data] if "messages" in data else data.get("chats", {}).get("list", [])
    items = [(flatten(m.get("text")), m.get("id"), m.get("reply_to_message_id"), m.get("date"))
             for chat in chats for m in chat.get("messages", []) if m.get("type") == "message"]
    n = run_batch(items)
    print(f"Done: {n} messages added/updated -> {EXCEL_FILE}")


async def find_channel(client):
    want = CHANNEL.strip().lstrip("@").lower()
    found = []
    async for d in client.iter_dialogs():
        if want in (d.name or "").lower() or want == (getattr(d.entity, "username", None) or "").lower():
            found.append(d)
    channels = [d for d in found if d.is_channel] or found
    if not channels:
        print(f'No chat found with name "{CHANNEL}". Your chats are:')
        async for d in client.iter_dialogs(limit=40):
            print("  -", d.name)
        raise SystemExit("Update CHANNEL in CONFIG to match one of the names above.")
    print(f"Channel found: {channels[0].name}")
    return channels[0].entity


def backfill(msgs):
    items = [(m.message, m.id, m.reply_to_msg_id, m.date) for m in reversed(msgs)]
    n = run_batch(items)
    print(f"Backfill complete: {n} rows added/updated.")


PENDING = []
_warned = {"v": False}


def flush_pending():
    if not PENDING:
        return True
    try:
        wb = open_wb()
        ws = wb.active
        known = known_msg_ids(ws)
        infos = []
        for text, mid, reply_to, date in list(PENDING):
            info = process(text, mid, reply_to, date, wb=wb, known=known)
            if info:
                infos.append(info)
        wb.save(EXCEL_FILE)
    except PermissionError:
        if not _warned["v"]:
            print("fo_trades.xlsx is open in Excel, cannot write new message.")
            print("Close Excel and the message will be written automatically (nothing lost).")
            _warned["v"] = True
        return False
    PENDING.clear()
    _warned["v"] = False
    for i in infos:
        print(f"[{datetime.now():%H:%M:%S}] {i}")
    return True


async def poll_once(client, entity, seen):
    msgs = await client.get_messages(entity, limit=30)
    for m in reversed(msgs):
        if m.id in seen or not parse(m.message or ""):
            continue
        seen.add(m.id)
        PENDING.append((m.message, m.id, m.reply_to_msg_id, m.date))
    flush_pending()


async def live():
    from telethon import TelegramClient, events
    client = TelegramClient("telegram_session", API_ID, API_HASH)
    print(f"Script version: {VERSION}")
    await client.start()
    entity = await find_channel(client)

    if BACKFILL_LAST:
        print(f"Matching last {BACKFILL_LAST} messages with Excel (may take 2-5 min, keep Excel closed)...")
        backfill([m async for m in client.iter_messages(entity, limit=BACKFILL_LAST)])

    seen = set()

    def handle(msg):
        if parse(msg.message or ""):
            seen.add(msg.id)
            PENDING.append((msg.message, msg.id, msg.reply_to_msg_id, msg.date))
            flush_pending()

    async def _loop():
        n = 0
        while True:
            await asyncio.sleep(10)
            n += 1
            flush_pending()
            if n % 3 == 0:
                try:
                    await poll_once(client, entity, seen)
                except Exception as e:
                    print(f"[{datetime.now():%H:%M:%S}] Could not check Telegram, will retry: {e}")
            if n % 60 == 0:
                print(f"[{datetime.now():%H:%M:%S}] Script is running...")

    asyncio.create_task(_loop())

    @client.on(events.NewMessage(chats=entity))
    async def _new(e):
        handle(e.message)

    @client.on(events.MessageEdited(chats=entity))
    async def _edit(e):
        handle(e.message)

    print("Running. Waiting for new messages... (Press Ctrl+C to stop)")
    await client.run_until_disconnected()


async def check():
    from telethon import TelegramClient
    client = TelegramClient("telegram_session", API_ID, API_HASH)
    await client.start()
    entity = await find_channel(client)
    print(f"Fetching last {CHECK_LAST} messages from channel...")
    msgs = [(m.id, m.date, m.message) async for m in client.iter_messages(entity, limit=CHECK_LAST)]
    known = read_known_ids_safe()
    if known is None:
        await client.disconnect()
        return
    res = compare_messages(msgs, known)
    print()
    print(f"Total messages in Telegram (seen): {len(msgs)}")
    print(f"  Already in Excel               : {len(res['ok'])}")
    print(f"  Missing in Excel (parseable)   : {len(res['missing'])}")
    print(f"  Trade-like but unparsed        : {len(res['unparsed'])}")
    print(f"  Other (ads/quotes/photos)      : {len(res['other']) + res['notext']}")
    try:
        write_report(res)
        print("Detailed list: check_report.xlsx (in this folder)")
    except PermissionError:
        print("check_report.xlsx is open, close it and run again.")
    if res["missing"]:
        print("\nTo add missing messages, run the normal script: python telegram_to_excel_live.py")
    await client.disconnect()


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--fix":
        fix_excel()
    elif arg == "--check":
        asyncio.run(check())
    elif arg:
        from_json(arg)
    else:
        asyncio.run(live())
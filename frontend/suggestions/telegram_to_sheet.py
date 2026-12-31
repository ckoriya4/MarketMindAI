"""
HDFC SKY Telegram channel -> GOOGLE SHEET (automatic, no Excel lock).

Important: Keep telegram_to_excel_live.py in the same folder (this uses its parsing logic).

Usage:
  python telegram_to_sheet.py --test     -> Check Google Sheet connection
  python telegram_to_sheet.py            -> LIVE: Update Sheet as soon as a new message arrives
  python telegram_to_sheet.py --check    -> Compare Telegram and Sheet

Install:  python -m pip install gspread google-auth telethon openpyxl
"""
import asyncio
import glob
import json
import os
import re
import sys
from datetime import datetime

import telegram_to_excel_live as base
from telegram_to_excel_live import HEADERS, parse, to_local

# ================= CONFIG =================
SHEET_ID = ""
SHEET_BACKFILL_LAST = 20000
# ==========================================

UPDATE_DATE = "Update Date"
UPDATE_DATE_AFTER = "Update"
DATE_FMT = "%d-%m-%Y %H:%M"
CHANNEL_COL = "Channel Name"
CHANNEL_NAME = ""

HERE = os.path.dirname(os.path.abspath(__file__))
DROP_COLS = ["Update Text"]
SHEET_HEADERS = [h for h in HEADERS if h not in DROP_COLS]
SHEET_HEADERS.insert(SHEET_HEADERS.index(UPDATE_DATE_AFTER) + 1, UPDATE_DATE)
SHEET_HEADERS.insert(1, CHANNEL_COL)
NCOL = len(SHEET_HEADERS)
COL = {h: i + 1 for i, h in enumerate(SHEET_HEADERS)}
DATE_RE = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{4})\s+(\d{1,2}):(\d{2})")


def col_letter(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


LAST_COL = col_letter(NCOL)


def find_credentials():
    for path in sorted(glob.glob(os.path.join(HERE, "*.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("type") == "service_account":
            return path, data.get("client_email", "")
    return None, ""


def read_sheet_id():
    raw = SHEET_ID
    p = os.path.join(HERE, "sheet_id.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8-sig") as f:
            raw = f.read().strip()
    m = re.search(r"/d/([A-Za-z0-9_-]+)", raw)
    return (m.group(1) if m else raw.strip()) or None


def open_sheet():
    import gspread
    cred, email = find_credentials()
    if not cred:
        raise SystemExit("Google JSON key file not found in this folder.")
    sid = read_sheet_id()
    if not sid:
        raise SystemExit("Sheet ID not found. Create sheet_id.txt with the Google Sheet link.")
    try:
        gc = gspread.service_account(filename=cred)
        sh = gc.open_by_key(sid)
    except gspread.exceptions.SpreadsheetNotFound:
        raise SystemExit(f"Sheet not found. Share the Sheet with this email as Editor:\n  {email}")
    except gspread.exceptions.APIError as e:
        msg = str(e)
        if "403" in msg or "PERMISSION" in msg.upper():
            raise SystemExit(f"Google denied permission. Share the Sheet with:\n  {email}\n"
                             "Also check if 'Google Sheets API' is enabled in Google Cloud.")
        raise
    print(f"Google Sheet opened: {sh.title}")
    return sh.sheet1


def norm_id(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return v


def blank(v):
    return v is None or v == ""


def compact_sheet(ws):
    """Remove completely empty rows from the Google Sheet."""
    values = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if not values:
        return
    header = values[0]
    data = [r for r in values[1:] if any(str(c).strip() for c in r)]
    if len(data) + 1 == len(values):
        return

    ws.clear()
    ws.update(values=[header] + data, range_name=f"A1:{LAST_COL}{len(data) + 1}")
    print(f"Compacted sheet: removed {len(values) - 1 - len(data)} empty rows.")


class SheetStore:
    def __init__(self, ws):
        self.ws = ws
        self.rows = []
        self.dirty = set()
        self.known = set()
        self.load()

    def load(self):
        vals = self.ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
        if not vals or not any(vals[0]):
            self.ws.update(values=[SHEET_HEADERS], range_name=f"A1:{LAST_COL}1")
            self.format_sheet()
            vals = [SHEET_HEADERS]
        else:
            if self.needs_update_date_col(vals[0]):
                self.add_update_date_col()
                vals = self.ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
            if self.drop_unwanted_cols(vals[0]):
                vals = self.ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
            first = [str(x).strip() for x in vals[0][:NCOL]]
            want = [h.strip() for h in SHEET_HEADERS]
            diff = [(i + 1, first[i] if i < len(first) else "", want[i]) for i in range(NCOL)
                    if i >= len(first) or first[i].lower() != want[i].lower()]
            if diff and not (len(diff) <= 3 and first[:2] == want[:2]):
                print("Row 1 found:", [str(x) for x in vals[0][:NCOL + 2]])
                print("Total rows:", len(vals), "| Expected:", want[:4], "...")
                print("Diff (col no., found, expected):", diff[:6])
                raise SystemExit("Sheet headings do not match. Copy the output above and send it.")
            if diff:
                print("Sheet headings had minor differences, fixing:", diff)
                try:
                    self.ws.update(values=[SHEET_HEADERS], range_name=f"A1:{LAST_COL}1")
                except Exception as e:
                    print("Could not write headings (not critical):", e)
        self.format_columns()
        self.rows = []
        for r in vals[1:]:
            r = list(r) + [""] * (NCOL - len(r))
            self.rows.append(r[:NCOL])
        for r in self.rows:
            for h in ("Idea Msg ID", "Update Msg ID"):
                v = norm_id(r[COL[h] - 1])
                r[COL[h] - 1] = v
                if not blank(v):
                    self.known.add(v)

    @staticmethod
    def needs_update_date_col(row1):
        first = [str(x).strip().lower() for x in row1]
        if UPDATE_DATE.lower() in first:
            return False
        old = [h.lower() for h in HEADERS]
        same = sum(1 for i, h in enumerate(old) if i < len(first) and first[i] == h)
        return first[:2] == old[:2] and same >= len(old) - 3

    def drop_unwanted_cols(self, row1):
        first = [str(x).strip().lower() for x in row1]
        idx = [i + 1 for i, h in enumerate(first) if h in [d.lower() for d in DROP_COLS]]
        for c in sorted(idx, reverse=True):
            self.ws.delete_columns(c)
            print(f"Deleted column: {row1[c - 1]} (column {col_letter(c)})")
        return bool(idx)

    def add_update_date_col(self):
        pos = COL[UPDATE_DATE]
        self.ws.insert_cols([[UPDATE_DATE]], col=pos)
        L = col_letter(pos)
        try:
            self.ws.format(f"{L}1", {"textFormat": {"bold": True}, "backgroundColor": {"red": 1, "green": 0.9, "blue": 0.6}})
            self.ws.format(f"{L}2:{L}", {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"})
        except Exception as e:
            print("Formatting not fully applied (not critical):", e)
        print(f"Added new column '{UPDATE_DATE}' (column {L}).")

    def format_sheet(self):
        try:
            self.ws.format(f"A1:{LAST_COL}1", {"textFormat": {"bold": True}, "backgroundColor": {"red": 1, "green": 0.9, "blue": 0.6}})
            self.ws.freeze(rows=1)
        except Exception as e:
            print("Formatting not fully applied (not critical):", e)
        self.format_columns()

    def format_columns(self):
        L = lambda h: col_letter(COL[h])
        fmts = [
            ("Message Date", {"numberFormat": {"type": "DATE_TIME", "pattern": "dd-mm-yyyy hh:mm"}}),
            ("Valid upto", {"numberFormat": {"type": "DATE", "pattern": "dd-mm-yyyy"}}),
            ("Call Issued On", {"numberFormat": {"type": "DATE", "pattern": "dd-mm-yyyy"}}),
            ("Yielding a return of", {"numberFormat": {"type": "PERCENT", "pattern": "0.00%"}}),
            (UPDATE_DATE, {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}),
        ]
        try:
            self.ws.batch_format([{"range": f"{L(h)}2:{L(h)}", "format": f} for h, f in fmts])
        except Exception as e:
            print("Formatting not fully applied (not critical):", e)

    def cell(self, i, h):
        return self.rows[i][COL[h] - 1]

    def setc(self, i, h, v):
        self.rows[i][COL[h] - 1] = v
        self.dirty.add(i)

    def new_row(self):
        self.rows.append([""] * NCOL)
        i = len(self.rows) - 1
        if CHANNEL_NAME:
            self.rows[i][COL[CHANNEL_COL] - 1] = base.clean_hdfc(CHANNEL_NAME)
        self.dirty.add(i)
        return i

    def update_dates(self, i):
        out = []
        for d, mo, y, h, mi in DATE_RE.findall(str(self.cell(i, UPDATE_DATE) or "")):
            try:
                out.append(datetime(int(y), int(mo), int(d), int(h), int(mi)))
            except ValueError:
                pass
        return out

    def add_update_date(self, i, when):
        if not when:
            return False
        when = when.replace(second=0, microsecond=0)
        lst = self.update_dates(i)
        if when in lst:
            return False
        lst = sorted(set(lst + [when]))
        self.setc(i, UPDATE_DATE, "\n".join(x.strftime(DATE_FMT) for x in lst))
        return True

    def index_of(self, msg_id):
        for i in range(len(self.rows) - 1, -1, -1):
            if self.cell(i, "Idea Msg ID") == msg_id or self.cell(i, "Update Msg ID") == msg_id:
                return i
        return None

    def apply_message(self, text, msg_id, reply_to, date):
        parsed = parse(text or "")
        if not parsed:
            return None
        kind, d = parsed
        msg_date = to_local(date)

        if msg_id in self.known:
            i = self.index_of(msg_id)
            if i is not None:
                changed = False
                if kind == "update":
                    for k, v in d.items():
                        if k in COL and not blank(v) and blank(self.cell(i, k)):
                            self.setc(i, k, v)
                            changed = True
                    if self.add_update_date(i, msg_date):
                        changed = True
                idea_id = self.cell(i, "Idea Msg ID")
                if (idea_id == msg_id or blank(idea_id)) and msg_date and blank(self.cell(i, "Message Date")):
                    self.setc(i, "Message Date", msg_date)
                    changed = True
                return f"Row {i + 2} empty cells filled" if changed else None
            if kind == "idea":
                return None

        if kind == "idea":
            i = self.new_row()
            for k, v in d.items():
                if k in COL:
                    self.setc(i, k, v)
            self.setc(i, "Message Date", msg_date)
            self.setc(i, "Idea Msg ID", msg_id)
            self.known.add(msg_id)
            return f"New idea: {d['Contract']} Buy {d['Buy']:g}"

        target = None
        if reply_to:
            target = next((i for i in range(len(self.rows) - 1, -1, -1) if self.cell(i, "Idea Msg ID") == reply_to), None)
        if target is None and d.get("Update Contract"):
            target = next((i for i in range(len(self.rows) - 1, -1, -1)
                           if self.cell(i, "Contract") == d["Update Contract"] and blank(self.cell(i, "Update Msg ID"))), None)
        if target is None:
            target = self.new_row()
            self.setc(target, "Message Date", msg_date)
        self.known.add(msg_id)
        prev = self.update_dates(target)
        if prev and msg_date and msg_date.replace(second=0, microsecond=0) < max(prev):
            if self.add_update_date(target, msg_date):
                return f"Update date added: {d['Update']} (row {target + 2})"
            return None
        for k, v in d.items():
            if k in COL:
                self.setc(target, k, v)
        self.setc(target, "Update Msg ID", msg_id)
        self.add_update_date(target, msg_date)
        when = f" [{msg_date:{DATE_FMT}}]" if msg_date else ""
        return f"Update: {d['Update']}{when} (row {target + 2})"

    @staticmethod
    def _out(row):
        out = []
        for h, v in zip(SHEET_HEADERS, row):
            if isinstance(v, str):
                v = re.sub(r"HDFC\s*SKY", "HS", v, flags=re.I)
            if h == UPDATE_DATE and isinstance(v, str) and v:
                v = "'" + v
            elif isinstance(v, datetime):
                v = v.strftime("%Y-%m-%d %H:%M:%S") if h == "Message Date" else v.strftime("%Y-%m-%d")
            elif v is None:
                v = ""
            out.append(v)
        return out

    def flush(self):
        if not self.dirty:
            return
        need = len(self.rows) + 1
        if self.ws.row_count < need + 50:
            self.ws.add_rows(need + 1000 - self.ws.row_count)
            self.format_columns()
        idx = sorted(self.dirty)
        runs, start, prev = [], idx[0], idx[0]
        for i in idx[1:]:
            if i == prev + 1:
                prev = i
                continue
            runs.append((start, prev))
            start = prev = i
        runs.append((start, prev))
        data = [{"range": f"A{a + 2}:{LAST_COL}{b + 2}", "values": [self._out(self.rows[i]) for i in range(a, b + 1)]}
                for a, b in runs]
        for k in range(0, len(data), 200):
            self.ws.batch_update(data[k:k + 200], value_input_option="USER_ENTERED")
        self.dirty.clear()


async def live():
    from telethon import TelegramClient, events
    global CHANNEL_NAME
    print("Script version: sheet-v6 (compact + Channel Name + HS)")
    store = SheetStore(open_sheet())
    compact_sheet(store.ws)
    store.load()

    client = TelegramClient("telegram_session", base.API_ID, base.API_HASH)
    await client.start()
    entity = await base.find_channel(client)
    CHANNEL_NAME = base.clean_hdfc(getattr(entity, "title", "") or "")
    seen = set()

    def process(msgs):
        infos = []
        for m in msgs:
            if not parse(m.message or ""):
                continue
            seen.add(m.id)
            info = store.apply_message(m.message, m.id, m.reply_to_msg_id, m.date)
            if info:
                infos.append(info)
        return infos

    def write(infos):
        try:
            store.flush()
        except Exception as e:
            print(f"[{datetime.now():%H:%M:%S}] Could not write to Google Sheet, retrying in 10 sec: {e}")
            return
        for i in infos:
            print(f"[{datetime.now():%H:%M:%S}] {i}")

    if SHEET_BACKFILL_LAST:
        print(f"Matching last {SHEET_BACKFILL_LAST} messages with Sheet (may take a few minutes)...")
        msgs = [m async for m in client.iter_messages(entity, limit=SHEET_BACKFILL_LAST)]
        infos = process(list(reversed(msgs)))
        write([])
        print(f"Backfill complete: {len(infos)} rows added/updated.")

    @client.on(events.NewMessage(chats=entity))
    async def _new(e):
        write(process([e.message]))

    @client.on(events.MessageEdited(chats=entity))
    async def _edit(e):
        write(process([e.message]))

    async def _loop():
        n = 0
        while True:
            await asyncio.sleep(10)
            n += 1
            if store.dirty:
                write([])
            if n % 3 == 0:
                try:
                    msgs = await client.get_messages(entity, limit=30)
                    new = [m for m in reversed(msgs) if m.id not in seen]
                    write(process(new))
                except Exception as e:
                    print(f"[{datetime.now():%H:%M:%S}] Could not check Telegram, will retry: {e}")
            if n % 60 == 0:
                print(f"[{datetime.now():%H:%M:%S}] Script is running...")

    asyncio.create_task(_loop())
    print("Running. Waiting for new messages... (Press Ctrl+C to stop)")
    await client.run_until_disconnected()


async def check():
    from telethon import TelegramClient
    store = SheetStore(open_sheet())
    client = TelegramClient("telegram_session", base.API_ID, base.API_HASH)
    await client.start()
    entity = await base.find_channel(client)
    print(f"Fetching last {base.CHECK_LAST} messages from channel...")
    msgs = [(m.id, m.date, m.message) async for m in client.iter_messages(entity, limit=base.CHECK_LAST)]
    res = base.compare_messages(msgs, store.known)
    print()
    print(f"Total messages in Telegram (seen): {len(msgs)}")
    print(f"  Already in Sheet               : {len(res['ok'])}")
    print(f"  Missing in Sheet (parseable)   : {len(res['missing'])}")
    print(f"  Trade-like but unparsed        : {len(res['unparsed'])}")
    print(f"  Other (ads/quotes/photos)      : {len(res['other']) + res['notext']}")
    try:
        base.write_report(res)
        print("Detailed list: check_report.xlsx (in this folder)")
    except PermissionError:
        print("check_report.xlsx is open, close it and run again.")
    await client.disconnect()


def test():
    cred, email = find_credentials()
    print("Key file :", os.path.basename(cred) if cred else "NOT FOUND")
    print("Email    :", email)
    store = SheetStore(open_sheet())
    print(f"Sheet has {len(store.rows)} rows. Connection OK!")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--test":
        test()
    elif arg == "--check":
        asyncio.run(check())
    else:
        asyncio.run(live())
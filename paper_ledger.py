"""Independent, read-only paper observation. No exchange or Telegram calls."""
import atexit
import csv
import json
import logging
import math
import queue
import sqlite3
import threading
import time
import uuid
from pathlib import Path

LOG = logging.getLogger("paper_ledger")
SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
 id TEXT PRIMARY KEY, display_id TEXT NOT NULL, revision TEXT NOT NULL,
 venue TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
 created_ms INTEGER NOT NULL, emitted_ms INTEGER NOT NULL, candle_ms INTEGER NOT NULL,
 reference REAL NOT NULL, stop REAL NOT NULL, target REAL NOT NULL,
 delivery_attempts INTEGER, delivery_accepted INTEGER, delivered_ms INTEGER,
 status TEXT NOT NULL DEFAULT 'awaiting_delivery', reason TEXT,
 paper_entry REAL, entry_ms INTEGER, last_quote_ms INTEGER,
 paper_exit REAL, exit_ms INTEGER, net_r REAL,
 bot_outcome TEXT, bot_exit REAL, bot_outcome_ms INTEGER,
 bot_delivery_attempts INTEGER, bot_delivery_accepted INTEGER,
 fee_bps REAL NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
 id TEXT PRIMARY KEY, signal_id TEXT NOT NULL REFERENCES signals(id),
 kind TEXT NOT NULL, observed_ms INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, health TEXT NOT NULL DEFAULT 'running', ended_ms INTEGER);
"""

def ms():
    return time.time_ns() // 1_000_000

def number(x):
    try:
        n = float(x)
        return n if math.isfinite(n) and n > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


class Ledger:
    """Single writer. Durable event history; sampled quotes, never actual fills."""
    def __init__(self, path, revision, fee_bps=10, max_quote_age_ms=5000,
                 max_gap_ms=30000, now=None):
        if not math.isfinite(fee_bps) or fee_bps < 0:
            raise ValueError("invalid modeled costs")
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.revision, self.fee_bps = revision, fee_bps
        self.session = uuid.uuid4().hex
        self.age, self.gap = max_quote_age_ms, max_gap_ms
        with self.db:
            # Never assume uninterrupted price observation across a process restart.
            self.db.execute("""UPDATE signals SET status='unresolved', reason='restart_gap'
                WHERE status IN ('awaiting_delivery','awaiting_quote','paper_open')""")
            self.db.execute("UPDATE sessions SET health='unclean_restart' WHERE health='running'")
            self.db.execute("INSERT INTO sessions(id,started_ms) VALUES (?,?)", (self.session, now or ms()))

    def close(self):
        with self.db:
            self.db.execute("UPDATE sessions SET health=CASE WHEN health='running' THEN 'closed' ELSE health END, ended_ms=? WHERE id=?",(ms(),self.session))
        self.db.close()

    def invalidate(self):
        with self.db:
            self.db.execute("UPDATE sessions SET health='lost_events' WHERE id=?", (self.session,))
            self.db.execute("""UPDATE signals SET status='unresolved', reason='ledger_write_error'
                WHERE status IN ('awaiting_delivery','awaiting_quote','paper_open')""")

    def record(self, event):
        eid, sid, kind, ts, data = (event[k] for k in ("id","signal_id","kind","observed_ms","data"))
        with self.db:
            if self.db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
                return
            if kind == "signal":
                self.db.execute("""INSERT OR IGNORE INTO signals
                    (id,display_id,revision,venue,symbol,side,created_ms,emitted_ms,candle_ms,
                    reference,stop,target,fee_bps,source)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (sid, data["trade_id"],self.revision,
                    data["ex_name"],data["symbol"],data["direction"],data["created_ts"]*1000,ts,
                    data["exec_ts"],data["entry"],data["stop"],data["tp"],self.fee_bps,"sampled_ticker_bid_ask"))
            row = self.db.execute("SELECT * FROM signals WHERE id=?", (sid,)).fetchone()
            if row is None:
                raise ValueError("event without signal")
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                            (eid,sid,kind,ts,json.dumps(data, allow_nan=False,sort_keys=True)))
            if kind == "delivery" and row["status"] == "awaiting_delivery":
                a, n = data["accepted"], data["attempted"]
                self.db.execute("""UPDATE signals SET delivery_attempts=?,delivery_accepted=?,
                    delivered_ms=?,status=?,reason=? WHERE id=?""",
                    (n,a,ts,"awaiting_quote" if a else "no_qualified_entry",
                     None if a else "no_accepted_delivery",sid))
            elif kind == "quote":
                self._quote(row,ts,data)
            elif kind == "bot_outcome":
                self.db.execute("""UPDATE signals SET bot_outcome=COALESCE(bot_outcome,?),
                    bot_exit=COALESCE(bot_exit,?),bot_outcome_ms=COALESCE(bot_outcome_ms,?),
                    bot_delivery_attempts=COALESCE(bot_delivery_attempts,?),bot_delivery_accepted=COALESCE(bot_delivery_accepted,?) WHERE id=?""",
                    (data["outcome"],data["price"],ts,data.get("attempted"),data.get("accepted"),sid))
                # Existing live tracker stops sampling this trade. No extra API calls.
                if row["status"] in ("awaiting_quote","paper_open","awaiting_delivery"):
                    self._finish(sid,"unresolved","live_tracker_stopped_before_shadow_resolution")

    def _finish(self,sid,status,reason):
        self.db.execute("UPDATE signals SET status=?,reason=? WHERE id=?", (status,reason,sid))

    def _quote(self,r,ts,d):
        if r["status"] not in ("awaiting_quote","paper_open"):
            return
        bid, ask, qt = number(d.get("bid")), number(d.get("ask")), number(d.get("timestamp"))
        if not bid or not ask or not qt or bid > ask or qt <= r["delivered_ms"] or qt > ts or ts-qt > self.age:
            # Missing/stale quotes cannot establish execution. A prolonged gap is unresolved.
            if ts-(r["last_quote_ms"] or r["delivered_ms"]) > self.gap:
                self._finish(r["id"],"unresolved","missing_or_stale_quotes")
            return
        qt = int(qt)
        if r["last_quote_ms"] and qt <= r["last_quote_ms"]:
            return
        if qt-(r["last_quote_ms"] or r["delivered_ms"]) > self.gap:
            self._finish(r["id"],"unresolved","quote_gap")
            return
        sid, long = r["id"],r["side"]=="LONG"
        if r["status"]=="awaiting_quote":
            entry, exit_quote = (ask,bid) if long else (bid,ask)
            # Conservative first fresh quote, never chase or pretend the candle close filled.
            if not (r["stop"] < min(entry,exit_quote) <= max(entry,exit_quote) < r["target"] if long
                    else r["target"] < min(entry,exit_quote) <= max(entry,exit_quote) < r["stop"]):
                self._finish(sid,"no_qualified_entry","first_quote_outside_stop_target")
                return
            if (long and entry > r["reference"]) or (not long and entry < r["reference"]):
                self._finish(sid,"no_qualified_entry","reference_not_available_at_first_quote")
                return
            self.db.execute("""UPDATE signals SET status='paper_open',paper_entry=?,entry_ms=?,
                last_quote_ms=? WHERE id=?""",(entry,qt,qt,sid))
            return
        exit_quote = bid if long else ask
        self.db.execute("UPDATE signals SET last_quote_ms=? WHERE id=?",(qt,sid))
        stop = exit_quote <= r["stop"] if long else exit_quote >= r["stop"]
        target = exit_quote >= r["target"] if long else exit_quote <= r["target"]
        if not (stop or target):
            return
        # Quote proxy, conservative target cap, observed stop overshoot; not actual orders.
        exit_price = exit_quote if stop else r["target"]
        entry = r["paper_entry"]; risk=abs(entry-r["stop"])
        gross=(exit_price-entry) if long else (entry-exit_price)
        net=gross-(entry+exit_price)*r["fee_bps"]/10000
        self.db.execute("""UPDATE signals SET status=?,reason='sampled_quote_not_fill',
            paper_exit=?,exit_ms=?,net_r=? WHERE id=?""",
            ("paper_stop" if stop else "paper_target",exit_price,qt,net/risk,sid))

    def export(self, file):
        rows=self.db.execute("SELECT * FROM signals ORDER BY emitted_ms,id")
        writer=csv.writer(file); writer.writerow([x[0] for x in rows.description])
        writer.writerows(rows)


class Observer:
    """Bounded nonblocking queue, separate database worker; fail-open to live scanner."""
    def __init__(self,path,revision="unknown",capacity=1024):
        self.queue=queue.Queue(capacity)
        self.failed=threading.Event()
        self.thread=threading.Thread(target=self._run,args=(path,revision),daemon=True)
        self.thread.start()
        atexit.register(self.shutdown)

    def shutdown(self):
        if not self.thread.is_alive():
            return
        try:
            self.queue.put(None, timeout=0.1)
            self.thread.join(timeout=1)
        except queue.Full:
            self._fail()

    def _fail(self):
        if not self.failed.is_set():
            self.failed.set()
            LOG.error("Paper ledger unavailable or lost events; do not use sample for performance assessment")

    def _run(self,path,revision):
        try:
            ledger=Ledger(path,revision)
            LOG.info("Paper ledger SQLite ready; prior unresolved rows preserved")
        except Exception:
            self._fail()
            return
        try:
            while True:
                e=self.queue.get()
                if e is None:
                    self.queue.task_done()
                    break
                try:
                    ledger.record(e)
                    if e["kind"] in ("signal", "bot_outcome"):
                        row = ledger.db.execute("SELECT status,bot_outcome FROM signals WHERE id=?",
                                                (e["signal_id"],)).fetchone()
                        LOG.info("Paper ledger committed | id=%s | event=%s | status=%s | bot_outcome=%s",
                                 e["signal_id"], e["kind"], row["status"], row["bot_outcome"])
                except Exception:
                    self._fail()
                finally:
                    if self.failed.is_set():
                        try:
                            ledger.invalidate()
                        except Exception:
                            pass
                    self.queue.task_done()
        finally:
            ledger.close()

    def emit(self,sid,kind,data,ts=None):
        if self.failed.is_set():
            return
        try:
            self.queue.put_nowait({"id":uuid.uuid4().hex,"signal_id":sid,"kind":kind,
                                   "observed_ms":ts if ts is not None else ms(),"data":data})
        except Exception:
            self._fail()

def start_observer(path, revision):
    if not path:
        return None
    try:
        # Explicit path, do not silently create ephemeral fallback or missing mount.
        if not Path(path).is_absolute() or not Path(path).parent.is_dir():
            raise ValueError("existing absolute directory required")
        return Observer(path,revision)
    except Exception:
        LOG.error("Paper ledger disabled: invalid storage configuration")
        return None

if __name__ == "__main__":
    import argparse
    p=argparse.ArgumentParser(description="Read-only signal ledger CSV export")
    p.add_argument("database"); p.add_argument("output")
    a=p.parse_args()
    # Opening for export must not initialise a session or mark unresolved.
    conn=sqlite3.connect(Path(a.database).resolve().as_uri()+"?mode=ro",uri=True)
    with open(a.output,"w",newline="") as f:
        rows=conn.execute("SELECT * FROM signals ORDER BY emitted_ms,id")
        w=csv.writer(f); w.writerow([x[0] for x in rows.description]); w.writerows(rows)
    conn.close()

import importlib.util
import io
import tempfile
import subprocess
import unittest
import uuid
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from paper_ledger import Ledger, Observer

TRADE={"trade_id":"ZZ-S-KCF-0101-2255","ex_name":"kucoin_futures","symbol":"ZZ/USDT:USDT","direction":"SHORT","entry":100.0,"stop":105.0,"tp":90.0,"rr":2.0,"created_ts":1000,"exec_ts":900000,"context_1h":"bearish","bias_15m":"bearish","reason":"fixture"}
def event(sid,kind,ts,data,eid=None):
    return dict(id=eid or uuid.uuid4().hex,signal_id=sid,kind=kind,observed_ms=ts,data=data)

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"ledger.sqlite"
        self.l=Ledger(self.path,"fixture",now=1000000)
    def tearDown(self):
        self.l.close(); self.tmp.cleanup()
    def row(self,sid="s"):
        return dict(self.l.db.execute("SELECT * FROM signals WHERE id=?",(sid,)).fetchone())
    def start(self,trade=None,sid="s",accepted=3):
        self.l.record(event(sid,"signal",1000000,trade or TRADE, "signal"+sid))
        self.l.record(event(sid,"delivery",1001000,dict(accepted=accepted,attempted=3)))
    def quote(self,bid,ask,time=1002000,ts=None,sid="s"):
        self.l.record(event(sid,"quote",time,dict(bid=bid,ask=ask,timestamp=ts if ts is not None else time)))
    def test_ff_fast_target_not_win(self):
        self.start(); self.quote(89,89.1)
        self.l.record(event("s","bot_outcome",1003000,dict(outcome="WIN",price=89)))
        r=self.row(); self.assertEqual(r["status"],"no_qualified_entry"); self.assertEqual(r["bot_outcome"],"WIN"); self.assertIsNone(r["net_r"])
    def test_short_quote_target_net_cost(self):
        self.start(); self.quote(101,101.1); self.quote(89,89.1,1003000)
        r=self.row(); self.assertEqual(r["status"],"paper_target"); self.assertAlmostEqual(r["net_r"],(11-.191)/4)
    def test_long_stop_gap_and_cost(self):
        t=dict(TRADE,direction="LONG",stop=95.,tp=110.)
        self.start(t); self.quote(98.9,99); self.quote(94,94.1,1003000)
        r=self.row(); self.assertEqual(r["status"],"paper_stop"); self.assertAlmostEqual(r["net_r"],(-5-.193)/4)
    def test_unavailable_reference(self):
        self.start(); self.quote(99,99.1)
        self.assertEqual(self.row()["reason"],"reference_not_available_at_first_quote")
    def test_no_delivery(self):
        self.start(accepted=0); self.quote(101,101.1)
        self.assertEqual(self.row()["reason"],"no_accepted_delivery")
    def test_stale_or_missing_quotes(self):
        self.start(); self.quote(101,101.1,1002000,ts=1000000)
        self.assertEqual(self.row()["status"],"awaiting_quote")
        self.quote(None,None,1032000)
        self.assertEqual(self.row()["status"],"unresolved")
    def test_gap_no_false_exit(self):
        self.start(); self.quote(101,101.1); self.quote(89,89.1,1040000)
        self.assertEqual(self.row()["reason"],"quote_gap")
    def test_restart_preserves_row_and_marks_gap(self):
        self.start(); self.quote(101,101.1); self.l.close(); self.l=Ledger(self.path,"fixture",now=1005000)
        self.assertEqual(self.row()["reason"],"restart_gap"); self.assertEqual(self.row()["paper_entry"],101)
        self.start(sid="another"); self.assertEqual(self.l.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0],2)
    def test_idempotent_event_and_display_collision(self):
        e=event("a","signal",1000000,TRADE,"repeat")
        self.l.record(e); self.l.record(e)
        self.start(sid="b")
        self.assertEqual(self.l.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0],2)
        self.assertEqual(self.l.db.execute("SELECT COUNT(*) FROM events WHERE id='repeat'").fetchone()[0],1)
    def test_live_outcome_separate(self):
        self.start(); self.quote(101,101.1)
        self.l.record(event("s","bot_outcome",1003000,dict(outcome="LOSS",price=105)))
        self.assertEqual(self.row()["status"],"unresolved"); self.assertEqual(self.row()["bot_outcome"],"LOSS")
    def test_csv_and_failure(self):
        self.start(); self.l.invalidate()
        self.assertEqual(self.row()["status"],"unresolved")
        f=io.StringIO(); self.l.export(f); self.assertIn("ZZ/USDT",f.getvalue())
        self.assertEqual(self.l.db.execute("SELECT health FROM sessions").fetchone()[0],"lost_events")

def load(name,file):
    if file=="bot.baseline.py" and not Path(file).exists():
        # Reproduce frozen deployed baseline from repository history.
        source=subprocess.check_output(["git","show","c2a272a25cc2be5271ec598dde03c5a5e1dbfa57:bot.py"],text=True)
        import types
        m=types.ModuleType(name); exec(compile(source,"bot.baseline.py","exec"),m.__dict__)
        return m
    spec=importlib.util.spec_from_file_location(name,file)
    m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
class FakeObserver:
    def __init__(self,ledger=None,fail=False): self.ledger=ledger; self.fail=fail
    def emit(self,sid,kind,data,ts):
        if self.fail: raise OSError("synthetic disk fault")
        self.ledger.record(event(sid,kind,ts,data))
class FakeResponse:
    status_code=200
    text='{"ok":true}'
    def json(self): return {"ok":True}
class Tick:
    def fetch_ticker(self,symbol): return {"last":106,"bid":106,"ask":106.1,"timestamp":1002000}

class IntegrationTests(unittest.TestCase):
    def run_bot(self,module,observer=None):
        alerts=[]
        module.BOT_TOKEN="fixture"; module.CHAT_IDS=["fake_a","fake_b","fake_c"]
        module.ct_time_str=lambda:"16:55 CT"
        module.utc_ts=lambda:1000
        module.time.time=lambda:1000.0
        if hasattr(module,"paper_observer"): module.paper_observer=observer; module.ms=lambda:1001000
        module.requests=type("R",(),{"post":staticmethod(lambda *args,**kwargs: (alerts.append(kwargs["json"]["text"]),FakeResponse())[1])})
        module.get_ex_cached=lambda _:Tick()
        # Exercise actual send_signal and tracker loop with one cycle.
        module.send_signal(deepcopy(TRADE))
        cap_before=module.can_open_more_trades(); count_before=module.open_trade_count()
        count=[0]
        def sleep(_):
            count[0]+=1
            if count[0]>1: raise KeyboardInterrupt
        with patch.object(module.time,"sleep",sleep):
            with self.assertRaises(KeyboardInterrupt): module.tracker_loop()
        return alerts, cap_before,count_before,module.open_trade_count(),dict(module.penalty_cooldowns),dict(module.recent_signals),dict(module.recent_coin_calls),module.closed_trades
    def test_live_parity_with_ledger_and_storage_failure(self):
        with tempfile.TemporaryDirectory() as td:
            l=Ledger(Path(td)/"ledger.sqlite","fixture",now=1000000)
            base=load("base","bot.baseline.py")
            cand=load("candidate","bot.py")
            failing=load("failure","bot.py")
            with patch("time.time",return_value=1000.0):
                a=self.run_bot(base)
                b=self.run_bot(cand,FakeObserver(l))
                c=self.run_bot(failing,FakeObserver(fail=True))
            self.assertEqual(a,b); self.assertEqual(a,c)
            self.assertEqual(len(a[0]),6) # three entry plus three stop notices
            self.assertEqual(l.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0],1)
            self.assertEqual(l.db.execute("SELECT bot_outcome FROM signals").fetchone()[0],"LOSS")
            l.close()
    def test_scanner_entrypoint_same_alerts_and_dedup(self):
        import pandas as pd
        def scan(m,observer=None):
            m.BOT_TOKEN="fixture"; m.CHAT_IDS=["fake_a"]; m.ct_time_str=lambda:"fixture"
            if hasattr(m,"paper_observer"): m.paper_observer=observer
            alerts=[]
            m.requests=type("R",(),{"post":staticmethod(lambda *a,**kw:(alerts.append(kw["json"]["text"]),FakeResponse())[1])})
            m.EXCHANGES=["okx","kucoin_futures"]; m.MAX_OPEN_TRADES=2
            m.get_ex_cached=lambda _:object()
            m.ensure_markets_loaded=lambda *_:True
            m.get_quality_universe=lambda *_:["A/USDT:USDT","B/USDT:USDT","C/USDT:USDT"]
            m.get_df_cached=lambda *a,**k:pd.DataFrame({"ts":range(200)})
            m.evaluate_long_setup=lambda *a:dict(TRADE,trade_id="long-"+a[1],symbol=a[1],ex_name=a[0],direction="LONG",stop=95,entry=100,tp=110)
            m.evaluate_short_setup=lambda *a:None
            def halt(_): raise KeyboardInterrupt
            with patch.object(m.time,"sleep",halt), patch("time.time",return_value=1000.0):
                with self.assertRaises(KeyboardInterrupt): m.scanner_loop()
            return alerts, m.open_trade_count(),m.can_open_more_trades(),dict(m.recent_coin_calls)
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"ledger.sqlite"; l=Ledger(p,"fixture")
            a=scan(load("scan_base","bot.baseline.py"))
            b=scan(load("scan_ledger","bot.py"),FakeObserver(l))
            self.assertEqual(a,b); self.assertEqual(a[1],2); self.assertEqual(len(a[0]),3)
            l.close(); l=Ledger(p,"fixture")
            c=scan(load("scan_restarted","bot.py"),FakeObserver(l))
            self.assertEqual(a,c)
            self.assertEqual(l.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0],4)
            self.assertEqual(l.db.execute("SELECT COUNT(*) FROM signals WHERE reason='restart_gap'").fetchone()[0],2)
            l.close()
    def test_async_worker_persists_and_closes(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"ledger.sqlite"; observer=Observer(p,"fixture")
            observer.emit("s","signal",TRADE,1000000)
            observer.emit("s","delivery",dict(accepted=3,attempted=3),1001000)
            observer.emit("s","quote",dict(bid=89,ask=89.1,timestamp=1002000),1002000)
            observer.shutdown()
            self.assertFalse(observer.thread.is_alive())
            with sqlite3.connect(p) as db:
                self.assertEqual(db.execute("SELECT status FROM signals").fetchone()[0],"no_qualified_entry")
                self.assertEqual(db.execute("SELECT health FROM sessions").fetchone()[0],"closed")
    def test_invalid_storage_fails_open(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            observer=Observer(Path(td)/"missing"/"ledger.sqlite","fixture")
            self.assertTrue(observer.failed.wait(2))
            observer.emit("s","signal",TRADE,1000000)
            self.assertEqual(observer.queue.qsize(),0)
    def test_restart_no_restored_live_cap(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"ledger.sqlite"; l=Ledger(p,"fixture")
            l.record(event("s","signal",1000000,TRADE))
            l.close(); l=Ledger(p,"fixture")
            m=load("restart","bot.py"); m.paper_observer=FakeObserver(l)
            self.assertEqual(m.open_trade_count(),0); self.assertTrue(m.can_open_more_trades()); self.assertEqual(m.penalty_cooldowns,{})
            self.assertEqual(l.db.execute("SELECT status FROM signals").fetchone()[0],"unresolved")
            l.close()

if __name__=="__main__": unittest.main()

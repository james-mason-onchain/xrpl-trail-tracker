"""
Tests for xrpl_whale_watch.py. No network and no extra installs needed.

Run:  python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import xrpl_whale_watch as w  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "bitget_2026-09-24.jsonl")
HUB = "rwNhefsz1UQEusxhCvHip3RANinWi4CTck"
REAL = "rDRV9nLg8xbLsafKZnhNgWuE1TiSLE95hs"


def payment(sender, dest, xrp, at, creates=False, tag=None, index=0, h="AB"):
    """A stream-style message for one successful XRP payment at ripple-epoch time `at`."""
    drops = str(round(xrp * 1_000_000))
    tx = {"TransactionType": "Payment", "Account": sender, "Destination": dest,
          "Amount": drops, "date": at}
    if tag is not None:
        tx["DestinationTag"] = tag
    nodes = [{"CreatedNode": {"LedgerEntryType": "AccountRoot",
                              "NewFields": {"Account": dest}}}] if creates else []
    meta = {"TransactionResult": "tesSUCCESS", "TransactionIndex": index,
            "delivered_amount": drops, "AffectedNodes": nodes}
    return {"tx_json": tx, "meta": meta, "hash": h}


class TempCsv(unittest.TestCase):
    """Keep flows.csv out of the repo while tests run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._csv = w.CSV_FILE
        w.CSV_FILE = os.path.join(self.tmp.name, "flows.csv")

    def tearDown(self):
        w.CSV_FILE = self._csv
        self.tmp.cleanup()

    def run_quiet(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            fn(*args)
        return out.getvalue()


class PoisoningCheck(unittest.TestCase):

    def test_one_shared_character_is_not_poisoning(self):
        # real dust sender from the Bitget case: only the 'D' after the 'r' matches
        strength, real, pre, suf = w.poisoning_verdict("rDQSFBVK7Nrh2tTCmPPRjpjxdTZ2afhvFz", {REAL})
        self.assertIsNone(strength)
        self.assertEqual((real, pre, suf), (REAL, 1, 0))

    def test_lookalike_copying_start_and_end_is_flagged(self):
        fake = "rDRV9xxxxxxxxxxxxxxxxxxxxxxxxE95hs"
        strength, real, pre, suf = w.poisoning_verdict(fake, {REAL, HUB})
        self.assertEqual((strength, real, pre, suf), ("moderate", REAL, 4, 5))

    def test_strong_when_both_ends_match_a_lot(self):
        fake = "rDRV9nLxxxxxxxxxxxxxxxxxxxxxLE95hs"
        self.assertEqual(w.poisoning_verdict(fake, {REAL})[0], "strong")

    def test_start_alone_is_not_enough(self):
        fake = "rDRV9nLg8xbLsafKZnhNgWuE1TiSLE95hZ"   # 30 at the start, none at the end
        self.assertIsNone(w.poisoning_verdict(fake, {REAL})[0])

    def test_thresholds_are_configurable(self):
        fake = "rDRxxxxxxxxxxxxxxxxxxxxxxxxxxxxxhs"   # 2 after 'r', 2 at end
        self.assertIsNone(w.poisoning_verdict(fake, {REAL})[0])
        self.assertEqual(w.poisoning_verdict(fake, {REAL}, 2, 2)[0], "moderate")

    def test_leading_r_is_not_counted(self):
        self.assertEqual(w.best_mimic("rZZZZ", {"rAAAA"})[2], 0)

    def test_tie_prefers_start_and_is_stable(self):
        peers = {"rwTTsHVUDF8Ub2nzV2oAeWxfJzUvobXLEf", "r3UGfDM4ZyFSCzKH7TQEjgago9QoUJagtJ"}
        for _ in range(5):
            self.assertEqual(w.best_mimic("r3CUuqXukpx393PvgP6Cn2z3kx5vPmesWf", peers)[1],
                             "r3UGfDM4ZyFSCzKH7TQEjgago9QoUJagtJ")


class TrackerUsesLedgerTime(TempCsv):
    """Windows run on ledger time, so they behave the same live and in replay."""

    def test_dust_window_closes_after_ten_minutes_of_ledger_time(self):
        t = w.Tracker(1_000_000, set(), 3)
        fake = "rDRV9xxxxxxxxxxxxxxxxxxxxxxxxE95hs"
        out = self.run_quiet(lambda: [
            t.handle(payment(HUB, REAL, 2_000_000, 1000)),
            t.handle(payment(fake, HUB, 0.00001, 1000 + 60)),          # inside the window
            t.handle(payment(fake, HUB, 0.00001, 1000 + 11 * 60)),     # after it
        ])
        self.assertEqual(out.count("DUST"), 1)
        self.assertIn("POSSIBLE POISONING (moderate)", out)

    def test_trail_expires_after_six_hours(self):
        t = w.Tracker(1_000_000, set(), 3)
        new1, new2 = "rNEW1aaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "rNEW2aaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        out = self.run_quiet(lambda: [
            t.handle(payment(REAL, HUB, 2_000_000, 0, creates=True)),
            t.handle(payment(HUB, new1, 50_000, 3600, creates=True)),
            t.handle(payment(HUB, new2, 50_000, 7 * 3600, creates=True)),
        ])
        self.assertEqual(out.count("HOP"), 1)

    def test_tagged_hop_is_cash_out(self):
        t = w.Tracker(1_000_000, set(), 3)
        out = self.run_quiet(lambda: [
            t.handle(payment(REAL, HUB, 2_000_000, 0, creates=True)),
            t.handle(payment(HUB, "rExchangeeeeeeeeeeeeeeeeeeeeeeeeee", 50_000, 60, tag=12345)),
        ])
        self.assertIn("CASH-OUT?", out)


class LedgerShapes(unittest.TestCase):

    def test_v1_ledger_is_ordered_and_dated(self):
        ledger = {"close_time": 812000000, "transactions": [
            {"TransactionType": "Payment", "Account": "rA", "Destination": "rB", "Amount": "1",
             "hash": "H2", "metaData": {"TransactionIndex": 2}},
            {"TransactionType": "Payment", "Account": "rA", "Destination": "rB", "Amount": "1",
             "hash": "H1", "metaData": {"TransactionIndex": 1}},
        ]}
        msgs = w.ledger_messages(ledger)
        self.assertEqual([m["hash"] for m in msgs], ["H1", "H2"])
        self.assertEqual(msgs[0]["tx_json"]["date"], 812000000)
        self.assertNotIn("metaData", msgs[0]["tx_json"])

    def test_v2_ledger_uses_tx_json_and_deliver_max(self):
        ledger = {"close_time": 812000000, "transactions": [
            {"hash": "H1", "tx_json": {"TransactionType": "Payment", "DeliverMax": "5"},
             "meta": {"TransactionIndex": 0}}]}
        msg = w.ledger_messages(ledger)[0]
        self.assertEqual(msg["tx_json"]["Amount"], "5")
        self.assertEqual(msg["hash"], "H1")

    def test_hash_only_transactions_are_skipped(self):
        self.assertEqual(w.ledger_messages({"close_time": 1, "transactions": ["H1"]}), [])


class TimeToLedger(unittest.TestCase):

    def test_binary_search_finds_first_ledger_at_or_after_time(self):
        # fake chain: ledger i closes at ripple time 4 * i
        def fetch(i):
            i = 1_000_000 if i == "validated" else i
            return {"ledger_index": i, "close_time": 4 * i}
        when = datetime.fromtimestamp(4 * 500_001 - 2 + w.RIPPLE_EPOCH, timezone.utc)
        self.assertEqual(w.ledger_at_time(when, fetch=fetch), 500_001)

    def test_future_time_is_an_error(self):
        fetch = lambda i: {"ledger_index": 10, "close_time": 40}   # noqa: E731
        with self.assertRaises(ValueError):
            w.ledger_at_time(datetime(2100, 1, 1, tzinfo=timezone.utc), fetch=fetch)


class Rpc(unittest.TestCase):

    def test_server_error_is_retried_then_raised(self):
        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        tries = []

        def fake_urlopen(req, timeout):
            tries.append(json.loads(req.data)["method"])
            return Reply(json.dumps({"result": {"status": "error",
                                                "error": "lgrNotFound"}}).encode())

        real_open, real_sleep = w.urllib.request.urlopen, w.time.sleep
        w.urllib.request.urlopen, w.time.sleep = fake_urlopen, lambda s: None
        try:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(RuntimeError):
                w.rpc("ledger", {"ledger_index": 1}, tries=3)
        finally:
            w.urllib.request.urlopen, w.time.sleep = real_open, real_sleep
        self.assertEqual(tries, ["ledger"] * 3)


class Cli(unittest.TestCase):

    def run_args(self, argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return w.parse_args(argv)

    def test_defaults(self):
        a = self.run_args([])
        self.assertEqual((a.poison_start, a.poison_end), (w.POISON_START, w.POISON_END))
        self.assertIsNone(a.replay)

    def test_replay_sources_are_exclusive(self):
        with self.assertRaises(SystemExit):
            self.run_args(["--replay", "1", "2", "--replay-file", "x.jsonl"])

    def test_from_needs_to(self):
        with self.assertRaises(SystemExit):
            self.run_args(["--replay-from", "2026-09-24T19:00"])

    def test_range_order(self):
        with self.assertRaises(SystemExit):
            self.run_args(["--replay", "5", "1"])

    def test_naive_time_is_utc(self):
        self.assertEqual(w.parse_time("2026-09-24T19:00").tzinfo, timezone.utc)


class BitgetReplay(TempCsv):
    """Replay of the 24 Sep 2026 Bitget theft, from the recorded fixture."""

    def replay(self, *argv):
        return self.run_quiet(w.main, ["--replay-file", FIXTURE, *argv])

    def test_detects_the_theft_and_the_split(self):
        out = self.replay()
        self.assertEqual(out.count(" FRESH "), 1)
        self.assertEqual(out.count(" IN "), 2)
        self.assertEqual(out.count(" HOP "), 5)
        self.assertEqual(out.count("!! LAYERING"), 1)
        self.assertEqual(out.count(" DUST "), 8)
        self.assertIn("Replay done: 16 ledgers, 16 transactions.", out)
        with open(w.CSV_FILE, encoding="utf-8") as f:
            rows = f.read().splitlines()
        self.assertEqual(len(rows), 1 + 1 + 2 + 5)   # header, FRESH, IN x2, HOP x5

    def test_single_character_dust_is_no_longer_called_poisoning(self):
        out = self.replay()
        self.assertNotIn("POSSIBLE POISONING", out)
        self.assertEqual(out.count("below the 3+3 poisoning threshold"), 8)

    def test_old_behaviour_with_loose_threshold(self):
        out = self.replay("--poison-start", "1", "--poison-end", "0")
        self.assertEqual(out.count("POSSIBLE POISONING"), 8)

    def test_server_replay_fetches_each_ledger_and_can_save_them(self):
        with open(FIXTURE, encoding="utf-8") as f:
            ledgers = [json.loads(line) for line in f]
        calls = []

        def fake_rpc(method, params, server=w.RPC_SERVER, tries=4):
            calls.append((method, params["ledger_index"], params.get("expand")))
            return {"ledger": ledgers[params["ledger_index"] - 1]}

        saved = os.path.join(self.tmp.name, "saved.jsonl")
        real_rpc, w.rpc = w.rpc, fake_rpc
        try:
            out = self.run_quiet(w.main, ["--replay", "1", "16", "--save-ledgers", saved])
        finally:
            w.rpc = real_rpc
        self.assertEqual([c[1] for c in calls], list(range(1, 17)))
        self.assertTrue(all(c[0] == "ledger" and c[2] for c in calls))
        self.assertEqual(out.count(" HOP "), 5)
        from_saved = self.run_quiet(w.main, ["--replay-file", saved])
        self.assertEqual(self.replay().splitlines()[1:], from_saved.splitlines()[1:])

    def test_fixture_matches_public_record(self):
        with open(FIXTURE, encoding="utf-8") as f:
            first = json.loads(f.readline())
        tx = first["transactions"][0]
        self.assertEqual(first["ledger_index"], 107209789)
        self.assertEqual(tx["Destination"], HUB)
        self.assertEqual(tx["metaData"]["delivered_amount"], "2248871536237")


if __name__ == "__main__":
    unittest.main()

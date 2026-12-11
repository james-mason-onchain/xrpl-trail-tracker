"""
XRPL whale watcher + fresh-wallet trail tracker, live or replayed over past ledgers.

What it does on the XRP Ledger:
  WHALE     XRP payments at or above --min (default 1,000,000 XRP)
  WATCHED   any transaction touching an address passed with --watch
  FRESH     a whale payment that CREATES a brand-new account (hack-style withdrawal)
  IN        more money arriving into a wallet already being tracked
  HOP       money leaving a tracked fresh wallet; brand-new receivers get tracked too,
            so the whole trail is followed automatically (up to --depth hops)
  LAYERING  one tracked wallet splitting into 3+ brand-new wallets within an hour
  CASH-OUT? a tracked wallet paying with a destination tag (usually an exchange deposit)
  DUST      tiny payments landing on whale wallets; flagged as POSSIBLE POISONING
            only when the sender's address copies enough characters at the start
            AND the end of a real counterparty (--poison-start / --poison-end)

Every tracked hop is appended to flows.csv, ready to turn into a flow map.

Setup:   pip install websockets          (live mode only; replay uses the standard library)
Live:    python xrpl_whale_watch.py
         python xrpl_whale_watch.py --min 5000000 --depth 4
         python xrpl_whale_watch.py --watch rDRV9nLg8xbLsafKZnhNgWuE1TiSLE95hs
Replay:  python xrpl_whale_watch.py --replay 107209789 107215000
         python xrpl_whale_watch.py --replay-from 2026-09-24T19:00 --replay-to 2026-09-25T00:00
         python xrpl_whale_watch.py --replay-file ledgers.jsonl
Stop:    Ctrl+C
"""

import argparse
import asyncio
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

SERVER = "wss://xrplcluster.com"   # public node; wss://s1.ripple.com also works
RPC_SERVER = "https://xrplcluster.com"   # full-history JSON-RPC for replay; https://s2.ripple.com:51234 also works
RIPPLE_EPOCH = 946684800           # XRPL time counts seconds from 2000-01-01
DUST_MAX_XRP = 0.001               # payments this small count as dust
DUST_WINDOW = 600                  # watch whale wallets for dust for 10 minutes
TRAIL_WINDOW = 6 * 3600            # follow fresh wallets for 6 hours
HOP_MIN_XRP = 10_000               # ignore hops smaller than this (noise)
LAYERING_WINDOW = 3600             # fan-out counted within 1 hour
LAYERING_MIN = 3                   # this many fresh children = layering alert
CSV_FILE = "flows.csv"
POISON_START = 3                   # lookalike must copy this many characters after the 'r'...
POISON_END = 3                     # ...AND this many at the end before it counts as poisoning
STRONG_MATCH = 5                   # both sides matching this many = strong


# ---------- helpers ----------

def xrp_amount(amount):
    """XRP arrives as a string of drops; issued tokens arrive as an object."""
    if isinstance(amount, str):
        return int(amount) / 1_000_000
    return None


def ledger_time(tx):
    t = tx.get("date")
    if t is None:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(t + RIPPLE_EPOCH, timezone.utc)


def created_accounts(meta):
    """Addresses this transaction brought into existence (account activation)."""
    out = set()
    for node in meta.get("AffectedNodes", []):
        created = node.get("CreatedNode")
        if created and created.get("LedgerEntryType") == "AccountRoot":
            acct = created.get("NewFields", {}).get("Account")
            if acct:
                out.add(acct)
    return out


def match_len(a, b, from_end=False):
    if from_end:
        a, b = a[::-1], b[::-1]
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def best_mimic(dust_sender, counterparties):
    """Which real counterparty the dust sender's address looks most like."""
    best = None
    for real in counterparties:
        if real == dust_sender:
            continue
        pre = max(match_len(dust_sender, real) - 1, 0)  # skip the shared leading 'r'
        suf = match_len(dust_sender, real, from_end=True)
        # ties go to the longer match at the start (what people check first),
        # then alphabetically so the answer doesn't change from run to run
        if best is None or (pre + suf, pre, best[1]) > (best[0], best[2], real):
            best = (pre + suf, real, pre, suf)
    return best


def poisoning_verdict(dust_sender, counterparties, min_start=POISON_START, min_end=POISON_END):
    """Compare a dust sender to the wallet's real counterparties.

    Returns (strength, real, pre, suf). strength is "strong", "moderate", or None when
    no counterparty is copied at both ends. A random address matches one or two
    characters by chance all the time, so a lookalike has to copy the start AND the
    end, which is what the generated vanity addresses used in poisoning do.
    """
    flagged = [m for m in (best_mimic(dust_sender, [real]) for real in counterparties)
               if m and m[2] >= min_start and m[3] >= min_end]
    if flagged:
        score, real, pre, suf = max(flagged)
        strength = "strong" if pre >= STRONG_MATCH and suf >= STRONG_MATCH else "moderate"
        return strength, real, pre, suf
    closest = best_mimic(dust_sender, counterparties)
    if closest:
        return None, closest[1], closest[2], closest[3]
    return None, None, 0, 0


def short(addr):
    return f"{addr[:6]}…{addr[-6:]}" if addr else "-"


def log_flow(row):
    new_file = not os.path.exists(CSV_FILE)
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time_utc", "event", "from", "to", "xrp", "dest_tag",
                        "root", "depth", "hash"])
        w.writerow(row)


# ---------- the tracker ----------

class Tracker:
    def __init__(self, min_xrp, watched, max_depth,
                 poison_start=POISON_START, poison_end=POISON_END):
        self.min_xrp = min_xrp
        self.watched = watched
        self.max_depth = max_depth
        self.poison_start = poison_start
        self.poison_end = poison_end
        self.dust_watch = {}   # wallet -> {"until": t, "peers": set()}
        self.trails = {}       # fresh wallet -> {"until", "root", "depth", "children": [(t, addr)]}

    def track_fresh(self, addr, root, depth, now):
        self.trails[addr] = {"until": now + TRAIL_WINDOW, "root": root,
                             "depth": depth, "children": []}

    def handle(self, msg):
        tx = msg.get("tx_json") or msg.get("transaction") or {}
        meta = msg.get("meta", {})
        if meta.get("TransactionResult") != "tesSUCCESS":
            return
        if tx.get("TransactionType") != "Payment" and not (
                tx.get("Account") in self.watched or tx.get("Destination") in self.watched):
            return

        when = ledger_time(tx)
        now = when.timestamp()   # ledger time, so the windows also work when replaying the past
        stamp = when.strftime("%H:%M:%S")
        sender = tx.get("Account", "")
        dest = tx.get("Destination", "")
        tag = tx.get("DestinationTag")
        tx_hash = msg.get("hash") or tx.get("hash", "")
        link = f"    https://xrpscan.com/tx/{tx_hash}"
        amount = None
        if tx.get("TransactionType") == "Payment":
            amount = xrp_amount(meta.get("delivered_amount", tx.get("Amount")))
        new_accts = created_accounts(meta)
        dest_is_new = dest in new_accts
        tag_txt = f"  DT:{tag}" if tag is not None else ""

        # 1. Dust landing on a recent whale wallet -> possible address poisoning
        dw = self.dust_watch.get(dest)
        if amount is not None and amount <= DUST_MAX_XRP and dw and dw["until"] > now:
            print(f"[{stamp}] DUST      {amount:.6f} XRP  {sender} -> {dest}")
            strength, real, pre, suf = poisoning_verdict(
                sender, dw["peers"], self.poison_start, self.poison_end)
            if strength:
                print(f"    POSSIBLE POISONING ({strength}): looks like {real} "
                      f"(matches {pre} after 'r', {suf} at end)")
            elif real and pre + suf > 0:
                print(f"    closest counterparty {short(real)} matches only {pre} after 'r', "
                      f"{suf} at end (below the {self.poison_start}+{self.poison_end} "
                      f"poisoning threshold)")
            print(link)
            return

        is_whale = amount is not None and amount >= self.min_xrp
        if is_whale:
            for me, peer in ((sender, dest), (dest, sender)):
                entry = self.dust_watch.setdefault(me, {"until": 0, "peers": set()})
                entry["until"] = now + DUST_WINDOW
                entry["peers"].add(peer)

        trail = self.trails.get(sender)
        on_trail = trail is not None and trail["until"] > now and amount is not None \
            and amount >= HOP_MIN_XRP

        # 2. Money leaving a wallet we're following
        if on_trail:
            depth = trail["depth"] + 1
            if tag is not None:
                event = "CASH-OUT?"
                note = "destination tag: likely an exchange deposit"
            elif dest_is_new:
                event = "HOP"
                note = f"new wallet, hop {depth}"
            else:
                event = "HOP"
                note = "existing wallet: check its labels/history"
            print(f"[{stamp}] {event:<9} {amount:>18,.2f} XRP  "
                  f"{short(sender)} -> {dest}{tag_txt}  ({note})")
            print(link)
            log_flow([when.isoformat(), event, sender, dest, f"{amount:.6f}",
                      tag if tag is not None else "", trail["root"], depth, tx_hash])

            if dest_is_new and depth <= self.max_depth:
                self.track_fresh(dest, trail["root"], depth, now)
                trail["children"].append((now, dest))
                recent = [c for t, c in trail["children"] if now - t <= LAYERING_WINDOW]
                if len(recent) == LAYERING_MIN:
                    print(f"    !! LAYERING: {short(sender)} split into {len(recent)} "
                          f"brand-new wallets within an hour (trail from {short(trail['root'])})")
            return

        # 3. More money arriving into a wallet we're already following
        dest_trail = self.trails.get(dest)
        if (dest_trail and dest_trail["until"] > now and amount is not None
                and amount >= HOP_MIN_XRP):
            print(f"[{stamp}] IN        {amount:>18,.2f} XRP  {sender} -> {short(dest)}"
                  f"{tag_txt}  (more funds into a tracked wallet)")
            print(link)
            log_flow([when.isoformat(), "IN", sender, dest, f"{amount:.6f}",
                      tag if tag is not None else "", dest_trail["root"],
                      dest_trail["depth"], tx_hash])
            return

        # 4. Whale payments, and the ones that create fresh wallets
        if is_whale:
            if dest_is_new:
                print(f"[{stamp}] FRESH     {amount:>18,.2f} XRP  {sender} -> {dest}"
                      f"{tag_txt}  (receiver did not exist before this payment)")
                print(link)
                self.track_fresh(dest, sender, 1, now)
                log_flow([when.isoformat(), "FRESH", sender, dest, f"{amount:.6f}",
                          tag if tag is not None else "", sender, 1, tx_hash])
                return

        if is_whale or sender in self.watched or dest in self.watched:
            label = "WATCHED" if (sender in self.watched or dest in self.watched) else "WHALE"
            amt = f"{amount:,.2f} XRP" if amount is not None else tx.get("TransactionType")
            print(f"[{stamp}] {label:<9} {amt:>22}  {sender} -> {dest or '-'}{tag_txt}")
            print(link)

        # 5. Housekeeping so memory stays small on long runs
        if len(self.dust_watch) > 5000:
            self.dust_watch = {k: v for k, v in self.dust_watch.items() if v["until"] > now}
        if len(self.trails) > 5000:
            self.trails = {k: v for k, v in self.trails.items() if v["until"] > now}


async def run(tracker):
    import websockets   # only live mode needs it
    async with websockets.connect(SERVER, max_size=None) as ws:
        await ws.send(json.dumps({"command": "subscribe", "streams": ["transactions"]}))
        print(f"Watching XRPL: whales >= {tracker.min_xrp:,.0f} XRP, following fresh-wallet "
              f"trails {tracker.max_depth} hops deep, logging to {CSV_FILE}")
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") == "transaction" and msg.get("validated"):
                tracker.handle(msg)


# ---------- replay over past ledgers ----------

def rpc(method, params, server=RPC_SERVER, tries=4):
    """One JSON-RPC call to a full-history node, retried with a short back-off."""
    body = json.dumps({"method": method, "params": [params]}).encode()
    for attempt in range(tries):
        try:
            req = urllib.request.Request(server, data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                result = json.loads(r.read())["result"]
            if result.get("status") == "error":
                raise RuntimeError(result.get("error_message") or result.get("error"))
            return result
        except Exception as e:
            if attempt == tries - 1:
                raise
            print(f"  {method} failed ({e}); retrying...", file=sys.stderr)
            time.sleep(2 ** attempt)


def fetch_ledger(index, server=RPC_SERVER, with_txs=True):
    params = {"ledger_index": index, "api_version": 1}
    if with_txs:
        params.update({"transactions": True, "expand": True})
    return rpc("ledger", params, server)["ledger"]


def ledger_messages(ledger):
    """Turn one ledger into stream-style messages in the order they were applied.

    Accepts both API shapes: v1 (transaction fields + "metaData") and
    v2 ("tx_json" + "meta"). Each tx gets the ledger's close time as its "date",
    which is what the live stream shows.
    """
    close = int(ledger["close_time"])
    out = []
    for t in ledger.get("transactions", []):
        if isinstance(t, str):   # hashes only: the ledger was fetched without expand
            continue
        if "tx_json" in t:
            tx, meta = dict(t["tx_json"]), t.get("meta", {})
        else:
            tx = {k: v for k, v in t.items() if k not in ("metaData", "meta")}
            meta = t.get("metaData") or t.get("meta") or {}
        if "Amount" not in tx and "DeliverMax" in tx:
            tx["Amount"] = tx["DeliverMax"]
        tx.setdefault("date", close)
        out.append({"tx_json": tx, "meta": meta, "hash": t.get("hash") or tx.get("hash", "")})
    out.sort(key=lambda m: m["meta"].get("TransactionIndex", 0))
    return out


def ledger_at_time(when, server=RPC_SERVER, fetch=None):
    """First validated ledger that closed at or after `when` (binary search on close time)."""
    fetch = fetch or (lambda i: fetch_ledger(i, server, with_txs=False))
    target = int(when.timestamp()) - RIPPLE_EPOCH
    lo = 32570   # oldest ledger public full-history servers keep
    hi = int(fetch("validated")["ledger_index"])
    if int(fetch(hi)["close_time"]) < target:
        raise ValueError(f"{when.isoformat()} is after the latest validated ledger")
    while lo < hi:
        mid = (lo + hi) // 2
        if int(fetch(mid)["close_time"]) < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def parse_time(text):
    when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def replay(tracker, ledgers):
    """Feed past ledgers through the same detectors the live stream uses."""
    n_ledgers = n_txs = 0
    for ledger in ledgers:
        for msg in ledger_messages(ledger):
            tracker.handle(msg)
            n_txs += 1
        n_ledgers += 1
        if n_ledgers % 500 == 0:
            print(f"  ...{n_ledgers:,} ledgers replayed (up to ledger "
                  f"{ledger.get('ledger_index', '?')})", file=sys.stderr)
    print(f"Replay done: {n_ledgers:,} ledgers, {n_txs:,} transactions.")


def ledgers_from_server(start, end, server=RPC_SERVER, save=None):
    out = open(save, "a", encoding="utf-8") if save else None
    try:
        for index in range(start, end + 1):
            ledger = fetch_ledger(index, server)
            if out:
                out.write(json.dumps(ledger) + "\n")
            yield ledger
    finally:
        if out:
            out.close()


def ledgers_from_file(path):
    """One ledger per line (JSON), as written by --save-ledgers."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="XRPL whale watcher and trail tracker, live or replayed")
    p.add_argument("--min", type=float, default=1_000_000,
                   help="minimum XRP payment to treat as a whale (default 1,000,000)")
    p.add_argument("--watch", nargs="*", default=[], help="addresses to flag on any activity")
    p.add_argument("--depth", type=int, default=3, help="how many hops to follow (default 3)")
    p.add_argument("--poison-start", type=int, default=POISON_START,
                   help=f"characters after the 'r' a dust sender must copy to count as "
                        f"poisoning (default {POISON_START})")
    p.add_argument("--poison-end", type=int, default=POISON_END,
                   help=f"characters at the end it must also copy (default {POISON_END})")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--replay", nargs=2, type=int, metavar=("START", "END"),
                     help="replay a range of past ledgers instead of watching live")
    src.add_argument("--replay-from", metavar="TIME",
                     help="replay from this UTC time, e.g. 2026-09-24T19:00 (needs --replay-to)")
    src.add_argument("--replay-file", metavar="PATH",
                     help="replay ledgers saved with --save-ledgers (no network needed)")
    p.add_argument("--replay-to", metavar="TIME", help="end time for --replay-from")
    p.add_argument("--rpc", default=RPC_SERVER,
                   help=f"full-history JSON-RPC server for replay (default {RPC_SERVER})")
    p.add_argument("--save-ledgers", metavar="PATH",
                   help="while replaying from a server, also save the ledgers to this file")
    args = p.parse_args(argv)
    if bool(args.replay_from) != bool(args.replay_to):
        p.error("--replay-from and --replay-to go together")
    if args.replay and args.replay[0] > args.replay[1]:
        p.error("--replay START must not be after END")
    return args


def main(argv=None):
    args = parse_args(argv)
    tracker = Tracker(args.min, set(args.watch), args.depth,
                      args.poison_start, args.poison_end)  # survives reconnects

    if args.replay_file:
        print(f"Replaying ledgers from {args.replay_file}")
        replay(tracker, ledgers_from_file(args.replay_file))
        return
    if args.replay or args.replay_from:
        if args.replay:
            start, end = args.replay
        else:
            start = ledger_at_time(parse_time(args.replay_from), args.rpc)
            end = ledger_at_time(parse_time(args.replay_to), args.rpc) - 1
        print(f"Replaying ledgers {start:,} to {end:,} from {args.rpc}: whales >= "
              f"{tracker.min_xrp:,.0f} XRP, trails {tracker.max_depth} hops deep, "
              f"logging to {CSV_FILE}")
        try:
            replay(tracker, ledgers_from_server(start, end, args.rpc, args.save_ledgers))
        except KeyboardInterrupt:
            print("Stopped.")
        return

    while True:
        try:
            asyncio.run(run(tracker))
        except KeyboardInterrupt:
            print("Stopped.")
            break
        except Exception as e:
            print(f"Connection lost ({e}); reconnecting in 5s...")
            time.sleep(5)


if __name__ == "__main__":
    main()

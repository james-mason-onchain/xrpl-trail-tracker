"""
XRPL live whale watcher + fresh-wallet trail tracker.

What it does, live on the XRP Ledger:
  WHALE     XRP payments at or above --min (default 1,000,000 XRP)
  WATCHED   any transaction touching an address passed with --watch
  FRESH     a whale payment that CREATES a brand-new account (hack-style withdrawal)
  IN        more money arriving into a wallet already being tracked
  HOP       money leaving a tracked fresh wallet; brand-new receivers get tracked too,
            so the whole trail is followed automatically (up to --depth hops)
  LAYERING  one tracked wallet splitting into 3+ brand-new wallets within an hour
  CASH-OUT? a tracked wallet paying with a destination tag (usually an exchange deposit)
  DUST      tiny payments landing on whale wallets, with the address they imitate
            (address poisoning)

Every tracked hop is appended to flows.csv, ready to turn into a flow map.

Setup:   pip install websockets
Run:     python xrpl_whale_watch.py
         python xrpl_whale_watch.py --min 5000000 --depth 4
         python xrpl_whale_watch.py --watch rDRV9nLg8xbLsafKZnhNgWuE1TiSLE95hs
Stop:    Ctrl+C
"""

import argparse
import asyncio
import csv
import json
import os
import time
from datetime import datetime, timezone

import websockets

SERVER = "wss://xrplcluster.com"   # public node; wss://s1.ripple.com also works
RIPPLE_EPOCH = 946684800           # XRPL time counts seconds from 2000-01-01
DUST_MAX_XRP = 0.001               # payments this small count as dust
DUST_WINDOW = 600                  # watch whale wallets for dust for 10 minutes
TRAIL_WINDOW = 6 * 3600            # follow fresh wallets for 6 hours
HOP_MIN_XRP = 10_000               # ignore hops smaller than this (noise)
LAYERING_WINDOW = 3600             # fan-out counted within 1 hour
LAYERING_MIN = 3                   # this many fresh children = layering alert
CSV_FILE = "flows.csv"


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
        pre = match_len(dust_sender, real) - 1  # skip the shared leading 'r'
        suf = match_len(dust_sender, real, from_end=True)
        if best is None or pre + suf > best[0]:
            best = (pre + suf, real, pre, suf)
    return best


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
    def __init__(self, min_xrp, watched, max_depth):
        self.min_xrp = min_xrp
        self.watched = watched
        self.max_depth = max_depth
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

        now = time.time()
        when = ledger_time(tx)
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
            mimic = best_mimic(sender, dw["peers"])
            if mimic and mimic[0] >= 1:
                score, real, pre, suf = mimic
                strength = "strong" if score >= 4 else "weak"
                print(f"    POSSIBLE POISONING ({strength}): looks like {real} "
                      f"(matches {pre} after 'r', {suf} at end)")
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
    async with websockets.connect(SERVER, max_size=None) as ws:
        await ws.send(json.dumps({"command": "subscribe", "streams": ["transactions"]}))
        print(f"Watching XRPL: whales >= {tracker.min_xrp:,.0f} XRP, following fresh-wallet "
              f"trails {tracker.max_depth} hops deep, logging to {CSV_FILE}")
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") == "transaction" and msg.get("validated"):
                tracker.handle(msg)


def main():
    p = argparse.ArgumentParser(description="Live XRPL whale watcher and trail tracker")
    p.add_argument("--min", type=float, default=1_000_000,
                   help="minimum XRP payment to treat as a whale (default 1,000,000)")
    p.add_argument("--watch", nargs="*", default=[], help="addresses to flag on any activity")
    p.add_argument("--depth", type=int, default=3, help="how many hops to follow (default 3)")
    args = p.parse_args()

    tracker = Tracker(args.min, set(args.watch), args.depth)  # survives reconnects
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

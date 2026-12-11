# XRPL Trail Tracker

A monitor for the XRP Ledger that follows large payments into brand-new wallets, tracks where the money goes next, and flags common laundering and scam patterns. It runs live, or replays past ledgers through the same detectors so you can test it on known cases.

Built as part of my training in blockchain investigations and AML. The test suite replays the public transactions of the September 2026 Bitget theft (see the example below).

## What it flags

| Alert | Meaning |
| --- | --- |
| `WHALE` | An XRP payment at or above your threshold (default 1,000,000 XRP) |
| `FRESH` | A large payment that **creates** a new account, a common pattern in exchange hacks |
| `IN` | More funds arriving into a wallet already being tracked |
| `HOP` | Funds leaving a tracked wallet. New receivers are tracked automatically, up to `--depth` hops |
| `LAYERING` | One tracked wallet splitting into 3+ brand-new wallets within an hour |
| `CASH-OUT?` | A tracked wallet paying with a destination tag, which usually means an exchange deposit |
| `DUST` | Tiny payments (0.001 XRP or less) landing on a whale wallet within 10 minutes of a whale payment |
| `POSSIBLE POISONING` | A `DUST` sender whose address copies the start **and** the end of one of the wallet's real counterparties (at least 3 characters after the `r` and 3 at the end by default) |
| `WATCHED` | Any activity on addresses you choose to watch |

Every tracked step is saved to `flows.csv`, ready for building flow maps or case reports.

## Run it live

```
pip install -r requirements.txt
python xrpl_whale_watch.py
python xrpl_whale_watch.py --min 5000000 --depth 4
python xrpl_whale_watch.py --watch rADDRESS1 rADDRESS2
python xrpl_whale_watch.py --poison-start 4 --poison-end 4
```

Stop with Ctrl+C. It connects to a public XRPL node (`wss://xrplcluster.com`) and reconnects automatically if the connection drops.

## Replay past ledgers

Replay needs no extra packages. It asks a full-history server for each ledger in order (JSON-RPC, `https://xrplcluster.com` by default) and feeds every transaction through the same code the live mode uses. All the time windows run on ledger time, so they behave exactly as they would have live.

```
python xrpl_whale_watch.py --replay 107209789 107214300
python xrpl_whale_watch.py --replay-from 2026-09-24T19:00 --replay-to 2026-09-25T00:00
python xrpl_whale_watch.py --replay-from 2026-09-24T19:00 --replay-to 2026-09-25T00:00 --save-ledgers bitget.jsonl
python xrpl_whale_watch.py --replay-file bitget.jsonl
```

- `--replay START END` replays a range of ledger indexes, both included.
- `--replay-from` / `--replay-to` take UTC times and find the matching ledgers for you.
- `--save-ledgers` writes each fetched ledger to a file (one JSON ledger per line), and `--replay-file` replays that file offline, so you can re-run a case with different settings without downloading it again.
- `--rpc` picks another full-history server, e.g. `https://s2.ripple.com:51234`.

A new ledger closes about every 4 seconds, so five hours is roughly 4,500 ledgers and one request each. Public servers rate-limit, so big ranges take a while; the script retries failed requests.

## Example: the Bitget theft (24 Sep 2026)

On 24 Sep 2026 attackers drained Bitget hot wallets, including XRP. This is the replay of the stolen XRP's first wallet, from `tests/fixtures/bitget_2026-09-24.jsonl`, a recorded copy of its 16 public transactions (links to xrpscan trimmed here):

```
[19:01:32] FRESH           2,248,871.54 XRP  rGDreBvnHrX1get7na3J4oowN19ny4GzFn -> rwNhefsz1UQEusxhCvHip3RANinWi4CTck  DT:0  (receiver did not exist before this payment)
[19:02:00] DUST      0.000010 XRP  rGBpbVC11etyeGpJCAPrfS1of7SrEM2Q2c -> rwNhefsz1UQEusxhCvHip3RANinWi4CTck
    closest counterparty rGDreB…y4GzFn matches only 1 after 'r', 0 at end (below the 3+3 poisoning threshold)
[19:16:20] IN             91,420,942.76 XRP  rwTTsHVUDF8Ub2nzV2oAeWxfJzUvobXLEf -> rwNhef…i4CTck  DT:0  (more funds into a tracked wallet)
[21:19:21] IN              9,306,865.80 XRP  rwTTsHVUDF8Ub2nzV2oAeWxfJzUvobXLEf -> rwNhef…i4CTck  DT:0  (more funds into a tracked wallet)
[21:42:02] HOP            20,000,000.00 XRP  rwNhef…i4CTck -> rDRV9nLg8xbLsafKZnhNgWuE1TiSLE95hs  (new wallet, hop 2)
[21:42:30] DUST      0.000010 XRP  rDQSFBVK7Nrh2tTCmPPRjpjxdTZ2afhvFz -> rwNhefsz1UQEusxhCvHip3RANinWi4CTck
    closest counterparty rDRV9n…LE95hs matches only 1 after 'r', 0 at end (below the 3+3 poisoning threshold)
[22:03:41] HOP            20,000,000.00 XRP  rwNhef…i4CTck -> r3UGfDM4ZyFSCzKH7TQEjgago9QoUJagtJ  (new wallet, hop 2)
[22:04:42] HOP            20,000,000.00 XRP  rwNhef…i4CTck -> rH7oMFKBgdK99TPQctFVzddD7srRzyCqZn  (new wallet, hop 2)
    !! LAYERING: rwNhef…i4CTck split into 3 brand-new wallets within an hour (trail from rGDreB…y4GzFn)
[22:06:01] HOP            20,000,000.00 XRP  rwNhef…i4CTck -> rwSjBrtxBC75TqZ5YvJ1TGfaRpQvVNsAKw  (new wallet, hop 2)
[23:43:41] HOP            22,976,677.00 XRP  rwNhef…i4CTck -> r6NcwN3dR5ciyBv9XsLyMNc9Kg2FBCs7Y  (new wallet, hop 2)
...
Replay done: 16 ledgers, 16 transactions.
```

Two wallets that xrpscan labels as Bitget sent about 102.98 million XRP to a newly created address, which split it into five new wallets in about two hours. Every move was followed within seconds by dust from another address (8 dust payments in all). Those dust senders only share the first character after the `r` with the wallet they follow, which happens by chance all the time, so the tracker reports them as `DUST` and shows the closest match, but does not call them poisoning. Run with `--poison-start 1 --poison-end 0` to see the old, looser behaviour. All transactions are public and can be checked on [xrpscan](https://xrpscan.com/account/rwNhefsz1UQEusxhCvHip3RANinWi4CTck).

## How it works

- **New accounts:** an XRPL account only exists once it is funded. The script reads each transaction's metadata for a newly created `AccountRoot` to know when a payment brought a wallet into existence.
- **Amounts:** it uses `delivered_amount`, what actually arrived, not the requested `Amount`, which protects against partial-payment tricks.
- **Address poisoning:** for 10 minutes after a whale payment, both wallets are watched for dust. Each dust sender is compared to the wallet's real counterparties by counting matching characters at the start (after the `r`) and at the end of the address. Poisoners generate addresses that copy both ends, because those are the parts people check. It is flagged only when both ends match enough: 3 and 3 by default (`--poison-start`, `--poison-end`), and called strong when both ends match 5 or more. A random address matches 3 and 3 by chance only about once in tens of billions.
- **Time:** every window (dust, trail, layering) is measured in ledger time, which is what lets a replay behave like the live run.

## Limits

- Live mode only sees activity while it is running; use replay for anything earlier. Replay downloads every ledger in the range, so keep ranges to hours, not months.
- Trails are followed for 6 hours after a wallet is first flagged. Launderers who wait longer slip out: in the Bitget case the split wallets started moving funds the next day, after their trails had ended.
- A new wallet is not proof of wrongdoing; normal users withdraw to new wallets too. The signal is the combination: new wallet, fast split, round amounts.
- Funds moved below the thresholds, through the DEX, or bridged to other chains are not followed.
- Only native XRP payments are tracked, not issued tokens.

## Tests

```
python -m unittest discover -s tests -v
```

No network or extra packages needed. The tests cover the poisoning check, the ledger-time windows, both XRPL API response shapes, the time-to-ledger search, the command line, and the Bitget replay.

## About

Built by James Mason with AI assistance, as a learning project in on-chain monitoring and investigation. Feedback is welcome.

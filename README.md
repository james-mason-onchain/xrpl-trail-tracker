# XRPL Trail Tracker

A live monitor for the XRP Ledger that follows large payments into brand-new wallets, tracks where the money goes next, and flags common laundering and scam patterns as they happen.

Built as part of my training in blockchain investigations and AML. Tested by replaying the September 2026 Bitget hack.

## What it flags

| Alert | Meaning |
| --- | --- |
| `WHALE` | An XRP payment at or above your threshold (default 1,000,000 XRP) |
| `FRESH` | A large payment that **creates** a new account, a common pattern in exchange hacks |
| `IN` | More funds arriving into a wallet already being tracked |
| `HOP` | Funds leaving a tracked wallet. New receivers are tracked automatically, up to `--depth` hops |
| `LAYERING` | One tracked wallet splitting into 3+ brand-new wallets within an hour |
| `CASH-OUT?` | A tracked wallet paying with a destination tag, which usually means an exchange deposit |
| `DUST` | Tiny payments landing on whale wallets, with the real address they imitate (address poisoning) |
| `WATCHED` | Any activity on addresses you choose to watch |

Every tracked step is saved to `flows.csv`, ready for building flow maps or case reports.

## Run it

```
pip install -r requirements.txt
python xrpl_whale_watch.py
python xrpl_whale_watch.py --min 5000000 --depth 4
python xrpl_whale_watch.py --watch rADDRESS1 rADDRESS2
```

Stop with Ctrl+C. It connects to a public XRPL node (`wss://xrplcluster.com`) and reconnects automatically if the connection drops.

## Example: replaying the Bitget hack (24 Sep 2026)

```
[19:01:32] FRESH        2,248,871.54 XRP  rGDreBvn...4GzFn -> rwNhefsz...i4CTck  DT:0  (receiver did not exist before this payment)
[19:16:20] IN          91,420,942.76 XRP  rwTTsHVU...XLEf -> rwNhef…i4CTck  DT:0  (more funds into a tracked wallet)
[21:42:02] HOP         20,000,000.00 XRP  rwNhef…i4CTck -> rDRV9nLg...LE95hs  (new wallet, hop 2)
[21:42:30] DUST     0.000010 XRP  rDQSFBVK...afhvFz -> rwNhefsz...i4CTck
    POSSIBLE POISONING (weak): looks like rDRV9nLg...LE95hs (matches 1 after 'r', 0 at end)
[22:03:41] HOP         20,000,000.00 XRP  rwNhef…i4CTck -> r3UGfDM4...UJagtJ  (new wallet, hop 2)
[22:04:42] HOP         20,000,000.00 XRP  rwNhef…i4CTck -> rH7oMFKB...yCqZn  (new wallet, hop 2)
    !! LAYERING: rwNhef…i4CTck split into 3 brand-new wallets within an hour
```

Two Bitget wallets sent about 102.98 million XRP to a newly created address, which split it into five new wallets within about two hours. Address-poisoning bots sent dust from lookalike addresses within seconds of each move. All transactions are public and can be checked on [xrpscan](https://xrpscan.com/account/rwNhefsz1UQEusxhCvHip3RANinWi4CTck).

## How it works

- **New accounts:** an XRPL account only exists once it is funded. The script reads each transaction's metadata for a newly created `AccountRoot` to know when a payment brought a wallet into existence.
- **Amounts:** it uses `delivered_amount`, what actually arrived, not the requested `Amount`, which protects against partial-payment tricks.
- **Address poisoning:** for 10 minutes after a whale payment, both wallets are watched for dust. Each dust sender is compared to the wallet's real counterparties by matching characters at the start and end of the address.

## Limits

- It only sees activity while it is running. Use an explorer or the XRPL API for history before that.
- A new wallet is not proof of wrongdoing; normal users withdraw to new wallets too. The signal is the combination: new wallet, fast split, round amounts.
- Funds moved below the thresholds, through the DEX, or bridged to other chains are not followed.
- Only native XRP payments are tracked, not issued tokens.

## About

Built by James Mason with AI assistance, as a learning project in on-chain monitoring and investigation. Feedback is welcome.

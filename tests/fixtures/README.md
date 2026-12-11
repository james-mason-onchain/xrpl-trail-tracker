# Test fixtures

`bitget_2026-09-24.jsonl` holds 16 ledgers, one per line, in the same shape the replay mode fetches (`ledger` with `expand`, API v1). Together they are every transaction of the first wallet that received XRP stolen from Bitget on 24 Sep 2026 (`rwNhefsz1UQEusxhCvHip3RANinWi4CTck`), from its creation to its fifth split.

They were rebuilt from public explorer records, not downloaded whole: each ledger only contains that one transaction, and only the fields the tracker reads are kept. The hashes are real, so any line can be checked on xrpscan. Two ledger indexes are confirmed (107209789 and 107212299); the rest are left as `null`.

# eBay RAM watcher

Checks eBay UK for newly listed RAM that matches my criteria, and sends a phone alert through [ntfy](https://ntfy.sh).
Runs on GitHub Actions every 5 minutes, so my PC doesn't need to be on.

- `watcher.py`: searches the eBay Browse API, applies the criteria and sends alerts. Standard library only.
- `.github/workflows/watch.yml`: the schedule and steps GitHub runs.

## Criteria

Must have:

- 64GB total, DDR4
- Fits a B550M motherboard: desktop DIMM (288-pin), unbuffered. Laptop SO-DIMMs, server RDIMM/LRDIMM (registered), DDR3 and DDR5 are rejected, including when only the part number gives them away (Samsung M393/M471, SK Hynix HMA..GR/GS, Crucial CT..G4S, Corsair CMSX, Kingston KSM, ...)
- Under £300 including postage
- Not faulty / for parts, not a PC or laptop bundle

Nice to have:

- Under £250
- 2 x 32GB sticks (4 x 16GB is still alerted, with a note: some B550M boards only have 2 RAM slots)
- Faster than 3000MHz

Listings that pass on the title are then looked up once more, so the seller's item specifics (form factor, stick count, speed) can fill gaps or reject them. The title wins where both say something.

## Alerts

- ⭐ priority 5: all three nice-to-haves, and confirmed desktop RAM
- 👍 priority 4: two of the three
- Other matches: priority 2 (quiet)
- Auctions are included and judged on the current bid plus postage. A matching auction gets a second ⏰ alert (priority 4 or more) when it has 3 hours left, if the bid is still under £300
- Daily "RAM watcher running" heartbeat at priority 1, from 08:00 UK time
- Alerts are sent day and night. To hold them overnight, set `QUIET_HOURS` (UK hours, e.g. `0-8`) in the workflow's `env:`.

## Setup

1. Create a GitHub repository and push this folder to it.
2. In the repository's Settings > Secrets and variables > Actions, add `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET` and `NTFY_TOPIC`. The same values as the laptop watcher work, or use a different ntfy topic to keep RAM alerts separate.
3. On the Actions tab, run "RAM watcher" with mode `test` to check alerts reach your phone.

eBay allows 5,000 Browse API calls a day per key. This watcher uses about 1,750 (3 searches x 2 checks x 288 runs, plus a lookup per new match). The laptop watcher uses about 1,730, so both fit on one key.

## Run locally

```bash
DRY_RUN=1 SHOW_ALL=1 EBAY_CLIENT_ID=... EBAY_CLIENT_SECRET=... python watcher.py
```

Check the rules against saved search results without calling eBay:

```bash
python watcher.py classify results.json
```

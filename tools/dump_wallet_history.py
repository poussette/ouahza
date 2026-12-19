#!/usr/bin/env python3
"""Dump the COMPLETE MultiversX history of one or more wallets into addr_<wallet>.json.

    python3 tools/dump_wallet_history.py erd1... [erd1... ...] [--out DIR] [--api URL]
                                         [--no-transactions] [--delay 0.3]

For each wallet it writes <out>/addr_<erd1...>.json with:
  account       /accounts/<w>                       (balance, nonce, ...; code removed)
  tokens        /accounts/<w>/tokens                (current ESDT balances)
  transfers     /accounts/<w>/transfers             ALL fields, status any, oldest -> newest
  transactions  /accounts/<w>/transactions          ALL fields (function, status, action...)
  meta          counts, first/last timestamp, API checks, tool version, time of dump

History is read by DATE WINDOWS (offset pagination is unreliable on large wallets): a window
is accepted only when the API returns fewer than a full page, otherwise it is halved.
HTTP 429 / 5xx / timeouts: waits (5 s doubling to 60 s) and retries. Ctrl+C or a crash keeps
what was read (<file>.partial) and the next run resumes. Standard library only.
Only public data is requested: no API key, nothing is sent except the wallet address.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = 1
PAGE = 100
ADDR_RE = re.compile(r"^erd1[a-z0-9]{58}$")


class Api:
    def __init__(self, base: str, delay: float, log=sys.stderr):
        self.base, self.delay, self.log = base.rstrip("/"), delay, log
        self.calls = 0

    def get(self, path: str, params: dict | None = None):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        wait, failures = 5.0, 0
        while True:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "ouahza-history-dump/1", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=45) as r:
                    body = r.read()
                self.calls += 1
                time.sleep(self.delay)
                return json.loads(body)
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504):
                    raise
                err = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                err = f"{type(exc).__name__}"
            failures += 1
            if failures > 10:
                raise RuntimeError(f"giving up after {failures} failures on {path} ({err})")
            print(f"\n  API busy ({err}), waiting {int(wait)} s...", file=self.log)
            time.sleep(wait)
            wait = min(60.0, wait * 2)


def ts_of(item) -> int | None:
    t = item.get("timestamp") if isinstance(item, dict) else None
    return t if isinstance(t, int) and not isinstance(t, bool) else None


def uid(item: dict) -> str:
    return f"{item.get('txHash')}|{item.get('type', '')}|{item.get('sender', '')}|{item.get('receiver', '')}|{json.dumps(item.get('action', ''), sort_keys=True)[:200]}|{item.get('value', '')}|{item.get('nonce', '')}"


def read_all(api: Api, path: str, base_params: dict, label: str, state: dict, save, now: int) -> list[dict]:
    """All items of `path` by date windows. `state` = {'items': [...], 'cursor': ts, 'win': secs}."""
    items: list[dict] = state.setdefault("items", [])
    seen = {uid(i) for i in items}
    if not state.get("cursor"):
        first = api.get(path, {**base_params, "order": "asc", "size": 1})
        starts = [ts_of(i) for i in first if ts_of(i) is not None] if isinstance(first, list) else []
        state["cursor"] = (min(starts) - 1) if starts else now
        state["win"] = 30 * 86400
    while state["cursor"] < now:
        cur, win = state["cursor"], max(1, state["win"])
        end = min(cur + win, now)
        rows = api.get(path, {**base_params, "order": "asc", "size": PAGE, "after": cur, "before": end + 1})
        if not isinstance(rows, list):
            raise RuntimeError(f"unexpected answer from {path}")
        if len(rows) >= PAGE and end - cur > 1:
            state["win"] = max(1, (end - cur) // 2)         # too dense: smaller window
            continue
        if len(rows) >= PAGE:
            # one second holds more than a page: read it by offset (rare)
            offset = PAGE
            while True:
                more = api.get(path, {**base_params, "order": "asc", "size": PAGE, "from": offset, "after": cur, "before": end + 1})
                if not isinstance(more, list) or not more:
                    break
                rows += more
                if len(more) < PAGE:
                    break
                offset += PAGE
        for r in rows:
            if isinstance(r, dict) and uid(r) not in seen:
                seen.add(uid(r))
                items.append(r)
        state["cursor"] = end
        n = len(rows)
        state["win"] = win * 4 if n < PAGE // 4 else win * 2 if n < PAGE // 2 else win // 2 if n > PAGE * 2 // 3 else win
        state["win"] = max(1, min(state["win"], 180 * 86400))
        save()
        print(f"\r  {label}: {len(items)} items, up to {time.strftime('%Y-%m-%d', time.gmtime(end))}   ", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    items.sort(key=lambda i: (ts_of(i) or 0, str(i.get("txHash"))))
    return items


def dump_wallet(api: Api, wallet: str, outdir: str, with_tx: bool) -> str:
    final = os.path.join(outdir, f"addr_{wallet}.json")
    part = final + ".partial"
    state = {"transfers": {}, "transactions": {}}
    if os.path.exists(part):
        try:
            with open(part, encoding="utf-8") as f:
                state = json.load(f)
            print(f"  resuming from {part}", file=sys.stderr)
        except (OSError, ValueError):
            pass

    def save():
        tmp = part + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, part)

    now = int(time.time()) - 5
    acct = api.get(f"/accounts/{wallet}", {"fields": "address,balance,nonce,shard,username,txCount,scrCount,transfersLast24h,assets,timestamp"})
    tokens, page = [], 0
    while True:
        batch = api.get(f"/accounts/{wallet}/tokens", {"size": 100, "from": page * 100})
        if not isinstance(batch, list) or not batch:
            break
        tokens += batch
        if len(batch) < 100:
            break
        page += 1
    t_count = api.get(f"/accounts/{wallet}/transfers/count", {})
    x_count = api.get(f"/accounts/{wallet}/transactions/count", {}) if with_tx else None

    transfers = read_all(api, f"/accounts/{wallet}/transfers", {}, "transfers", state["transfers"], save, now)
    transactions = []
    if with_tx:
        transactions = read_all(api, f"/accounts/{wallet}/transactions", {}, "transactions", state["transactions"], save, now)

    meta = {
        "tool": "dump_wallet_history", "version": VERSION, "wallet": wallet, "api": api.base,
        "dumped_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "transfers": len(transfers), "transfers_count_api": t_count,
        "transactions": len(transactions), "transactions_count_api": x_count,
        "first_transfer": ts_of(transfers[0]) if transfers else None,
        "last_transfer": ts_of(transfers[-1]) if transfers else None,
        "api_calls": api.calls,
        "complete": (not isinstance(t_count, int)) or len(transfers) >= t_count,
    }
    with open(final + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "account": acct, "tokens": tokens, "transfers": transfers, "transactions": transactions}, f)
    os.replace(final + ".tmp", final)
    if os.path.exists(part):
        os.remove(part)
    print(f"  -> {final}: {len(transfers)} transfers (API says {t_count}), {len(transactions)} transactions", file=sys.stderr)
    if not meta["complete"]:
        print(f"  WARNING: {len(transfers)} < {t_count}: some transfers are missing, run again", file=sys.stderr)
    return final


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wallets", nargs="+", help="erd1... addresses")
    ap.add_argument("--out", default=".", help="output directory (default: current)")
    ap.add_argument("--api", default="https://api.multiversx.com")
    ap.add_argument("--no-transactions", action="store_true", help="transfers only (faster)")
    ap.add_argument("--delay", type=float, default=0.3, help="pause between calls, seconds")
    a = ap.parse_args(argv)
    bad = [w for w in a.wallets if not ADDR_RE.match(w)]
    if bad:
        print("not a MultiversX wallet address:", *bad, file=sys.stderr)
        return 2
    os.makedirs(a.out, exist_ok=True)
    api = Api(a.api, a.delay)
    rc = 0
    for i, w in enumerate(dict.fromkeys(a.wallets), 1):
        print(f"[{i}/{len(a.wallets)}] {w}", file=sys.stderr)
        try:
            dump_wallet(api, w, a.out, not a.no_transactions)
        except KeyboardInterrupt:
            print("\ninterrupted: progress kept, run the same command again to resume", file=sys.stderr)
            return 130
        except Exception as exc:  # noqa: BLE001
            print(f"\n  failed: {exc} (progress kept, run again to resume)", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())

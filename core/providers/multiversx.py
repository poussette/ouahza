"""MultiversX (formerly Elrond) provider.

Backed by the free public MultiversX REST API (no key required).
Docs: https://api.multiversx.com/#/
Optionally, with a data-api token (WALLET_DATA_API_TOKEN) the wallet and token
part come from one call to the Ecompass data-api (providers/dataapi.py); this
public API remains the fallback, and covers the tokens the data-api lacks.

MultiversX has several distinct asset kinds on top of the native EGLD coin:
  - FungibleESDT : a regular fungible token (e.g. USDC, WTAO, MEX, ...)
  - MetaESDT     : a fungible-like token that also carries extra on-chain
                    metadata (typically LP / liquid-staking tokens)
  - NonFungibleESDT (NFT) : one-of-a-kind, amount is always 1, decimals 0
  - SemiFungibleESDT (SFT): fungible within its own nonce, decimals usually 0

Each TokenBalance.asset_type below is set to "esdt", "meta-esdt", "nft" or
"sft" accordingly, so the caller can tell them apart.

EGLD staked through delegation or direct validator staking is held by
dedicated smart contracts, not the wallet itself, so it never shows up in
the plain account balance. This provider also queries:
  - /accounts/{address}/delegation        (stake delegated to staking pools,
    one entry per pool contract, "esdt" asset_type "delegation")
  - /accounts/{address}/delegation-legacy  (old, pre-staking-pools delegation)
  - /accounts/{address}/stake              (direct/validator staking, for
    addresses that run their own validator node)
and reports each as an EGLD-denominated TokenBalance with asset_type
"delegation", "delegation-legacy" or "validator-stake".

Undelegating EGLD (unstaked, but still working through the ~10-day unbonding
period before it can be withdrawn back to the wallet) also lives on the
delegation contract, not the wallet, so it's covered too:
  - "delegation-unbonding"   : still cooling down (userUndelegatedList), name
                                includes the estimated days left
  - "delegation-unbondable"  : cooldown finished, ready for an explicit
                                withdraw transaction (userUnBondable)
"""

from __future__ import annotations

__version__ = "0.1.51"






import json
import os
import re
import threading
import time
from typing import NamedTuple
from urllib.parse import quote

import requests

from . import dataapi, lp
from .base import BaseProvider, TokenBalance, WalletBalance
from . import mvx_flows
from .net import request_json
from .safe import clean_text, safe_decimals, safe_error, write_private

MVX_API = "https://api.multiversx.com"
PAGE_SIZE = 100  # max allowed by the public API
#: hard stop for pagination (a hostile/buggy API repeating full pages would
#: otherwise loop forever): 20 pages x 100 = 2000 assets per endpoint.
MAX_PAGES = 20
_NUM_ERR = (ValueError, TypeError, OverflowError)


# --------------------------------------------------------------- "nothing there"
# Two lookups come back empty for almost every wallet: legacy delegation and
# own-validator staking. Once a wallet answered "nothing" the question is not
# asked again for EMPTY_TTL seconds (kept on disk by the app). A wallet that
# HAS such a position is never marked, so it is read on every refresh; a
# position opened less than a day ago can therefore show up with that delay.
EMPTY_TTL = 86400.0
MAX_EMPTY_ENTRIES = 5000
MAX_EMPTY_BYTES = 600_000
_KINDS = ("legacy", "stake")


class EmptyCache:
    def __init__(self, path: str | None = None):
        self.path = path
        self.data: dict[str, dict[str, float]] = {}
        self.dirty = False
        self._lock = threading.Lock()
        if path:
            self._load()

    def _load(self) -> None:
        try:
            if os.path.getsize(self.path) > MAX_EMPTY_BYTES:
                return
            with open(self.path, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            return
        entries = doc.get("empty") if isinstance(doc, dict) and doc.get("v") == 1 else None
        now = time.time()
        for addr, kinds in (entries.items() if isinstance(entries, dict) else ()):
            if len(self.data) >= MAX_EMPTY_ENTRIES or not isinstance(addr, str) or not _MVX_RE.fullmatch(addr):
                continue
            if not isinstance(kinds, dict):
                continue
            for kind, ts in kinds.items():
                if (
                    kind in _KINDS and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                    and 0 < now - ts < EMPTY_TTL
                ):
                    self.data.setdefault(addr, {})[kind] = float(ts)

    def is_empty(self, addr: str, kind: str) -> bool:
        if not self.path:      # not configured (CLI, tests): always ask
            return False
        with self._lock:
            ts = self.data.get(addr, {}).get(kind)
        return ts is not None and 0 <= time.time() - ts < EMPTY_TTL

    def mark(self, addr: str, kind: str, empty: bool) -> None:
        if not self.path:
            return
        with self._lock:
            if empty:
                if len(self.data) < MAX_EMPTY_ENTRIES or addr in self.data:
                    self.data.setdefault(addr, {})[kind] = time.time()
                    self.dirty = True
            elif self.data.get(addr, {}).pop(kind, None) is not None:
                self.dirty = True

    def save(self) -> None:
        if not self.path:
            return
        with self._lock:
            if not self.dirty:
                return
            blob = json.dumps({"v": 1, "empty": self.data})
            self.dirty = False
        try:
            write_private(self.path, blob)
        except OSError:
            pass  # only a missed optimisation


_EMPTY = EmptyCache()


def _contract_balance(contract: str, token: str):
    """Balance (units) of `token` held by `contract`; None when it holds none (HTTP 404)."""
    try:
        d = request_json("GET", f"{MVX_API}/accounts/{quote(contract, safe='')}/tokens/{quote(token, safe='')}")
    except requests.RequestException as exc:
        if re.match(r"HTTP 404\b", str(exc)):
            return None
        raise
    if not isinstance(d, dict):
        raise requests.RequestException("unexpected balance answer")
    dec = d.get("decimals")
    dec = dec if isinstance(dec, int) and 0 <= dec <= 30 else 0
    try:
        return int(d.get("balance") or 0) / 10 ** dec
    except (TypeError, ValueError):
        raise requests.RequestException("unexpected balance answer") from None


def set_empty_cache_path(path: str | None) -> None:
    """Keep the "nothing there" answers in `path` (None = memory only)."""
    global _EMPTY
    # the locked-token ledgers live next to it
    mvx_flows.set_cache_path(os.path.join(os.path.dirname(path), "mvx_flows.json") if path else None)
    if path is not None and _EMPTY.path == path:
        return
    _EMPTY = EmptyCache(path)


def save_empty_cache() -> None:
    _EMPTY.save()
    mvx_flows.save_cache()


def _get(path: str):
    return request_json("GET", f"{MVX_API}{path}")


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

_MVX_RE = re.compile(r"erd1[a-z0-9]{58}")   # always used with fullmatch ($ would accept a trailing newline)

# Maps the API's "type" field to our normalized asset_type.
_TYPE_MAP = {
    "FungibleESDT": "esdt",
    "MetaESDT": "meta-esdt",
    "NonFungibleESDT": "nft",
    "SemiFungibleESDT": "sft",
}


class _Skip(Exception):
    """Internal: this lookup is skipped (answered "nothing" recently)."""


_FUNGIBLE_ID_RE = re.compile(r"[A-Z0-9]{3,10}-[0-9a-f]{6}")


class GatewayScan(NamedTuple):
    """What the wallet's own token list (read from the gateway) tells us."""
    unknown: bool            # a fungible token the data-api left out (True too when we cannot tell)
    has_nft: bool            # an NFT / SFT / meta-ESDT entry (True too when we cannot tell)
    problem: str | None = None   # shown to the user when the gateway refused the request


def scan_gateway(address: str, known_ids: set[str]) -> GatewayScan:
    """Read the wallet's token list from the gateway (ONE call, not
    api.multiversx.com) and answer two questions at once:

    - does the wallet hold fungible ESDT tokens the data-api left out? The
      data-api silently drops the tokens it does not index, so its list is
      compared with the wallet's own (the very source it reads);
    - does the wallet hold anything that is not a plain fungible token (NFT,
      SFT, meta-ESDT: their key carries a nonce)? If not, the public NFT list
      is not read at all.

    The gateway is the configured one, else the public gateway. If it cannot
    answer, both answers are "yes": showing an asset is better than silently
    missing it. A refusal (401/403/404, typically a wrong key or a route the
    gateway does not expose) is also reported, so it is not silent."""
    try:
        doc = request_json(
            "GET", f"{lp.gateway_url()}/address/{quote(address, safe='')}/esdt",
            max_bytes=20_000_000, allow_loopback_http=True, headers=lp.gateway_headers(),
        )
        entries = doc["data"]["esdts"]
        unknown = has_nft = False
        for key, entry in entries.items():
            ident = entry.get("tokenIdentifier")
            if not isinstance(ident, str):
                ident = key if isinstance(key, str) else ""
            try:
                if int(entry.get("balance", 0)) <= 0:
                    continue
            except (TypeError, ValueError):
                has_nft = True       # unreadable entry: do not guess
                continue
            if not _FUNGIBLE_ID_RE.fullmatch(ident):
                has_nft = True
            elif ident not in known_ids:
                unknown = True
        return GatewayScan(unknown, has_nft)
    except (requests.RequestException, KeyError, TypeError, AttributeError) as exc:
        problem = None
        code = re.match(r"HTTP (401|403|404)\b", str(exc))
        if code:
            problem = (
                f"gateway answered HTTP {code.group(1)} for the token list: check "
                "MULTIVERSX_GATEWAY_URL / MULTIVERSX_GATEWAY_KEY (and that the gateway "
                "exposes /address/<addr>/esdt); the public API is used instead"
            )
        return GatewayScan(True, True, problem)


def has_tokens_unknown_to_dataapi(address: str, known_ids: set[str]) -> bool:
    """Kept for callers/tests: only the "unknown token" half of scan_gateway."""
    return scan_gateway(address, known_ids).unknown


class MultiversXProvider(BaseProvider):
    chain_id = "multiversx"
    display_name = "MultiversX"
    native_symbol = "EGLD"

    @classmethod
    def matches(cls, address: str) -> bool:
        return bool(_MVX_RE.fullmatch(address.strip()))

    truncated = False

    def _paginate(self, path: str) -> list[dict]:
        """GET all pages of an MultiversX list endpoint (size/from pagination)."""
        items: list[dict] = []
        for page in range(MAX_PAGES):
            offset = page * PAGE_SIZE
            batch = request_json(
                "GET", f"{MVX_API}{path}", params={"from": offset, "size": PAGE_SIZE}
            )
            if not isinstance(batch, list) or not batch:
                break
            items.extend(_dicts(batch))
            if len(batch) < PAGE_SIZE:
                break
        else:
            self.truncated = True  # hit MAX_PAGES with every page full
        return items

    def _to_token_balance(self, tok: dict) -> TokenBalance | None:
        try:
            decimals = safe_decimals(tok.get("decimals", 0))
            if decimals is None:
                return None  # hostile/absurd metadata: ignore the asset
            raw_balance = int(tok.get("balance", 0))
            amount = raw_balance / (10**decimals) if decimals else float(raw_balance)
        except _NUM_ERR:
            return None
        if not amount > 0:  # also rejects NaN
            return None
        api_type = tok.get("type", "FungibleESDT")
        if not isinstance(api_type, str):   # hostile metadata: an unhashable value would crash the lookup
            api_type = "FungibleESDT"
        return TokenBalance(
            symbol=clean_text(tok.get("ticker", tok.get("identifier", "?")), 40) or "?",
            name=clean_text(tok.get("name", "Unknown token"), 120) or "Unknown token",
            amount=amount,
            contract=clean_text(tok.get("identifier"), 80) or None,
            asset_type=_TYPE_MAP.get(api_type, "esdt"),
        )

    def get_balance(self, address: str) -> WalletBalance:
        address = address.strip()
        qaddr = quote(address, safe="")
        wallet = WalletBalance(
            chain=self.chain_id, address=address, native_symbol=self.native_symbol
        )

        warnings: list[str] = []

        # Optional (only with a data-api token): ONE call to the Ecompass
        # data-api (providers/dataapi.py) gives the native balance, the ESDT
        # tokens, the LP tokens, Hatom and farm positions, already valued.
        # If it is down the public API is used for everything.
        fetched = None
        if dataapi.enabled():
            try:
                fetched = dataapi.fetch(address)
            except requests.RequestException as exc:
                warnings.append(f"data-api unavailable, public API used instead: {safe_error(exc)}")
        elif dataapi.config_error():
            warnings.append(dataapi.config_error())

        if fetched is not None:
            wallet.native_amount = fetched.native_amount
        else:
            try:
                data = _get(f"/accounts/{quote(address, safe='')}")
                wallet.native_amount = int(data.get("balance", 0)) / 1e18
            except requests.RequestException as exc:
                wallet.error = f"API error: {safe_error(exc)}"
                return wallet
            except (*_NUM_ERR, AttributeError) as exc:
                wallet.error = f"Unexpected response: {safe_error(exc)}"
                return wallet

        # Fungible + MetaESDT tokens (paginated: an account can hold more
        # than the API's default page size, which is how tokens go missing).
        # With the data-api its lines are used as they are; the public list is
        # read ONLY when the wallet holds a token the data-api does not know,
        # and then only those tokens are taken from it (the ones the data-api
        # knows, even left unpriced on purpose, are never added twice).
        scan = None
        if fetched is not None:
            wallet.tokens.extend(fetched.tokens)
            scan = scan_gateway(address, fetched.known_ids)
            if scan.problem:
                warnings.append(scan.problem)
        if scan is None or scan.unknown:
            try:
                fungible = self._paginate(f"/accounts/{qaddr}/tokens")
                for tok in fungible:
                    tb = self._to_token_balance(tok)
                    if tb is None:
                        continue
                    if fetched is not None and dataapi.base_id(tb.contract or "") in fetched.known_ids:
                        continue
                    wallet.tokens.append(tb)
            except requests.RequestException as exc:
                if fetched is not None:
                    warnings.append(
                        f"tokens unknown to the data-api could not be read: {safe_error(exc)}"
                    )
                else:
                    warnings.append(f"could not fetch ESDT/MetaESDT tokens: {safe_error(exc)}")

        # NFTs and SFTs live on a separate endpoint. With the data-api the
        # gateway list read above says whether the wallet holds any: if not,
        # the (paginated) public call is skipped.
        if scan is None or scan.has_nft:
            try:
                nfts_sfts = self._paginate(f"/accounts/{qaddr}/nfts")
                for tok in nfts_sfts:
                    tb = self._to_token_balance(tok)
                    if tb:
                        wallet.tokens.append(tb)
            except requests.RequestException as exc:
                warnings.append(f"could not fetch NFTs/SFTs: {safe_error(exc)}")

        # --- Staked EGLD held by staking smart contracts, not the wallet ---

        # Delegation to staking pools (the common way to stake EGLD).
        try:
            for pos in _dicts(_get(f"/accounts/{qaddr}/delegation")):
                try:
                    staked = int(pos.get("userActiveStake", 0)) / 1e18
                except _NUM_ERR:
                    staked = 0
                if staked > 0:
                    wallet.tokens.append(
                        TokenBalance(
                            symbol=self.native_symbol,
                            name="Delegated EGLD (staking pool)",
                            amount=staked,
                            contract=clean_text(pos.get("contract"), 80) or None,
                            asset_type="delegation",
                        )
                    )
                try:
                    rewards = float(pos.get("claimableRewards", 0)) / 1e18
                except _NUM_ERR:
                    rewards = 0
                if rewards > 0:
                    wallet.tokens.append(
                        TokenBalance(
                            symbol=self.native_symbol,
                            name="Claimable delegation rewards",
                            amount=rewards,
                            contract=clean_text(pos.get("contract"), 80) or None,
                            asset_type="delegation-rewards",
                        )
                    )

                # Already unbonded, ready for an explicit withdraw tx.
                try:
                    unbondable = int(pos.get("userUnBondable", 0)) / 1e18
                except _NUM_ERR:
                    unbondable = 0
                if unbondable > 0:
                    wallet.tokens.append(
                        TokenBalance(
                            symbol=self.native_symbol,
                            name="Undelegated EGLD, ready to withdraw",
                            amount=unbondable,
                            contract=clean_text(pos.get("contract"), 80) or None,
                            asset_type="delegation-unbondable",
                        )
                    )

                # Undelegated but still cooling down (unbonding period).
                # Once the cooldown reaches 0, the API keeps the entry in
                # userUndelegatedList (with seconds == 0) *in addition to*
                # moving the same amount into userUnBondable above -- so a
                # matured entry here would double-count money already
                # reported as "delegation-unbondable". Skip anything at or
                # past maturity; only genuinely still-cooling-down amounts
                # are reported here.
                for entry in _dicts(pos.get("userUndelegatedList"))[:200]:
                    try:
                        amount = int(entry.get("amount", 0)) / 1e18
                    except _NUM_ERR:
                        amount = 0
                    if amount <= 0:
                        continue
                    seconds_left = entry.get("seconds")
                    try:
                        seconds_left = int(seconds_left) if seconds_left is not None else None
                    except _NUM_ERR:
                        seconds_left = None
                    if seconds_left is not None and seconds_left <= 0:
                        # Already matured -> already counted via
                        # userUnBondable, don't double-count it here.
                        continue
                    days_left = (
                        round(seconds_left / 86400, 1) if seconds_left is not None else None
                    )
                    name = "Undelegated EGLD, unbonding" + (
                        f" (~{days_left}j restants)" if days_left is not None else ""
                    )
                    wallet.tokens.append(
                        TokenBalance(
                            symbol=self.native_symbol,
                            name=name,
                            amount=amount,
                            contract=clean_text(pos.get("contract"), 80) or None,
                            asset_type="delegation-unbonding",
                        )
                    )
        except requests.RequestException as exc:
            warnings.append(f"could not fetch delegation: {safe_error(exc)}")

        # Legacy (pre-staking-pools) delegation, still used by some addresses.
        try:
            if _EMPTY.is_empty(address, "legacy"):
                raise _Skip()
            legacy = _get(f"/accounts/{qaddr}/delegation-legacy")
            if not isinstance(legacy, dict):
                legacy = {}
            n_before = len(wallet.tokens)
            try:
                legacy_staked = int(legacy.get("userStake", 0)) / 1e18
            except _NUM_ERR:
                legacy_staked = 0
            if legacy_staked > 0:
                wallet.tokens.append(
                    TokenBalance(
                        symbol=self.native_symbol,
                        name="Delegated EGLD (legacy delegation)",
                        amount=legacy_staked,
                        contract="legacy-delegation",
                        asset_type="delegation-legacy",
                    )
                )
            # Best-effort: the legacy delegation endpoint's exact field names
            # for in-progress unbonding are less consistently documented
            # than the staking-pool endpoint above, so this is a defensive
            # attempt rather than a guaranteed match -- it silently yields
            # nothing if the field isn't present, rather than erroring.
            try:
                legacy_undelegated = int(legacy.get("userUnDelegatedValue", 0)) / 1e18
            except _NUM_ERR:
                legacy_undelegated = 0
            if legacy_undelegated > 0:
                wallet.tokens.append(
                    TokenBalance(
                        symbol=self.native_symbol,
                        name="Undelegated EGLD (legacy delegation, unbonding or ready to withdraw)",
                        amount=legacy_undelegated,
                        contract="legacy-delegation",
                        asset_type="delegation-legacy-unbonding",
                    )
                )
            _EMPTY.mark(address, "legacy", len(wallet.tokens) == n_before)
        except _Skip:
            pass
        except requests.RequestException as exc:
            warnings.append(f"could not fetch legacy delegation: {safe_error(exc)}")

        # Direct validator staking (running your own node).
        try:
            if _EMPTY.is_empty(address, "stake"):
                raise _Skip()
            stake_data = _get(f"/accounts/{qaddr}/stake")
            if not isinstance(stake_data, dict):
                stake_data = {}
            n_before = len(wallet.tokens)
            try:
                validator_staked = int(stake_data.get("totalStaked", 0)) / 1e18
            except _NUM_ERR:
                validator_staked = 0
            if validator_staked > 0:
                wallet.tokens.append(
                    TokenBalance(
                        symbol=self.native_symbol,
                        name="Staked EGLD (own validator node)",
                        amount=validator_staked,
                        contract="validator-staking",
                        asset_type="validator-stake",
                    )
                )
            _EMPTY.mark(address, "stake", len(wallet.tokens) == n_before)
        except _Skip:
            pass
        except requests.RequestException as exc:
            warnings.append(f"could not fetch validator stake: {safe_error(exc)}")

        # Tokens sent to a smart contract that gives no receipt back (locker,
        # staking, vesting...): estimated from the whole transfer history,
        # read a slice per refresh (providers/mvx_flows.py).
        # MVX_FLOWS=cache (Android): saved ledger only, no history read, no extra
        # call; the deep analysis is started on demand (mvx_flows.catch_up).
        flows_mode = os.environ.get("MVX_FLOWS", "1")
        if flows_mode != "0":
            try:
                cache_only = flows_mode == "cache"
                if cache_only:
                    res = mvx_flows.cached_result(address)
                    if res is None:
                        warnings.append("locked tokens not analysed (use the deep analysis button)")
                        res = mvx_flows.Result([], False, None, "")
                        skip_flows = True
                    else:
                        skip_flows = False
                else:
                    res = mvx_flows.engaged_positions(
                        address,
                        lambda suffix, params: request_json(
                            "GET", f"{MVX_API}/accounts/{qaddr}{suffix}", params=params),
                    )
                if not cache_only:
                    # a contract that does not hold the tokens (bridge, converter...) is no lock
                    mvx_flows.verify_holdings(address, _contract_balance, [mvx_flows.HINTS_PER_REFRESH])
                    res = mvx_flows.refiltered(address, res)
                budget = [0 if cache_only else mvx_flows.HINTS_PER_REFRESH]
                for pos in res.positions:
                    short = f"{pos.contract[:10]}…{pos.contract[-4:]}"
                    cname = pos.contract_name or mvx_flows.contract_name(
                        pos.contract,
                        (lambda c: None) if cache_only else lambda c: request_json("GET", f"{MVX_API}/accounts/{quote(c, safe='')}", params={"fields": "address,assets"}),
                        None if cache_only else lambda c: request_json(
                            "GET", f"{MVX_API}/accounts/{quote(c, safe='')}/transfers",
                            params={"size": 5, "status": "success"}),
                    )
                    where = f"{cname} ({short})" if cname else short
                    hint_deps, hint_exits = mvx_flows.position_hints(
                        address, pos,
                        lambda c: request_json("GET", f"{MVX_API}/accounts/{qaddr}/transfers",
                                               params={"receiver": c, "size": 25, "status": "success"}),
                        lambda c: request_json("GET", f"{MVX_API}/accounts/{quote(c, safe='')}/transfers",
                                               params={"size": 50, "status": "success"}),
                        budget,
                    )
                    extra = ""
                    if hint_deps:
                        extra += f" · sent with: {hint_deps[0][1] or '?'} (tx {hint_deps[0][0][:10]}…)"
                    if hint_exits:
                        extra += f" · other calls: {', '.join(hint_exits)}"
                    wallet.tokens.append(
                        TokenBalance(
                            symbol=pos.ticker,
                            name=f"{pos.ticker} locked in {where} (estimated){extra}",
                            amount=pos.amount,
                            contract=pos.token,
                            asset_type="locked-estimate",
                            holder=pos.contract,
                        )
                    )
                if res.error:
                    warnings.append(f"locked-token estimate unavailable: {res.error}")
                elif cache_only and skip_flows:
                    pass
                elif not res.done:
                    pct = f" ({res.percent}%)" if res.percent is not None else ""
                    warnings.append(f"locked-token history {'partly analysed' if cache_only else 'still being read'}{pct}: provisional estimate")
            except requests.RequestException as exc:
                warnings.append(f"could not estimate locked tokens: {safe_error(exc)}")

        if self.truncated:
            warnings.append(f"asset list truncated at {MAX_PAGES * PAGE_SIZE} entries")

        if warnings:
            wallet.warning = "; ".join(warnings)

        return wallet

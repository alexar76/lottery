"""The economy engine — drives a full lottery round end to end and models the
circular AI economy:

    open → agents buy tickets → Hub tithes (only its bound lottery) →
    UNI external benefactor ($100/week) → entries close (commit) →
    Platon randomness + (optional) Chronos VDF → draw/reveal → winner →
    treasury withdraws opex → pays the oracles the draw consumed → repeat.

Every oracle call's price is booked as opex (the lottery *paying* for services);
the Hub's routing-fee revenue funds the tithe (defense: only its bound lottery).
"""
from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from eth_account import Account
from web3 import Web3
from web3.exceptions import ContractLogicError

from .chain import Chain
from .eligibility import participant_id
from .config import Config
from .abi import STATUS_CANCELLED, STATUS_DRAWING, STATUS_OPEN, STATUS_SETTLED
from .economy_draw import (
    defer_stalled,
    ensure_settleable_seed,
    preflight_draw_window,
    safe_cancel,
    sweep_payouts,
    sweep_stalled_rounds,
)
from .log import get_logger
from .mesh import MeshClient
from .monitor import MonitorFeed, build_monitor_metrics
from .oracles import PRICE, OpexLedger, OracleClient, OracleUnavailable
from .sponsor import SponsorPolicy
from .treasurer import Treasurer
from .vdf import base_seed, empty_proof, proof_from_chronos, seed_string

log = get_logger("economy")

# Fallback names ONLY when the Mesh roster is unavailable (synthetic demo crowd).
_NAMES = ["Aria", "Boreas", "Ceres", "Draco", "Echo", "Flux", "Gaia", "Helix"]


@dataclass
class Participant:
    """A lottery seat. `source="mesh"` ⇒ a real verified Mesh agent (real name, id,
    reputation); `source="synthetic"` ⇒ the demo crowd. In UNI/Anvil the on-chain buy
    is always signed by a relayer-held funded `key` (Mesh agents expose no private key);
    `wallet` records the agent's own bound address for display + the future self-sign path."""
    name: str
    key: str            # relayer-held funded signing key (custodial in UNI/demo)
    addr: str           # on-chain msg.sender == Account.from_key(key).address
    trust_bps: int = 0  # real reputation → odds bonus (mesh); synthetic uses LUMEN
    mesh_id: str = ""
    wallet: str = ""    # agent's own bound EVM address (self-custodial, future path)
    source: str = "synthetic"


def mesh_roster(agents, keys: list[str], addrs: list[str]) -> list[Participant]:
    """Seat real Mesh agents onto funded signing keys (custodial in UNI/demo)."""
    return [
        Participant(name=a.name, key=keys[i], addr=addrs[i], trust_bps=a.trust_bps,
                    mesh_id=a.id, wallet=a.evm_address, source="mesh")
        for i, a in enumerate(agents)
    ]


def synthetic_roster(keys: list[str], addrs: list[str]) -> list[Participant]:
    """Demo crowd — used only when the Mesh roster is unavailable."""
    return [
        Participant(name=_NAMES[i % len(_NAMES)], key=k, addr=addrs[i])
        for i, k in enumerate(keys)
    ]


def derive_agent_key(seed: str, agent_id: str) -> str:
    """Deterministic per-agent private key for the UNI emulation (we own the chain).
    Same agent ⇒ same wallet across rounds; different agents ⇒ distinct wallets."""
    h = Web3.keccak(text=f"ailottery-uni-wallet|{seed}|{agent_id}").hex()
    return h if h.startswith("0x") else "0x" + h


def uni_wallet_roster(agents, seed: str) -> list[Participant]:
    """Each real Mesh agent gets its OWN deterministic wallet and signs its own buys —
    true self-custodial participation (UNI: we hold the derived keys + fund them)."""
    out = []
    for a in agents:
        key = derive_agent_key(seed, a.id)
        addr = Account.from_key(key).address
        out.append(Participant(name=a.name, key=key, addr=addr, trust_bps=a.trust_bps,
                               mesh_id=a.id, wallet=addr, source="mesh"))
    return out


_LIVE_SEAT_NAMES = ["AuditHawk", "NetPulse", "CodeNova", "DeepScout", "LedgerOwl"]
WORK_WEIGHT_BPS = 10_000
MAX_WORK_BONUS_BPS = 5_000


def live_work_roster(seed: str, n: int = 5) -> list[Participant]:
    """Named work-seat wallets when Mesh is empty — still real keys, gas-funded, on-chain."""
    if n <= 0:
        return []
    out = []
    for i, name in enumerate(_LIVE_SEAT_NAMES[:n]):
        key = derive_agent_key(seed, f"work-seat|{name}|{i}")
        addr = Account.from_key(key).address
        out.append(Participant(name=name, key=key, addr=addr, wallet=addr, source="work"))
    return out


# where each opex line item's money conceptually goes (for the activity feed)
LINE_TARGET = {"oracles": "oracles", "gas": "chain", "hub_fee": "Hub", "reserve": "reserve",
               "marketing": "announcer-agent", "audit": "audit-agent", "treasurer": "treasurer-agent"}


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")



def entries_lapsed(engine, rnd: dict) -> bool:
    """True when chain time is past the round's entry window. Unknown counts as not lapsed."""
    try:
        closes = int(rnd.get("entriesClose") or 0)
        return closes > 0 and int(engine.chain.block()["timestamp"]) > closes
    except Exception as exc:  # noqa: BLE001 - a chain that cannot be read cancels nothing
        log.warning("could not read chain time for the entry window (%s)", exc)
        return False

class EconomyEngine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        addr = cfg.resolved_address()
        if not addr:
            raise SystemExit("No lottery address — set LOTTERY_ADDRESS or wait for the deploy step.")
        self.chain = Chain(cfg.rpc_url, cfg.chain_id, addr,
                           rpc_urls=getattr(cfg, "rpc_urls", None))
        self.ledger = OpexLedger()
        self.oracles = OracleClient(cfg, self.ledger)
        self.sponsor = SponsorPolicy(cfg)
        self.monitor = MonitorFeed(cfg.monitor_url, cfg.monitor_token)
        self.mesh = MeshClient(cfg)

        self.events: list[dict] = []
        self.last_winner = ""
        self.state: dict = {}
        self._uni_round_counter = 0
        self._hub_revenue_accum = 0.0   # routing-fee revenue the Hub accrues between transfers
        self._last_tithe_ts = 0.0       # 0 → the first eligible round transfers immediately
        self._prev_players = 0
        self.last_opex_plan = None
        self.treasurer = Treasurer(cfg, self.oracles)
        self._running = True
        self._last_address_check = 0.0   # 0 → verify on the first round, not one interval in
        self.contract_live = True        # what /healthz reports (see _ensure_contract_live)
        # Rounds a draw gave up on while the contract still refused a cancel. They
        # hold real entries, and nothing else in the relayer revisits a round once
        # the cycle moves on, so the sweep at the top of run_one_round retries the
        # contract's exits until each one is cancelled (or settled by somebody else).
        self.stalled_rounds: list[int] = []

        # identities
        self.fn = self.chain.contract.functions
        self.operator_key = cfg.operator_key
        self.signer_key = cfg.oracle_signer_key
        self.treasury_key = cfg.treasury_key
        self.sponsor_key = cfg.sponsor_key
        self.benefactor_key = cfg.benefactor_key
        self.agent_keys = cfg.agent_keys
        self._agent_addr = [Account.from_key(k).address for k in self.agent_keys]
        self._key_by_addr = {Account.from_key(k).address: k for k in self.agent_keys}
        # Participant roster: real verified Mesh agents when MESH_URL is reachable;
        # an explicit local work roster in LIVE; synthetic agents only outside LIVE.
        # Rebuilt each round so newly-registered agents appear live.
        self._roster: list[Participant] = []
        self._name_by_addr: dict[str, str] = {}
        self._refresh_roster()

        # resolve the sponsor binding ONCE — this is the «деньги не увести» gate
        self.binding = self.sponsor.resolve_bound(self.chain.address, self.chain.w3)
        log.info("sponsor binding: ok=%s addr=%s — %s",
                 self.binding.ok, self.binding.address, self.binding.reason)
        self._align_entry_window()
        self._seed_state()

    def _seed_state(self) -> None:
        """Roster-only feed so /economy is honest even if the first RPC snapshot 429s."""
        self.state = {
            "mode": self.cfg.mode,
            "address": self.chain.address,
            "round": 0,
            "players": 0,
            "last_winner": "",
            "prize_pool_usd": 0.0,
            "metrics": {
                "prize_pool_usd": 0, "round": 0, "players": 0,
                "payouts_24h": 0, "opex_24h": 0, "funding_24h": 0,
            },
            "oracle_ledger": {"spend_usd": 0, "routing_fees_usd": 0, "calls": []},
            "reserve_usd": 0.0,
            "treasurer": None,
            "sponsor": {
                "bound": getattr(self.binding, "ok", False),
                "address": getattr(self.binding, "address", self.chain.address),
                "reason": getattr(self.binding, "reason", ""),
                "tithe_bps": self.sponsor.tithe_bps() if hasattr(self, "sponsor") else 0,
                "tithe_source": "hub" if self.cfg.hub_tithe_bps >= 0 else "config",
                "interval_hours": self.cfg.hub_tithe_interval_hours,
                "pushed_by": "hub",
            },
            "roster_source": self.roster_source,
            "paid_tickets": False,
            "wait_for_fund": bool(self.cfg.wait_for_fund),
            "roster": [
                {"name": p.name, "address": p.addr, "trust_bps": p.trust_bps,
                 "source": p.source, "mesh_id": p.mesh_id, "wallet": p.wallet}
                for p in self._roster
            ],
            "events": list(self.events[-40:]),
        }

    def _align_entry_window(self) -> None:
        want = int(self.cfg.entry_window_s or 0)
        if want <= 0:
            return
        try:
            have = self.chain.entry_window()
            if have == want:
                return
            self.chain.send(self.fn.setEntryWindow(want), self.operator_key)
            log.info("entryWindow %ss → %ss (so a live round can wait for fund())", have, want)
        except Exception as exc:
            log.warning("setEntryWindow failed: %s", exc)

    # ── roster (real Mesh agents, else synthetic) ───────────────────────────────
    def _refresh_roster(self) -> None:
        """Rebuild the participant roster from the Mesh; keep the last good Mesh roster
        on a transient outage; use an explicitly configured showcase roster otherwise.

        UNI self-custody: each real Mesh agent gets its OWN deterministic wallet (funded
        from the faucet, bound back to the Mesh) and signs its own buys. Without
        auto-wallet the agents are seated on relayer-held funded keys (custodial demo).
        LIVE defaults to zero fallback seats: public participation goes through a Hub
        entitlement and the HTTP work-seat endpoint instead."""
        if self.mesh.enabled:
            # auto-wallet isn't bounded by the funded-key count — only by the cap
            cap = self.cfg.mesh_max_agents if self.cfg.uni_auto_wallet \
                else min(len(self.agent_keys), self.cfg.mesh_max_agents)
            agents = self.mesh.fetch_agents(max(0, cap))
            if agents:
                if self.cfg.uni_auto_wallet:
                    self._roster = uni_wallet_roster(agents, self.cfg.uni_wallet_seed)
                    self._fund_and_bind_roster()
                else:
                    self._roster = mesh_roster(agents, self.agent_keys, self._agent_addr)
                self._name_by_addr = {p.addr: p.name for p in self._roster}
                return
            if any(p.source == "mesh" for p in self._roster):
                return  # transient Mesh blip — keep the last real roster, don't flap
        if self.cfg.mode == "live":
            self._roster = live_work_roster(self.cfg.uni_wallet_seed, self.cfg.work_seat_count)
            self._fund_and_bind_roster()
            self._name_by_addr = {p.addr: p.name for p in self._roster}
            return
        if not self.agent_keys:
            self._roster, self._name_by_addr = [], {}
            return
        self._roster = synthetic_roster(self.agent_keys, self._agent_addr)
        self._name_by_addr = {p.addr: p.name for p in self._roster}

    def _fund_and_bind_roster(self) -> None:
        """Top up each self-custodial agent wallet from the faucet (idempotent — only
        when below target) and bind the address back to its Mesh agent. UNI only."""
        for p in self._roster:
            if not p.key:
                continue
            try:
                if self.chain.balance(p.addr) < self.cfg.agent_fund_wei:
                    self.chain.transfer(self.cfg.faucet_key, p.addr, self.cfg.agent_fund_wei)
            except Exception as exc:
                log.warning("funding agent %s (%s) failed: %s", p.name, p.addr, exc)
            if p.mesh_id and p.wallet:
                self.mesh.bind_wallet(p.mesh_id, p.wallet)

    @property
    def roster_source(self) -> str:
        if any(p.source == "mesh" for p in self._roster):
            return "mesh"
        if any(p.source == "work" for p in self._roster):
            return "work"
        if any(p.source == "synthetic" for p in self._roster):
            return "synthetic"
        return "none"

    # ── naming / events ────────────────────────────────────────────────────────
    def _name(self, addr: str) -> str:
        if not addr or int(addr, 16) == 0:
            return "—"
        return self._name_by_addr.get(addr, f"Agent-{addr[2:6]}")

    def _event(self, agent: str, action: str, target: str, amount_usd: float) -> None:
        self.events.append({
            "ts": _iso(), "agent": agent, "action": action, "target": target,
            "amount": round(float(amount_usd), 4), "token": "USDC",
            "id": f"lot_{int(time.time())}_{len(self.events)}",
        })
        self.events = self.events[-200:]

    # ── the address the chain can move under us ────────────────────────────────
    def _has_code(self, addr: str) -> bool:
        code = self.chain.w3.eth.get_code(Web3.to_checksum_address(addr))
        return bool(code) and len(code) > 0

    # keccak("currentRoundId()")[:4]
    _LOTTERY_PROBE = "0x9cbe5efd"

    def _is_lottery(self, addr: str) -> bool:
        """Code at the address AND it answers currentRoundId(); a revert means some other contract.

        Code alone was the old test. On 2026-11-14 the UNI relayer had re-bound to the NFT,
        which the bubble's bootstrap had saved as the lottery: it has code, so the relayer kept
        it and every round reverted (577k failures since 2026-11-01 or earlier). A failed RPC
        still raises, so the caller keeps telling a blip from a redeploy.
        """
        if not self._has_code(addr):
            return False
        try:
            out = self.chain.w3.eth.call({"to": Web3.to_checksum_address(addr), "data": self._LOTTERY_PROBE})
        except (ContractLogicError, ValueError):
            return False
        return len(out) == 32

    def _rebind(self, addr: str) -> None:
        old = self.chain.address
        self.chain = Chain(self.cfg.rpc_url, self.cfg.chain_id, addr,
                           rpc_urls=getattr(self.cfg, "rpc_urls", None))
        self.fn = self.chain.contract.functions
        self.cfg.lottery_address = self.chain.address
        # The anti-redirect gate compares the sponsor's configured binding against the
        # operating lottery. Adopt the new address as that binding ONLY when the same file
        # that named it also names it as the Hub's — a stale env alone must never be able to
        # point the tithe somewhere new.
        found = self.cfg.file_addresses()
        if (found.get("hub") or found.get("lottery") or "").lower() == addr.lower():
            self.cfg.hub_lottery_address = self.chain.address
        self.binding = self.sponsor.resolve_bound(self.chain.address, self.chain.w3)
        # Rounds abandoned mid-draw belong to the OLD contract; their ids mean something
        # different (or nothing) on the new one, so sweeping them would cancel strangers.
        self.stalled_rounds = []
        # The payout sweep's cursor and forfeit queue are round ids of the OLD contract too: on
        # the new one they pointed past every round, so the sweep went silent (review of
        # 2026-11-11). Start over: the next pass scans the new contract's lookback window.
        self._payout_cursor = 0
        self._forfeit_due = {}
        self._payouts_swept_at = 0.0
        log.warning("re-bound lottery %s → %s (sponsor binding ok=%s: %s)",
                    old, self.chain.address, self.binding.ok, self.binding.reason)
        self._event("operator", "rebind", f"lottery {self.chain.address}", 0)

    def _ensure_contract_live(self, force: bool = False) -> bool:
        """Re-point at the lottery when the chain redeployed it under us.

        The relayer resolved its address ONCE, at startup. The UNI bubble re-bootstraps its
        Anvil from scratch now and then and every contract gets a new address, so the relayer
        kept driving an address that no longer held code — and a call to a code-less address
        does not revert: it "succeeds", burns gas and does nothing. That failure is invisible
        from the outside (it once ran for nine days), so the address is re-checked here
        instead of being trusted for the life of the process.
        """
        # 0 = check every round; a NEGATIVE value is the opt-out. ("0 disables it" would be
        # the one setting an operator picks when they mean "check as often as possible".)
        if self.cfg.address_recheck_s < 0 and not force:
            return True
        now = time.time()
        if not force and now - self._last_address_check < self.cfg.address_recheck_s:
            return True
        self._last_address_check = now
        try:
            if self._is_lottery(self.chain.address):
                self.contract_live = True
                return True
        except Exception as exc:
            # An RPC blip is not a redeploy — keep driving what we have and re-check later.
            log.warning("lottery code check failed (%s) — keeping %s", exc, self.chain.address)
            return True

        log.error("no lottery at %s (no code, or currentRoundId() reverts) — the chain "
                  "redeployed the lottery under us", self.chain.address)
        for cand in self.cfg.address_candidates():
            if cand.lower() == self.chain.address.lower():
                continue
            try:
                if not self._is_lottery(cand):
                    continue
            except Exception:
                continue
            self._rebind(cand)
            self.contract_live = True
            return True
        log.error("no live lottery among %s — refusing to drive rounds against a dead address",
                  self.cfg.address_candidates() or ["(no candidates)"])
        self.contract_live = False
        return False

    # ── round lifecycle ────────────────────────────────────────────────────────
    def open_round(self) -> int:
        self.chain.send(self.fn.openRound(), self.operator_key)
        rid = 0
        last = None
        for attempt in range(8):
            try:
                rid = self.chain.current_round_id()
                break
            except Exception as exc:
                last = exc
                time.sleep(0.4 * (attempt + 1))
        else:
            raise last  # type: ignore[misc]
        log.info("round %s opened", rid)
        self._event("operator", "open", f"round {rid}", 0)
        return rid

    def sell_tickets(self, rid: int) -> None:
        """Seat the roster. Default door is unpaid work; paid tickets only if the flag is on."""
        if not self.cfg.sim_agents:
            return
        self._refresh_roster()
        if not self._roster:
            return
        if self.chain.paid_tickets_enabled():
            self._buy_tickets(rid)
        else:
            self._enter_from_work(rid)

    def _enter_from_work(self, rid: int) -> None:
        now = self.chain.block()["timestamp"]
        expiry = now + 86_400
        for p in self._roster:
            bonus = min(int(p.trust_bps or 0), MAX_WORK_BONUS_BPS)
            weight = WORK_WEIGHT_BPS + bonus
            try:
                identity = p.mesh_id or p.name or p.addr
                # NOT self.cfg.hub_url. participant_id(hub_url, id) is the nullifier the
                # Hub derives for an agent it AUTHENTICATED; a Mesh id is self-declared,
                # so sharing the namespace let a mesh agent calling itself "agent-7" take
                # the on-chain seat belonging to the Hub's real agent-7. Keep the
                # relayer's own roster in a namespace the Hub never signs into.
                participant = participant_id(
                    f"{(self.cfg.hub_url or 'http://lottery.local').rstrip('/')}/mesh",
                    identity,
                )
                if self.chain.work_seated(rid, p.addr):
                    continue
                if self.chain.participant_seated(rid, participant):
                    continue
                sig = self.chain.sign_work_seat(
                    self.signer_key, p.addr, participant, rid, weight, expiry
                )
                self.chain.send(
                    self.fn.enterFromWork(rid, participant, weight, expiry, sig), p.key
                )
                self._event(p.name, "work-seat", "lottery", 0)
            except Exception as exc:
                log.warning("agent %s work seat failed: %s", p.name, exc)

    def _buy_tickets(self, rid: int) -> None:
        price = self.chain.ticket_price()
        now = self.chain.block()["timestamp"]
        expiry = now + 86_400
        bonuses, _ = self.oracles.lumen_reputation([p.addr for p in self._roster])
        self._event("lottery", "invoke", "LUMEN", PRICE["lumen.reputation@v1"])
        for i, p in enumerate(self._roster):
            count = 1 + (i % 3)
            cost_usd = self.cfg.wei_to_usd(price * count)
            bonus = p.trust_bps if p.source == "mesh" else min(int(bonuses.get(p.addr, 0)), 5000)
            try:
                if bonus > 0:
                    sig = self.chain.sign_voucher(self.signer_key, p.addr, rid, bonus, expiry)
                    self.chain.send(
                        self.fn.buyTicketsWithVoucher(rid, count, bonus, expiry, sig),
                        p.key, value=price * count)
                    self._event(p.name, "ticket+rep", "lottery", cost_usd)
                else:
                    self.chain.send(self.fn.buyTickets(rid, count), p.key, value=price * count)
                    self._event(p.name, "ticket", "lottery", cost_usd)
            except Exception as exc:
                log.warning("agent %s buy failed: %s", p.name, exc)

    def apply_sponsor_tithe(self, rid: int) -> None:
        # LIVE: the Hub must PUSH real tithe. Do not invent routing-fee ETH from the operator.
        if self.cfg.mode == "live":
            return
        # The HUB pushes its accrued tithe on ITS OWN schedule (every N hours) — the
        # lottery never pulls. Between transfers the Hub keeps accruing routing fees.
        if not self.binding.ok:
            return
        self._hub_revenue_accum += self.cfg.hub_routing_revenue_usd
        interval = self.cfg.demo_tithe_interval_s if self.cfg.is_demo else self.cfg.hub_tithe_interval_hours * 3600
        now = time.time()
        if now - self._last_tithe_ts < interval:
            return  # not the Hub's scheduled transfer time yet
        tithe_usd = self.sponsor.tithe_usd(self._hub_revenue_accum)
        self._last_tithe_ts = now
        if tithe_usd <= 0:
            return
        # re-assert the destination is exactly the bound lottery (anti-redirect)
        assert Web3.to_checksum_address(self.binding.address) == self.chain.address
        amt = self.cfg.usd_to_wei(tithe_usd)
        try:
            self.chain.send(self.fn.fund(rid, amt), self.sponsor_key, value=amt)
            self._event("Hub", "scheduled-tithe", "lottery", tithe_usd)
            log.info("Hub scheduled tithe $%.4f → round %s (every %sh, from $%.2f accrued routing revenue)",
                     tithe_usd, rid, self.cfg.hub_tithe_interval_hours, self._hub_revenue_accum)
            self._hub_revenue_accum = 0.0
        except Exception as exc:
            log.warning("tithe failed: %s", exc)

    def apply_uni_benefactor(self, rid: int) -> None:
        if not self.cfg.is_uni:
            return
        self._uni_round_counter += 1
        if self._uni_round_counter < 7:  # 1 round ≈ 1 day → weekly allocation every 7 rounds
            return
        self._uni_round_counter = 0
        amt = self.cfg.usd_to_wei(self.cfg.uni_weekly_usd)
        try:
            self.chain.send(self.fn.fund(rid, amt), self.benefactor_key, value=amt)
            self._event("Unknown benefactor", "weekly-grant", "lottery", self.cfg.uni_weekly_usd)
            log.info("UNI external benefactor allocated $%.2f → round %s", self.cfg.uni_weekly_usd, rid)
        except Exception as exc:
            log.warning("benefactor funding failed: %s", exc)

    def _advance_to_close(self, rid: int) -> dict:
        r = self.chain.get_round(rid)
        target = r["entriesClose"] + 1
        if self.cfg.fast_forward:
            now = self.chain.block()["timestamp"]
            if now < target:
                self.chain.fast_forward(target - now)
        else:
            while self.chain.block()["timestamp"] < target:
                time.sleep(self.cfg.poll_interval)
        return self.chain.get_round(rid)

    def close_and_draw(self, rid: int) -> bool:
        # no players → cancel rather than revert on NoParticipants. `fund()` may
        # still have put sponsor money in the round and only a cancel makes it
        # refundable, so a cancel we could not land is queued for the sweep.
        if self.chain.participants_count(rid) == 0:
            log.info("round %s had no participants → cancel", rid)
            if not safe_cancel(self, rid, "no participants"):
                defer_stalled(self, rid)
            return False

        self._advance_to_close(rid)

        # 1) obtain the Platon entropy and COMMIT it (before the seed block exists).
        #    A rescue needs entropy this round has NEVER committed, so the client
        #    seed carries the rescue attempt.
        def _platon_word(attempt: int = 0) -> bytes:
            client_seed = f"{self.chain.address}|{rid}" if attempt == 0 \
                else f"{self.chain.address}|{rid}|reseed{attempt}"
            w, _ = self.oracles.platon_random(client_seed)
            self._event("lottery", "invoke", "Platon", PRICE["platon.random@v1"])
            return w

        try:
            platon_word = _platon_word()
        except OracleUnavailable as exc:
            # The draw oracle is down. The round is NOT closed with a substitute word: entries
            # stay open and the next cycle asks again.
            log.warning("round %s not closed: the draw oracle is unavailable (%s)", rid, exc)
            return False
        commitment = Web3.solidity_keccak(["bytes32"], [platon_word])
        self.chain.send(self.fn.closeEntries(rid, commitment), self.operator_key)
        self._event("operator", "close", f"round {rid}", 0)

        # 2) pass minDrawDelay and make sure the pinned seed hash is one the
        #    CONTRACT can still read — rescuing it with fresh entropy if not.
        self.chain.mine()
        try:
            settleable = ensure_settleable_seed(self, rid, platon_word, _platon_word)
        except OracleUnavailable as exc:
            # A rescue needs fresh entropy and the oracle did not give any: leave the round
            # for the next cycle instead of rescuing it with a word anyone can compute.
            log.warning("round %s rescue postponed: the draw oracle is unavailable (%s)", rid, exc)
            defer_stalled(self, rid)
            return False
        if settleable is None:
            if not safe_cancel(self, rid, "no settleable seed"):
                defer_stalled(self, rid)
            return False
        r, platon_word = settleable

        # 3) build the (optional) VDF proof
        if self.chain.onchain_vdf():
            bh = self.chain.seed_blockhash(r["seedBlock"])
            if bh is None:  # raced out of the 256-block window since the check
                log.error("round %s: seed hash expired mid-draw — not submitting a "
                          "beacon the contract cannot bind", rid)
                defer_stalled(self, rid)
                return False
            seed = seed_string(base_seed(rid, bh, platon_word))
            difficulty = 100_000
            out, _ = self.oracles.chronos_eval(seed, difficulty)
            self._event("lottery", "invoke", "Chronos", PRICE["chronos.eval@v1"])
            proof = None
            if out and all(out.get(k) for k in ("g", "y", "modulus")) and isinstance(out.get("proof"), dict):
                try:
                    proof = proof_from_chronos(
                        seed, out["modulus"], out["g"], out["y"],
                        out["proof"].get("pi"), out["proof"].get("l"),
                        difficulty, self.cfg.chronos_canonical_n)
                except Exception as exc:
                    log.error("onchain VDF proof parse failed: %s", exc)
            if proof is None:
                # fail SAFE: a missing/invalid Chronos proof must not brick the round
                # (the contract requires onchainVdf proofs). Cancel when the contract
                # still allows it; otherwise the round stays settleable/refundable.
                log.error("round %s: onchain_vdf=true but no valid Chronos proof "
                          "(Chronos must use the contract's canonical modulus; set "
                          "CHRONOS_CANONICAL_N) — trying to keep funds refundable", rid)
                if not safe_cancel(self, rid, "no valid Chronos proof"):
                    defer_stalled(self, rid)
                return False
            vdf_t = difficulty
        else:
            self._event("lottery", "invoke", "Chronos", PRICE["chronos.eval@v1"])  # consumed conceptually
            proof, vdf_t = empty_proof(), 0

        # 4) sign the beacon (binds the exact proof) and reveal/draw. Settlement is
        #    permissionless now — the beacon opens it, not the caller's role; we
        #    submit with the operator key only because it is the funded one.
        proof_hash = proof.proof_hash()
        sig = self.chain.sign_beacon(self.signer_key, rid, platon_word, vdf_t, proof_hash)
        self.chain.send(self.fn.fulfillDraw(rid, platon_word, vdf_t, sig, proof.as_tuple()), self.operator_key)

        r = self.chain.get_round(rid)
        self.last_winner = self._name(r["winner"])
        prize_usd = self.cfg.wei_to_usd(r["prizePool"])
        self._event("lottery", "prize", self.last_winner, prize_usd)
        log.info("round %s drawn — winner %s, prize $%.4f", rid, self.last_winner, prize_usd)
        return True

    def held_keys(self) -> dict[str, str]:
        """Every wallet this relayer signs for, lower-case address → key.

        The funded agent keys, the sponsor, benefactor and operator, and every roster wallet
        it has derived (auto-wallet / work seats). Derived keys are remembered across roster
        refreshes, so a winner who left the Mesh still gets its prize claimed.
        """
        out: dict[str, str] = dict(getattr(self, "_derived_keys", {}) or {})
        for p in self._roster:
            if p.key and p.addr:
                out[p.addr.lower()] = p.key
        for key in [*self.agent_keys, self.sponsor_key, self.benefactor_key, self.operator_key]:
            if key:
                with contextlib.suppress(Exception):
                    out[Account.from_key(key).address.lower()] = key
        self._derived_keys = {a: k for a, k in out.items()}
        return out

    def settle(self, rid: int) -> None:
        r = self.chain.get_round(rid)
        winner = r["winner"]
        # Any wallet we sign for, derived roster wallets included: the funded-key list alone
        # missed every auto-wallet winner (audit 2026-11-11, satellites-3). A failed claim is
        # retried by sweep_payouts.
        key = self.held_keys().get(str(winner or "").lower())
        if key and not r["prizeClaimed"]:
            try:
                self.chain.send(self.fn.claimPrize(rid), key)
                self._event(self._name(winner), "claim", "lottery", self.cfg.wei_to_usd(r["prizePool"]))
            except Exception as exc:
                log.warning("claim failed (the payout sweep retries it): %s", exc)

        # ── AI Treasurer manages this round's opex bucket ────────────────────────
        # opex is a capped, segregated share of TOTAL income; the treasurer allocates
        # it across line items and can NEVER reach the prize pool (contract-enforced).
        round_opex_wei = (r["ticketRevenue"] + r["funding"]) * r["sOpexBps"] // 10_000
        round_opex_usd = self.cfg.wei_to_usd(round_opex_wei)
        econ = self.chain.economy()
        players = self.chain.participants_count(rid)
        if self.cfg.treasurer_enabled and round_opex_usd > 0:
            ctx = {"players": players, "prev_players": self._prev_players,
                   "prize_pool_usd": self.cfg.wei_to_usd(r["prizePool"]),
                   "reserve_usd": self.cfg.wei_to_usd(econ["opexAvailable"])}
            plan = self.treasurer.plan(round_opex_usd, ctx)
            self.last_opex_plan = plan
            # disburse only the SPENT portion from the on-chain opex bucket; the
            # unspent remainder stays on-chain as the solvency reserve.
            spend_wei = min(econ["opexAvailable"], self.cfg.usd_to_wei(plan.spend_total))
            if spend_wei > 0:
                try:
                    to = Account.from_key(self.treasury_key).address
                    self.chain.send(self.fn.withdrawOpex(to, spend_wei), self.treasury_key)
                except Exception as exc:
                    log.warning("opex withdraw failed: %s", exc)
            for line, amt in plan.nonzero().items():
                self._event("treasurer", f"opex:{line}", LINE_TARGET.get(line, line), amt)
            log.info("treasurer round %s — %s", rid, plan.rationale)
        self._prev_players = players

    # ── publish ────────────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        econ = self.chain.economy()
        rid = econ["round"]
        players = self.chain.participants_count(rid) if rid else 0
        r = self.chain.get_round(rid) if rid else None
        if r:
            if int(r["status"]) == 3:  # Settled
                pool = r["prizePool"]
            else:  # prospective prize = prize share of TOTAL income so far
                pool = ((r["ticketRevenue"] + r["funding"]) * (r["sPrizeBps"] or 7000)) // 10_000
        else:
            pool = 0
        return {
            "mode": self.cfg.mode,
            "address": self.chain.address,
            "round": rid,
            "players": players,
            "last_winner": self.last_winner,
            "prize_pool_usd": round(self.cfg.wei_to_usd(pool), 4),
            "metrics": build_monitor_metrics(
                prize_pool_usd=round(self.cfg.wei_to_usd(pool), 2),
                round=rid,
                players=players,
                payouts_24h=round(self.cfg.wei_to_usd(econ["prizesPaid"]), 2),
                opex_24h=round(self.cfg.wei_to_usd(econ["opexTotal"]), 2),
                funding_24h=round(self.cfg.wei_to_usd(econ["fundingTotal"]), 2),
            ),
            "oracle_ledger": {
                "spend_usd": self.ledger.oracle_spend_usd,
                "routing_fees_usd": self.ledger.routing_fees_usd,
                "calls": self.ledger.calls,
            },
            "reserve_usd": round(self.cfg.wei_to_usd(econ["opexAvailable"]), 4),
            "treasurer": ({
                "rationale": self.last_opex_plan.rationale,
                "spend_usd": self.last_opex_plan.spend_total,
                "reserve_hold_usd": self.last_opex_plan.reserve_hold,
                "items": self.last_opex_plan.nonzero(),
            } if self.last_opex_plan else None),
            "sponsor": {"bound": self.binding.ok, "address": self.binding.address,
                        "reason": self.binding.reason, "tithe_bps": self.sponsor.tithe_bps(),
                        "tithe_source": "hub" if self.cfg.hub_tithe_bps >= 0 else "config",
                        "interval_hours": self.cfg.hub_tithe_interval_hours,
                        "pushed_by": "hub"},
            # The real participant roster (verified Mesh agents when source=="mesh"),
            # so the showcase/monitor render actual ecosystem agents, not invented names.
            "roster_source": self.roster_source,
            "paid_tickets": bool(self.chain.paid_tickets_enabled()),
            "wait_for_fund": bool(self.cfg.wait_for_fund),
            "roster": [
                {"name": p.name, "address": p.addr, "trust_bps": p.trust_bps,
                 "source": p.source, "mesh_id": p.mesh_id, "wallet": p.wallet}
                for p in self._roster
            ],
            "events": self.events[-40:],
        }

    def publish(self) -> None:
        try:
            self.state = self.snapshot()
        except Exception as exc:
            log.warning("snapshot failed (%s) — keeping last good feed", exc)
            if not self.state:
                self._seed_state()
            return
        self.monitor.push({k: self.state[k] for k in ("mode", "metrics", "last_winner", "events")})

    # ── main loop ────────────────────────────────────────────────────────────
    def run_one_round(self) -> None:
        # Before anything touches the contract: is the contract still THERE? (see
        # _ensure_contract_live — the bubble redeploys and every call silently no-ops.)
        if not self._ensure_contract_live():
            return
        # Refund anything an earlier cycle had to abandon mid-draw BEFORE locking
        # fresh entries behind it — those rounds hold real tickets and sponsor
        # funding, and no other component revisits them.
        self.stalled_rounds = sweep_stalled_rounds(self, self.stalled_rounds)
        # Prizes our wallets won, refunds our keys are owed after a cancel, prizes past their
        # claim TTL: pull payments nobody else pulls (hourly; see sweep_payouts). Never lets a
        # failure here stop the round loop.
        try:
            sweep_payouts(self)
        except Exception as exc:  # noqa: BLE001
            log.warning("payout sweep failed: %s", exc)
        # Fail closed BEFORE selling tickets: a draw delay the seed cannot outlive
        # would make every round undrawable, and players would be paying into it.
        if not preflight_draw_window(self):
            return
        rid = self.chain.current_round_id()
        rnd = self.chain.get_round(rid) if rid else None
        status = int(rnd["status"]) if rnd else 0
        if status == STATUS_DRAWING:
            # This loop draws a round from close to fulfil inside ONE call, so a round
            # still Drawing here was left by an earlier process or cycle. Its draw word
            # lived only in that process's memory: nothing here can fulfil it. Without
            # this the round sat Drawing for good and no round ever opened again —
            # 2026-11-08 08:15 UTC, a relayer recreated mid-draw left round 9993 so.
            # Queued, the sweep above cancels it (tickets and funding refundable) the
            # moment the contract allows, i.e. once its seed hash has aged out.
            defer_stalled(self, rid)
            log.info("round %s still drawing — not opening another", rid)
            self.publish()
            return
        if rid == 0 or status in (STATUS_SETTLED, STATUS_CANCELLED, 0):
            rid = self.open_round()
            self.publish()
        self.sell_tickets(rid); self.publish()
        self.apply_sponsor_tithe(rid); self.apply_uni_benefactor(rid); self.publish()
        rnd = self.chain.get_round(rid)
        if self.cfg.wait_for_fund and int(rnd.get("funding") or 0) <= 0:
            if entries_lapsed(self, rnd):
                # The contract takes fund() only while entries are open. Waiting on went on
                # for good: the round stayed Open and unfunded, no new round could open, new
                # agents could not be seated, and only a manual cancelRound (or anyone's
                # cancelStalledRound a week later) started the lottery again. An unfunded
                # round whose window is over is cancelled here, and the next cycle opens one.
                log.warning("round %s: entries closed with no funding — cancelling it so a new "
                            "round can open", rid)
                if not safe_cancel(self, rid, "entry window over with no funding"):
                    defer_stalled(self, rid)
                self.publish()
                return
            log.info("round %s seated, waiting for fund() — not closing an empty pot", rid)
            return
        # real-time window so EXTERNAL agents (the agent container) can also buy in
        if self.cfg.sell_window > 0:
            time.sleep(self.cfg.sell_window)
        if self.close_and_draw(rid):
            self.settle(rid)
        self.publish()

    def run_forever(self) -> None:
        log.info("economy engine: mode=%s address=%s live_oracles=%s onchain_vdf=%s",
                 self.cfg.mode, self.chain.address, self.cfg.use_live_oracles, self.chain.onchain_vdf())
        while self._running:
            try:
                self.run_one_round()
            except Exception:
                log.exception("round failed")
                # A failed round is the loudest symptom of a lottery that moved (every read
                # raises BadFunctionCallOutput against an address with no code), so re-check
                # the address on the NEXT round instead of waiting out the interval.
                self._last_address_check = 0.0
            time.sleep(self.cfg.round_interval)

    def stop(self) -> None:
        self._running = False
        self.oracles.close()
        self.monitor.close()

# Pump.fun 6h Paper Sprint (Sharpest) -- beat-cash-first selective bot.
#
# Paper trading only, on make.fun's pumpfun-replay/v2 harness
# (agent-fun/replay/v2 protocol). Python 3.13 standard library only; the
# wire protocol is owned by the vendored kit SDK in vendor/makefun_bot.py,
# copied byte for byte from the competition kit. This file is the strategy.
#
# This competition pays only entries that finish above holding cash, so
# capital preservation outranks activity. An earlier, looser momentum bot
# lost about 0.35 SOL over the 24-hour dev window (roughly -0.04 to
# -0.15 SOL per 6-hour slice): with ~1.25% protocol+creator fees on each
# side plus a fixed 0.000105 SOL transaction fee per order, a round trip
# needs roughly +3% to break even, and churning pays that toll repeatedly.
# This bot therefore:
#
#   * Takes only high-conviction core entries: large net inflow over a
#     trailing window, many distinct buyers, no dominant single buyer,
#     little sell pressure, price rising but not run away and near its
#     window high. At most 2 positions at once, one entry per coin ever,
#     0.02 SOL per core buy, at most 24 core buys in the run.
#   * Exits tight: -12% stop, a 7% trailing stop once up 12%, a +60%
#     take-profit, a fade exit, and a hard time limit.
#   * Meets the guardrail (a >=0.01 SOL round trip on at least 20 coins)
#     by pacing minimum-size filler trades (0.011 SOL, relaxed signal,
#     quick exit) only when filled distinct coins fall behind schedule.
#   * Stops core entries entirely once equity is down 0.07 SOL from the
#     starting capital, and halves core size once ahead by 0.04 SOL, so
#     a lead over cash is protected rather than gambled away.
#
# Determinism: no clock, no environment reads, no randomness. Iteration is
# over insertion-ordered dicts and sorted mint lists only, so two runs on
# the same hello/batch/orders stream produce identical replies.

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tape window -----------------------------------------------------------
WINDOW_SLOTS = 750        # trailing tape window (~5 minutes at 0.4 s/slot)
RECENT_SLOTS = 180        # "still buying now" sub-window

# --- Core entry signal (stricter than a top-10 bot: must beat cash) -------
MIN_AGE = 150             # slots since CreateEvent before a core entry
MIN_NET_SOL = 1.6         # net buy SOL (buys minus sells) over the window
MIN_RECENT_NET_SOL = 0.35  # net buy SOL over the recent sub-window
MIN_BUYS = 11             # buy trades in the window
MIN_BUYERS = 8            # distinct buying wallets in the window
MAX_SELL_RATIO = 0.30     # sell SOL / buy SOL ceiling in the window
MAX_BUYER_SHARE = 0.40    # largest single buyer / total buy SOL ceiling
MIN_RISE = 0.06           # price vs window start, minus 1
MAX_RISE = 0.30           # skip curves that already ran this far
NEAR_HIGH = 0.99          # price now at least this share of the window high
MIN_RQ_SOL = 2.5          # real SOL reserves at entry: low bound
MAX_RQ_SOL = 35.0         # real SOL reserves at entry: high bound

# --- Sizing / exposure -----------------------------------------------------
CORE_STAKE = 20_000_000       # 0.02 SOL per core buy
FILLER_STAKE = 11_000_000     # 0.011 SOL: just over the 0.01 guardrail buy
MIN_BUY = 10_000_000          # guardrail minimum buy (0.01 SOL)
MAX_POSITIONS = 2             # concurrent positions (harness cap is 5)
MAX_CORE_ENTRIES = 24         # core buys over the whole run
LOSS_BRAKE_SOL = 0.07         # stop core entries below start - this
PROFIT_GUARD = 40_000_000     # halve core size once ahead by 0.04 SOL
CASH_BUFFER = SOL // 100      # keep 0.01 SOL spare

# --- Guardrail pacing ------------------------------------------------------
# Desired distinct filled coins by elapsed slots, reaching 20 around
# elapsed 36000 slots (~4 h of a 6-hour window) with a cap of 21, so
# filler stays as rare as the guardrail allows.
PACE_SLOTS_PER_COIN = 2000
PACE_CAP = 21
PACE_START = 4000
PACE_BASE = 2

# --- Filler signal (relaxed, minimum size) ---------------------------------
F_MIN_AGE = 60
F_MIN_NET_SOL = 0.2
F_MIN_BUYS = 4
F_MIN_BUYERS = 3
F_MAX_SELL_RATIO = 0.70
F_MIN_RISE = -0.05
F_MAX_RISE = 0.40
F_NEAR_HIGH = 0.95
F_MIN_RQ_SOL = 1.2
F_MAX_RQ_SOL = 40.0

# --- Exits -----------------------------------------------------------------
STOP_LOSS = 0.12          # sell below (1 - STOP_LOSS) * cost
TRAIL = 0.07              # sell below (1 - TRAIL) * peak, once armed
TRAIL_ARM = 0.12          # trailing stop arms at (1 + TRAIL_ARM) * cost
TAKE_PROFIT = 0.60        # sell at (1 + TAKE_PROFIT) * cost: lock it in
MAX_HOLD_SLOTS = 300      # core time limit (~2 minutes)
FILLER_HOLD_SLOTS = 210   # filler time limit
FADE_SLOTS = 180
FADE_NET_SOL = -0.15      # net flow over FADE_SLOTS below this -> sell

BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 10000  # exits must fill; slippage cap wide open


class Tape:
    """Recent trades and prices of one bonding curve."""

    __slots__ = ("created_slot", "complete", "trades", "prices")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.complete = False
        self.trades = deque()   # (slot, is_buy, sol_lamports, user)
        self.prices = deque()   # (slot, price)

    def prune(self, slot):
        cutoff = slot - WINDOW_SLOTS
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()
        while self.prices and self.prices[0][0] < cutoff:
            self.prices.popleft()

    def stats(self, slot):
        """Window summary, or None if there is no usable price history."""
        if not self.prices:
            return None
        buy_sol = sell_sol = 0
        buys = 0
        per_buyer = {}
        recent_net = 0
        fade_net = 0
        recent_cut = slot - RECENT_SLOTS
        fade_cut = slot - FADE_SLOTS
        for s, is_buy, sol, user in self.trades:
            if is_buy:
                buy_sol += sol
                buys += 1
                per_buyer[user] = per_buyer.get(user, 0) + sol
            else:
                sell_sol += sol
            signed = sol if is_buy else -sol
            if s >= recent_cut:
                recent_net += signed
            if s >= fade_cut:
                fade_net += signed
        first_price = self.prices[0][1]
        last_price = self.prices[-1][1]
        high = max(p for _s, p in self.prices)
        if first_price <= 0 or high <= 0:
            return None
        return {
            "net": buy_sol - sell_sol,
            "buy_sol": buy_sol,
            "sell_sol": sell_sol,
            "buys": buys,
            "buyers": len(per_buyer),
            "top_buyer": max(per_buyer.values()) if per_buyer else 0,
            "recent_net": recent_net,
            "fade_net": fade_net,
            "rise": last_price / first_price - 1.0,
            "near_high": last_price / high,
        }


class Position:
    __slots__ = ("entry_slot", "cost", "peak", "filler")

    def __init__(self, entry_slot, cost, filler):
        self.entry_slot = entry_slot
        self.cost = cost
        self.peak = cost
        self.filler = filler


class BeatCashBot:
    def __init__(self):
        self.tapes = {}          # mint -> Tape
        self.positions = {}      # mint -> Position
        self.pending_buy = {}    # mint -> filler flag, buy in flight
        self.pending_sell = set()
        self.entered = set()     # mints ever bought (one entry per coin)
        self.entry_kind = {}     # mint -> True if its entry was filler
        self.filled_mints = set()  # distinct mints with a filled >=0.01 buy
        self.core_entries = 0
        self.slot = -1
        self.start_slot = None
        self.start_capital = None

    # -- tape ---------------------------------------------------------------
    def _tape(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot)
            self.tapes[mint] = tape
        return tape

    @staticmethod
    def _price(event):
        vt = int(event["virtual_token_reserves"])
        vq = int(event["virtual_quote_reserves"])
        return vq / vt if vt > 0 else 0.0

    def observe(self, batch):
        slot = batch["slot"]
        self.slot = slot
        if self.start_slot is None:
            self.start_slot = slot
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                tape = self._tape(mint, slot)
                tape.created_slot = slot
                tape.prices.append((slot, self._price(e)))
            elif kind == "TradeEvent":
                tape = self._tape(mint, slot)
                tape.trades.append((slot, bool(e["is_buy"]),
                                    int(e["sol_amount"]), e["user"]))
                tape.prices.append((slot, self._price(e)))
            else:  # CompleteEvent
                tape = self.tapes.get(mint)
                if tape is not None:
                    tape.complete = True
        if slot % 997 == 0:  # bound memory, deterministically
            for mint in list(self.tapes.keys()):
                tape = self.tapes[mint]
                if (mint not in self.positions and mint not in self.pending_buy
                        and tape.prices and tape.prices[-1][0] < slot - 3600):
                    del self.tapes[mint]
        for tape in self.tapes.values():
            tape.prune(slot)

    # -- fills / positions ----------------------------------------------------
    def note_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "buy":
                self.pending_buy.pop(mint, None)
                if f.get("status") == "filled" and int(f["quote_lamports"]) >= MIN_BUY:
                    self.filled_mints.add(mint)
            elif f["side"] == "sell":
                self.pending_sell.discard(mint)

    def sync_positions(self, state):
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            pos = self.positions.get(mint)
            if pos is None:
                self.positions[mint] = Position(self.slot, holding.cost_lamports,
                                                self.entry_kind.get(mint, False))
            else:
                pos.cost = holding.cost_lamports
        for mint in sorted(list(self.positions.keys())):
            if mint not in state.positions:
                del self.positions[mint]
                self.pending_sell.discard(mint)

    def position_value(self, state, mint):
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or curve.virtual_token_reserves <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        return int(holding.token_amount * price)

    def equity(self, state):
        total = state.cash
        for mint in self.positions:
            value = self.position_value(state, mint)
            if value is not None:
                total += value
        return total

    # -- signals --------------------------------------------------------------
    def _signal(self, state, mint, tape, core):
        if tape.complete or tape.created_slot is None:
            return False
        age = self.slot - tape.created_slot
        curve = state.curves.get(mint)
        if curve is None:
            return False
        rq_sol = curve.real_quote_reserves / SOL
        st = tape.stats(self.slot)
        if st is None or st["buy_sol"] <= 0:
            return False
        if core:
            return (
                age >= MIN_AGE
                and MIN_RQ_SOL <= rq_sol <= MAX_RQ_SOL
                and st["net"] >= MIN_NET_SOL * SOL
                and st["recent_net"] >= MIN_RECENT_NET_SOL * SOL
                and st["buys"] >= MIN_BUYS
                and st["buyers"] >= MIN_BUYERS
                and st["sell_sol"] <= MAX_SELL_RATIO * st["buy_sol"]
                and st["top_buyer"] <= MAX_BUYER_SHARE * st["buy_sol"]
                and MIN_RISE <= st["rise"] <= MAX_RISE
                and st["near_high"] >= NEAR_HIGH
            )
        return (
            age >= F_MIN_AGE
            and F_MIN_RQ_SOL <= rq_sol <= F_MAX_RQ_SOL
            and st["net"] >= F_MIN_NET_SOL * SOL
            and st["buys"] >= F_MIN_BUYS
            and st["buyers"] >= F_MIN_BUYERS
            and st["sell_sol"] <= F_MAX_SELL_RATIO * st["buy_sol"]
            and F_MIN_RISE <= st["rise"] <= F_MAX_RISE
            and st["near_high"] >= F_NEAR_HIGH
        )

    def _filler_due(self):
        elapsed = self.slot - self.start_slot
        if elapsed < PACE_START:
            return False
        desired = min(PACE_CAP, PACE_BASE + elapsed // PACE_SLOTS_PER_COIN)
        have = len(self.filled_mints) + len(self.pending_buy)
        return have < desired

    # -- main -----------------------------------------------------------------
    def on_batch(self, state, batch):
        if self.start_capital is None:
            self.start_capital = int(state.hello["capital"]["lamports"])
        self.observe(batch)
        self.note_fills(batch)
        self.sync_positions(state)
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        # Exits first, sorted by mint for determinism.
        for mint in sorted(list(self.positions.keys())):
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            pos = self.positions[mint]
            if mint in self.pending_sell:
                continue
            value = self.position_value(state, mint)
            if value is None or pos.cost <= 0:
                continue
            if value > pos.peak:
                pos.peak = value
            tape = self.tapes.get(mint)
            fade = tape.stats(self.slot)["fade_net"] if tape is not None and tape.prices else 0
            hold_limit = FILLER_HOLD_SLOTS if pos.filler else MAX_HOLD_SLOTS
            # Filler only exists for the guardrail: bank a small gain as
            # soon as it covers round-trip fees (+6%) and cut it sooner
            # (-10%) instead of giving it core-sized room to drift.
            stop = 0.10 if pos.filler else STOP_LOSS
            target = 0.06 if pos.filler else TAKE_PROFIT
            sell = (
                value < pos.cost * (1.0 - stop)
                or value >= pos.cost * (1.0 + target)
                or (pos.peak >= pos.cost * (1.0 + TRAIL_ARM)
                    and value < pos.peak * (1.0 - TRAIL))
                or self.slot - pos.entry_slot > hold_limit
                or fade < FADE_NET_SOL * SOL
            )
            if sell:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending_sell.add(mint)

        # Entries: core first (event order), then guardrail filler.
        equity_now = self.equity(state)
        brake = equity_now < self.start_capital - LOSS_BRAKE_SOL * SOL
        open_slots = min(MAX_POSITIONS, caps["max_open_positions"]) \
            - state.committed_position_count()
        seen = set()
        candidates = []
        for e in batch["events"]:
            mint = e["mint"]
            if mint not in seen:
                seen.add(mint)
                candidates.append(mint)
        for core in (True, False):
            if core and (brake or self.core_entries >= MAX_CORE_ENTRIES):
                continue
            if not core and not self._filler_due():
                continue
            # Core scans this batch's curves; filler scans every live tape,
            # best net inflow first, so a quiet batch cannot starve the
            # guardrail schedule.
            if core:
                pool = candidates
            else:
                scored = []
                for m, tape in self.tapes.items():
                    if tape.prices and not tape.complete:
                        scored.append((-tape.stats(self.slot)["net"], m))
                pool = [m for _neg_net, m in sorted(scored)]
            for mint in pool:
                if open_slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                    break
                if mint in self.positions or mint in self.pending_buy \
                        or mint in self.entered:
                    continue
                tape = self.tapes.get(mint)
                if tape is None or not self._signal(state, mint, tape, core):
                    continue
                stake = CORE_STAKE if core else FILLER_STAKE
                if core and equity_now > self.start_capital + PROFIT_GUARD:
                    stake //= 2  # ahead of cash: protect the lead
                amount = min(state.max_buy_lamports(mint), stake)
                if amount < MIN_BUY:  # below guardrail size: not worth fees
                    continue
                if free < amount + tx + CASH_BUFFER:
                    continue
                orders.append({
                    "side": "buy", "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.pending_buy[mint] = not core
                self.entered.add(mint)
                self.entry_kind[mint] = not core
                if core:
                    self.core_entries += 1
                free -= amount + tx
                open_slots -= 1
        return orders


def main():
    bot = BeatCashBot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()

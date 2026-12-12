"""Single-supervisor spend accounting. Unknown provider outcomes retain their reservation."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from .log import log_event
from .policy import pause, unattended

TEAM_USD = 500
MICRO = 1_000_000
FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


@dataclass(frozen=True)
class Budget:
    store: object
    rates: tuple  # USD per million tokens, numerically equal to microdollars per token
    external_usd: Decimal
    cap_usd: Decimal = Decimal(TEAM_USD)

    def __post_init__(self):
        if len(self.rates) != len(FIELDS) or not all(
            0 < x < Decimal("Infinity") for x in self.rates
        ):
            raise ValueError("Supply four positive, finite token prices")
        if not 0 <= self.external_usd <= TEAM_USD or not 0 < self.cap_usd <= TEAM_USD:
            raise ValueError("Invalid team budget")

    def cost(self, usage):
        counts = [
            usage["input_tokens"],
            usage["output_tokens"],
            *(usage.get(k, 0) or 0 for k in FIELDS[2:]),
        ]
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError("Bad token usage")
        return int(
            sum(n * r for n, r in zip(counts, self.rates)).to_integral_value(
                rounding=ROUND_CEILING
            )
        )

    def spent(self):
        return (self.store.get_cache("swarm_spend") or {"data": 0})["data"]

    def limit(self):
        return self.cap_usd * MICRO / (2 if unattended() else 1)

    def reserve(self, input_limit, output_limit):
        maximum = max(self.rates[0], *self.rates[2:])
        amount = int(
            (maximum * input_limit + self.rates[1] * output_limit).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
        total = self.spent() + amount
        if total > self.limit() or total + self.external_usd * MICRO > TEAM_USD * MICRO:
            raise ValueError("Claude budget exhausted")
        self.store.set_cache("swarm_spend", total)
        return amount

    def settle(self, reserved, usage):
        cost = self.cost(usage)
        spent = self.spent() - reserved + cost
        self.store.set_cache("swarm_spend", spent)
        self.alert()
        if cost > reserved:
            raise ValueError("Provider usage exceeded reservation")
        return cost

    def alert(self):
        total = self.external_usd + Decimal(self.spent()) / MICRO
        if total >= TEAM_USD * Decimal("0.8") or self.spent() >= self.limit() * Decimal(
            "0.8"
        ):
            pause(self.store, "budget")
        for pct in (50, 80):
            key = f"swarm_alert_{pct}"
            if total >= TEAM_USD * pct / 100 and not self.store.get_cache(key):
                log_event(
                    "swarm",
                    "budget_alert",
                    level="warning",
                    percent=pct,
                    total_usd=str(total),
                )
                self.store.set_cache(key, True)

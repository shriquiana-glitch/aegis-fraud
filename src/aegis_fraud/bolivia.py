"""Review signals for BOB payments. The calendar is a pilot hypothesis."""

from calendar import monthrange
from datetime import timedelta

from .features import LOCAL, Features, History
from .schema import Factor, LocalRisk, Policy, Transfer


def assess(
    tx: Transfer, row: Features, policy: Policy, history: History | None = None
) -> LocalRisk:
    local = tx.timestamp.astimezone(LOCAL)
    risk = LocalRisk()
    if 14 <= local.day <= 16:
        risk.calendar.append("quincena")
    if monthrange(local.year, local.month)[1] - local.day < 3:
        risk.calendar.append("fin_de_mes")
    if local.month == 12 and local.day in policy.aguinaldo_days:
        risk.calendar.append("aguinaldo")
    if local.date() in policy.bonus_dates:
        risk.calendar.append("bono")
    limit = tx.daily_limit_minor
    if limit is None and policy.qr_daily_limit_bob is not None:
        limit = int(policy.qr_daily_limit_bob * 100)
    if (
        tx.channel == "qr"
        and limit
        and limit * 9 <= tx.amount_minor * 10 <= limit * 10
        and row.young_payee == 1
        and (local.hour >= 22 or local.hour < 6 or local.weekday() >= 5)
    ):
        risk.signals.append(
            Factor(
                code="qr_baiting",
                explanation=(
                    f"QR for {tx.amount_minor / limit:.1%} of daily limit "
                    "to a payee under seven days old "
                    "at night or on a weekend"
                ),
            )
        )
    if history is not None:
        prior = history.device_attempts.get((tx.sender, tx.device))
        if prior and len(prior) == 2:
            (at, first), (_, second) = prior
            if (
                tx.timestamp - at < timedelta(seconds=policy.probing_window_seconds)
                and second >= 2 * first
                and tx.amount_minor >= max(2 * second, 8 * first, 50_000)
            ):
                risk.signals.append(
                    Factor(
                        code="threshold_probing",
                        explanation=(
                            "Three escalating attempts on one account and device within "
                            f"{policy.probing_window_seconds}s"
                        ),
                    )
                )
    if risk.calendar and row.first_payment and row.young_payee == 1 and row.drain_10m >= 0.65:
        risk.signals.append(
            Factor(
                code="payday_drain",
                explanation=(
                    "First payment to a new account with high outflow in a payroll window"
                ),
            )
        )
    return risk

"""Holdover: what does it cost when purchased equipment waits for the site?

Input: one item's dates (shipped, on site, planned energization), how it is
stored, its warranty clocks and the storage rules from its manual.

Output: warranty expiry and whether it lapses before energization, the
battery refresh charges and inspections the wait triggers, any storage
condition violations, a dated preservation plan, the earliest sensible ship
date (ship earlier and you burn warranty), and procurement actions to take.

`simulate_delay` reruns everything with energization pushed out, which is the
question a schedule slip raises. All arithmetic is deterministic. Costs are
computed only from rates the user supplies; otherwise exposure is unpriced.
"""

from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, Field

from leadline.workdays import Duration, WorkCalendar, add_months


# --- inputs -------------------------------------------------------------------

class WarrantyStart(str, Enum):
    SHIPMENT = "shipment"
    DELIVERY = "delivery"
    INSTALLATION = "installation"   # treated as energization date
    STARTUP = "startup"             # "start-up", "commissioning", "energization"
    SALE = "sale"                   # "date of sale" / invoice: treated as shipment


class WarrantyRule(str, Enum):
    FIRST = "first"   # "whichever occurs first"
    LATER = "later"   # "whichever is later"


class WarrantyClock(BaseModel):
    months: int = Field(gt=0)
    starts: WarrantyStart


class WarrantyTerms(BaseModel):
    clocks: list[WarrantyClock] = Field(min_length=1)
    rule: WarrantyRule = WarrantyRule.FIRST


class RefreshBand(BaseModel):
    """'Refresh charge every 6 months when stored at up to 30 C.'"""
    max_temp_c: float
    interval: Duration


class InspectionThreshold(BaseModel):
    """'Stored more than 12 months: manufacturer check-up before energizing.'"""
    stored_longer_than: Duration
    action: str


class PeriodicTask(BaseModel):
    """'Insulation resistance test every 6 months in storage.'"""
    every: Duration
    action: str


class StorageRules(BaseModel):
    battery_refresh: list[RefreshBand] = []
    min_temp_c: float | None = None
    max_temp_c: float | None = None
    max_humidity_pct: float | None = None
    space_heaters_required: bool = False
    heater_watts_per_section: float | None = None
    inspection_thresholds: list[InspectionThreshold] = []
    periodic_tasks: list[PeriodicTask] = []


class StorageConditions(BaseModel):
    avg_temp_c: float
    max_humidity_pct: float | None = None
    climate_controlled: bool = True


class Rates(BaseModel):
    """Only what the user knows. Missing rates leave that exposure unpriced."""
    refresh_charge_usd: float | None = None   # per battery string per refresh
    battery_strings: int = 1
    storage_usd_per_month: float | None = None
    checkup_usd: float | None = None          # manufacturer check-up before energizing


class HoldoverItem(BaseModel):
    tag: str
    equipment: str
    ship_date: date
    on_site_date: date
    energization_date: date
    manufacture_date: date | None = Field(None, description="Battery shelf-life clock; defaults to ship date")
    warranty: WarrantyTerms | None = None
    rules: StorageRules = StorageRules()
    storage: StorageConditions
    rates: Rates = Rates()
    min_warranty_after_energization_months: int = 12


# --- outputs ------------------------------------------------------------------

class Severity(str, Enum):
    OK = "ok"
    WATCH = "watch"
    ACTION = "action"


class Task(BaseModel):
    due: date
    action: str
    source: str


class WarrantyView(BaseModel):
    expires: date
    deciding_clock: str
    lapses_before_energization: bool
    months_covered_after_energization: float
    earliest_ship_for_full_coverage: date | None = None


class HoldoverResult(BaseModel):
    tag: str
    equipment: str
    energization_date: date
    months_in_storage: float
    severity: Severity
    warranty: WarrantyView | None = None
    refresh_charges: list[date] = []
    thresholds_crossed: list[str] = []
    condition_violations: list[str] = []
    preservation_plan: list[Task] = []
    cost_usd: float | None = Field(None, description="Priced exposure only; see unpriced")
    unpriced: list[str] = []
    actions: list[str] = []
    needs_human_review: bool = False
    notes: list[str] = []


# --- helpers ------------------------------------------------------------------

_CAL = WorkCalendar()


def _shift(d: date, dur: Duration, worst_short: bool = True) -> date:
    """Move forward by a duration; for intervals use the SHORTER end (more frequent = safer)."""
    amount = dur.low if worst_short else dur.high
    return _CAL.shift(d, amount, dur.unit)


def _months_between(a: date, b: date) -> float:
    return round((b - a).days / 30.4375, 1)


def _clock_start(item: HoldoverItem, starts: WarrantyStart) -> date:
    return {
        WarrantyStart.SHIPMENT: item.ship_date,
        WarrantyStart.SALE: item.ship_date,
        WarrantyStart.DELIVERY: item.on_site_date,
        WarrantyStart.INSTALLATION: item.energization_date,
        WarrantyStart.STARTUP: item.energization_date,
    }[starts]


def _warranty(item: HoldoverItem) -> tuple[WarrantyView, list[str]]:
    notes = []
    w = item.warranty
    ends = [(add_months(_clock_start(item, c.starts), c.months), c) for c in w.clocks]
    pick = min if w.rule is WarrantyRule.FIRST else max
    expires, clock = pick(ends, key=lambda e: e[0])
    if any(c.starts in (WarrantyStart.STARTUP, WarrantyStart.INSTALLATION) for c in w.clocks):
        notes.append("Start-up/installation clocks are counted from the planned energization date.")
    if any(c.starts is WarrantyStart.SALE for c in w.clocks):
        notes.append("'Date of sale' is counted from the ship date; confirm against the invoice date.")

    # Earliest ship date that still leaves full coverage after energization:
    # every shipment-based clock must end no earlier than energization + minimum coverage.
    earliest = None
    target_end = add_months(item.energization_date, item.min_warranty_after_energization_months)
    ship_clocks = [c for c in w.clocks if c.starts in (WarrantyStart.SHIPMENT, WarrantyStart.SALE)]
    if w.rule is WarrantyRule.FIRST and ship_clocks:
        earliest = max(add_months(target_end, -c.months) for c in ship_clocks)

    view = WarrantyView(
        expires=expires,
        deciding_clock=f"{clock.months} months after {clock.starts.value}",
        lapses_before_energization=expires <= item.energization_date,
        months_covered_after_energization=max(0.0, _months_between(item.energization_date, expires)),
        earliest_ship_for_full_coverage=earliest,
    )
    return view, notes


def _refresh_band(rules: StorageRules, temp: float) -> RefreshBand | None:
    bands = sorted(rules.battery_refresh, key=lambda b: b.max_temp_c)
    return next((b for b in bands if temp <= b.max_temp_c), None)


# --- public API ---------------------------------------------------------------

def run_holdover(item: HoldoverItem) -> HoldoverResult:
    if not item.ship_date <= item.on_site_date:
        raise ValueError(f"{item.tag}: on-site date {item.on_site_date} is before ship date {item.ship_date}")

    r = HoldoverResult(tag=item.tag, equipment=item.equipment, energization_date=item.energization_date,
                       months_in_storage=max(0.0, _months_between(item.on_site_date, item.energization_date)),
                       severity=Severity.OK)
    plan: list[Task] = []
    cost, priced_any = 0.0, False

    # Warranty
    if item.warranty:
        r.warranty, notes = _warranty(item)
        r.notes += notes
        w = r.warranty
        if w.lapses_before_energization:
            r.actions.append(
                f"Warranty ends {w.expires} ({w.deciding_clock}), before energization on {item.energization_date}. "
                "Negotiate warranty start at commissioning or buy an extension before shipment.")
        elif w.months_covered_after_energization < item.min_warranty_after_energization_months:
            r.actions.append(
                f"Only {w.months_covered_after_energization} months of warranty remain after energization "
                f"(target {item.min_warranty_after_energization_months}). Negotiate warranty start at "
                "commissioning or an extension.")
        if w.earliest_ship_for_full_coverage and item.ship_date < w.earliest_ship_for_full_coverage:
            r.actions.append(
                f"Shipping on {item.ship_date} burns warranty while the item waits. Shipping on or after "
                f"{w.earliest_ship_for_full_coverage} keeps {item.min_warranty_after_energization_months} months "
                "of coverage after energization: ask the vendor to hold at factory or defer shipment.")
    else:
        r.notes.append("No warranty terms supplied; warranty exposure not assessed.")

    # Battery refresh charges, counted from manufacture (or shipment) until energization
    if item.rules.battery_refresh:
        band = _refresh_band(item.rules, item.storage.avg_temp_c)
        if band is None:
            r.needs_human_review = True
            r.condition_violations.append(
                f"Storage at {item.storage.avg_temp_c} C is above every temperature in the manual's refresh table; "
                "the manual gives no safe interval.")
        else:
            start = item.manufacture_date or item.ship_date
            if item.manufacture_date is None:
                r.notes.append("Battery shelf life counted from ship date; use the manufacture date if known "
                               "(it is earlier, so refreshes would fall due sooner).")
            due = _shift(start, band.interval)
            while due < item.energization_date:
                r.refresh_charges.append(due)
                plan.append(Task(due=due, action="Refresh-charge batteries",
                                 source=f"every {band.interval.describe()} at up to {band.max_temp_c:g} C"))
                due = _shift(due, band.interval)
            if r.refresh_charges:
                if item.rates.refresh_charge_usd is not None:
                    cost += len(r.refresh_charges) * item.rates.battery_strings * item.rates.refresh_charge_usd
                    priced_any = True
                else:
                    r.unpriced.append(f"{len(r.refresh_charges)} battery refresh charge(s): no rate given")

    # Storage-duration thresholds
    for t in item.rules.inspection_thresholds:
        crossed_on = _shift(item.on_site_date, t.stored_longer_than, worst_short=True)
        if crossed_on < item.energization_date:
            r.thresholds_crossed.append(
                f"Stored longer than {t.stored_longer_than.describe()} (from {crossed_on}): {t.action}")
            plan.append(Task(due=crossed_on, action=t.action,
                             source=f"stored longer than {t.stored_longer_than.describe()}"))
            if "check" in t.action.lower() or "manufacturer" in t.action.lower():
                if item.rates.checkup_usd is not None:
                    cost += item.rates.checkup_usd
                    priced_any = True
                else:
                    r.unpriced.append(f"{t.action}: no rate given")

    # Periodic tasks while stored
    for p in item.rules.periodic_tasks:
        due = _shift(item.on_site_date, p.every)
        while due < item.energization_date:
            plan.append(Task(due=due, action=p.action, source=f"every {p.every.describe()}"))
            due = _shift(due, p.every)

    # Conditions
    s, rules = item.storage, item.rules
    if rules.max_temp_c is not None and s.avg_temp_c > rules.max_temp_c:
        r.condition_violations.append(f"Storage temperature {s.avg_temp_c} C exceeds the manual's {rules.max_temp_c} C.")
    if rules.min_temp_c is not None and s.avg_temp_c < rules.min_temp_c:
        r.condition_violations.append(f"Storage temperature {s.avg_temp_c} C is below the manual's {rules.min_temp_c} C.")
    if rules.max_humidity_pct is not None and s.max_humidity_pct is not None \
            and s.max_humidity_pct > rules.max_humidity_pct:
        r.condition_violations.append(
            f"Storage humidity up to {s.max_humidity_pct}% exceeds the manual's {rules.max_humidity_pct}%.")
    if rules.space_heaters_required and r.months_in_storage > 0:
        watts = f" ({rules.heater_watts_per_section:g} W per section)" if rules.heater_watts_per_section else ""
        plan.append(Task(due=item.on_site_date, action=f"Energize space heaters and keep them on until energization{watts}",
                         source="manual: space heaters required in storage"))
        if not s.climate_controlled:
            r.notes.append("Storage is not climate controlled; space heaters and condensation checks are critical.")

    # Storage cost
    if r.months_in_storage > 0:
        if item.rates.storage_usd_per_month is not None:
            cost += r.months_in_storage * item.rates.storage_usd_per_month
            priced_any = True
        else:
            r.unpriced.append(f"{r.months_in_storage} months of storage: no rate given")

    r.preservation_plan = sorted(plan, key=lambda t: t.due)
    r.cost_usd = round(cost, 2) if priced_any else None

    if r.condition_violations or (r.warranty and r.warranty.lapses_before_energization):
        r.severity = Severity.ACTION
    elif r.actions or r.thresholds_crossed or r.refresh_charges:
        r.severity = Severity.WATCH
    return r


class DelayRow(BaseModel):
    slip_months: int
    energization_date: date
    severity: Severity
    warranty_expires: date | None
    warranty_lapses: bool
    months_covered_after_energization: float | None
    refresh_charges: int
    thresholds_crossed: int
    cost_usd: float | None


def simulate_delay(item: HoldoverItem, slips_months: list[int] = (0, 1, 2, 3, 4, 6, 9, 12)) -> list[DelayRow]:
    """Rerun Holdover with energization pushed out by each slip (equipment dates unchanged)."""
    rows = []
    for m in slips_months:
        res = run_holdover(item.model_copy(update={"energization_date": add_months(item.energization_date, m)}))
        rows.append(DelayRow(
            slip_months=m, energization_date=res.energization_date, severity=res.severity,
            warranty_expires=res.warranty.expires if res.warranty else None,
            warranty_lapses=bool(res.warranty and res.warranty.lapses_before_energization),
            months_covered_after_energization=res.warranty.months_covered_after_energization if res.warranty else None,
            refresh_charges=len(res.refresh_charges), thresholds_crossed=len(res.thresholds_crossed),
            cost_usd=res.cost_usd,
        ))
    return rows


class ShipFloor(BaseModel):
    earliest_ship: date | None
    reasons: list[str]


def earliest_sensible_ship(warranty: WarrantyTerms | None, rules: StorageRules, energization: date,
                           transit: Duration | None = None, min_warranty_months: int = 12) -> ShipFloor:
    """Earliest ship date that neither burns warranty nor crosses the first storage threshold.

    - Warranty: with "whichever first" shipment clocks, shipping before
      energization + min coverage - clock months cuts coverage after energization.
    - Storage: arriving earlier than the shortest inspection threshold before
      energization triggers that inspection.
    """
    floors: list[tuple[date, str]] = []
    if warranty and warranty.rule is WarrantyRule.FIRST:
        target = add_months(energization, min_warranty_months)
        for c in warranty.clocks:
            if c.starts in (WarrantyStart.SHIPMENT, WarrantyStart.SALE):
                floors.append((add_months(target, -c.months),
                               f"keeps {min_warranty_months} months of warranty after energization "
                               f"({c.months} months after {c.starts.value})"))
    if rules.inspection_thresholds:
        t = min(rules.inspection_thresholds, key=lambda x: _CAL.shift(date(2000, 1, 1), x.stored_longer_than.low,
                                                                      x.stored_longer_than.unit))
        arrive = _CAL.shift(energization, -t.stored_longer_than.low, t.stored_longer_than.unit)
        ship = _CAL.shift(arrive, -transit.high, transit.unit) if transit else arrive
        floors.append((ship, f"avoids '{t.action}' (stored longer than {t.stored_longer_than.describe()})"))
    if not floors:
        return ShipFloor(earliest_ship=None, reasons=["no warranty or storage rule limits early shipment"])
    latest = max(d for d, _ in floors)
    return ShipFloor(earliest_ship=latest, reasons=[why for d, why in floors if d == latest])

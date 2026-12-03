"""Holdover tests built on rules from public documents:

- ABB terms: warranty ends 12 months after installation or 18 months after shipment, whichever first.
- EnerSys PowerSafe OPzV: refresh charge every 12 months at 20 C, 6 months at 30 C, 3 months at 40 C.
- Schneider SureSeT: stored 6-12 months -> basic preventive maintenance; over 12 months -> manufacturer check-up.
"""

from datetime import date

import pytest

from leadline.holdover import (
    HoldoverItem, InspectionThreshold, PeriodicTask, Rates, RefreshBand, Severity, StorageConditions,
    StorageRules, WarrantyClock, WarrantyRule, WarrantyStart, WarrantyTerms, run_holdover, simulate_delay,
)
from leadline.workdays import Duration

ABB_WARRANTY = WarrantyTerms(rule=WarrantyRule.FIRST, clocks=[
    WarrantyClock(months=12, starts=WarrantyStart.INSTALLATION),
    WarrantyClock(months=18, starts=WarrantyStart.SHIPMENT),
])
OPZV_REFRESH = [
    RefreshBand(max_temp_c=20, interval=Duration.of(12, "months")),
    RefreshBand(max_temp_c=30, interval=Duration.of(6, "months")),
    RefreshBand(max_temp_c=40, interval=Duration.of(3, "months")),
]
SURESET_THRESHOLDS = [
    InspectionThreshold(stored_longer_than=Duration.of(6, "months"), action="Basic preventive maintenance"),
    InspectionThreshold(stored_longer_than=Duration.of(12, "months"), action="Full manufacturer check-up"),
]


def ups(**kw) -> HoldoverItem:
    fields = dict(
        tag="UPS-01", equipment="UPS with VRLA battery strings",
        ship_date=date(2027, 3, 1), on_site_date=date(2027, 3, 15), energization_date=date(2027, 9, 1),
        warranty=ABB_WARRANTY,
        rules=StorageRules(battery_refresh=OPZV_REFRESH, inspection_thresholds=SURESET_THRESHOLDS),
        storage=StorageConditions(avg_temp_c=25),
    )
    return HoldoverItem(**(fields | kw))


def test_on_schedule_item_is_fine():
    r = run_holdover(ups())
    assert r.warranty.expires == date(2028, 9, 1)
    assert not r.warranty.lapses_before_energization
    assert r.warranty.months_covered_after_energization == 12.0
    assert r.warranty.earliest_ship_for_full_coverage == date(2027, 3, 1)
    assert r.refresh_charges == []           # first refresh due 2027-09-01, the energization day itself
    assert r.thresholds_crossed == []
    assert r.severity is Severity.OK
    assert r.actions == []


def test_four_month_slip_burns_warranty_and_triggers_work():
    r = run_holdover(ups(energization_date=date(2028, 1, 1)))
    # Shipment clock now decides: 2027-03-01 + 18 months.
    assert r.warranty.expires == date(2028, 9, 1)
    assert r.warranty.deciding_clock == "18 months after shipment"
    assert r.warranty.months_covered_after_energization == 8.0
    assert r.refresh_charges == [date(2027, 9, 1)]   # 25 C -> 6-month band
    assert any("Basic preventive maintenance" in t for t in r.thresholds_crossed)
    assert any("hold at factory or defer shipment" in a for a in r.actions)
    assert r.severity is Severity.WATCH


def test_long_slip_lapses_warranty_before_energization():
    r = run_holdover(ups(energization_date=date(2028, 10, 1)))
    assert r.warranty.lapses_before_energization
    assert r.severity is Severity.ACTION
    assert len(r.thresholds_crossed) == 2
    assert any("before energization" in a for a in r.actions)


def test_refresh_interval_follows_storage_temperature():
    cold = run_holdover(ups(energization_date=date(2028, 9, 1), storage=StorageConditions(avg_temp_c=18)))
    hot = run_holdover(ups(energization_date=date(2028, 9, 1), storage=StorageConditions(avg_temp_c=38)))
    assert cold.refresh_charges == [date(2028, 3, 1)]                 # every 12 months
    assert len(hot.refresh_charges) == 5  # every 3 months; the 6th falls on energization day itself
    assert hot.refresh_charges[0] == date(2027, 6, 1)


def test_temperature_above_table_needs_a_person():
    r = run_holdover(ups(storage=StorageConditions(avg_temp_c=45)))
    assert r.needs_human_review
    assert r.severity is Severity.ACTION
    assert "above every temperature" in r.condition_violations[0]


def test_whichever_is_later_rule():
    later = WarrantyTerms(rule=WarrantyRule.LATER, clocks=[
        WarrantyClock(months=12, starts=WarrantyStart.SALE),
        WarrantyClock(months=12, starts=WarrantyStart.INSTALLATION),
    ])
    r = run_holdover(ups(warranty=later, energization_date=date(2028, 1, 1)))
    assert r.warranty.expires == date(2029, 1, 1)
    assert r.warranty.earliest_ship_for_full_coverage is None


def test_costs_only_from_given_rates():
    unpriced = run_holdover(ups(energization_date=date(2028, 1, 1)))
    assert unpriced.cost_usd is None
    assert any("refresh" in u for u in unpriced.unpriced)
    priced = run_holdover(ups(energization_date=date(2028, 1, 1),
                              rates=Rates(refresh_charge_usd=1500, battery_strings=2, storage_usd_per_month=1000)))
    # 1 refresh x 2 strings x 1500 + 9.6 months x 1000
    assert priced.cost_usd == pytest.approx(3000 + 9.6 * 1000)


def test_preservation_plan_is_dated_and_sorted():
    rules = StorageRules(battery_refresh=OPZV_REFRESH, inspection_thresholds=SURESET_THRESHOLDS,
                         space_heaters_required=True, heater_watts_per_section=200,
                         periodic_tasks=[PeriodicTask(every=Duration.of(6, "months"),
                                                      action="Insulation resistance test")])
    r = run_holdover(ups(rules=rules, energization_date=date(2028, 6, 1)))
    dues = [t.due for t in r.preservation_plan]
    assert dues == sorted(dues)
    assert r.preservation_plan[0].action.startswith("Energize space heaters")
    assert "200 W per section" in r.preservation_plan[0].action
    assert sum(t.action == "Insulation resistance test" for t in r.preservation_plan) == 2


def test_condition_violations():
    rules = StorageRules(max_temp_c=40, min_temp_c=0, max_humidity_pct=75)
    r = run_holdover(ups(rules=rules, storage=StorageConditions(avg_temp_c=25, max_humidity_pct=90)))
    assert r.condition_violations == ["Storage humidity up to 90.0% exceeds the manual's 75.0%."]
    assert r.severity is Severity.ACTION


def test_delay_simulator_shows_the_cliff():
    rows = simulate_delay(ups(), [0, 4, 13])
    assert [r.severity for r in rows] == [Severity.OK, Severity.WATCH, Severity.ACTION]
    assert [r.warranty_lapses for r in rows] == [False, False, True]
    assert rows[1].months_covered_after_energization == 8.0
    assert rows[2].refresh_charges == 3  # 2027-09-01, 2028-03-01, 2028-09-01


def test_bad_dates_are_refused():
    with pytest.raises(ValueError):
        run_holdover(ups(on_site_date=date(2027, 2, 1)))

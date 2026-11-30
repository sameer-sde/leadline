"""Deterministic date arithmetic: calendar days, working days, weeks, months.

The model never does date math. It extracts durations ("12 to 14 weeks",
"10 working days"); this module turns them into dates.
"""

from __future__ import annotations

import calendar as _cal
from datetime import date, timedelta
from enum import Enum

from pydantic import BaseModel, Field, model_validator


class Unit(str, Enum):
    DAYS = "days"                  # calendar days
    WORKING_DAYS = "working_days"  # Mon-Fri, excluding holidays
    WEEKS = "weeks"                # calendar weeks (7 days)
    MONTHS = "months"              # calendar months


class Duration(BaseModel):
    """A duration, possibly a range: "12 to 14 weeks" -> low=12, high=14."""

    low: float = Field(ge=0)
    high: float = Field(ge=0)
    unit: Unit

    @model_validator(mode="after")
    def _ordered(self) -> "Duration":
        if self.high < self.low:
            raise ValueError(f"range is reversed: {self.low} to {self.high}")
        return self

    @classmethod
    def of(cls, value: float, unit: Unit | str) -> "Duration":
        return cls(low=value, high=value, unit=Unit(unit))

    @classmethod
    def between(cls, low: float, high: float, unit: Unit | str) -> "Duration":
        return cls(low=low, high=high, unit=Unit(unit))

    @property
    def is_range(self) -> bool:
        return self.low != self.high

    def describe(self) -> str:
        if self.is_range:
            return f"{_fmt(self.low)}-{_fmt(self.high)} {unit_label(self.unit, 2)}"
        return f"{_fmt(self.low)} {unit_label(self.unit, self.low)}"


def _fmt(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"


def unit_label(unit: Unit, amount: float) -> str:
    """'weeks' / 'week', 'working days' / 'working day'."""
    label = unit.value.replace("_", " ")
    return label[:-1] if amount == 1 else label


def describe_amount(amount: float, unit: Unit) -> str:
    return f"{_fmt(amount)} {unit_label(unit, amount)}"


class WorkCalendar(BaseModel):
    """Mon-Fri working week plus project holidays."""

    holidays: frozenset[date] = frozenset()

    def is_working_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def add_working_days(self, d: date, n: int) -> date:
        """Date that is `n` working days after `d` (n may be negative)."""
        step = 1 if n >= 0 else -1
        remaining = abs(n)
        while remaining:
            d += timedelta(days=step)
            if self.is_working_day(d):
                remaining -= 1
        return d

    def previous_working_day(self, d: date) -> date:
        """`d` itself if it's a working day, otherwise the working day before it."""
        while not self.is_working_day(d):
            d -= timedelta(days=1)
        return d

    def shift(self, d: date, amount: float, unit: Unit) -> date:
        """Move `d` by `amount` units (negative moves backwards)."""
        if unit is Unit.DAYS:
            return d + timedelta(days=round(amount))
        if unit is Unit.WEEKS:
            return d + timedelta(days=round(amount * 7))
        if unit is Unit.WORKING_DAYS:
            if not float(amount).is_integer():
                raise ValueError(f"working days must be whole numbers, got {amount}")
            return self.add_working_days(d, int(amount))
        if unit is Unit.MONTHS:
            if not float(amount).is_integer():
                raise ValueError(f"months must be whole numbers, got {amount}")
            return add_months(d, int(amount))
        raise ValueError(unit)


def add_months(d: date, n: int) -> date:
    """Calendar months; clamps to month end (Jan 31 + 1 month = Feb 28/29)."""
    month_index = d.month - 1 + n
    year, month = d.year + month_index // 12, month_index % 12 + 1
    day = min(d.day, _cal.monthrange(year, month)[1])
    return date(year, month, day)

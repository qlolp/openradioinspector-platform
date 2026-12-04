"""Расчёт частоты, длительности и памяти IQ-записи по профилям оператора."""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Iterable

REASON_NO_REQUIREMENTS = "Профиль записи не выбран"
REASON_RATE = "Для выбранного профиля нужна более высокая частота дискретизации"
REASON_LENGTH = "В доступную память не помещается нужная длительность записи"


@dataclass(frozen=True)
class IqRequirement:
    """Требования к IQ-данным для одного цифрового стандарта."""

    standard: str
    min_sample_rate_hz: float
    min_duration_s: float
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "standard": self.standard,
            "min_sample_rate_hz": self.min_sample_rate_hz,
            "min_duration_s": self.min_duration_s,
            "note": self.note,
        }


# Прикладные декодеры передают проверенные требования явно, по одному стандарту.
# Пустой кортеж означает: цифровые декодеры не заявлены. UI читает /capabilities
# и не показывает режим как доступный без профиля прибора. Крипторасшифровка
# трафика сюда не входит — только оценка частоты/длительности/памяти записи.
IQ_REQUIREMENTS: tuple[IqRequirement, ...] = ()


@dataclass
class IqStandardVerdict:
    """Результат проверки требований одного стандарта."""

    standard: str
    allowed: bool
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "standard": self.standard,
            "allowed": self.allowed,
            "reason": self.reason,
        }


@dataclass
class IqPlan:
    """План записи и демодуляции IQ по набору стандартов."""

    required_rate_hz: float = 0.0
    required_duration_s: float = 0.0
    required_words: float = 0.0
    allowed_duration_s: float = 0.0
    allowed_rate_hz: float = 0.0
    possible: bool = False
    reason: str = ""
    standards: list[IqStandardVerdict] = field(default_factory=list)

    @property
    def allowed_standards(self) -> list[str]:
        """Стандарты, анализ которых возможен при данных параметрах прибора."""
        return [item.standard for item in self.standards if item.allowed]

    @property
    def rejected_standards(self) -> list[str]:
        """Стандарты, анализ которых невозможен."""
        return [item.standard for item in self.standards if not item.allowed]

    def as_dict(self) -> dict:
        return {
            "required_rate_hz": self.required_rate_hz,
            "required_duration_s": self.required_duration_s,
            "required_words": self.required_words,
            "allowed_duration_s": self.allowed_duration_s,
            "allowed_rate_hz": self.allowed_rate_hz,
            "possible": self.possible,
            "reason": self.reason,
            "standards": [item.as_dict() for item in self.standards],
        }


def plan_iq_analysis(
    requirements: list[IqRequirement],
    sample_rate_hz: float,
    memory_words: float,
    resample: bool = True,
) -> IqPlan:
    """Рассчитывает возможность анализа цифровых сигналов.

    ``sample_rate_hz`` — частота дискретизации, доступная на приборе;
    ``memory_words`` — объём памяти прибора для записи IQ в словах;
    ``resample`` — выполнять ли ресемплинг к требуемой частоте, когда
    прибор даёт большую частоту дискретизации.
    """
    plan = IqPlan()
    if not requirements:
        plan.reason = REASON_NO_REQUIREMENTS
        return plan

    plan.required_rate_hz = max(item.min_sample_rate_hz for item in requirements)
    plan.required_duration_s = max(item.min_duration_s for item in requirements)
    plan.required_words = plan.required_rate_hz * plan.required_duration_s
    plan.allowed_rate_hz = sample_rate_hz

    if sample_rate_hz < plan.required_rate_hz:
        plan.reason = REASON_RATE
        plan.standards = [
            IqStandardVerdict(item.standard, False, REASON_RATE)
            for item in requirements
        ]
        return plan

    effective_rate = plan.required_rate_hz if resample else sample_rate_hz
    plan.allowed_rate_hz = effective_rate

    available_duration = memory_words / effective_rate if effective_rate else 0.0
    plan.allowed_duration_s = min(available_duration, plan.required_duration_s)

    for item in requirements:
        if item.min_sample_rate_hz > sample_rate_hz:
            plan.standards.append(
                IqStandardVerdict(item.standard, False, REASON_RATE)
            )
        elif item.min_duration_s > plan.allowed_duration_s + 1e-9:
            plan.standards.append(
                IqStandardVerdict(item.standard, False, REASON_LENGTH)
            )
        else:
            plan.standards.append(IqStandardVerdict(item.standard, True))

    plan.possible = any(item.allowed for item in plan.standards)
    if not plan.possible:
        plan.reason = REASON_LENGTH
    return plan


def requirements_for(standards: list[str], profiles: Iterable[IqRequirement] | None = None) -> list[IqRequirement]:
    """Ищет имена в заданном наборе профилей без учёта регистра."""
    wanted = {name.strip().casefold() for name in standards if name.strip()}
    available = IQ_REQUIREMENTS if profiles is None else profiles
    return [item for item in available if item.standard.casefold() in wanted]


def format_plan(plan: IqPlan) -> str:
    """Текстовое представление плана записи IQ."""
    lines = [
        f"Требуемая частота дискретизации: {plan.required_rate_hz / 1e3:.1f} кГц",
        f"Требуемая длительность записи: {plan.required_duration_s:.3f} с",
        f"Требуемый объём памяти: {plan.required_words / 1e6:.3f} млн слов IQ",
        f"Допустимая длительность записи: {plan.allowed_duration_s:.3f} с",
    ]
    for item in plan.standards:
        mark = "+" if item.allowed else "-"
        suffix = f" ({item.reason})" if item.reason else ""
        lines.append(f"  {mark} {item.standard}{suffix}")
    return "\n".join(lines)

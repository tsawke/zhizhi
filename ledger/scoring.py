from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from .models import Audit, Award, Claim, Membership, Notice, Policy, Task, Term


DAILY = {Task.CHECKIN, Task.STUDY, Task.ENGLISH}
A = DAILY | {Task.GROUP, Task.KEY, Task.NOTE, Task.UPGRADE}
B = {Task.SERVICE, Task.RESOURCE, Task.LEADER}
LEARNING = DAILY | {Task.GROUP, Task.KEY}
DOUBLE_REVIEW = {Task.KEY, Task.NOTE, Task.UPGRADE, *B}
CREDITED = Claim.State.CREDITED
DEFAULT = {
    "points": {
        Task.CHECKIN: 1, Task.STUDY: 1, Task.ENGLISH: 1, Task.GROUP: 3, Task.KEY: 6,
        Task.NOTE: 5, Task.UPGRADE: 1, Task.SERVICE: 1, Task.RESOURCE: 3, Task.LEADER: 2,
        Task.SPORT: 1, Task.GENERAL: 2, Task.BONUS: 1,
    },
    "term_max": {"A": 120, "B": 60, "C": 20},
    "daily_learning": 1, "weekly_learning": 3, "weekly_group": 2, "term_notes": 2,
    "monthly_upgrade": 2, "term_upgrade": 8, "weekly_service": 4, "term_resource": 5,
    "monthly_leader": 2, "term_leader": 8, "weekly_sport": 1, "term_sport": 8,
    "monthly_general": 4, "term_bonus": 2,
}


def category(task):
    return "A" if task in A else "B" if task in B else "C"


def monday(day):
    return day - timedelta(days=day.weekday())


def month_key(day):
    return day.replace(day=1)


def current_term():
    today = timezone.localdate()
    return Term.objects.filter(start__lte=today).first() or Term.objects.first()


def membership(person, term, day=None):
    day = day or timezone.localdate()
    return person.memberships.filter(term=term, starts__lte=day).filter(
        Q(ends__isnull=True) | Q(ends__gt=day)
    ).select_related("group").first()


def eligible(group, day):
    return group.memberships.filter(starts__lte=day).filter(
        Q(ends__isnull=True) | Q(ends__gt=day)
    ).exclude(
        pk__in=group.memberships.filter(pauses__starts__lte=day).filter(
            Q(pauses__ends__isnull=True) | Q(pauses__ends__gt=day)
        ).values("pk")
    )


def record(actor, action, obj, **data):
    Audit.objects.create(actor=actor, action=action, object_key=f"{obj._meta.model_name}:{obj.pk}", data=data)


def notify(pk, title, url=""):
    Notice.objects.create(person_id=pk, title=title[:160], url=url)


def applicable(day, policies):
    for policy in policies:
        if policy.effective <= day:
            return policy
    raise ValidationError("该日期没有已发布的积分规则。")


def parameters(policy):
    changes = policy.parameters
    return {
        **DEFAULT, **changes,
        "points": {**DEFAULT["points"], **changes.get("points", {})},
        "term_max": {**DEFAULT["term_max"], **changes.get("term_max", {})},
    }


def nominal(claim, params):
    if claim.activity_id:
        return claim.activity.points
    base = params["points"][claim.task]
    return (claim.minutes // 30) * base if claim.task == Task.SERVICE else base


@dataclass(frozen=True)
class Entry:
    claim: int
    person: int
    policy: int
    category: str
    expected: int
    actual: int
    explanation: str


def entries_for(term, candidates=(), excluded=()):
    policies = list(Policy.objects.all())
    claims = list(Claim.objects.filter(term=term).filter(
        Q(state=CREDITED) | Q(id__in=candidates)
    ).exclude(id__in=excluded).select_related("activity", "original_claim").prefetch_related("attendance"))
    upgrades = defaultdict(list)
    bases = []
    for claim in claims:
        if claim.task == Task.UPGRADE:
            upgrades[claim.original_claim_id].append(claim)
        else:
            bases.append(claim)
    bases.sort(key=lambda c: (c.day, c.at or time.max, c.event_code, c.pk))
    totals = Counter()
    used = Counter()
    result = []

    def award(claim, person_id, original=None):
        policy = applicable(claim.day, policies)
        params = parameters(policy)
        task = claim.task
        cat = category(task)
        expected = nominal(claim, params)
        actual = expected
        week = monday(claim.day)
        month = month_key(claim.day)
        count_limits = []
        point_limits = []
        explanation = ""

        def quota(name, slot):
            return (person_id, name, slot), params[name]

        if task in DAILY:
            count_limits = [quota("daily_learning", claim.day), quota("weekly_learning", week)]
        elif task == Task.GROUP:
            count_limits = [quota("weekly_group", week)]
        elif task == Task.NOTE:
            count_limits = [quota("term_notes", None)]
        elif task == Task.UPGRADE:
            point_limits = [quota("monthly_upgrade", month), quota("term_upgrade", None)]
            if not original or original.actual == 0:
                actual, explanation = 0, "原记录未计分"
        elif task == Task.SERVICE:
            point_limits = [quota("weekly_service", week)]
        elif task == Task.RESOURCE:
            count_limits = [quota("term_resource", None)]
        elif task == Task.LEADER:
            point_limits = [quota("monthly_leader", month), quota("term_leader", None)]
        elif task == Task.SPORT:
            count_limits = [quota("weekly_sport", week), quota("term_sport", None)]
        elif task == Task.GENERAL:
            point_limits = [quota("monthly_general", month)]
        elif task == Task.BONUS:
            count_limits = [quota("term_bonus", None)]

        event_key = (person_id, "event", task, claim.event_code.casefold()) if claim.event_code else None
        if event_key and used[event_key] and task != Task.UPGRADE:
            actual, explanation = 0, "同一编号已记录"
        if any(used[key] >= limit for key, limit in count_limits):
            actual, explanation = 0, "达到计分次数上限"
        for key, limit in point_limits:
            balance = max(0, limit - used[key])
            if actual > balance:
                actual, explanation = balance, "达到任务额度"
        balance = max(0, params["term_max"][cat] - totals[(person_id, cat)])
        if actual > balance:
            actual, explanation = balance, f"达到 {cat} 类学期上限"
        if not actual and not explanation:
            explanation = "不足最小计分时长"
        if actual:
            totals[(person_id, cat)] += actual
            for key, _ in count_limits:
                used[key] += 1
            for key, _ in point_limits:
                used[key] += actual
        if event_key:
            used[event_key] += 1
        entry = Entry(claim.pk, person_id, policy.pk, cat, expected, actual, explanation)
        result.append(entry)
        return entry

    for claim in bases:
        recipients = [a.person_id for a in claim.attendance.all()] if claim.task == Task.GROUP else [claim.owner_id]
        for person_id in sorted(recipients):
            earned = award(claim, person_id)
            related = [
                upgrade for upgrade in upgrades.get(claim.pk, [])
                if upgrade.owner_id == person_id
            ]
            related.sort(key=lambda item: item.pk)
            if related:
                award(related[0], person_id, earned)
    return result


def award_delta(term, planned):
    original = {
        (item.claim_id, item.person_id): item.actual
        for item in Award.objects.filter(term=term)
    }
    calculated = {(item.claim, item.person): item.actual for item in planned}
    return [
        {"claim": key[0], "person": key[1], "before": value, "after": calculated.get(key, 0)}
        for key, value in original.items() if calculated.get(key) != value
    ]


def write_awards(term, planned):
    existing = {(item.claim_id, item.person_id): item for item in Award.objects.filter(term=term)}
    keep = set()
    added = []
    changed = []
    for item in planned:
        key = (item.claim, item.person)
        keep.add(key)
        values = {
            "policy_id": item.policy, "category": item.category, "expected": item.expected,
            "actual": item.actual, "explanation": item.explanation,
        }
        if row := existing.get(key):
            if any(getattr(row, name) != value for name, value in values.items()):
                for name, value in values.items():
                    setattr(row, name, value)
                changed.append(row)
        else:
            added.append(Award(claim_id=item.claim, person_id=item.person, term=term, **values))
    if changed:
        Award.objects.bulk_update(changed, ["policy", "category", "expected", "actual", "explanation"])
    if added:
        Award.objects.bulk_create(added)
    stale = [row.pk for key, row in existing.items() if key not in keep]
    if stale:
        Award.objects.filter(pk__in=stale).delete()


def can_review(actor, claim):
    if actor.role == "member" or actor.pk == claim.owner_id:
        return False
    if claim.task == Task.GROUP and claim.group_id:
        if claim.attendance.filter(person=actor).exists():
            return False
        for day in {claim.day, timezone.localdate()}:
            member = membership(actor, claim.term, day)
            if member and member.group_id == claim.group_id:
                return False
    if claim.activity_id:
        if claim.entered_by_id == actor.pk and actor.role != "manager":
            return False
        for day in {claim.day, timezone.localdate()}:
            reviewer = membership(actor, claim.term, day)
            participant = membership(claim.owner, claim.term, day)
            if reviewer and participant and reviewer.group_id == participant.group_id:
                return False
    return True


def authorized_record(user, claim, manage_mode=False):
    if user.pk == claim.owner_id:
        return True
    if manage_mode and (user.pk in (claim.assigned_id, claim.first_id, claim.second_id) or user.role == "manager"):
        return can_review(user, claim)
    return (
        claim.task == Task.GROUP and claim.state == CREDITED and claim.group_id
        and claim.group.memberships.filter(person=user, starts__lte=timezone.localdate())
        .filter(Q(ends__isnull=True) | Q(ends__gt=timezone.localdate())).exists()
    )


def award_totals(term, person):
    totals = {"A": 0, "B": 0, "C": 0}
    if term:
        for cat, value in Award.objects.filter(term=term, person=person).values_list("category", "actual"):
            totals[cat] += value
    return totals


def group_month(group, month):
    weeks = [
        item.week for item in group.regular_weeks.filter(approved=True, enabled=True).select_related("week")
        if month_key(item.week.monday + timedelta(days=6)) == month
    ]
    if not weeks:
        return None
    members = list(group.memberships.prefetch_related("pauses"))
    term = group.term
    active_days = {}
    for member in members:
        active_days[member.pk] = [
            day for week in weeks for offset in range(7)
            if str(offset + 1) in week.weekdays
            and term.start <= (day := week.monday + timedelta(days=offset)) <= term.end
            and member.starts <= day and (not member.ends or day < member.ends)
            and not any(p.starts <= day and (not p.ends or day < p.ends) for p in member.pauses.all())
        ]
    learning = defaultdict(set)
    all_awards = Award.objects.filter(term=term, claim__task__in=LEARNING)
    for person_id, day in all_awards.values_list("person_id", "claim__day"):
        learning[person_id].add(day)
    nominated = {
        monday(claim.day): claim
        for claim in group.claims.filter(state=CREDITED, task=Task.GROUP, representative=True)
        .order_by("day", "id").prefetch_related("attendance")
    }
    denominator = Fraction(0)
    participation = Fraction(0)
    habits = Fraction(0)
    qualifying = 0
    for week in weeks:
        days = {
            week.monday + timedelta(days=int(number) - 1)
            for number in week.weekdays if number in "1234567"
            and term.start <= week.monday + timedelta(days=int(number) - 1) <= term.end
        }
        if not days:
            continue
        nominated_claim = nominated.get(week.monday)
        present = set()
        if nominated_claim and nominated_claim.day in days and 50 <= nominated_claim.minutes <= 100 and nominated_claim.body:
            eligible_people = {
                member.person_id for member in members if nominated_claim.day in active_days[member.pk]
            }
            present = {item.person_id for item in nominated_claim.attendance.all()} & eligible_people
            if len(present) >= max(2, (len(eligible_people) + 1) // 2):
                qualifying += 1
        for member in members:
            member_days = set(active_days[member.pk]) & days
            if not member_days:
                continue
            weight = Fraction(len(member_days), len(days))
            observed = len(learning[member.person_id] & member_days)
            denominator += weight
            participation += weight if member.person_id in present else 0
            habits += weight * min(Fraction(observed) / (2 * weight), 1)

    if not denominator:
        return None
    r = participation / denominator
    w = Fraction(qualifying, len(weeks))
    l = habits / denominator
    f = int(group.reports.filter(month=month, accepted=True, permission=True).exclude(result="").exists())
    score = 40 * r + 30 * w + 20 * l + 10 * f
    final = (Decimal(score.numerator) / Decimal(score.denominator)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"r": round(float(r) * 100, 2), "w": round(float(w) * 100, 2), "l": round(float(l) * 100, 2), "f": f, "score": final, "weeks": len(weeks)}

import json
from datetime import datetime, time, timedelta

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ledger.identity import issue_token
from ledger.models import (
    SUPER_ADMIN_SEAT_LIMIT, Activity, Claim, GroupWeek, IdentityRequest, Membership, Person,
    Policy, Seat, StudyGroup, TeachingWeek, Term,
)
from ledger.scoring import entries_for, monday, write_awards


class Command(BaseCommand):
    help = "Initialize rule baseline, super administrator seats, optional synthetic data, and a one-use invitation."

    def add_arguments(self, parser):
        parser.add_argument("--demo", action="store_true")
        parser.add_argument("--invite", choices=["reviewer", "student", "manager2", "manager3"])

    @transaction.atomic
    def handle(self, *args, **options):
        today = timezone.localdate()
        Policy.objects.get_or_create(
            label="4.0 初始规则", defaults={"effective": today.replace(year=today.year - 1, month=9, day=1),
                                             "note": "以第四版实施计划书和平台设置要求 v1.0 为基线。补交按平台设置要求。"},
        )
        for i in range(1, SUPER_ADMIN_SEAT_LIMIT + 1):
            Seat.objects.get_or_create(number=i)
        central, created = Person.objects.get_or_create(
            username=Person.SITE_OWNER_USERNAME, defaults={"first_name": "Owner", "role": "manager", "password": make_password(None)},
        )
        if created:
            Seat.objects.filter(number=1, holder__isnull=True).update(holder=central)
        if options["demo"]:
            self.synthetic(today)
        elif options["invite"]:
            raise CommandError("Synthetic invitations are available only with --demo.")
        who = options["invite"]
        if not who:
            return
        identity = {
            "reviewer": ("TEST-REVIEW", "演示审核员", "reviewer", None),
            "student": ("TEST-01", "演示成员甲", "member", None),
            "manager2": ("TEST-MANAGER2", "演示超管乙", "manager", 2),
            "manager3": ("TEST-MANAGER3", "演示超管丙", "manager", 3),
        }
        username, label, role, number = identity[who]
        person, new = Person.objects.get_or_create(username=username, defaults={"first_name": label, "role": role})
        if new:
            person.set_unusable_password()
            person.save(update_fields=["password"])
        elif person.role != role:
            raise CommandError("The account already has a different role.")
        if number:
            seat = Seat.objects.select_for_update().get(number=number)
            if seat.holder_id not in (None, person.pk):
                raise CommandError("That seat is occupied by another account.")
            seat.holder = person
            seat.save(update_fields=["holder"])
        row = IdentityRequest.objects.create(
            kind=IdentityRequest.Kind.INVITE, identifier=username, name=label, person=person,
        )
        token = issue_token(row)
        self.stdout.write(json.dumps({"identifier": username, "reference": row.reference, "token": token,
                                      "expires": row.expires.isoformat()}, ensure_ascii=True))

    def synthetic(self, today):
        if Term.objects.exists():
            return
        lower = monday(today) - timedelta(days=28)
        upper = today + timedelta(days=42)
        term = Term.objects.create(name="2026–2027 第一学期（验收）", academic_year="2026–2027", start=lower, end=upper,
                                   cutoff=timezone.make_aware(datetime.combine(upper + timedelta(days=3), time(23, 59))))
        members = []
        for suffix, label in enumerate("甲乙丙丁", start=1):
            members.append(Person.objects.create(username=f"TEST-{suffix:02}", first_name=f"演示成员{label}",
                                                 grade="验收", password=make_password(None)))
        group = StudyGroup.objects.create(term=term, title="海棠学习小组", topic="数学复习与学习方法",
                                           leader=members[0], delegate=members[1], state="active", recruiting=False)
        for person in members:
            Membership.objects.create(term=term, group=group, person=person, starts=lower)
        cursor = lower
        while cursor <= upper:
            week = TeachingWeek.objects.create(term=term, monday=cursor)
            GroupWeek.objects.create(group=group, week=week, approved=True, enabled=True)
            cursor += timedelta(days=7)
        common = Claim.objects.create(term=term, owner=members[0], group=group, task="group", day=today - timedelta(days=1),
                                      title="微积分习题讨论", event_code="TEST-G01", place="学习活动室",
                                      minutes=60, representative=True, body="共同核对两道例题的解题过程。",
                                      state=Claim.State.CREDITED)
        common.attendee.set(members[:3])
        Claim.objects.create(term=term, owner=members[0], task="checkin", title="线性代数复盘",
                             body="归纳基变换的计算步骤。", day=today - timedelta(days=2), state=Claim.State.CREDITED)
        Claim.objects.create(term=term, owner=members[0], task="note", title="例题整理稿",
                             body="演示用的投稿证明。", day=today - timedelta(days=1), state=Claim.State.OPEN)
        group.announcements.create(author=members[0], title="共学记录已更新", content="可在小组页核对出席与本月计分。")
        Activity.objects.create(term=term, code="TEST-A01", title="学习经验分享会", day=today + timedelta(days=6),
                                category="A", points=6, requirements="完成全程签到并提交现场小结。", created_by=members[0])
        write_awards(term, entries_for(term))

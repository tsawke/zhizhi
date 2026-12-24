import secrets
import uuid
from pathlib import Path

from django.contrib.auth.models import AbstractUser
from django.conf import settings
from django.db import models
from django.db.models import Q


class Person(AbstractUser):
    SITE_OWNER_USERNAME = settings.ZHIZHI_OWNER_USERNAME

    class Role(models.TextChoices):
        MEMBER = "member", "参与者"
        REVIEWER = "reviewer", "普通管理员"
        MANAGER = "manager", "超级管理员"

    role = models.CharField(max_length=12, choices=Role, default=Role.MEMBER)
    grade = models.CharField("年级", max_length=16, blank=True)
    major = models.CharField("专业或意向专业", max_length=80, blank=True)

    @property
    def label(self):
        return self.get_full_name() or self.username

    def __str__(self):
        return self.label


class Term(models.Model):
    name = models.CharField("学期名称", max_length=48, unique=True)
    academic_year = models.CharField("学年", max_length=16)
    start = models.DateField("开始日期")
    end = models.DateField("结束日期")
    cutoff = models.DateTimeField("补交截止")
    locked = models.BooleanField(default=False)
    snapshots = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-start"]
        constraints = [models.CheckConstraint(condition=Q(end__gte=models.F("start")), name="term_order")]

    def __str__(self):
        return self.name


class Policy(models.Model):
    label = models.CharField("版本号", max_length=30, unique=True)
    effective = models.DateField("生效日期", unique=True)
    note = models.TextField("变更说明")
    parameters = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-effective"]

    def __str__(self):
        return self.label


class StudyGroup(models.Model):
    class State(models.TextChoices):
        DRAFT = "draft", "组队中"
        PENDING = "pending", "待成立审核"
        ACTIVE = "active", "已成立"

    term = models.ForeignKey(Term, on_delete=models.PROTECT, related_name="groups")
    title = models.CharField("小组名称", max_length=45)
    topic = models.CharField("主题或主要课程", max_length=100)
    description = models.TextField("小组简介", max_length=500, blank=True)
    leader = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="led_groups")
    delegate = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="delegated_groups", null=True, blank=True)
    state = models.CharField(max_length=8, choices=State, default=State.DRAFT)
    recruiting = models.BooleanField("正在招募", default=True)
    candidates = models.ManyToManyField(Person, related_name="candidate_groups", blank=True)

    class Meta:
        ordering = ["title", "id"]
        constraints = [models.UniqueConstraint(fields=["term", "title"], name="unique_group_term_name")]

    def __str__(self):
        return self.title


class Membership(models.Model):
    term = models.ForeignKey(Term, on_delete=models.PROTECT)
    group = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, related_name="memberships")
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="memberships")
    starts = models.DateField()
    ends = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["term", "person"], condition=Q(ends__isnull=True), name="one_open_membership"),
            models.CheckConstraint(condition=Q(ends__isnull=True) | Q(ends__gte=models.F("starts")), name="member_interval"),
        ]


class Pause(models.Model):
    membership = models.ForeignKey(Membership, on_delete=models.PROTECT, related_name="pauses")
    starts = models.DateField()
    ends = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["membership"], condition=Q(ends__isnull=True), name="one_open_pause")]


class GroupRequest(models.Model):
    class Kind(models.TextChoices):
        JOIN = "join", "加入小组"
        MOVE = "move", "换组"
        PAUSE = "pause", "暂停参与"
        RESUME = "resume", "恢复参与"
        LEADER = "leader", "组长转让"

    class State(models.TextChoices):
        OPEN = "open", "待处理"
        DONE = "done", "已通过"
        CLOSED = "closed", "已关闭"

    kind = models.CharField(max_length=8, choices=Kind)
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="group_requests")
    origin = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, null=True, blank=True, related_name="outgoing")
    target = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, related_name="incoming")
    assignee = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="handoffs")
    reason = models.CharField("说明", max_length=300, blank=True)
    state = models.CharField(max_length=8, choices=State, default=State.OPEN)
    stage = models.PositiveSmallIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created", "id"]
        constraints = [
            models.UniqueConstraint(fields=["kind", "person", "target"], condition=Q(state="open"), name="one_group_request"),
        ]


class TeachingWeek(models.Model):
    term = models.ForeignKey(Term, on_delete=models.PROTECT, related_name="weeks")
    monday = models.DateField("周一日期")
    weekdays = models.CharField("开放日", max_length=7, default="1234567", help_text="1–7 对应周一至周日。")

    class Meta:
        ordering = ["monday"]
        constraints = [models.UniqueConstraint(fields=["term", "monday"], name="one_calendar_week")]


class GroupWeek(models.Model):
    group = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, related_name="regular_weeks")
    week = models.ForeignKey(TeachingWeek, on_delete=models.PROTECT)
    approved = models.BooleanField(default=False)
    enabled = models.BooleanField(default=True)
    requested_enabled = models.BooleanField(null=True, blank=True)
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["group", "week"], name="one_group_week")]


class Activity(models.Model):
    term = models.ForeignKey(Term, on_delete=models.PROTECT, related_name="activities")
    code = models.CharField("活动编号", max_length=48)
    title = models.CharField("活动名称", max_length=90)
    day = models.DateField("活动日期")
    category = models.CharField("计分类别", max_length=1, choices=[("A", "A · 重点项目"), ("C", "C · 一般书院活动")])
    points = models.PositiveSmallIntegerField("积分")
    requirements = models.TextField("完成条件", max_length=1000)
    created_by = models.ForeignKey(Person, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-day", "code"]
        constraints = [models.UniqueConstraint(fields=["term", "code"], name="one_activity_code")]

    def __str__(self):
        return self.title


class Task(models.TextChoices):
    CHECKIN = "checkin", "日常学习打卡"
    STUDY = "study", "个人自习"
    ENGLISH = "english", "英语学习"
    GROUP = "group", "小组共学"
    KEY = "key", "学委会重点项目"
    NOTE = "note", "笔记或资料投稿"
    UPGRADE = "upgrade", "学习专项升级"
    SERVICE = "service", "答疑、分享、值守或活动服务"
    RESOURCE = "resource", "被采用的独立资源"
    LEADER = "leader", "学习组长或导师小组长工作"
    SPORT = "sport", "自律运动"
    GENERAL = "general", "一般书院活动"
    BONUS = "bonus", "彩蛋任务"


class Claim(models.Model):
    class State(models.TextChoices):
        DRAFT = "draft", "草稿"
        OPEN = "open", "待审核"
        SECOND = "second", "待复核"
        RETURNED = "returned", "退回修改"
        CREDITED = "credited", "已入账"
        RECOMPUTE = "recompute", "待重算确认"
        CLOSED = "closed", "已关闭"
        VOID = "void", "已撤销"

    term = models.ForeignKey(Term, on_delete=models.PROTECT, related_name="claims")
    owner = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="claims")
    group = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, null=True, blank=True, related_name="claims")
    activity = models.ForeignKey(Activity, on_delete=models.PROTECT, null=True, blank=True, related_name="claims")
    original_claim = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="upgrades")
    task = models.CharField("任务", max_length=12, choices=Task)
    title = models.CharField("主题", max_length=100)
    body = models.TextField("说明与成果", max_length=2400, blank=True)
    url = models.URLField("证明链接", blank=True)
    event_code = models.CharField("场次编号", max_length=48, blank=True)
    place = models.CharField("地点或线上方式", max_length=120, blank=True)
    day = models.DateField("完成日期")
    at = models.TimeField("开始时间", null=True, blank=True)
    minutes = models.PositiveSmallIntegerField("有效分钟", default=0)
    representative = models.BooleanField("指定为该周团队计分场次", default=False)
    attendee = models.ManyToManyField(Person, through="Attendance", related_name="attended_claims")
    state = models.CharField(max_length=12, choices=State, default=State.DRAFT)
    assigned = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="assigned_claims")
    first = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="first_reviews")
    second = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="second_reviews")
    entered_by = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="entered_claims")
    submitted = models.JSONField(default=dict, blank=True)
    client_key = models.UUIDField(null=True, blank=True, unique=True)
    decision = models.TextField(blank=True, max_length=1200)
    updated = models.DateTimeField(auto_now=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-day", "-id"]
        indexes = [models.Index(fields=["term", "state"]), models.Index(fields=["owner", "term"])]
        constraints = [
            models.UniqueConstraint(fields=["activity", "owner"], condition=Q(activity__isnull=False), name="one_activity_attendance"),
        ]

    def __str__(self):
        return self.title


class Attendance(models.Model):
    claim = models.ForeignKey(Claim, on_delete=models.PROTECT, related_name="attendance")
    person = models.ForeignKey(Person, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["claim", "person"], name="one_claim_attendee")]


def attachment_path(instance, filename):
    return f"{instance.claim.term_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}"


class Attachment(models.Model):
    claim = models.ForeignKey(Claim, on_delete=models.PROTECT, related_name="attachments")
    file = models.FileField(upload_to=attachment_path)
    name = models.CharField(max_length=150)
    size = models.PositiveIntegerField()
    created = models.DateTimeField(auto_now_add=True)
    cleared = models.DateTimeField(null=True, blank=True)


class Award(models.Model):
    claim = models.ForeignKey(Claim, on_delete=models.PROTECT, related_name="awards")
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="awards")
    term = models.ForeignKey(Term, on_delete=models.PROTECT, related_name="awards")
    policy = models.ForeignKey(Policy, on_delete=models.PROTECT)
    category = models.CharField(max_length=1)
    expected = models.PositiveSmallIntegerField()
    actual = models.PositiveSmallIntegerField()
    explanation = models.CharField(max_length=150, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["claim", "person"], name="one_award")]
        indexes = [models.Index(fields=["person", "term"])]


class Correction(models.Model):
    claim = models.ForeignKey(Claim, on_delete=models.PROTECT, related_name="changes")
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="correction_requests")
    reason = models.TextField("原因", max_length=500)
    result = models.CharField(max_length=400, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    resolved = models.DateTimeField(null=True, blank=True)


class Announcement(models.Model):
    group = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, related_name="announcements")
    author = models.ForeignKey(Person, on_delete=models.PROTECT)
    title = models.CharField("标题", max_length=75)
    content = models.TextField("正文", max_length=1200)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]


class MonthlyReport(models.Model):
    group = models.ForeignKey(StudyGroup, on_delete=models.PROTECT, related_name="reports")
    author = models.ForeignKey(Person, on_delete=models.PROTECT)
    month = models.DateField("归属月份")
    body = models.TextField("共学情况、困难和下月安排", max_length=2400)
    result = models.TextField("精选成果说明", blank=True, max_length=1500)
    result_author = models.CharField("成果作者", max_length=100, blank=True)
    url = models.URLField("成果链接", blank=True)
    permission = models.BooleanField("作者已同意向登录参与者共享成果", default=False)
    accepted = models.BooleanField(default=False)
    note = models.CharField("审核说明", max_length=300, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["group", "month"], name="one_monthly_report")]


def random_reference():
    return secrets.token_hex(12)


class IdentityRequest(models.Model):
    class Kind(models.TextChoices):
        ENROLL = "enroll", "申请开通"
        RECOVER = "recover", "找回密码"
        INVITE = "invite", "初始邀请"
        SETUP = "setup", "直接设密"

    class State(models.TextChoices):
        OPEN = "open", "待核验"
        ISSUED = "issued", "核验完成"
        USED = "used", "已完成"
        REJECTED = "rejected", "已关闭"

    reference = models.CharField(max_length=24, default=random_reference, unique=True, editable=False)
    kind = models.CharField(max_length=8, choices=Kind)
    identifier = models.CharField("学号", max_length=30)
    name = models.CharField("姓名", max_length=50)
    grade = models.CharField("年级", max_length=16, blank=True)
    major = models.CharField("专业或意向专业", max_length=80, blank=True)
    person = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True)
    authorized_by = models.ForeignKey(
        Person, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    authorized_role = models.CharField(max_length=12, choices=Person.Role, blank=True, db_default="")
    state = models.CharField(max_length=8, choices=State, default=State.OPEN)
    secret_hash = models.CharField(max_length=180, blank=True)
    expires = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["identifier", "state"])]


class RegistrationInvite(models.Model):
    class Role(models.TextChoices):
        MEMBER = Person.Role.MEMBER, "普通用户"
        REVIEWER = Person.Role.REVIEWER, "普通管理员"
        MANAGER = Person.Role.MANAGER, "超级管理员"

    reference = models.CharField(max_length=24, default=random_reference, unique=True, editable=False)
    created_by = models.ForeignKey(Person, on_delete=models.PROTECT)
    secret_hash = models.CharField(max_length=180)
    expires = models.DateTimeField()
    created = models.DateTimeField(auto_now_add=True)
    used = models.DateTimeField(null=True, blank=True)
    revoked = models.DateTimeField(null=True, blank=True)
    application = models.OneToOneField(IdentityRequest, null=True, blank=True, on_delete=models.PROTECT)
    role = models.CharField(max_length=12, choices=Role, default=Role.MEMBER)

    class Meta:
        ordering = ["-created", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(role__in=["member", "reviewer", "manager"]), name="invited_account_role")
        ]

    @property
    def status(self):
        from django.utils import timezone

        if self.used:
            return "已使用"
        if self.revoked:
            return "已撤销"
        if self.expires <= timezone.now():
            return "已到期"
        return "可用"


class Roster(models.Model):
    identifier = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=50)
    grade = models.CharField(max_length=16)
    role = models.CharField(max_length=12, choices=Person.Role, default=Person.Role.MEMBER)
    major = models.CharField(max_length=80, blank=True)


class Notice(models.Model):
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="notices")
    title = models.CharField(max_length=160)
    url = models.CharField(max_length=180, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    read = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created", "-id"]


SUPER_ADMIN_SEAT_LIMIT = 5


class Seat(models.Model):
    number = models.PositiveSmallIntegerField(unique=True)
    holder = models.OneToOneField(Person, null=True, blank=True, on_delete=models.PROTECT, related_name="seat")

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(number__gte=1, number__lte=SUPER_ADMIN_SEAT_LIMIT), name="super_admin_seat_number")]


class Handoff(models.Model):
    seat = models.ForeignKey(Seat, on_delete=models.PROTECT)
    outgoing = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="handoffs_out")
    incoming = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="handoffs_in")
    approver = models.ForeignKey(Person, null=True, blank=True, on_delete=models.PROTECT, related_name="handoffs_approved")
    created = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True, blank=True)


class Audit(models.Model):
    actor = models.ForeignKey(Person, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=45)
    object_key = models.CharField(max_length=80)
    data = models.JSONField(default=dict)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created", "-id"]


class Throttle(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    expires = models.DateTimeField()

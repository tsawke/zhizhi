import json
from datetime import date, timedelta
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from openpyxl import Workbook, load_workbook

from .account_roles import assignable_roles, manageable_accounts, set_account_role
from .forms import DateInput, DateTimeInput, normalized_id
from .identity import issue_setup_link, staff_only, super_only
from .models import (
    Attachment, Audit, Award, Claim, Correction, Membership, Person,
    Policy, Roster, Seat, StudyGroup, TeachingWeek, Term,
)
from .scoring import DEFAULT, current_term, group_month, month_key, record


class TermForm(forms.ModelForm):
    class Meta:
        model = Term
        fields = ("name", "academic_year", "start", "end", "cutoff")
        labels = {"name": "学期名称", "academic_year": "学年", "start": "开始日期",
                  "end": "结束日期", "cutoff": "补交截止"}
        widgets = {"start": DateInput, "end": DateInput, "cutoff": DateTimeInput}

    def clean(self):
        values = super().clean()
        start, end, cutoff = (values.get(key) for key in ("start", "end", "cutoff"))
        if start and end and start > end:
            self.add_error("end", "结束日期须不早于开始日期。")
        if end and cutoff and timezone.localtime(cutoff).date() < end:
            self.add_error("cutoff", "补交截止不得早于学期结束日期。")
        if start and end and Term.objects.filter(start__lte=end, end__gte=start).exclude(pk=self.instance.pk).exists():
            self.add_error("start", "该日期范围与现有学期重叠。")
        return values


class PolicyForm(forms.ModelForm):
    parameters = forms.CharField(label="计分参数", widget=forms.Textarea(attrs={"rows": 12}), required=False,
                                 help_text="JSON 对象。省略值沿用第四版基线。")
    effective = forms.DateField(label="生效日期", widget=DateInput)

    class Meta:
        model = Policy
        fields = ("label", "effective", "note", "parameters")

    def clean_parameters(self):
        try:
            values = json.loads(self.cleaned_data["parameters"] or "{}")
            if not isinstance(values, dict):
                raise ValueError
            for key, value in values.items():
                default = DEFAULT[key]
                if isinstance(default, dict):
                    if not isinstance(value, dict):
                        raise ValueError
                    if any(k not in default or type(v) is not int or not 0 <= v <= 400 for k, v in value.items()):
                        raise ValueError
                elif type(value) is not int or not 0 <= value <= 400:
                    raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise ValidationError("请填写有效参数。只接受已知字段及 0–400 的整数。") from exc
        return values

    def clean_effective(self):
        value = self.cleaned_data["effective"]
        if value <= timezone.localdate() or Policy.objects.filter(effective__gte=value).exists():
            raise ValidationError("请选择未来日期，并晚于最新已发布版本。")
        return value


@super_only
def management(request):
    return render(request, "ledger/management.html", {
        "terms": Term.objects.all(), "rules": Policy.objects.all(), "seats": Seat.objects.select_related("holder"),
        "audit": Audit.objects.select_related("actor").only("id", "actor__username", "actor__first_name", "action", "object_key", "created")[:40],
    })


@super_only
@require_http_methods(["GET", "POST"])
def term_form(request, pk=None):
    term = get_object_or_404(Term, pk=pk, locked=False) if pk else None
    form = TermForm(request.POST or None, instance=term)
    if term:
        for name in ("start", "end", "academic_year"):
            form.fields[name].disabled = True
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            if term:
                locked = Term.objects.select_for_update().get(pk=term.pk)
                if locked.locked:
                    raise PermissionDenied
            row = form.save()
            record(request.user, "更新学期" if term else "新建学期", row, cutoff=row.cutoff.isoformat())
        messages.success(request, "学期配置已保存。")
        return redirect("management")
    return render(request, "ledger/form.html", {"title": "调整补交截止" if term else "新建学期", "form": form, "button": "保存学期"})


@super_only
@require_http_methods(["GET", "POST"])
def publish_policy(request):
    form = PolicyForm(request.POST or None, initial={"parameters": json.dumps(DEFAULT, ensure_ascii=False, indent=2)})
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                row = form.save()
                record(request.user, "发布规则版本", row, effective=row.effective.isoformat())
        except IntegrityError:
            form.add_error(None, "此版本或生效日期已存在。")
        else:
            messages.success(request, "新版本已发布，将按生效日期启用。")
            return redirect("management")
    return render(request, "ledger/form.html", {"title": "发布规则版本", "form": form,
                   "button": "发布版本", "description": "既有版本保留。新规则按活动完成日期适用。"})


@super_only
@require_http_methods(["GET", "POST"])
def calendar(request, pk):
    term = get_object_or_404(Term, pk=pk)
    if request.method == "POST":
        try:
            day = date.fromisoformat(request.POST.get("monday", ""))
            weekdays = "".join(sorted(set(request.POST.get("weekdays", ""))))
            if day.weekday() or not (term.start - timedelta(days=6) <= day <= term.end):
                raise ValidationError("日期须为与本学期相交的一周的周一。")
            if set(weekdays) - set("1234567"):
                raise ValidationError("开放日只可填写 1 至 7。")
            reason = request.POST.get("reason", "").strip()[:300]
            with transaction.atomic():
                term = Term.objects.select_for_update().get(pk=term.pk)
                if term.locked or (day <= timezone.localdate() and not reason):
                    raise ValidationError("已锁定学期不可改动。调整已经开始的周须说明原因。")
                prior = term.weeks.filter(monday=day).first()
                row, _ = TeachingWeek.objects.update_or_create(term=term, monday=day, defaults={"weekdays": weekdays})
                record(request.user, "更新统计日历", row, before=prior.weekdays if prior else None, after=weekdays, reason=reason)
                messages.success(request, "统计日历已更新。")
        except (ValueError, ValidationError) as exc:
            messages.error(request, " ".join(exc.messages) if isinstance(exc, ValidationError) else "请输入有效日期。")
    return render(request, "ledger/calendar.html", {"term": term})


@super_only
@require_POST
def close_term(request, pk):
    action = request.POST.get("action")
    reason = request.POST.get("reason", "").strip()[:300]
    try:
        with transaction.atomic():
            term = get_object_or_404(Term.objects.select_for_update(), pk=pk)
            if not reason:
                raise ValidationError("请填写操作原因。")
            if action == "open" and term.locked:
                term.locked = False
            elif action == "close" and not term.locked:
                pending = term.claims.filter(state__in=["open", "second", "recompute", "returned"]).exists()
                corrections = Correction.objects.filter(claim__term=term, resolved__isnull=True).exists()
                if pending or corrections:
                    raise ValidationError("仍有待审、退回修改或更正中的记录。")
                if timezone.now() < term.cutoff + timedelta(days=7):
                    raise ValidationError("须完成补交截止后的 7 日核对期。")
                ledger = list(Award.objects.filter(term=term).values("person_id", "claim_id", "actual", "expected", "category", "policy_id"))
                groups = []
                months = sorted({month_key(w.monday + timedelta(days=6)) for w in term.weeks.all()})
                for group in term.groups.filter(state="active"):
                    for month in months:
                        if rating := group_month(group, month):
                            groups.append({"group": group.pk, "month": month.isoformat(), **rating, "score": str(rating["score"])})
                term.snapshots = [*term.snapshots, {"at": timezone.now().isoformat(), "actor": request.user.pk,
                                                    "reason": reason, "ledger": ledger, "groups": groups}]
                term.locked = True
            else:
                raise ValidationError("此操作不适用当前状态。")
            term.save(update_fields=["locked", "snapshots"])
            record(request.user, "结算学期" if term.locked else "重新开放更正", term, reason=reason)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, "学期状态已更新。")
    return redirect("management")


def parse_roster(file):
    headers = ["学号", "姓名", "年级", "角色", "专业"]
    if file.size > 2 * 1024**2 or not file.name.lower().endswith(".xlsx"):
        raise ValidationError("请上传不超过 2 MB 的 XLSX 名单。")
    try:
        with ZipFile(file) as archive:
            if sum(item.file_size for item in archive.infolist()) > 16 * 1024**2:
                raise ValidationError("名单解压后过大。")
        file.seek(0)
        workbook = load_workbook(file, read_only=True, data_only=False)
        try:
            rows = workbook.active.iter_rows(min_col=1, max_col=5, max_row=201, values_only=True)
            actual = list(next(rows, ()))
            if actual[:4] != headers[:4] or actual[4:] not in ([None], headers[4:]):
                raise ValidationError("首行依次填写学号、姓名、年级、角色、专业。")
            data = []
            seen = set()
            for i, (identifier, name, grade, role, major) in enumerate(rows, start=2):
                if all(value is None for value in (identifier, name, grade, role, major)):
                    continue
                if not isinstance(identifier, str):
                    raise ValidationError(f"第 {i} 行的学号必须是文本单元格。")
                identifier = normalized_id(identifier)
                if identifier in seen:
                    raise ValidationError(f"第 {i} 行包含重复学号。")
                name, grade, major = str(name or "").strip(), str(grade or "").strip(), str(major or "").strip()
                roles = {"参与者": "member", "普通管理员": "reviewer", "超级管理员": "manager"}
                if not name or len(name) > 50 or not grade or len(grade) > 16 or role not in roles or len(major) > 80:
                    raise ValidationError(f"第 {i} 行的姓名、年级、角色或专业有误。")
                seen.add(identifier)
                data.append({"identifier": identifier, "name": name, "grade": grade, "role": roles[role], "major": major})
            if not data or workbook.active.max_row and workbook.active.max_row > 201:
                raise ValidationError("名单每次须包含 1 至 200 条记录。")
            return data
        finally:
            workbook.close()
    except (BadZipFile, OSError, ValueError, KeyError, AttributeError) as exc:
        raise ValidationError("无法读取 XLSX 名单。") from exc


@super_only
@require_http_methods(["GET", "POST"])
def roster_import(request):
    data = []
    if request.method == "POST":
        try:
            if request.POST.get("action") == "commit":
                data = request.session.pop("roster_preview", [])
                if not data:
                    raise ValidationError("请先上传并预览名单。")
                added = 0
                with transaction.atomic():
                    for value in data:
                        if Person.objects.filter(username=value["identifier"]).exists():
                            continue
                        row, new = Roster.objects.get_or_create(identifier=value["identifier"], defaults=value)
                        if new:
                            record(request.user, "导入核验参考名单", row)
                            added += 1
                messages.success(request, f"已写入 {added} 条核验参考，原记录保留。")
                return redirect("management")
            file = request.FILES.get("file")
            if not file:
                raise ValidationError("请先选择名单文件。")
            data = parse_roster(file)
            request.session["roster_preview"] = data
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
    return render(request, "ledger/roster.html", {"rows": data})


@staff_only
@never_cache
@require_http_methods(["GET", "POST"])
def roles(request):
    allowed = assignable_roles(request.user)
    choices = [(role, label) for role, label in Person.Role.choices if role in allowed]
    query = (request.POST if request.method == "POST" else request.GET).get("q", "").strip()[:80]
    setup_link = ""
    setup_person = None
    if request.method == "POST":
        identifier = request.POST.get("identifier", "")
        try:
            if request.POST.get("action") == "setup":
                row, code = issue_setup_link(request.user, identifier)
                setup_link = request.build_absolute_uri(reverse("set_password")) + "#" + code
                setup_person = row.person
            else:
                status = request.POST.get("is_active")
                if status not in (None, "yes", "no"):
                    raise ValidationError("请选择有效的登录权限。")
                target = set_account_role(
                    request.user, identifier, request.POST.get("role"),
                    is_active=None if status is None else status == "yes",
                )
                messages.success(request, f"{target.label}的账号权限已保存。")
                return redirect(reverse("roles", query={"q": query} if query else None))
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
    accounts = manageable_accounts(request.user)
    if query:
        accounts = accounts.filter(
            Q(username__icontains=query) | Q(first_name__icontains=query) | Q(last_name__icontains=query)
        )
    accounts = list(accounts.order_by("username")[:51])
    return render(request, "ledger/roles.html", {
        "seats": Seat.objects.select_related("holder").order_by("number") if Person.Role.MANAGER in allowed else (),
        "role_choices": choices, "query": query, "accounts": accounts[:50], "more_accounts": len(accounts) > 50,
        "setup_link": setup_link, "setup_person": setup_person,
    })


def append_safe(sheet, values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


@super_only
@require_http_methods(["GET", "POST"])
def exports(request):
    if request.method == "GET":
        return render(request, "ledger/exports.html", {"terms": Term.objects.all(),
                     "groups": StudyGroup.objects.filter(state="active").select_related("term")})
    selection = request.POST.get("kind")
    term = get_object_or_404(Term, pk=request.POST.get("term"))
    person = request.POST.get("person", "").strip().upper()[:30]
    group = None
    month = None
    if request.POST.get("month"):
        try:
            month = date.fromisoformat(request.POST["month"] + "-01")
        except ValueError as exc:
            raise ValidationError("无效月份。") from exc
    if request.POST.get("group"):
        group = get_object_or_404(StudyGroup, pk=request.POST["group"], term=term, state="active")
    output = Workbook()
    meta = output.active
    meta.title = "统计口径"
    append_safe(meta, ["学期", term.name])
    append_safe(meta, ["导出时间", timezone.localtime().isoformat()])
    append_safe(meta, ["规则版本", ", ".join(Policy.objects.filter(effective__lte=term.end).values_list("label", flat=True))])
    append_safe(meta, ["月份", month.isoformat()[:7] if month else "全学期"])
    append_safe(meta, ["小组", group.title if group else "全部"])
    if selection == "people":
        rows = Award.objects.filter(term=term).select_related("person", "claim", "policy").order_by("person__username", "claim__day", "pk")
        if person:
            rows = rows.filter(person__username=person)
        if group:
            rows = rows.filter(person_id__in=group.memberships.filter(ends__isnull=True).values("person_id"))
            append_safe(meta, ["小组筛选", "按当前成员归属筛选个人账单"])
        if month:
            rows = rows.filter(claim__day__year=month.year, claim__day__month=month.month)
        detail = output.create_sheet("个人明细")
        total = output.create_sheet("分类汇总")
        append_safe(detail, ["学号", "姓名", "活动日期", "任务", "主题", "分类", "原始分", "实际分", "原因", "规则版本"])
        append_safe(total, ["学号", "姓名", "A", "B", "C", "总分"])
        totals = {}
        for row in rows:
            user = row.person
            numbers = totals.setdefault((user.username, user.label), {"A": 0, "B": 0, "C": 0})
            numbers[row.category] += row.actual
            append_safe(detail, [user.username, user.label, row.claim.day, row.claim.get_task_display(),
                                 row.claim.title, row.category, row.expected, row.actual, row.explanation, row.policy.label])
        for key, numbers in totals.items():
            append_safe(total, [*key, *numbers.values(), sum(numbers.values())])
    elif selection == "groups":
        base = term.groups.filter(state="active")
        selection_groups = base.filter(pk=group.pk) if group else base
        roster = output.create_sheet("成员")
        participation = output.create_sheet("共学出席")
        scores = output.create_sheet("月度评分")
        append_safe(roster, ["小组", "学号", "姓名", "生效日期", "退出日期（当日起不含）"])
        append_safe(participation, ["小组", "场次编号", "完成日期", "学号", "姓名", "指定场次"])
        append_safe(scores, ["小组", "月", "R (%)", "W (%)", "L (%)", "F", "S", "适用周数"])
        months = [month] if month else sorted({month_key(w.monday + timedelta(days=6)) for w in term.weeks.all()})
        for item in selection_groups:
            for member in item.memberships.select_related("person"):
                append_safe(roster, [item.title, member.person.username, member.person.label, member.starts, member.ends])
            rows = item.claims.filter(state=Claim.State.CREDITED, task="group").prefetch_related("attendance__person")
            if month:
                rows = rows.filter(day__year=month.year, day__month=month.month)
            for claim in rows:
                for row in claim.attendance.all():
                    append_safe(participation, [item.title, claim.event_code, claim.day, row.person.username, row.person.label, claim.representative])
            for period in months:
                if score := group_month(item, period):
                    append_safe(scores, [item.title, period.isoformat()[:7], score["r"], score["w"], score["l"],
                                      score["f"], score["score"], score["weeks"]])
    else:
        raise PermissionDenied
    record(request.user, "导出统计数据", term, scope=selection, month=month.isoformat() if month else "", group=group.pk if group else None)
    for sheet in output:
        for column in sheet.columns:
            width = max((len(str(cell.value)) for cell in column if cell.value is not None), default=10)
            sheet.column_dimensions[column[0].column_letter].width = min(45, max(12, 1.2 * width))
        sheet.freeze_panes = "A2"
    buffer = BytesIO()
    output.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="zhizhi-{selection}-{term.pk}.xlsx"'
    return response

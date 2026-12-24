from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .forms import AnnouncementForm, GroupForm, ReportForm
from .identity import staff_only, super_only
from .models import Claim, GroupRequest, GroupWeek, Membership, MonthlyReport, Pause, Person, StudyGroup, TeachingWeek, Term
from .scoring import award_totals, current_term, eligible, group_month, membership, month_key, notify, record

G = StudyGroup.State
K = GroupRequest.Kind
S = GroupRequest.State


def group_url(group):
    return reverse("group", args=[group.pk])


def group_for(terms, group, person):
    if not terms:
        return False
    row = membership(person, terms)
    return row and row.group_id == group.pk


def monthly_from(request, group=None):
    today = timezone.localdate()
    term = group.term if group else current_term()
    latest = min(today, term.end) if term else today
    param = request.GET.get("month")
    if param:
        try:
            candidate = date.fromisoformat(param + "-01")
            if term and month_key(term.start) <= candidate <= month_key(term.end + timedelta(days=6)):
                return candidate
        except ValueError:
            pass
    return month_key(latest)


@login_required
@require_http_methods(["GET", "POST"])
def groups(request):
    term = current_term()
    own = membership(request.user, term) if term else None
    form = GroupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if not term or term.locked or timezone.localdate() < term.start or timezone.localdate() > term.end:
            form.add_error(None, "当前没有开放的组队学期。")
        else:
            try:
                with transaction.atomic():
                    term = Term.objects.select_for_update().get(pk=term.pk)
                    if term.locked or membership(request.user, term) or term.groups.filter(leader=request.user).exists():
                        raise ValidationError("已有主学习小组或本学期已创建小组。")
                    group = form.save(commit=False)
                    group.term = term
                    group.leader = request.user
                    group.save()
                    group.candidates.add(request.user)
                    record(request.user, "创建小组草稿", group)
                    return redirect("group", pk=group.pk)
            except (IntegrityError, ValidationError):
                form.add_error(None, "已有小组、小组名称已占用，或本学期已锁定。")
    public = []
    personal_requests = []
    drafts = []
    month = monthly_from(request)
    if term:
        for group in term.groups.filter(state=G.ACTIVE):
            public.append({"group": group, "count": group.memberships.filter(ends__isnull=True).count(),
                           "rating": group_month(group, month)})
        drafts = term.groups.exclude(state=G.ACTIVE).filter(recruiting=True)
        personal_requests = request.user.group_requests.filter(target__term=term).select_related("target", "origin")[:20]
    return render(request, "ledger/groups.html", {
        "term": term, "own": own, "public": public, "month": month, "drafts": drafts,
        "personal_requests": personal_requests, "form": form if term and not own else None,
    })


@login_required
def group_detail(request, pk):
    group = get_object_or_404(StudyGroup.objects.select_related("term", "leader", "delegate"), pk=pk)
    own = group_for(group.term, group, request.user)
    lead = request.user.pk == group.leader_id
    manage = own and request.user.pk in (group.leader_id, group.delegate_id)
    candidacy = group.candidates.filter(pk=request.user.pk).exists()
    if group.state != G.ACTIVE and not (lead or candidacy or group.recruiting):
        raise PermissionDenied
    visible_team = own or lead
    roster = []
    if visible_team:
        people = (
            [item.person for item in group.memberships.filter(ends__isnull=True).select_related("person")]
            if group.state == G.ACTIVE else list(group.candidates.all())
        )
        present = set(eligible(group, timezone.localdate()).values_list("person_id", flat=True))
        for person in people:
            scores = award_totals(group.term, person)
            roster.append({
                "user": person,
                "role": "组长" if person.pk == group.leader_id else "联络备份" if person.pk == group.delegate_id else "成员",
                "paused": group.state == G.ACTIVE and person.pk not in present,
                "total": sum(scores.values()),
                "attendance": person.attended_claims.filter(group=group, state=Claim.State.CREDITED).count() if lead else None,
                "submissions": person.claims.filter(term=group.term).exclude(state=Claim.State.DRAFT).count() if lead else None,
            })
    month = monthly_from(request, group)
    own_term = membership(request.user, group.term)
    active = group.state == G.ACTIVE
    pending = []
    if lead:
        pending = list(GroupRequest.objects.filter(
            target=group, state=S.OPEN, kind__in=[K.JOIN, K.PAUSE, K.RESUME]
        ).select_related("person"))
        pending += [
            item for item in GroupRequest.objects.filter(state=S.OPEN, kind=K.MOVE)
            .filter(origin=group, stage=0).select_related("person", "target")
        ]
        pending += list(GroupRequest.objects.filter(target=group, state=S.OPEN, kind=K.MOVE, stage=1).select_related("person"))
    pending += list(GroupRequest.objects.filter(target=group, state=S.OPEN, kind=K.LEADER, assignee=request.user))
    return render(request, "ledger/group.html", {
        "group": group, "own": own, "lead": lead, "manage": manage, "candidacy": candidacy,
        "active": active, "roster": roster, "pending": pending, "month": month, "rating": group_month(group, month),
        "combined": sum(person["total"] for person in roster) if active and own else None,
        "own_term": own_term, "paused": own and own_term.pauses.filter(ends__isnull=True).exists(),
        "announcements": group.announcements.all()[:20] if own else [],
        "sessions": group.claims.filter(state=Claim.State.CREDITED, task="group")[:15] if own else [],
        "weeks": group.term.weeks.all() if manage else [],
        "regular_weeks": group.regular_weeks.select_related("week").order_by("week__monday") if own else [],
        "reports": (group.reports.order_by("-month") if own else group.reports.filter(accepted=True, permission=True).exclude(result=""))[:12],
        "count": group.memberships.filter(ends__isnull=True).count() if active else group.candidates.count(),
        "announcement_form": AnnouncementForm(prefix="notice") if manage else None,
        "report_form": ReportForm(prefix="report", initial={"month": month}) if manage else None,
    })


def require_group_open(term):
    if term.locked or not term.start <= timezone.localdate() <= term.end:
        raise ValidationError("当前学期组务已关闭。")


def group_intent(actor, group, action, reason, recipient=""):
    term = group.term
    require_group_open(term)
    existing = membership(actor, term)
    day = timezone.localdate()
    if action == "apply":
        if not group.recruiting or group.state == G.PENDING or (existing and existing.group_id == group.pk):
            raise ValidationError("该小组暂不可申请加入。")
        if existing and group.state != G.ACTIVE:
            raise ValidationError("换组只可选择已成立的小组。")
        kind = K.MOVE if existing else K.JOIN
        if existing and existing.group.leader_id == actor.pk:
            raise ValidationError("组长换组前，请先完成组长转让。")
        row, created = GroupRequest.objects.get_or_create(
            kind=kind, person=actor, target=group, state=S.OPEN,
            defaults={"origin": existing.group if existing else None, "reason": reason},
        )
        if created:
            record(actor, "发起组务申请", row)
            notify(existing.group.leader_id if existing else group.leader_id, "收到新的入组或换组申请。", group_url(existing.group if existing else group))
    elif action == "constitute":
        if actor.pk != group.leader_id or group.state != G.DRAFT:
            raise PermissionDenied
        if group.candidates.count() < 4 or group.candidates.count() > 8:
            if not reason:
                raise ValidationError("人数超出常规范围，请说明申请例外的原因。")
        group.state = G.PENDING
        group.save(update_fields=["state"])
        record(actor, "提交小组成立", group, reason=reason)
    elif action in ("pause", "resume"):
        if not existing or existing.group_id != group.pk:
            raise PermissionDenied
        paused = existing.pauses.filter(ends__isnull=True).exists()
        if (action == "pause") == paused:
            raise ValidationError("目前的参与状态不适用此操作。")
        row, _ = GroupRequest.objects.get_or_create(
            kind=K.PAUSE if action == "pause" else K.RESUME, person=actor, target=group, state=S.OPEN,
            defaults={"reason": reason},
        )
        record(actor, "发起参与状态申请", row)
        notify(group.leader_id, "你有一项待处理的参与状态申请。", group_url(group))
    elif action in ("delegate", "transfer"):
        if actor.pk != group.leader_id or group.state != G.ACTIVE:
            raise PermissionDenied
        target = Person.objects.filter(username=recipient.upper(), memberships__group=group,
                                       memberships__ends__isnull=True, is_active=True).exclude(pk=actor.pk).first()
        if not target:
            raise ValidationError("请选择其他在组成员。")
        if action == "delegate":
            old = group.delegate_id
            group.delegate = target
            group.save(update_fields=["delegate"])
            record(actor, "指定联络备份", group, before=old, after=target.pk, date=day.isoformat())
        else:
            row, created = GroupRequest.objects.get_or_create(kind=K.LEADER, target=group, person=actor, state=S.OPEN,
                                                              defaults={"assignee": target, "reason": reason})
            if not created and row.assignee_id != target.pk:
                raise ValidationError("已有待接受的组长转让。")
            record(actor, "发起组长转让", row)
        notify(target.pk, "你有一项小组职务安排。", group_url(group))
    else:
        raise ValidationError("无效的组务操作。")


@login_required
@require_POST
def intent(request, pk):
    group = get_object_or_404(StudyGroup, pk=pk)
    action = request.POST.get("action", "")
    reason = request.POST.get("reason", "").strip()[:300]
    try:
        with transaction.atomic():
            term = Term.objects.select_for_update().get(pk=group.term_id)
            group = StudyGroup.objects.select_for_update().get(pk=pk)
            group.term = term
            group_intent(request.user, group, action, reason, request.POST.get("recipient", "").strip()[:30])
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, "组务操作已保存。")
    return redirect("group", pk=pk)


def activate_membership(person, group, today, current=None):
    if current:
        current.ends = today
        current.save(update_fields=["ends"])
        current.pauses.filter(ends__isnull=True).update(ends=today)
        if current.group.delegate_id == person.pk:
            StudyGroup.objects.filter(pk=current.group_id).update(delegate=None)
    return Membership.objects.create(person=person, group=group, term=group.term, starts=today)


def request_step(actor, item, accept, manager=False):
    today = timezone.localdate()
    term = item.target.term
    require_group_open(term)
    target = item.target
    origin = item.origin
    kind = item.kind
    if kind == K.LEADER:
        if item.assignee_id != actor.pk or target.leader_id != item.person_id:
            raise PermissionDenied
    elif item.stage == 2:
        if not manager or actor.pk == item.person_id or group_for(term, target, actor) or (origin and group_for(term, origin, actor)):
            raise PermissionDenied
    else:
        assigned = origin.leader_id if kind == K.MOVE and item.stage == 0 else target.leader_id
        if actor.pk != assigned:
            raise PermissionDenied
    if not accept:
        item.state = S.CLOSED
    elif kind == K.LEADER:
        if not group_for(term, target, actor):
            raise ValidationError("接任者已不在组。")
        target.leader = actor
        if target.delegate_id == actor.pk:
            target.delegate = None
        target.save(update_fields=["leader", "delegate"])
        item.state = S.DONE
    elif kind in (K.PAUSE, K.RESUME):
        current = membership(item.person, term)
        if not current or current.group_id != target.pk:
            raise ValidationError("组员当前归属已变化。")
        pause = current.pauses.filter(ends__isnull=True).first()
        if kind == K.PAUSE and not pause:
            Pause.objects.create(membership=current, starts=today)
        elif kind == K.RESUME and pause:
            pause.ends = today
            pause.save(update_fields=["ends"])
        item.state = S.DONE
    elif kind == K.MOVE and item.stage == 0:
        item.stage = 1
        notify(target.leader_id, "收到待确认的换组申请。", group_url(target))
    else:
        current = membership(item.person, term)
        if kind == K.JOIN and current or kind == K.MOVE and (not current or current.group_id != origin.pk or origin.leader_id == item.person_id):
            raise ValidationError("申请人的组籍已变化，请重新办理。")
        if target.state == G.DRAFT and kind == K.JOIN:
            target.candidates.add(item.person)
            item.state = S.DONE
        elif target.state != G.ACTIVE:
            raise ValidationError("目标小组尚未成立。")
        elif not manager and (target.memberships.filter(ends__isnull=True).count() >= 8 or
                               current and origin.memberships.filter(ends__isnull=True).count() <= 4):
            item.stage = 2
        else:
            activate_membership(item.person, target, today, current)
            item.state = S.DONE
    item.save(update_fields=["state", "stage"])
    record(actor, "处理组务申请", item, stage=item.stage, state=item.state, date=today.isoformat())
    notify(item.person_id, f"{item.get_kind_display()} · {item.get_state_display()}", group_url(target))


@login_required
@require_POST
def group_request_step(request, pk):
    base = get_object_or_404(GroupRequest.objects.select_related("target"), pk=pk)
    try:
        with transaction.atomic():
            term = Term.objects.select_for_update().get(pk=base.target.term_id)
            row = get_object_or_404(GroupRequest.objects.select_for_update(), pk=pk, state=S.OPEN)
            row.target.term = term
            request_step(request.user, row, request.POST.get("action") == "approve",
                         manager=request.user.role == "manager" and request.session.get("mode") == "manage")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, "申请处理完成。")
    return redirect("group_admin" if request.session.get("mode") == "manage" else "group", **({} if request.session.get("mode") == "manage" else {"pk": base.target_id}))


@staff_only
def group_admin(request):
    return render(request, "ledger/group_admin.html", {
        "groups": StudyGroup.objects.filter(state=G.PENDING).select_related("leader", "term"),
        "exceptions": GroupRequest.objects.filter(state=S.OPEN, stage=2).select_related("person", "target", "origin"),
        "week_requests": GroupWeek.objects.filter(requested_enabled__isnull=False, group__term__locked=False).select_related("group", "week"),
        "reports": [row for row in MonthlyReport.objects.filter(accepted=False, group__term__locked=False).select_related("group__term", "author") if row.author_id != request.user.pk and not group_for(row.group.term, row.group, request.user)],
    })


@super_only
@require_POST
def founder_decision(request, pk):
    base = get_object_or_404(StudyGroup, pk=pk)
    try:
        with transaction.atomic():
            term = Term.objects.select_for_update().get(pk=base.term_id)
            require_group_open(term)
            group = get_object_or_404(StudyGroup.objects.select_for_update(), pk=pk, state=G.PENDING)
            if group.candidates.filter(pk=request.user.pk).exists():
                raise PermissionDenied("不能审核本人所在的申请小组。")
            action = request.POST.get("action")
            reason = request.POST.get("reason", "").strip()[:300]
            candidates = list(group.candidates.all())
            if action == "approve":
                if not 4 <= len(candidates) <= 8 and not reason:
                    raise ValidationError("请注明人数例外的批准原因。")
                if any(membership(person, term) for person in candidates):
                    raise ValidationError("候选成员已加入其他正式小组，请先退回核对。")
                for person in candidates:
                    activate_membership(person, group, timezone.localdate())
                group.state = G.ACTIVE
            else:
                if not reason:
                    raise ValidationError("退回时须填写原因。")
                group.state = G.DRAFT
            group.save(update_fields=["state"])
            record(request.user, "审核成立", group, decision=group.state, reason=reason)
            for person in candidates:
                notify(person.pk, f"{group.title} · {group.get_state_display()}", group_url(group))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, "小组成立申请已处理。")
    return redirect("group_admin")


@login_required
@require_POST
def group_content(request, pk, kind):
    if kind not in {"week", "report", "announcement"}:
        raise PermissionDenied
    group = get_object_or_404(StudyGroup, pk=pk, state=G.ACTIVE)
    if request.user.pk not in (group.leader_id, group.delegate_id) or not group_for(group.term, group, request.user):
        raise PermissionDenied
    if group.term.locked:
        raise PermissionDenied
    if kind == "week":
        week = get_object_or_404(TeachingWeek, pk=request.POST.get("week"), term=group.term)
        with transaction.atomic():
            if Term.objects.select_for_update().get(pk=group.term_id).locked:
                raise PermissionDenied
            existing = GroupWeek.objects.filter(group=group, week=week).first()
            enabled = request.POST.get("action") != "disable"
            reason = request.POST.get("reason", "").strip()[:300]
            if (not enabled or timezone.localdate() >= week.monday) and not reason:
                messages.error(request, "修改已开始的常规周须说明原因。")
            elif existing and existing.approved and existing.enabled == enabled:
                messages.info(request, "该周已按此安排批准。")
            else:
                row, _ = GroupWeek.objects.update_or_create(group=group, week=week, defaults={
                    "requested_enabled": enabled, "reason": reason,
                })
                record(request.user, "申请调整常规周", row, enabled=enabled, reason=reason,
                       prior_approved=bool(existing and existing.approved), prior_enabled=bool(existing and existing.enabled))
                messages.success(request, "常规周申请已提交。")
    else:
        form = AnnouncementForm(request.POST, prefix="notice") if kind == "announcement" else ReportForm(request.POST, prefix="report")
        if form.is_valid():
            row = form.save(commit=False)
            row.group = group
            row.author = request.user
            with transaction.atomic():
                if Term.objects.select_for_update().get(pk=group.term_id).locked:
                    raise PermissionDenied
                if kind == "report":
                    if not month_key(group.term.start) <= row.month <= month_key(min(timezone.localdate(), group.term.end)):
                        messages.error(request, "请选择本学期已经开始的月份。")
                        return redirect("group", pk=pk)
                    existing = group.reports.filter(month=row.month).first()
                    if existing and existing.accepted:
                        messages.error(request, "已核准成果需先请管理员开启更正。")
                        return redirect("group", pk=pk)
                    if existing:
                        row.pk = existing.pk
                row.save()
                record(request.user, "提交小组公告" if kind == "announcement" else "提交月报", row)
                messages.success(request, "已保存。")
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
    return redirect("group", pk=pk)


@staff_only
@require_POST
def content_approval(request, pk, kind):
    if kind not in {"week", "report"}:
        raise PermissionDenied
    model = GroupWeek if kind == "week" else MonthlyReport
    row = get_object_or_404(model.objects.select_related("group__term"), pk=pk)
    if group_for(row.group.term, row.group, request.user) or row.group.term.locked:
        raise PermissionDenied
    note = request.POST.get("note", "").strip()[:300]
    action = request.POST.get("action")
    with transaction.atomic():
        if Term.objects.select_for_update().get(pk=row.group.term_id).locked:
            raise PermissionDenied
        row = model.objects.select_for_update().get(pk=pk)
        if kind == "week":
            if row.requested_enabled is None:
                raise PermissionDenied
            if action == "approve":
                row.approved = True
                row.enabled = row.requested_enabled
            row.requested_enabled = None
            row.save(update_fields=["approved", "enabled", "requested_enabled"])
        else:
            if row.author_id == request.user.pk or row.accepted:
                raise PermissionDenied
            if action == "approve":
                row.accepted = True
            row.note = note
            row.save(update_fields=["accepted", "note"])
        record(request.user, "审核小组内容", row, decision=action or "", reason=note)
        notify(row.group.leader_id, "常规周或月报已有审核结果。", group_url(row.group))
    return redirect("group_admin")

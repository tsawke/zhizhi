from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .forms import ActivityForm, ClaimForm, normalized_id, validate_uploads
from .identity import staff_only, super_only
from .models import Activity, Attachment, Award, Claim, Correction, Person, Task, Term
from .scoring import (
    DEFAULT, DOUBLE_REVIEW, award_delta, can_review, current_term, eligible, entries_for, membership,
    monday, notify, record, write_awards, authorized_record, category,
)

S = Claim.State


def is_manage(request):
    return request.user.role != "member" and request.session.get("mode") == "manage"


def claim_url(item):
    return reverse("claim", args=[item.pk])


def log_notice(item, title):
    notify(item.owner_id, title, claim_url(item))


def unpaused_member(person, term, day):
    member = membership(person, term, day)
    return member if member and eligible(member.group, day).filter(pk=member.pk).exists() else None


def open_for_submission(term):
    return term and not term.locked and timezone.now() < term.cutoff


def before_state(item):
    return {
        "task": item.task, "title": item.title, "minutes": item.minutes, "body": item.body,
        "day": item.day.isoformat(), "at": item.at.isoformat() if item.at else "",
        "code": item.event_code, "url": item.url, "place": item.place,
        "original": item.original_claim_id, "representative": item.representative,
        "attendees": sorted(item.attendance.values_list("person_id", flat=True)),
    }


@login_required
@require_http_methods(["GET", "POST"])
def submit(request, pk=None):
    existing = get_object_or_404(
        Claim.objects.select_related("term", "group"), pk=pk, owner=request.user,
        activity__isnull=True, state__in=[S.DRAFT, S.RETURNED],
    ) if pk else None
    term = existing.term if existing else current_term()
    member = membership(request.user, term) if term else None
    if not open_for_submission(term) or not member:
        return render(request, "ledger/empty.html", {
            "title": "提交材料", "description": "计分期尚未开放。" if not term else ("加入当期主学习小组后可以申报。" if not member else "当期已截止补交或已结算。"),
            "action": reverse("groups"), "label": "查看小组",
        }, status=403)
    try:
        nonce = UUID(request.POST.get("client_key", "")) if request.method == "POST" and not existing else None
    except ValueError:
        nonce = None
    uploads = request.FILES.getlist("attachments")
    draft = request.POST.get("action") == "draft"
    form = ClaimForm(
        request.POST or None, instance=existing, term=term, person=request.user,
        group=member.group, files_for_proof=uploads, draft=draft,
    )
    if request.method == "POST" and form.is_valid():
        written = []
        try:
            validate_uploads(uploads)
            with transaction.atomic():
                term = Term.objects.select_for_update().get(pk=term.pk)
                if not open_for_submission(term):
                    raise ValidationError("此学期已截止补交。")
                if existing:
                    locked = Claim.objects.select_for_update().get(pk=existing.pk)
                    if locked.state not in (S.DRAFT, S.RETURNED) or locked.updated != existing.updated:
                        raise ValidationError("记录状态已变更，请刷新后重试。")
                if not existing and nonce:
                    duplicate = Claim.objects.filter(client_key=nonce, owner=request.user).first()
                    if duplicate:
                        return redirect("claim", pk=duplicate.pk)
                item = form.save(commit=False)
                if not existing:
                    item.client_key = nonce
                on_day = unpaused_member(request.user, term, item.day)
                if not draft and not on_day:
                    raise ValidationError("活动当天须有有效、未暂停的在组记录。")
                item.term = term
                item.owner = request.user
                item.group = member.group if item.task == Task.GROUP else None
                if item.group and (not on_day or on_day.group_id != item.group_id) and not draft:
                    raise ValidationError("请由活动发生时的组务负责人提交。")
                item.original_claim = item.original_claim if item.task == Task.UPGRADE else None
                item.representative = item.task == Task.GROUP and item.representative
                item.state = S.DRAFT if draft else S.OPEN
                item.assigned = item.first = item.second = None
                item.decision = ""
                item.save()
                people = form.cleaned_data.get("attendees") if item.task == Task.GROUP else None
                item.attendee.set(list(people) if people is not None else [])
                original_bytes = item.attachments.filter(cleared__isnull=True).aggregate(n=Sum("size"))["n"] or 0
                size = sum(f.size for f in uploads)
                if item.attachments.filter(cleared__isnull=True).count() + len(uploads) > 10 or original_bytes + size > 50 * 1024**2:
                    raise ValidationError("含现有附件，每项最多 10 份、合计 50 MB。")
                total = Attachment.objects.filter(cleared__isnull=True).aggregate(n=Sum("size"))["n"] or 0
                if size and total + size > 3 * 1024**3:
                    raise ValidationError("项目附件空间已达上限，请联系管理员。")
                for upload in uploads:
                    attachment = Attachment(claim=item, name=Path(upload.name).name[:150], size=upload.size)
                    attachment.file.save(upload.name, upload, save=False)
                    written.append((attachment.file.storage, attachment.file.name))
                    attachment.save()
                if not draft:
                    item.submitted = before_state(item)
                    item.save(update_fields=["submitted", "updated"])
                    record(request.user, "提交申报", item, original=item.submitted)
                    if item.task == Task.GROUP:
                        for pk in item.attendance.exclude(person=request.user).values_list("person_id", flat=True):
                            notify(pk, "你已被登记为共学参加者，可查看结果或提出更正。", claim_url(item))
                messages.success(request, "草稿已保存。" if draft else "已提交审核。")
                return redirect("claim", pk=item.pk)
        except ValidationError as exc:
            for storage, name in written:
                storage.delete(name)
            form.add_error(None, exc)
        except Exception:
            for storage, name in written:
                storage.delete(name)
            raise

    expected = {str(task): {"category": category(task), "score": value} for task, value in DEFAULT["points"].items()}
    return render(request, "ledger/submit.html", {
        "title": "编辑申报" if existing else "提交材料", "form": form, "existing": existing, "expected": expected, "nonce": nonce or uuid4(),
    })


@login_required
@require_http_methods(["GET"])
def claim_detail(request, pk):
    item = get_object_or_404(Claim.objects.select_related("owner", "term", "group", "activity", "assigned"), pk=pk)
    authorized = authorized_record(request.user, item, is_manage(request))
    participant = item.task == Task.GROUP and item.attendance.filter(person=request.user).exists() and item.state != S.DRAFT
    if not (authorized or participant):
        raise Http404
    private = item.owner_id == request.user.pk or (authorized and is_manage(request) and can_review(request.user, item))
    awards = item.awards.select_related("person", "policy")
    if not private or not is_manage(request):
        awards = awards.filter(person=request.user)
    history = item.changes.select_related("person").all() if private else item.changes.filter(person=request.user)
    plan = award_delta(item.term, entries_for(item.term, (item.pk,))) if (
        is_manage(request) and request.user.role == "manager" and item.state == S.RECOMPUTE and can_review(request.user, item)
    ) else []
    return render(request, "ledger/claim.html", {
        "item": item, "authorized": authorized, "private": private, "awards": awards,
        "history": history, "plan": plan,
        "reviewing": is_manage(request) and can_review(request.user, item),
    })


@login_required
@require_POST
def withdraw(request, pk):
    with transaction.atomic():
        item = get_object_or_404(Claim.objects.select_for_update(), pk=pk, owner=request.user)
        if item.activity_id or item.state not in (S.DRAFT, S.RETURNED, S.OPEN) or item.assigned_id:
            raise PermissionDenied("该记录已开始审核或入账。")
        item.state = S.RETURNED if request.POST.get("action") == "edit" else S.VOID
        item.save(update_fields=["state", "updated"])
        record(request.user, "撤回待审申报" if item.state == S.RETURNED else "撤销申报", item)
    return redirect("edit_claim" if item.state == S.RETURNED else "claim", pk=pk)


@login_required
def attachment_download(request, pk):
    row = get_object_or_404(Attachment.objects.select_related("claim__group"), pk=pk, cleared__isnull=True)
    if not authorized_record(request.user, row.claim, is_manage(request)):
        raise Http404
    try:
        response = FileResponse(row.file.open("rb"), as_attachment=True, filename=row.name, content_type="application/octet-stream")
    except FileNotFoundError as exc:
        raise Http404 from exc
    response["X-Content-Type-Options"] = "nosniff"
    return response


def apply_award(actor, item, force=False, replacement=False):
    if item.representative and item.group_id:
        start = monday(item.day)
        previous = item.group.claims.filter(
            day__range=(start, start + timedelta(days=6)), state=S.CREDITED, representative=True
        ).exclude(pk=item.pk)
        if previous.exists():
            if not replacement:
                raise ValidationError("该周已有指定场次。请经超级管理员确认替换，或取消本场的团队计分标记。")
            for old in previous:
                old.representative = False
                old.save(update_fields=["representative"])
                record(actor, "替换团队指定共学", old, replacement=item.pk)
    planned = entries_for(item.term, candidates=(item.pk,))
    changes = award_delta(item.term, planned)
    if changes and not force:
        item.state = S.RECOMPUTE
        item.save(update_fields=["state", "updated"])
        record(actor, "预览补交影响", item, changes=changes)
        return
    item.state = S.CREDITED
    item.save(update_fields=["state", "updated"])
    write_awards(item.term, planned)
    record(actor, "积分入账", item, changes=changes)
    for person in {entry.person for entry in planned if entry.claim == item.pk} | {item.owner_id}:
        notify(person, f"已入账 · {item.title}", claim_url(item))
    for change in changes:
        notify(change["person"], "较早记录补交后，已重新核算对应额度。", reverse("account"))


@staff_only
def review_queue(request):
    open_items = Claim.objects.filter(state__in=[S.OPEN, S.SECOND, S.RECOMPUTE], term__locked=False).select_related(
        "owner", "group", "term", "activity", "assigned"
    ).order_by("updated", "id")[:500]
    items = [
        item for item in open_items if can_review(request.user, item) and (
            item.state == S.RECOMPUTE and request.user.role == "manager"
            or item.state != S.RECOMPUTE and item.assigned_id in (None, request.user.pk)
            and (item.state != S.SECOND or item.first_id != request.user.pk)
        )
    ]
    pending_corrections = []
    if request.user.role == "manager":
        pending_corrections = [
            row for row in Correction.objects.filter(resolved__isnull=True).select_related("claim__term", "person")[:100]
            if can_review(request.user, row.claim) and row.person_id != request.user.pk
        ]
    return render(request, "ledger/review.html", {"items": items, "corrections": pending_corrections})


@staff_only
@require_POST
def review_action(request, pk):
    action = request.POST.get("action", "")
    reason = request.POST.get("reason", "").strip()[:1000]
    try:
        with transaction.atomic():
            base = get_object_or_404(Claim, pk=pk)
            term = Term.objects.select_for_update().get(pk=base.term_id)
            item = Claim.objects.select_for_update().get(pk=pk)
            if term.locked or not can_review(request.user, item):
                raise PermissionDenied
            if action in ("confirm", "replace") and item.state == S.RECOMPUTE:
                if request.user.role != "manager" or not reason:
                    raise ValidationError("由无利益冲突的超级管理员填写原因后确认。")
                item.decision = reason
                item.save(update_fields=["decision"])
                apply_award(request.user, item, force=True, replacement=action == "replace")
            elif item.state not in (S.OPEN, S.SECOND) or (item.state == S.SECOND and item.first_id == request.user.pk):
                raise ValidationError("此记录当前不可由你处理。")
            elif action == "assign":
                if request.user.role != "manager":
                    raise PermissionDenied
                target = Person.objects.filter(username=request.POST.get("assignee", "").strip().upper(), is_active=True).first()
                if not target or not can_review(target, item) or (item.state == S.SECOND and target.pk == item.first_id):
                    raise ValidationError("该人员没有资格处理这笔记录。")
                before = item.assigned_id
                item.assigned = target
                item.save(update_fields=["assigned", "updated"])
                record(request.user, "分配审核", item, before=before, after=target.pk)
                notify(target.pk, "你有一项新的审核任务。", claim_url(item))
            elif item.assigned_id and item.assigned_id != request.user.pk:
                raise ValidationError("该记录已被其他管理员认领。")
            elif action in ("claim", "release"):
                item.assigned = request.user if action == "claim" else None
                item.save(update_fields=["assigned", "updated"])
                record(request.user, "认领审核" if action == "claim" else "释放认领", item)
            elif item.assigned_id != request.user.pk:
                raise ValidationError("请先认领记录。")
            elif action in ("return", "close"):
                if not reason or (item.activity_id and action == "return"):
                    raise ValidationError("请填写退回或关闭的原因。签到名单错误应由录入人更正或关闭重录。")
                item.state = S.RETURNED if action == "return" else S.CLOSED
                item.assigned = None
                item.decision = reason
                item.save(update_fields=["state", "assigned", "decision", "updated"])
                record(request.user, "退回申报" if action == "return" else "关闭申报", item, reason=reason)
                log_notice(item, f"{item.get_state_display()} · {item.title}")
            elif action == "approve":
                minimum = 50 if item.task in (Task.STUDY, Task.GROUP) else 30 if item.task == Task.SERVICE else 0
                maximum = 100 if item.task in (Task.STUDY, Task.GROUP) else 1440
                raw_minutes = request.POST.get("minutes", "").strip()
                requested = int(raw_minutes) if raw_minutes.isdecimal() and len(raw_minutes) < 5 else item.minutes
                if not minimum <= requested <= maximum:
                    raise ValidationError("核定时长不符合任务规则。")
                if requested != item.minutes and not reason:
                    raise ValidationError("调整有效时长须填写原因。")
                if requested != item.minutes:
                    record(request.user, "核定有效时长", item, before=item.minutes, after=requested, reason=reason)
                    item.minutes = requested
                item.assigned = None
                item.decision = reason
                if item.state == S.OPEN and item.task in DOUBLE_REVIEW and not item.activity_id:
                    item.state = S.SECOND
                    item.first = request.user
                    item.save()
                    record(request.user, "初审通过", item, reason=reason)
                else:
                    if item.state == S.SECOND:
                        item.second = request.user
                    else:
                        item.first = request.user
                    replace = item.representative and item.group_id and item.group.claims.filter(
                        day__range=(monday(item.day), monday(item.day) + timedelta(days=6)),
                        state=S.CREDITED, representative=True,
                    ).exclude(pk=item.pk).exists()
                    if replace and request.POST.get("individual_only") == "yes":
                        item.representative = False
                        replace = False
                    if replace:
                        item.state = S.RECOMPUTE
                    item.save()
                    record(request.user, "审核通过", item, reason=reason)
                    if not replace:
                        apply_award(request.user, item)
            else:
                raise ValidationError("请选择有效的审核操作。")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("review")
    messages.success(request, "操作已保存。")
    return redirect("claim", pk=pk) if action in ("claim", "assign") else redirect("review")


@login_required
@require_POST
def request_correction(request, pk):
    item = get_object_or_404(Claim, pk=pk, state__in=[S.CREDITED, S.CLOSED])
    party = item.owner_id == request.user.pk or item.awards.filter(person=request.user).exists()
    if not (party or (is_manage(request) and authorized_record(request.user, item, True))):
        raise Http404
    reason = request.POST.get("reason", "").strip()[:500]
    if not reason:
        messages.error(request, "请写明需要更正的项目。")
    else:
        with transaction.atomic():
            Claim.objects.select_for_update().get(pk=item.pk)
            if not item.changes.filter(person=request.user, resolved__isnull=True).exists():
                change = Correction.objects.create(claim=item, person=request.user, reason=reason)
                record(request.user, "提交更正申请", change)
                messages.success(request, "更正申请已提交。")
    return redirect("claim", pk=pk)


@super_only
@require_POST
def resolve_correction(request, pk):
    note = request.POST.get("note", "").strip()[:400]
    action = request.POST.get("action")
    if not note:
        messages.error(request, "请填写更正处理说明。")
        return redirect("review")
    with transaction.atomic():
        initial = get_object_or_404(Correction.objects.select_related("claim"), pk=pk)
        term = Term.objects.select_for_update().get(pk=initial.claim.term_id)
        change = get_object_or_404(Correction.objects.select_for_update(), pk=pk, resolved__isnull=True)
        item = Claim.objects.select_for_update().get(pk=change.claim_id)
        independent = request.user.pk not in {change.person_id, item.first_id, item.second_id, item.entered_by_id}
        if term.locked or not independent or not can_review(request.user, item):
            raise PermissionDenied("已锁定学期或需由独立超级管理员处理。")
        if action == "void" and item.state == S.CREDITED:
            planned = entries_for(term, excluded=(item.pk,))
            delta = award_delta(term, planned)
            item.state = S.VOID
            item.save(update_fields=["state", "updated"])
            write_awards(term, planned)
            record(request.user, "撤销并重算", item, changes=delta, reason=note)
            for person in {row["person"] for row in delta}:
                notify(person, "更正已入账，请核对个人账单。", reverse("account"))
        elif action == "reopen" and item.state == S.CLOSED:
            item.state = S.OPEN
            item.assigned = item.first = item.second = None
            item.save()
            record(request.user, "复核后重新开放", item, reason=note)
        elif action == "replace" and item.state == S.CREDITED and item.task == Task.GROUP:
            start = monday(item.day)
            for old in item.group.claims.filter(state=S.CREDITED, representative=True, day__range=(start, start + timedelta(days=6))).exclude(pk=item.pk):
                old.representative = False
                old.save(update_fields=["representative"])
            item.representative = True
            item.save(update_fields=["representative"])
            record(request.user, "修改团队指定共学", item, reason=note)
        elif action != "retain":
            messages.error(request, "当前记录不适用此处理方式。")
            return redirect("review")
        change.result = note
        change.resolved = timezone.now()
        change.save(update_fields=["result", "resolved"])
        record(request.user, "处理更正申请", change, decision=action, note=note)
        notify(change.person_id, "更正申请已有处理结果。", claim_url(item))
    messages.success(request, "更正处理完成。")
    return redirect("review")


@staff_only
@require_http_methods(["GET", "POST"])
def new_activity(request):
    term = current_term()
    form = ActivityForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.code = item.code.strip().upper()
        if not term or term.locked or not term.start <= item.day <= term.end:
            form.add_error("day", "请选择当前学期日期。")
        elif Activity.objects.filter(term=term, code=item.code).exists():
            form.add_error("code", "此编号已存在。")
        else:
            item.term = term
            item.created_by = request.user
            item.save()
            record(request.user, "创建统一活动", item)
            messages.success(request, "统一活动已发布。")
            return redirect("activities")
    return render(request, "ledger/form.html", {"title": "创建统一活动", "form": form, "button": "发布活动"})


@staff_only
@require_http_methods(["GET", "POST"])
def take_attendance(request, pk):
    activity = get_object_or_404(Activity.objects.select_related("term"), pk=pk)
    preview = None
    if request.method == "POST":
        try:
            raw = request.POST.get("identifiers", "").replace("，", ",").replace(",", " ")
            ids = list(dict.fromkeys(normalized_id(value) for value in raw.split()))
            if not ids or len(ids) > 200:
                raise ValidationError("请输入 1 至 200 个学号。")
            found = Person.objects.filter(username__in=ids, is_active=True)
            eligible_people = {
                person.username: person for person in found if unpaused_member(person, activity.term, activity.day)
            }
            conflicts = [value for value in ids if value not in eligible_people]
            already = set(activity.claims.exclude(state__in=(S.CLOSED, S.VOID)).values_list("owner__username", flat=True))
            preview = {"eligible": [value for value in ids if value not in conflicts and value not in already],
                       "errors": conflicts, "known": [value for value in ids if value in already],
                       "raw": "\n".join(ids)}
            if request.POST.get("action") == "confirm":
                if request.POST.get("verified") != "yes":
                    raise ValidationError("请确认人员符合活动条件。")
                if conflicts or activity.day > timezone.localdate():
                    raise ValidationError("请先修正异常名单，并在活动发生后录入。")
                with transaction.atomic():
                    term = Term.objects.select_for_update().get(pk=activity.term_id)
                    if term.locked:
                        raise ValidationError("该学期已锁定。")
                    created = 0
                    for value in ids:
                        person = eligible_people[value]
                        if not unpaused_member(person, term, activity.day):
                            raise ValidationError(f"{value} 的在组资格已变化，请重新预览。")
                        item, added = Claim.objects.get_or_create(
                            term=term, owner=person, activity=activity,
                            defaults={"title": activity.title, "event_code": activity.code, "day": activity.day,
                                      "entered_by": request.user, "body": activity.requirements,
                                      "task": Task.KEY if activity.category == "A" else Task.GENERAL, "state": S.OPEN},
                        )
                        if not added and item.state not in (S.CLOSED, S.VOID):
                            continue
                        if not added and item.state == S.VOID:
                            continue
                        item.state = S.OPEN
                        item.entered_by = request.user
                        item.first = item.second = item.assigned = None
                        item.submitted = before_state(item)
                        item.save()
                        record(request.user, "录入合格签到", item)
                        if request.user.role == "manager" and can_review(request.user, item):
                            apply_award(request.user, item)
                        created += 1
                    messages.success(request, f"已处理 {created} 条新签到，其余现存记录保持原状。")
                    return redirect("activities")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
    return render(request, "ledger/attendance.html", {"item": activity, "preview_data": preview})

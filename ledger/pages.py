from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .groups import monthly_from
from .models import Activity, Award, Claim, Policy, Term
from .release_notes import RELEASE_NOTES
from .scoring import award_totals, current_term, group_month, membership


def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.fetchone()
    return JsonResponse({"status": "ok"})


@login_required
def home(request):
    term = current_term()
    today = timezone.localdate()
    member = membership(request.user, term) if term else None
    group = member.group if member else None
    subtotal = award_totals(term, request.user)
    return render(request, "ledger/home.html", {
        "term": term, "today": today, "group": group, "total": sum(subtotal.values()), "subtotal": subtotal,
        "month": monthly_from(request, group), "rating": group_month(group, monthly_from(request, group)) if group else None,
        "announcements": group.announcements.all()[:4] if group else [],
        "sessions": group.claims.filter(state=Claim.State.CREDITED, task="group")[:6] if group else [],
        "notices": request.user.notices.filter(read=False)[:6],
        "drafts": request.user.claims.filter(term=term, state__in=[Claim.State.DRAFT, Claim.State.RETURNED]).count(),
    })


@login_required
def activities(request):
    term = current_term()
    member = membership(request.user, term) if term else None
    status = {
        row.activity_id: row
        for row in request.user.claims.filter(term=term, activity__isnull=False)
    }
    return render(request, "ledger/activities.html", {
        "term": term,
        "rows": [(item, status.get(item.pk)) for item in Activity.objects.filter(term=term)[:100]],
        "sessions": member.group.claims.filter(task="group", state=Claim.State.CREDITED)[:25] if member else [],
    })


@login_required
def account(request):
    active = current_term()
    chosen = request.GET.get("term", "")
    term = Term.objects.filter(pk=int(chosen)).first() if chosen.isdecimal() and len(chosen) < 10 else active
    terms = Term.objects.all()
    totals = award_totals(term, request.user)
    year_total = sum(Award.objects.filter(person=request.user, term__academic_year=term.academic_year).values_list("actual", flat=True)) if term else 0
    return render(request, "ledger/account.html", {
        "term": term, "terms": terms, "subtotal": totals, "total": sum(totals.values()), "year_total": year_total,
        "awards": Award.objects.filter(person=request.user, term=term).select_related("claim", "policy").order_by("-claim__day", "-id"),
        "claims": request.user.claims.filter(term=term).exclude(state=Claim.State.CREDITED).select_related("activity")[:80],
        "notices": request.user.notices.all()[:40],
    })


@login_required
@require_POST
def read_all(request):
    request.user.notices.filter(read=False).update(read=True)
    return redirect("account")


class ProfileForm(forms.Form):
    major = forms.CharField(label="专业或意向专业", required=False, max_length=80)


@login_required
def profile(request):
    form = ProfileForm(request.POST or None, initial={"major": request.user.major})
    if request.method == "POST" and form.is_valid():
        request.user.major = form.cleaned_data["major"]
        request.user.save(update_fields=["major"])
        messages.success(request, "个人资料已更新。")
        return redirect("account")
    return render(request, "ledger/form.html", {"title": "编辑专业信息", "form": form, "button": "保存资料"})


@login_required
def rules(request):
    return render(request, "ledger/rules.html", {"policies": Policy.objects.all()})


@login_required
def changelog(request):
    return render(request, "ledger/changelog.html", {"releases": RELEASE_NOTES})


def privacy(request):
    return render(request, "ledger/privacy.html")


def page_not_found(request, exception):
    return render(request, "ledger/empty.html", {"title": "未找到此记录", "description": "请返回平台入口，或通过原业务列表查找。"}, status=404)


def forbidden(request, exception):
    return render(request, "ledger/empty.html", {"title": "此操作暂不可用", "description": str(exception) or "请从当前身份对应的工作台查看可用功能。"}, status=403)

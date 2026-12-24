import hashlib
import secrets
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from .account_roles import assignable_roles, lock_managed_account
from .forms import IdentityForm, RedeemForm, SetupPasswordForm, normalized_id
from .models import IdentityRequest, Person, Roster, Throttle
from .owner_auth import OwnerIdentityUnavailable, verify_owner_password
from .scoring import record


def staff_only(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.role == "member" or request.session.get("mode") != "manage":
            raise PermissionDenied("请切换到管理身份。")
        return view(request, *args, **kwargs)
    return wrapped


def super_only(view):
    @staff_only
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.role != "manager":
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapped


@transaction.atomic
def limited(request, scope, attempts, identifier=""):
    now = timezone.now()
    ip = request.META.get("HTTP_X_REAL_IP", "") if not settings.DEBUG else request.META.get("REMOTE_ADDR", "")
    key = hashlib.sha256(f"{scope}:{ip}:{identifier}".encode()).hexdigest()
    row, _ = Throttle.objects.select_for_update().get_or_create(key=key, defaults={"expires": now + timedelta(minutes=15)})
    if row.expires <= now:
        row.expires = now + timedelta(minutes=15)
        row.count = 0
    if row.count >= attempts:
        return True
    row.count += 1
    row.save(update_fields=["count", "expires"])
    return False


def enter_management(request):
    if request.user.role not in (Person.Role.MANAGER, Person.Role.REVIEWER):
        raise PermissionDenied
    request.session["mode"] = "manage"
    return redirect("management" if request.user.role == Person.Role.MANAGER else "review")


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password")
@sensitive_variables("password")
def signin(request, staff_login=False):
    if request.user.is_authenticated and not staff_login:
        return redirect("home")

    template = "ledger/signin.html"
    context = {"staff_login": staff_login, "next": request.GET.get("next", ""),
               "public_applications": settings.PUBLIC_APPLICATIONS}
    if request.method == "GET":
        return render(request, template, context)

    identifier = request.POST.get("identifier", "").strip().upper()[:30]
    context["identifier"] = identifier
    if limited(request, "signin", 30) or limited(request, "account", 8, identifier):
        context["error"] = "尝试次数过多，请稍后再试。"
        return render(request, template, context, status=429)

    password = request.POST.get("password", "")
    central = identifier == Person.SITE_OWNER_USERNAME
    if central:
        try:
            verified = bool(password) and verify_owner_password(password)
        except OwnerIdentityUnavailable:
            context["error"] = "主账号验证服务暂时不可用，请稍后再试。"
            return render(request, template, context, status=503)
        user = Person.objects.filter(username=identifier, is_active=True).first() if verified else None
    else:
        user = authenticate(request, username=identifier, password=password[:128])

    is_staff = user is not None and user.role in {Person.Role.MANAGER, Person.Role.REVIEWER}
    if user is None or (staff_login and not is_staff):
        context["error"] = (
            "账号或密码有误，或账号尚未获得管理权限。"
            if staff_login else "账号或密码有误，或账号尚未开通。"
        )
        return render(request, template, context)

    if central:
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        request.session.set_expiry(2 * 60 * 60)
    else:
        login(request, user)
    if is_staff and (staff_login or central):
        return enter_management(request)

    target = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(target, {request.get_host()}, require_https=request.is_secure()):
        return redirect(target)
    return redirect("home")


@require_POST
def signout(request):
    logout(request)
    return redirect("signin")


@login_required
@require_POST
def mode(request):
    if request.POST.get("mode") == "manage":
        return enter_management(request)
    request.session["mode"] = "participate"
    return redirect("home")


@require_http_methods(["GET", "POST"])
def request_access(request, recovery=False):
    title = "找回密码" if recovery else "申请开通"
    enabled = settings.PUBLIC_APPLICATIONS or (recovery and not settings.PREVIEW)
    form = IdentityForm(request.POST or None, recovery=recovery)
    if request.method == "POST":
        if not enabled:
            raise PermissionDenied("当前采用定向邀请。")
        if limited(request, "application", 8):
            return render(request, "ledger/access.html", {"title": title, "error": "提交过于频繁，请稍后再试。"}, status=429)
        if form.is_valid():
            row = form.save(commit=False)
            if row.identifier == Person.SITE_OWNER_USERNAME:
                form.add_error("identifier", "本人账号请通过 平台统一身份管理。")
                return render(request, "ledger/access.html", {"title": title, "form": form})
            row.kind = IdentityRequest.Kind.RECOVER if recovery else IdentityRequest.Kind.ENROLL
            row.save()
            return render(request, "ledger/access.html", {"title": title, "reference": row.reference, "received": True})
    return render(request, "ledger/access.html", {"title": title, "form": form if enabled else None, "enabled": enabled})


@require_http_methods(["GET", "POST"])
def access_status(request):
    result = None
    if request.method == "POST":
        if limited(request, "status", 35):
            return render(request, "ledger/status.html", {"result": "查询过于频繁。"}, status=429)
        reference = request.POST.get("reference", "").strip()[:24]
        item = IdentityRequest.objects.filter(reference=reference).first()
        result = item.get_state_display() if item else "未查到此申请。"
    return render(request, "ledger/status.html", {"result": result})


def issue_token(row):
    token = secrets.token_urlsafe(24)
    if row.kind != IdentityRequest.Kind.SETUP:
        IdentityRequest.objects.filter(
            identifier=row.identifier, state=IdentityRequest.State.ISSUED
        ).exclude(pk=row.pk).exclude(kind=IdentityRequest.Kind.SETUP).update(
            state=IdentityRequest.State.REJECTED, secret_hash="",
        )
    row.secret_hash = make_password(token)
    row.expires = timezone.now() + timedelta(hours=24)
    row.state = IdentityRequest.State.ISSUED
    row.save()
    return token


@transaction.atomic
@sensitive_variables("token")
def issue_setup_link(actor, identifier):
    actor, target, _ = lock_managed_account(actor, identifier)
    if not target.is_active or target.has_usable_password():
        raise ValidationError("设密链接仅适用于启用且尚未设置密码的账号。")
    row = IdentityRequest(
        kind=IdentityRequest.Kind.SETUP, identifier=target.username, name=target.label, person=target,
        authorized_by=actor, authorized_role=target.role,
    )
    token = issue_token(row)
    record(actor, "签发账号设密链接", target)
    return row, f"{row.reference}.{token}"


@staff_only
@require_http_methods(["GET", "POST"])
def identity_queue(request):
    issued = None
    if request.method == "POST":
        with transaction.atomic():
            row = get_object_or_404(IdentityRequest.objects.select_for_update(), pk=request.POST.get("item"), state=IdentityRequest.State.OPEN)
            if row.identifier in (request.user.username, Person.SITE_OWNER_USERNAME):
                raise PermissionDenied("请由其他管理员核验。")
            if row.kind == IdentityRequest.Kind.RECOVER:
                person = Person.objects.select_for_update().filter(username=row.identifier).first()
                if person and person.role not in assignable_roles(request.user):
                    raise PermissionDenied
            if request.POST.get("action") == "reject":
                row.state = IdentityRequest.State.REJECTED
                row.save(update_fields=["state"])
                record(request.user, "关闭身份申请", row)
            else:
                row.person = Person.objects.select_for_update().filter(username=row.identifier).first()
                valid = (
                    row.person and row.person.is_active and row.person.label == row.name
                    if row.kind == IdentityRequest.Kind.RECOVER else not row.person
                )
                if not valid or request.POST.get("verified") != "yes":
                    messages.error(request, "本项身份不匹配，或尚未确认已人工核验。")
                else:
                    if row.kind == IdentityRequest.Kind.RECOVER:
                        row.authorized_by = Person.objects.get(pk=request.user.pk)
                        row.authorized_role = row.person.role
                        if row.authorized_role not in assignable_roles(row.authorized_by):
                            raise PermissionDenied
                    issued = {"reference": row.reference, "token": issue_token(row)}
                    record(request.user, "签发身份凭证", row)
    restricted = Person.objects.exclude(role__in=assignable_roles(request.user)).exclude(
        username=Person.SITE_OWNER_USERNAME,
    ).values("username")
    rows = list(IdentityRequest.objects.filter(state=IdentityRequest.State.OPEN).exclude(
        kind=IdentityRequest.Kind.RECOVER, identifier__in=restricted,
    ).order_by("created")[:100])
    hints = {i.identifier: i for i in Roster.objects.filter(identifier__in=[item.identifier for item in rows])}
    return render(request, "ledger/identities.html", {
        "rows": [(row, hints.get(row.identifier)) for row in rows], "issued": issued,
    })


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password", "repeat", "token")
def redeem(request, via_link=False):
    template = "ledger/set_password.html" if via_link else "ledger/access.html"
    form_class = SetupPasswordForm if via_link else RedeemForm
    form = form_class(request.POST or None)
    context = {"title": "设置密码", "form": form, "button": "保存新密码"}
    if request.method == "POST":
        if limited(request, "redeem", 15):
            context.update(error="尝试过于频繁，请稍后重试。", form=None)
            return render(request, template, context, status=429)
        if form.is_valid():
            try:
                person = save_initial_or_recovered_password(form.cleaned_data, via_link=via_link)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, "密码已设置，请登录。")
                return redirect("staff_signin" if via_link and person.role != Person.Role.MEMBER else "signin")
    return render(request, template, context)


@transaction.atomic
@sensitive_variables("values")
def save_initial_or_recovered_password(values, *, via_link):
    rows = IdentityRequest.objects.select_for_update().filter(
        reference=values["reference"], state=IdentityRequest.State.ISSUED, expires__gt=timezone.now(),
    )
    kind = IdentityRequest.Kind.SETUP
    row = (rows.filter(kind=kind) if via_link else rows.exclude(kind=kind)).first()
    invalid = ValidationError("凭证有误、过期或已使用。")
    if not row or not check_password(values["token"], row.secret_hash):
        raise invalid

    person = Person.objects.select_for_update().filter(pk=row.person_id).first()
    if not person:
        if via_link or row.kind == IdentityRequest.Kind.RECOVER:
            raise invalid
        if Person.objects.filter(username=row.identifier).exists():
            raise ValidationError("该账号已建立。请联系核验人。")
        roster = Roster.objects.filter(identifier=row.identifier, name=row.name).first()
        person = Person(username=row.identifier, first_name=row.name, grade=roster.grade if roster else row.grade, major=row.major)
    if not person.is_active or person.username == Person.SITE_OWNER_USERNAME:
        raise invalid
    if person.pk and row.kind != IdentityRequest.Kind.RECOVER and person.has_usable_password():
        raise invalid
    if row.authorized_by_id and (
        row.authorized_role != person.role or person.role not in assignable_roles(row.authorized_by)
    ):
        raise invalid
    if row.kind == IdentityRequest.Kind.RECOVER and person.role == Person.Role.MANAGER and not row.authorized_by_id:
        raise invalid
    if via_link and IdentityRequest.objects.filter(kind=kind, person=person, pk__gt=row.pk).exists():
        raise invalid

    validate_password(values["password"], person)
    person.set_password(values["password"])
    person.save(update_fields=["password"] if person.pk else None)
    row.person = person
    row.secret_hash = ""
    row.state = IdentityRequest.State.USED
    row.save(update_fields=["person", "secret_hash", "state"])
    record(person, "使用设密链接" if via_link else "使用身份凭证", row)
    return person


@login_required
@require_http_methods(["GET", "POST"])
def change_password(request):
    if request.user.username == Person.SITE_OWNER_USERNAME:
        return redirect(settings.OWNER_PASSWORD_URL or "account")
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        messages.success(request, "密码已更新。")
        return redirect("account")
    return render(request, "ledger/form.html", {"title": "修改密码", "form": form, "button": "更新密码"})

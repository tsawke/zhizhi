import re
import secrets
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from .account_roles import assignable_roles, lock_seats, set_super_admin_seat
from .forms import InvitationRegistrationForm
from .identity import enter_management, limited, staff_only
from .models import Person, RegistrationInvite
from .scoring import record


def new_link(actor, role=RegistrationInvite.Role.MEMBER):
    if role not in assignable_roles(actor):
        raise PermissionDenied

    token = secrets.token_urlsafe(24)
    invite = RegistrationInvite.objects.create(
        created_by=actor, role=role, secret_hash=make_password(token), expires=timezone.now() + timedelta(days=7),
    )
    record(actor, "创建一次性注册邀请", invite, role=role)
    return invite, f"{invite.reference}.{token}"


def registration_path(code):
    return reverse("join", query={"invite": code})


def managed_invites(actor):
    invites = RegistrationInvite.objects.filter(role__in=assignable_roles(actor))
    if actor.role == Person.Role.REVIEWER:
        return invites.filter(created_by=actor)
    return invites


@staff_only
@never_cache
@require_http_methods(["GET", "POST"])
def invitations(request):
    links = []
    selected_role = request.POST.get("role", RegistrationInvite.Role.MEMBER)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create":
            amount = request.POST.get("count", "").strip()
            if not amount.isdecimal() or len(amount) > 2 or not 1 <= int(amount) <= 10:
                messages.error(request, "每次可创建 1 至 10 个链接。")
            else:
                with transaction.atomic():
                    actor = Person.objects.select_for_update().get(pk=request.user.pk)
                    for _ in range(int(amount)):
                        invite, code = new_link(actor, selected_role)
                        links.append((invite, request.build_absolute_uri(registration_path(code))))
        elif action == "revoke":
            with transaction.atomic():
                invite = get_object_or_404(managed_invites(request.user).select_for_update(), pk=request.POST.get("invite"),
                                           used__isnull=True, revoked__isnull=True)
                actor = Person.objects.select_for_update().get(pk=request.user.pk)
                if invite.role not in assignable_roles(actor) or (
                    actor.role == Person.Role.REVIEWER and invite.created_by_id != actor.pk
                ):
                    raise PermissionDenied
                invite.revoked = timezone.now()
                invite.secret_hash = ""
                invite.save(update_fields=["revoked", "secret_hash"])
                record(request.user, "撤销注册邀请", invite)
            messages.success(request, "该邀请已撤销。")
            return redirect("invitations")
    choices = [(value, label) for value, label in RegistrationInvite.Role.choices if value in assignable_roles(request.user)]
    return render(request, "ledger/invitations.html", {
        "links": links, "invites": managed_invites(request.user)[:90],
        "selected_role": selected_role,
        "role_choices": choices if len(choices) > 1 else (),
    })


class InvalidInvitation(Exception):
    """The link is unavailable or its issuer can no longer grant this role."""


@sensitive_variables("code", "token")
def available_invitation(code, *, lock=False):
    if not re.fullmatch(r"[a-f0-9]{24}\.[A-Za-z0-9_-]{32}", code):
        raise InvalidInvitation()
    reference, token = code.split(".")
    invitations = RegistrationInvite.objects
    if lock:
        invitations = invitations.select_for_update()
    invite = invitations.filter(
        reference=reference, expires__gt=timezone.now(), used__isnull=True, revoked__isnull=True,
    ).first()
    if not invite or not check_password(token, invite.secret_hash):
        raise InvalidInvitation()
    return invite


@transaction.atomic
@sensitive_variables("code", "values")
def register_invitee(code, values):
    invite = available_invitation(code, lock=True)
    seats = lock_seats() if invite.role == Person.Role.MANAGER else None
    issuer = Person.objects.select_for_update().get(pk=invite.created_by_id)
    if invite.role not in assignable_roles(issuer):
        raise InvalidInvitation()

    identifier = values["identifier"]
    duplicate = ValidationError({"identifier": "该学号已注册，请登录或找回密码。"})
    if Person.objects.filter(username__iexact=identifier).exists():
        raise duplicate
    account, created = Person.objects.get_or_create(username=identifier, defaults={
        "first_name": values["name"], "grade": values["grade"], "major": values["major"],
        "role": invite.role, "password": lambda: make_password(values["password"]),
    })
    if not created:
        raise duplicate

    if seats is not None:
        set_super_admin_seat(seats, account, account.role)

    invite.used = timezone.now()
    invite.secret_hash = ""
    invite.save(update_fields=["used", "secret_hash"])
    record(account, "受邀注册账号", invite, role=invite.role)
    return account


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password", "repeat")
@sensitive_variables("code")
def join(request):
    template = "ledger/join.html"
    code = request.GET.get("invite", "")
    if not code:
        return render(request, template)
    posting = request.method == "POST"
    if posting and limited(request, "join", 12):
        return render(request, template, {"limited": True}, status=429)

    form = InvitationRegistrationForm(request.POST if posting else None)
    try:
        if posting and form.is_valid():
            try:
                account = register_invitee(code, form.cleaned_data)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                login(request, account, backend="django.contrib.auth.backends.ModelBackend")
                messages.success(request, "注册成功。")
                if account.role != Person.Role.MEMBER:
                    return enter_management(request)
                return redirect("home")

        # Opening a link, previewing it in chat or correcting a form never consumes it.
        invite = available_invitation(code)
        if invite.role not in assignable_roles(invite.created_by):
            raise InvalidInvitation()
    except InvalidInvitation:
        return render(request, template, {"error": "注册链接已使用或已失效。"})
    return render(request, template, {"form": form, "role": invite.get_role_display()})

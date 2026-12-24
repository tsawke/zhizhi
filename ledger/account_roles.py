from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse

from .forms import normalized_id
from .models import Person, Seat
from .scoring import notify, record


def assignable_roles(actor):
    if actor.is_active:
        if actor.role == Person.Role.MANAGER:
            if actor.username == Person.SITE_OWNER_USERNAME:
                return Person.Role.values
            return (Person.Role.MEMBER, Person.Role.REVIEWER)
        if actor.role == Person.Role.REVIEWER:
            return (Person.Role.MEMBER,)
    return ()


def manageable_accounts(actor):
    return Person.objects.filter(role__in=assignable_roles(actor)).exclude(
        username=Person.SITE_OWNER_USERNAME,
    )


def lock_seats():
    return list(Seat.objects.select_for_update().order_by("number"))


def set_super_admin_seat(seats, target, role):
    seat = next((item for item in seats if item.holder_id == target.pk), None)
    if role == Person.Role.MANAGER and seat is None:
        seat = next((item for item in seats if item.holder_id is None), None)
        if seat is None:
            raise ValidationError("超管席位已满。")
        seat.holder = target
        seat.save(update_fields=["holder"])
    elif role != Person.Role.MANAGER and seat is not None:
        seat.holder = None
        seat.save(update_fields=["holder"])


def lock_managed_account(actor, identifier):
    identifier = normalized_id(identifier)
    seats = lock_seats()
    actor = Person.objects.select_for_update().get(pk=actor.pk)
    if not assignable_roles(actor) or (
        actor.role == Person.Role.MANAGER and not any(seat.holder_id == actor.pk for seat in seats)
    ):
        raise PermissionDenied

    if identifier == Person.SITE_OWNER_USERNAME:
        raise PermissionDenied
    target = Person.objects.select_for_update().filter(username=identifier).first()
    if target is None:
        raise ValidationError("请填写已开通账号的学号或登录账号。")
    if target.role not in assignable_roles(actor):
        raise PermissionDenied
    return actor, target, seats


@transaction.atomic
def set_account_role(actor, identifier, role, *, is_active=None):
    if role not in Person.Role.values:
        raise ValidationError("请选择有效角色。")
    actor, target, seats = lock_managed_account(actor, identifier)
    if role not in assignable_roles(actor):
        raise PermissionDenied

    set_super_admin_seat(seats, target, role)
    changes = {}
    if target.role != role:
        changes["role"] = [target.role, role]
        target.role = role
    if is_active is not None and target.is_active != is_active:
        changes["is_active"] = [target.is_active, is_active]
        target.is_active = is_active
    if changes:
        target.save(update_fields=list(changes))
        record(actor, "设置账号权限", target, **changes)
        notify(target.pk, "你的账号权限有变动。", reverse("account"))
    return target

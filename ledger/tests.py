from datetime import datetime, time, timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from PIL import Image

from .identity import issue_token
from .invitations import new_link, registration_path
from .models import Activity, Attachment, Award, Claim, GroupWeek, IdentityRequest, Membership, Person, Policy, RegistrationInvite, Seat, StudyGroup, TeachingWeek, Term
from .scoring import entries_for, group_month, monday, month_key, write_awards


class PlatformTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        today = timezone.localdate()
        cls.week = monday(today - timedelta(days=7))
        cls.term = Term.objects.create(
            name="验收学期", academic_year="验收学年", start=cls.week, end=today + timedelta(days=20),
            cutoff=timezone.make_aware(datetime.combine(today + timedelta(days=22), time(23, 59))),
        )
        Policy.objects.create(label="基线", effective=cls.week, note="测试默认")
        cls.manager = Person.objects.create(username="M-01", first_name="超管", role="manager")
        cls.reviewer = Person.objects.create(username="R-01", first_name="审核甲", role="reviewer")
        cls.reviewer2 = Person.objects.create(username="R-02", first_name="审核乙", role="reviewer")
        cls.people = [Person.objects.create(username=f"00{i}", first_name=f"成员{i}") for i in range(8)]
        cls.group = StudyGroup.objects.create(term=cls.term, title="测试小组", topic="数学",
                                              leader=cls.people[0], state="active")
        for person in cls.people:
            Membership.objects.create(term=cls.term, group=cls.group, person=person, starts=cls.week)
        school_week = TeachingWeek.objects.create(term=cls.term, monday=cls.week)
        GroupWeek.objects.create(group=cls.group, week=school_week, approved=True)

    def become(self, person, mode="participate"):
        self.client.force_login(person)
        session = self.client.session
        session["mode"] = mode
        session.save()

    def claim(self, person=None, **values):
        fields = {"term": self.term, "owner": person or self.people[0], "task": "checkin",
                  "day": self.week, "title": "验收材料", "body": "有效内容", "state": "credited"}
        return Claim.objects.create(**{**fields, **values})

    def test_anonymous_gate_and_dashboard_routes(self):
        for name in ("home", "groups", "rules", "account", "review", "exports", "changelog"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302, name)
        self.assertContains(self.client.get(reverse("signin")), "致知计划")
        self.become(self.people[0])
        for name in ("home", "groups", "rules", "account", "activities", "submit"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertContains(self.client.get(reverse("account")), f'href="{reverse("changelog")}"')
        self.assertContains(self.client.get(reverse("changelog")), "当前版本")
        self.assertEqual(self.client.get(reverse("exports")).status_code, 403)

    def test_fourth_zero_and_early_claim_requires_recompute(self):
        for index in (1, 2, 3):
            self.claim(day=self.week + timedelta(days=index))
        write_awards(self.term, entries_for(self.term))
        early = self.claim(state="open")
        self.become(self.reviewer, "manage")
        self.assertEqual(self.client.post(reverse("review_action", args=[early.pk]), {"action": "claim"}).status_code, 302)
        self.assertEqual(self.client.post(reverse("review_action", args=[early.pk]), {"action": "approve"}).status_code, 302)
        early.refresh_from_db()
        self.assertEqual(early.state, "recompute")
        self.assertEqual(early.awards.count(), 0)
        self.become(self.manager, "manage")
        self.assertEqual(self.client.post(reverse("review_action", args=[early.pk]), {"action": "confirm", "reason": "补交核验"}).status_code, 302)
        early.refresh_from_db()
        self.assertEqual(early.state, "credited")
        self.assertEqual(list(Award.objects.order_by("claim__day").values_list("actual", flat=True)), [1, 1, 1, 0])

    def test_upgrade_at_category_cap(self):
        event = Activity.objects.create(term=self.term, code="A-119", title="封顶边界", day=self.week,
                                        category="A", points=119, requirements="登记完成", created_by=self.manager)
        earlier = self.claim(task="key", activity=event, event_code=event.code, at=time(8))
        original = self.claim(task="study", minutes=60, at=time(9))
        upgrade = self.claim(task="upgrade", original_claim=original, at=time(9))
        rows = {row.claim: row for row in entries_for(self.term)}
        self.assertEqual([rows[key.pk].actual for key in (earlier, original, upgrade)], [119, 1, 0])

    def test_nominated_below_threshold_counts_r_and_learning(self):
        claim = self.claim(task="group", group=self.group, representative=True, minutes=60)
        claim.attendee.set(self.people[:2])
        write_awards(self.term, entries_for(self.term))
        result = group_month(self.group, month_key(self.week + timedelta(days=6)))
        self.assertEqual((result["r"], result["w"], result["l"], result["weeks"]), (25, 0, 12.5, 1))

    def test_two_reviewers_and_self_recusal(self):
        item = self.claim(task="note", state="open")
        self.become(self.reviewer, "manage")
        name = reverse("review_action", args=[item.pk])
        self.client.post(name, {"action": "claim"})
        self.client.post(name, {"action": "approve"})
        item.refresh_from_db()
        self.assertEqual(item.state, "second")
        self.client.post(name, {"action": "claim"})
        item.refresh_from_db()
        self.assertIsNone(item.assigned_id)
        self.become(self.reviewer2, "manage")
        self.client.post(name, {"action": "claim"})
        self.client.post(name, {"action": "approve"})
        item.refresh_from_db()
        self.assertEqual(item.state, "credited")
        self.assertEqual(item.awards.get().actual, 5)
        item = self.claim(self.reviewer2, state="open")
        self.assertEqual(self.client.post(reverse("review_action", args=[item.pk]), {"action": "claim"}).status_code, 403)

    def test_attachment_download_requires_object_permission(self):
        square = BytesIO()
        Image.new("RGB", (4, 4), "white").save(square, "PNG")
        self.become(self.people[0])
        with TemporaryDirectory() as temporary, override_settings(MEDIA_ROOT=temporary):
            response = self.client.post(reverse("submit"), {
                "task": "checkin", "title": "图片证明", "day": self.week, "body": "附件验证",
                "client_key": "68c4237b-5006-442b-970c-c367eeb69568", "action": "submit",
                "attachments": SimpleUploadedFile("proof.png", square.getvalue(), "image/png"),
            })
            self.assertEqual(response.status_code, 302, response.content[:400])
            item = Claim.objects.get(title="图片证明")
            attachment = Attachment.objects.get(claim=item)
            url = reverse("download", args=[attachment.pk])
            download = self.client.get(url)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(b"".join(download.streaming_content), square.getvalue())
            download.close()
            self.become(self.people[1])
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.get(reverse("claim", args=[item.pk])).status_code, 404)

    def test_credential_cannot_be_reused(self):
        person = self.people[0]
        person.password = make_password(None)
        person.save()
        item = IdentityRequest.objects.create(kind="invite", identifier=person.username, name=person.label, person=person)
        token = issue_token(item)
        payload = {"reference": item.reference, "token": token, "password": "MossRiver!4021!", "repeat": "MossRiver!4021!"}
        self.assertEqual(self.client.post(reverse("activate"), payload).status_code, 302)
        self.assertContains(self.client.post(reverse("activate"), payload), "凭证有误")
        self.assertTrue(Person.objects.get(pk=person.pk).check_password(payload["password"]))

    @patch("ledger.identity.verify_owner_password")
    def test_site_owner_signs_in_with_page_form(self, verify):
        person = Person.objects.create(username="OWNER", first_name="Owner", role="manager")
        route = reverse("staff_signin")
        response = self.client.get(route, HTTP_X_ZHIZHI_OWNER="owner", HTTP_X_ZHIZHI_ASSERTION="untrusted")
        self.assertContains(response, "管理员登录")
        self.assertContains(response, 'name="identifier" value=""')
        self.assertNotIn("WWW-Authenticate", response.headers)
        self.assertNotIn("_auth_user_id", self.client.session)
        verify.assert_not_called()

        verify.return_value = False
        response = self.client.post(route, {"identifier": "owner", "password": "invalid"})
        self.assertContains(response, "账号或密码有误")
        self.assertNotIn("WWW-Authenticate", response.headers)
        self.assertNotIn("_auth_user_id", self.client.session)

        verify.return_value = True
        self.assertRedirects(self.client.post(route, {"identifier": "owner", "password": "verified"}), reverse("management"))
        verify.assert_called_with("verified")
        self.assertEqual(self.client.session["_auth_user_id"], str(person.pk))
        self.assertEqual(self.client.session["mode"], "manage")

    @patch("ledger.identity.verify_owner_password")
    def test_site_owner_can_use_shared_signin_and_csrf_is_required(self, verify):
        from .owner_auth import OwnerIdentityUnavailable

        Person.objects.create(username="OWNER", first_name="Owner", role="manager")
        payload = {"identifier": "owner", "password": "verified"}
        protected = Client(enforce_csrf_checks=True)
        self.assertEqual(protected.post(reverse("staff_signin"), payload).status_code, 403)
        verify.assert_not_called()
        verify.side_effect = OwnerIdentityUnavailable
        response = self.client.post(reverse("signin"), payload)
        self.assertContains(response, "主账号验证服务暂时不可用", status_code=503)
        self.assertNotIn("_auth_user_id", self.client.session)
        verify.side_effect = None
        verify.return_value = True
        self.assertRedirects(self.client.post(reverse("signin"), payload), reverse("management"))

    def test_staff_form_only_admits_appointed_accounts_and_routes_by_role(self):
        for user, destination in (
            (self.reviewer, "review"),
            (self.manager, "management"),
            (self.people[0], None),
        ):
            with self.subTest(role=user.role):
                user.set_password("staff-login-test-pass")
                user.save(update_fields=["password"])
                client = Client()
                response = client.post(
                    reverse("staff_signin"), {"identifier": user.username, "password": "staff-login-test-pass"}
                )
                if destination:
                    self.assertRedirects(response, reverse(destination))
                    self.assertEqual(client.session["mode"], "manage")
                else:
                    self.assertContains(response, "账号尚未获得管理权限")
                    self.assertNotIn("_auth_user_id", client.session)
                    self.assertRedirects(
                        client.post(reverse("signin"), {"identifier": user.username, "password": "staff-login-test-pass"}),
                        reverse("home"),
                    )

    def test_owner_sets_roles_directly_and_super_admins_only_set_ordinary_roles(self):
        owner = Person.objects.create(username=Person.SITE_OWNER_USERNAME, role=Person.Role.MANAGER)
        Seat.objects.create(number=1, holder=owner)
        Seat.objects.create(number=2, holder=self.manager)
        Seat.objects.create(number=3)
        route = reverse("roles")
        self.become(self.manager, "manage")
        self.assertEqual(self.client.post(route, {"identifier": self.reviewer.username, "role": "manager"}).status_code, 403)
        self.assertEqual(self.client.post(route, {"identifier": owner.username, "role": "reviewer"}).status_code, 403)
        account = self.people[0]
        self.assertRedirects(self.client.post(route, {"identifier": account.username, "role": "reviewer"}), route)
        account.refresh_from_db()
        self.assertEqual(account.role, Person.Role.REVIEWER)

        self.become(owner, "manage")
        self.assertRedirects(self.client.post(route, {"identifier": account.username, "role": "manager"}), route)
        self.assertEqual(Seat.objects.get(number=3).holder_id, account.pk)
        account.refresh_from_db()
        self.assertEqual(account.role, Person.Role.MANAGER)

        self.become(self.manager, "manage")
        self.assertEqual(self.client.post(route, {"identifier": account.username, "role": "reviewer"}).status_code, 403)

    def test_owner_allocates_at_most_five_seats_and_can_reuse_a_vacated_seat(self):
        owner = Person.objects.create(username=Person.SITE_OWNER_USERNAME, role=Person.Role.MANAGER)
        Seat.objects.create(number=1, holder=owner)
        for number in range(2, 6):
            Seat.objects.create(number=number)
        self.become(owner, "manage")
        route = reverse("roles")
        for account in self.people[:4]:
            self.assertRedirects(self.client.post(route, {"identifier": account.username, "role": "manager"}), route)
        candidate = self.people[4]
        self.assertContains(self.client.post(route, {"identifier": candidate.username, "role": "manager"}), "超管席位已满")
        self.assertEqual(Seat.objects.filter(holder__isnull=False).count(), 5)
        self.assertEqual(Person.objects.get(pk=candidate.pk).role, Person.Role.MEMBER)
        self.assertRedirects(self.client.post(route, {"identifier": self.people[0].username, "role": "reviewer"}), route)
        self.assertRedirects(self.client.post(route, {"identifier": candidate.username, "role": "manager"}), route)
        self.assertEqual(Seat.objects.get(number=2).holder_id, candidate.pk)

    def test_switch_to_management_matches_staff_login_even_after_repeated_switches(self):
        for account, target in ((self.manager, "management"), (self.reviewer, "review")):
            self.become(account)
            for _ in range(2):
                self.assertContains(self.client.get(reverse("account")), "切换至管理身份")
                page = self.client.post(reverse("mode"), {"mode": "manage"}, follow=True)
                self.assertRedirects(page, reverse(target))
                if account == self.manager:
                    self.assertContains(page, "新建学期")
                    self.assertEqual(self.client.get(reverse("new_term")).status_code, 200)
                else:
                    self.assertNotContains(page, "新建学期")
                    self.assertEqual(self.client.get(reverse("new_term")).status_code, 403)
                self.assertRedirects(self.client.post(reverse("mode"), {"mode": "participate"}), reverse("home"))
                self.assertEqual(self.client.get(reverse("management")).status_code, 403)
        self.become(self.people[0])
        self.assertEqual(self.client.post(reverse("mode"), {"mode": "manage"}).status_code, 403)

    @override_settings(PUBLIC_APPLICATIONS=False, PREVIEW=False)
    def test_registration_requires_only_a_complete_link(self):
        for name in ("signin", "apply", "join"):
            page = self.client.get(reverse(name))
            self.assertContains(page, "注册链接")
            self.assertNotContains(page, "凭证")
            self.assertNotContains(page, "invite_code")
        self.assertContains(self.client.get(reverse("recover")), reverse("activate"))
        invite, code = new_link(self.manager)
        route = registration_path(code) + "&from=singlemessage"
        for _ in range(2):
            page = self.client.get(route)
            self.assertContains(page, "注册账号")
            self.assertContains(page, "普通用户")
            self.assertNotContains(page, "凭证")
            self.assertNotContains(page, "invite_code")
            self.assertEqual(page.headers["Referrer-Policy"], "strict-origin")
            self.assertIn("no-store", page.headers["Cache-Control"])
        invite.refresh_from_db()
        self.assertIsNone(invite.used)
        payload = {"identifier": "00351", "name": "受邀成员", "grade": "2026",
                   "password": "Hillside!7256^", "repeat": "Hillside!7256^"}
        self.assertNotContains(self.client.post(reverse("join"), payload), "注册账号")
        self.assertFalse(Person.objects.filter(username="00351").exists())
        self.assertRedirects(self.client.post(route, payload), reverse("home"))
        self.assertContains(Client().get(route), "已使用")

    def test_invalid_invitations_never_display_a_registration_form(self):
        revoked, revoked_code = new_link(self.manager)
        expired, expired_code = new_link(self.manager)
        _, demoted_code = new_link(self.reviewer)
        revoked.revoked = timezone.now()
        revoked.save(update_fields=["revoked"])
        expired.expires = timezone.now() - timedelta(minutes=1)
        expired.save(update_fields=["expires"])
        self.reviewer.role = Person.Role.MEMBER
        self.reviewer.save(update_fields=["role"])
        for code in (revoked_code, expired_code, demoted_code, "incomplete"):
            route = registration_path(code)
            for page in (self.client.get(route), self.client.post(route, {
                "identifier": "01235", "name": "受邀成员", "grade": "2026",
                "password": "Hillside!7256^", "repeat": "Hillside!7256^",
            })):
                self.assertContains(page, "失效")
                self.assertNotContains(page, "凭证")
                self.assertNotContains(page, "注册账号")
        self.assertFalse(Person.objects.filter(username="01235").exists())

    def test_invitation_registration_activates_account_and_consumes_link_once(self):
        for actor, role, destination, identifier in (
            (self.reviewer, RegistrationInvite.Role.MEMBER, "home", "00321"),
            (self.manager, RegistrationInvite.Role.REVIEWER, "review", "00322"),
        ):
            with self.subTest(role=role):
                invite, code = new_link(actor, role)
                client = Client()
                route = registration_path(code)
                payload = {"identifier": identifier, "name": "受邀成员", "grade": "2026",
                           "password": "Hillside!7256^", "repeat": "Hillside!7256^",
                           "role": "manager"}
                self.assertRedirects(client.post(route, payload), reverse(destination))
                invite.refresh_from_db()
                account = Person.objects.get(username=identifier)
                self.assertEqual(account.role, role)
                self.assertTrue(account.check_password(payload["password"]))
                self.assertEqual(client.session["_auth_user_id"], str(account.pk))
                self.assertIsNotNone(invite.used)
                self.assertFalse(IdentityRequest.objects.filter(identifier=identifier).exists())
                if role == RegistrationInvite.Role.REVIEWER:
                    self.assertEqual(client.session["mode"], "manage")
                    self.assertEqual(client.get(reverse("invitations")).status_code, 200)
                    self.assertEqual(client.get(reverse("management")).status_code, 403)
                self.assertContains(client.post(route, {**payload, "identifier": "00999"}), "已使用")
                self.assertFalse(Person.objects.filter(username="00999").exists())

    def test_invitation_issuer_permissions(self):
        route = reverse("invitations")
        payload = {"action": "create", "count": "1"}
        self.become(self.people[0])
        self.assertEqual(self.client.post(route, payload).status_code, 403)
        self.become(self.reviewer, "manage")
        response = self.client.get(route)
        self.assertNotContains(response, 'name="role"')
        self.assertEqual(self.client.post(route, {**payload, "role": "reviewer"}).status_code, 403)
        self.assertFalse(RegistrationInvite.objects.exists())
        self.assertContains(self.client.post(route, payload), "本次生成的链接")
        self.assertEqual(RegistrationInvite.objects.get().role, RegistrationInvite.Role.MEMBER)

        self.become(self.manager, "manage")
        self.assertContains(self.client.get(route), 'name="role"')
        self.assertEqual(self.client.post(route, {**payload, "role": "manager"}).status_code, 403)
        self.assertContains(self.client.post(route, {**payload, "role": "reviewer"}), "本次生成的链接")
        staff_invite = RegistrationInvite.objects.get(role=RegistrationInvite.Role.REVIEWER)
        self.become(self.reviewer, "manage")
        self.assertEqual(self.client.post(route, {"action": "revoke", "invite": staff_invite.pk}).status_code, 404)

    def test_invalid_registration_keeps_invitation_available(self):
        invite, code = new_link(self.manager)
        route = registration_path(code)
        password = "Hillside!7256^"
        payload = {"identifier": self.people[0].username, "name": "受邀成员", "grade": "2026",
                   "password": password, "repeat": password}
        self.assertContains(self.client.post(route, payload), "该学号已注册")
        page = self.client.post(route, {**payload, "identifier": "00321", "repeat": "wrong"})
        self.assertContains(page, "两次输入的密码不同")
        self.assertContains(page, "注册账号")
        self.assertNotContains(page, "凭证")
        self.assertNotContains(page, "invite_code")
        invite.refresh_from_db()
        self.assertIsNone(invite.used)
        self.assertRedirects(self.client.post(route, {**payload, "identifier": "00321"}), reverse("home"))

    def test_owner_only_invites_super_admin_and_registration_takes_a_free_seat(self):
        owner = Person.objects.create(username=Person.SITE_OWNER_USERNAME, role=Person.Role.MANAGER)
        for number, holder in enumerate((owner, self.manager, *self.people[:3]), start=1):
            holder.role = Person.Role.MANAGER
            holder.save(update_fields=["role"])
            Seat.objects.create(number=number, holder=holder)

        self.become(owner, "manage")
        invitations = reverse("invitations")
        self.assertContains(self.client.get(invitations), '<option value="manager">')
        response = self.client.post(invitations, {"action": "create", "count": "1", "role": "manager"})
        self.assertContains(response, "本次生成的链接")
        invite, link = response.context["links"][0]
        self.assertIn("/join/?invite=", link)
        self.assertContains(response, "复制注册链接")

        recipient = Client()
        route = link
        self.assertContains(recipient.get(route), "超级管理员")
        password = "Hillside!7256^"
        payload = {"identifier": "00323", "name": "受邀超管", "grade": "2026",
                   "password": password, "repeat": password, "role": "member"}
        self.assertContains(recipient.post(route, payload), "超管席位已满")
        self.assertFalse(Person.objects.filter(username="00323").exists())
        invite.refresh_from_db()
        self.assertIsNone(invite.used)
        self.client.post(reverse("roles"), {"identifier": self.people[0].username, "role": "member"})
        self.assertRedirects(recipient.post(route, payload), reverse("management"))

        new_super = Person.objects.get(username="00323", role=Person.Role.MANAGER)
        self.assertEqual(new_super.seat.number, 3)
        self.assertEqual(recipient.session["mode"], "manage")
        self.assertContains(recipient.post(route, {**payload, "identifier": "00324"}), "已使用")

    def test_account_lookup_and_login_status_only_apply_to_subordinates(self):
        Seat.objects.create(number=2, holder=self.manager)
        route = reverse("roles")
        account = self.people[0]
        self.become(self.reviewer, "manage")
        self.assertContains(self.client.get(route, {"q": account.label}), account.username)
        self.assertNotContains(self.client.get(route, {"q": self.reviewer2.label}), self.reviewer2.username)
        self.assertEqual(self.client.post(route, {
            "identifier": self.reviewer2.username, "role": "member", "is_active": "no",
        }).status_code, 403)
        self.assertEqual(self.client.post(route, {
            "identifier": account.username, "role": "reviewer",
        }).status_code, 403)
        self.assertRedirects(self.client.post(route, {
            "identifier": account.username, "role": "member", "is_active": "no",
        }), route)
        self.assertFalse(Person.objects.get(pk=account.pk).is_active)

        self.become(self.manager, "manage")
        self.assertContains(self.client.get(route, {"q": self.reviewer2.label}), self.reviewer2.username)
        self.assertRedirects(self.client.post(route, {
            "identifier": account.username, "role": "reviewer", "is_active": "yes",
        }), route)
        self.assertTrue(Person.objects.get(pk=account.pk, role="reviewer").is_active)

    def test_existing_super_admin_uses_latest_setup_link_and_signs_in(self):
        owner = Person.objects.create(username=Person.SITE_OWNER_USERNAME, role=Person.Role.MANAGER)
        Seat.objects.create(number=1, holder=owner)
        Seat.objects.create(number=2, holder=self.manager)
        account = self.manager
        account.set_unusable_password()
        account.save(update_fields=["password"])
        route = reverse("roles")
        setup = {"identifier": account.username, "action": "setup"}
        self.become(self.reviewer, "manage")
        self.assertEqual(self.client.post(route, setup).status_code, 403)
        self.become(owner, "manage")
        links = [self.client.post(route, setup).context["setup_link"] for _ in range(2)]
        recipient = Client()
        self.assertContains(recipient.get(reverse("set_password")), 'data-setup-password')
        password = "MossRiver!4021!"

        def payload(link):
            reference, token = link.split("#")[1].split(".")
            return {"reference": reference, "token": token, "password": password, "repeat": password}

        self.assertContains(recipient.post(reverse("activate"), payload(links[1])), "凭证有误")
        self.assertContains(recipient.post(reverse("set_password"), payload(links[0])), "凭证有误")
        self.assertRedirects(recipient.post(reverse("set_password"), payload(links[1])), reverse("staff_signin"))
        self.assertContains(recipient.post(reverse("set_password"), payload(links[1])), "凭证有误")
        self.assertContains(self.client.post(route, setup), "尚未设置密码")
        self.assertRedirects(recipient.post(reverse("staff_signin"), {
            "identifier": account.username, "password": password,
        }), reverse("management"))
        self.assertEqual(Person.objects.get(pk=account.pk).seat.number, 2)

    def test_setup_link_is_invalid_after_the_target_is_promoted(self):
        from .identity import issue_setup_link

        owner = Person.objects.create(username=Person.SITE_OWNER_USERNAME, role=Person.Role.MANAGER)
        Seat.objects.create(number=1, holder=owner)
        Seat.objects.create(number=2)
        account = self.people[0]
        account.set_unusable_password()
        account.save(update_fields=["password"])
        _, code = issue_setup_link(self.reviewer, account.username)
        self.become(owner, "manage")
        self.assertRedirects(self.client.post(reverse("roles"), {
            "identifier": account.username, "role": "manager",
        }), reverse("roles"))
        reference, token = code.split(".")
        password = "MossRiver!4021!"
        self.assertContains(Client().post(reverse("set_password"), {
            "reference": reference, "token": token, "password": password, "repeat": password,
        }), "凭证有误")
        self.assertFalse(Person.objects.get(pk=account.pk).has_usable_password())

    def test_export_preserves_text_and_is_super_only(self):
        self.claim(title="=2+2")
        write_awards(self.term, entries_for(self.term))
        self.become(self.reviewer, "manage")
        self.assertEqual(self.client.post(reverse("exports"), {"kind": "people", "term": self.term.pk}).status_code, 403)
        self.become(self.manager, "manage")
        response = self.client.post(reverse("exports"), {"kind": "people", "term": self.term.pk})
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook["个人明细"]["A2"].value, "000")
        self.assertEqual(workbook["个人明细"]["E2"].data_type, "s")

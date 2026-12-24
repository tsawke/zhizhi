import re
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from PIL import Image, UnidentifiedImageError
from django import forms
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import Activity, Announcement, Claim, IdentityRequest, MonthlyReport, Person, StudyGroup, Task
from .scoring import DAILY, eligible


ID_PATTERN = r"^[0-9A-Za-z][0-9A-Za-z_-]{2,29}$"
FILE_TYPES = {
    ".jpg": ("image", "JPEG"), ".jpeg": ("image", "JPEG"), ".png": ("image", "PNG"),
    ".webp": ("image", "WEBP"), ".pdf": ("pdf", None), ".docx": ("office", "word/document.xml"),
    ".xlsx": ("office", "xl/workbook.xml"), ".pptx": ("office", "ppt/presentation.xml"),
}


def normalized_id(identifier):
    value = identifier.strip().upper()
    if not re.fullmatch(ID_PATTERN, value):
        raise ValidationError("请输入有效学号。")
    return value


def validate_uploads(files):
    if len(files) > 10 or sum(f.size for f in files) > 50 * 1024**2:
        raise ValidationError("每次最多 10 份附件，合计不超过 50 MB。")
    for upload in files:
        ext = Path(upload.name).suffix.lower()
        member = FILE_TYPES.get(ext)
        if not member or not upload.size:
            raise ValidationError("支持 JPG、PNG、WebP、PDF、DOCX、XLSX、PPTX。视频请填写受控链接。")
        kind, signature = member
        maximum = 5 if kind == "image" else 20
        if upload.size > maximum * 1024**2:
            raise ValidationError(f"{upload.name} 超过 {maximum} MB。")
        try:
            if kind == "image":
                with Image.open(upload) as image:
                    if image.format != signature or image.width * image.height > 30_000_000:
                        raise ValidationError("图片格式或像素尺寸不符合要求。")
                    image.verify()
            elif kind == "pdf":
                if upload.read(5) != b"%PDF-":
                    raise ValidationError("文件内容与 PDF 扩展名不符。")
            else:
                with ZipFile(upload) as archive:
                    names = archive.namelist()
                    if signature not in names or any("vbaproject" in name.lower() for name in names):
                        raise ValidationError("请上传格式匹配且不含宏的 Office 文档。")
        except (BadZipFile, UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError) as exc:
            raise ValidationError(f"{upload.name} 无法读取。") from exc
        finally:
            upload.seek(0)


class DateInput(forms.DateInput):
    input_type = "date"

    def __init__(self, attrs=None, format="%Y-%m-%d"):
        super().__init__(attrs, format)


class TimeInput(forms.TimeInput):
    input_type = "time"

    def __init__(self, attrs=None, format="%H:%M"):
        super().__init__(attrs, format)


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, attrs=None, format="%Y-%m-%dT%H:%M"):
        super().__init__(attrs, format)


class IdentityForm(forms.ModelForm):
    identifier = forms.CharField(label="学号", max_length=30)
    name = forms.CharField(label="姓名", max_length=50)

    class Meta:
        model = IdentityRequest
        fields = ("identifier", "name", "grade", "major")

    def __init__(self, *args, recovery=False, **kwargs):
        super().__init__(*args, **kwargs)
        if recovery:
            del self.fields["grade"]
            del self.fields["major"]
        else:
            self.fields["grade"].required = True

    def clean_identifier(self):
        return normalized_id(self.cleaned_data["identifier"])


class InvitationRegistrationForm(IdentityForm):
    class Meta(IdentityForm.Meta):
        labels = {"major": "专业或意向专业（选填）"}

    password = forms.CharField(
        help_text="至少 12 个字符，请避免使用纯数字或常见密码。",
        label="设置密码", max_length=128, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    repeat = forms.CharField(
        label="确认密码", max_length=128, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_identifier(self):
        identifier = super().clean_identifier()
        if identifier == Person.SITE_OWNER_USERNAME:
            raise ValidationError("该标识用于站点管理员登录。")
        return identifier

    def clean(self):
        values = super().clean()
        password = values.get("password")
        if password and values.get("repeat") and values["repeat"] != password:
            self.add_error("repeat", "两次输入的密码不同。")
        if password:
            account = Person(username=values.get("identifier", ""), first_name=values.get("name", ""))
            try:
                validate_password(password, user=account)
            except ValidationError as error:
                self.add_error("password", error)
        return values


class RedeemForm(forms.Form):
    reference = forms.RegexField(label="申请编号", regex=r"^[0-9a-f]{24}$", max_length=24)
    token = forms.CharField(label="一次性凭证", max_length=96, widget=forms.PasswordInput)
    password = forms.CharField(label="设置密码", max_length=128, strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    repeat = forms.CharField(label="确认密码", max_length=128, strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))

    def clean(self):
        values = super().clean()
        password = values.get("password")
        if password:
            validate_password(password)
        if password and values.get("repeat") != password:
            self.add_error("repeat", "两次输入的密码不同。")
        return values


class SetupPasswordForm(RedeemForm):
    reference = forms.RegexField(
        label="申请编号", regex=r"^[0-9a-f]{24}$", max_length=24, widget=forms.HiddenInput,
    )
    token = forms.RegexField(
        label="设密凭证", regex=r"^[A-Za-z0-9_-]{32}$", max_length=32, widget=forms.HiddenInput,
    )


class GroupForm(forms.ModelForm):
    class Meta:
        model = StudyGroup
        fields = ("title", "topic", "description", "recruiting")
        labels = {"title": "小组名称", "topic": "学习主题", "description": "小组简介"}


class AnnouncementForm(forms.ModelForm):
    class Meta:
        model = Announcement
        fields = ("title", "content")
        labels = {"title": "标题", "content": "公告正文"}


class ReportForm(forms.ModelForm):
    month = forms.DateField(label="归属月份", widget=DateInput, help_text="填写该月任意一天。")

    class Meta:
        model = MonthlyReport
        fields = ("month", "body", "result", "result_author", "url", "permission")
        labels = {"body": "共学情况、困难及下月安排", "result": "精选共享成果", "result_author": "成果作者", "url": "成果链接", "permission": "作者同意向平台参与者共享"}

    def clean_month(self):
        return self.cleaned_data["month"].replace(day=1)

    def clean(self):
        values = super().clean()
        if values.get("result") and not values.get("result_author"):
            self.add_error("result_author", "有精选成果时请注明作者。")
        if values.get("url") and not values["url"].startswith("https://"):
            self.add_error("url", "仅支持 HTTPS 链接。")
        return values


class ActivityForm(forms.ModelForm):
    day = forms.DateField(label="活动日期", widget=DateInput)
    points = forms.IntegerField(label="完成后积分", min_value=1, max_value=120)

    class Meta:
        model = Activity
        fields = ("title", "code", "day", "category", "points", "requirements")
        labels = {"title": "活动名称", "code": "活动编号", "category": "类别", "requirements": "合格签到条件"}


class ClaimForm(forms.ModelForm):
    task = forms.ChoiceField(label="任务", choices=[pair for pair in Task.choices if pair[0] != Task.KEY])
    day = forms.DateField(label="完成日期", widget=DateInput)
    at = forms.TimeField(label="开始时间", required=False, widget=TimeInput)
    minutes = forms.IntegerField(label="有效学习或服务分钟", required=False, min_value=0, max_value=1440)
    attendees = forms.ModelMultipleChoiceField(label="实际参加者", queryset=Person.objects.none(), required=False,
                                               widget=forms.CheckboxSelectMultiple)
    original_claim = forms.ModelChoiceField(label="升级关联原记录", queryset=Claim.objects.none(), required=False)
    representative = forms.BooleanField(label="指定为当周团队计分共学", required=False)

    class Meta:
        model = Claim
        fields = ("task", "title", "day", "at", "minutes", "place", "event_code", "body",
                  "url", "attendees", "representative", "original_claim")
        labels = {"title": "主题", "body": "学习复盘、成果或贡献说明", "url": "受控证明链接",
                  "place": "地点或线上方式", "event_code": "场次编号"}
        widgets = {"body": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, person, term, group=None, files_for_proof=(), draft=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.term, self.person, self.group = term, person, group
        self.files_for_proof = files_for_proof
        self.draft = draft
        if not group or person.pk not in (group.leader_id, group.delegate_id):
            self.fields["task"].choices = [pair for pair in self.fields["task"].choices if pair[0] != Task.GROUP]
            del self.fields["attendees"]
            del self.fields["representative"]
        else:
            self.fields["attendees"].queryset = Person.objects.filter(memberships__group=group).distinct().order_by("username")
            self.fields["attendees"].label_from_instance = lambda user: user.label
            if self.instance.pk:
                self.initial["attendees"] = list(self.instance.attendance.values_list("person_id", flat=True))
        self.fields["original_claim"].queryset = Claim.objects.filter(
            term=term, state=Claim.State.CREDITED, task__in=(Task.CHECKIN, Task.STUDY, Task.GROUP)
        ).filter(awards__person=person, awards__actual__gt=0).distinct()
        self.fields["day"].initial = timezone.localdate()

    def clean(self):
        values = super().clean()
        day, task = values.get("day"), values.get("task")
        if not day or not task:
            return values
        if not self.term.start <= day <= min(self.term.end, timezone.localdate()):
            self.add_error("day", "请选择本学期内已经完成的日期。")
        values["minutes"] = values.get("minutes") or 0
        url = values.get("url", "")
        if url and not url.startswith("https://"):
            self.add_error("url", "仅支持 HTTPS 链接。")
        if self.draft:
            return values
        existing_files = self.instance.pk and self.instance.attachments.filter(cleared__isnull=True).exists()
        body = values.get("body")
        if task in DAILY and not (body or self.files_for_proof or existing_files):
            self.add_error("body", "请填写文字复盘或上传照片。")
        if task == Task.STUDY and not 50 <= values["minutes"] <= 100:
            self.add_error("minutes", "个人自习须填写 50 至 100 分钟。")
        if task == Task.GROUP:
            attendees = set(values.get("attendees", []).values_list("pk", flat=True)) if values.get("attendees") is not None else set()
            allowed = set(eligible(self.group, day).values_list("person_id", flat=True))
            if len(attendees) < 2 or attendees - allowed:
                self.add_error("attendees", "请选择当天至少两位有效在组的实际参加者。")
            if not 50 <= values["minutes"] <= 100:
                self.add_error("minutes", "小组共学须填写 50 至 100 分钟。")
            if not values.get("place"):
                self.add_error("place", "请填写地点或线上方式。")
        if task == Task.SERVICE and values["minutes"] < 30:
            self.add_error("minutes", "请填写至少 30 分钟的可核验服务时长。")
        if task not in DAILY and not body:
            self.add_error("body", "请填写任务事实、成果或证据说明。")
        if task in {Task.GROUP, Task.SERVICE, Task.GENERAL, Task.BONUS} and not values.get("event_code"):
            self.add_error("event_code", "请填写活动或场次编号。")
        if task == Task.UPGRADE:
            base = values.get("original_claim")
            if not base or (base and base.day != day):
                self.add_error("original_claim", "请选择与完成日期相同的原记录。")
            elif base.upgrades.filter(owner=self.person).exclude(pk=self.instance.pk).exclude(
                state__in=(Claim.State.DRAFT, Claim.State.VOID, Claim.State.CLOSED)
            ).exists():
                self.add_error("original_claim", "该记录已经有一笔专项升级。")
        return values

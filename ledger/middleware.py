from django.conf import settings
from django.urls import reverse


class PrivateResponses:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info == reverse("join"):
            response["Referrer-Policy"] = "strict-origin"
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        return response


def shell_context(request):
    navigation = [
        ("home", "首页", "home"), ("activities", "活动", "calendar"),
        ("submit", "提交", "plus"), ("groups", "小组", "people"), ("account", "我的", "user"),
    ]
    staff = request.user.is_authenticated and request.user.role != "member"
    return {
        "primary_nav": [{"url": reverse(route), "label": label, "icon": icon} for route, label, icon in navigation],
        "admin_mode": staff and request.session.get("mode") == "manage",
        "preview": settings.PREVIEW,
    }

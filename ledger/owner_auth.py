import json
import socket
from http.client import HTTPConnection, HTTPException

from django.conf import settings
from django.views.decorators.debug import sensitive_variables


class OwnerIdentityUnavailable(Exception):
    """The central account could not be checked."""


class OwnerIdentityConnection(HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=6)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


@sensitive_variables("password", "payload")
def verify_owner_password(password):
    if not settings.OWNER_IDENTITY_SOCKET or not hasattr(socket, "AF_UNIX"):
        raise OwnerIdentityUnavailable

    payload = json.dumps(
        {"mode": "authenticate", "username": settings.ZHIZHI_OWNER_USERNAME.lower(), "password": password}, ensure_ascii=False
    ).encode("utf-8")
    if len(payload) > 4096:
        return False

    connection = OwnerIdentityConnection(settings.OWNER_IDENTITY_SOCKET)
    try:
        connection.request("POST", "/verify", payload, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status == 401:
                return False
            if response.status != 200:
                raise OwnerIdentityUnavailable
            profile = json.loads(response.read(4096))
    except (OSError, HTTPException, ValueError):
        raise OwnerIdentityUnavailable from None
    finally:
        connection.close()
    if not isinstance(profile, dict):
        raise OwnerIdentityUnavailable
    return profile.get("username") == settings.ZHIZHI_OWNER_USERNAME.lower() and profile.get("active") is True and profile.get("admin") is True

"""HTTP client for the QR-only flow observed on IMAU's own login page."""

import base64
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx

from .exam_contract import APP_HOST, CONTROLLER, CURRENT, ENTRY, EXAMS, TERMS, verify


SSO = "https://ids.imau.edu.cn"
LOGIN = SSO + "/authserver/login"
QR = SSO + "/authserver/qrCode/"
KNOWN_FORM = {"lt", "uuid", "cllt", "dllt", "execution", "_eventId", "rmShown"}
ENTRY_PATH = urlsplit(ENTRY).path
REDIRECTS = {301, 302, 303, 307, 308}
TOKEN = re.compile(r"[A-Za-z0-9_+\-/=]{12,100}")
POLL_SECONDS = 3
LOCAL_LIMIT = 240
AGENT = "Mozilla/5.0 IMAU-ExamSync/0.1"
FORM = "application/x-www-form-urlencoded; charset=UTF-8"


class AuthFlowError(Exception):
    """Safe UI error without school URLs, credentials or raw response bodies."""


class QRForm(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.fields = None
        self.action = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            if self.fields is None and attrs.get("id") == "qrLoginForm" and attrs.get("method", "").lower() == "post":
                self.active = True
                self.fields = {}
                self.action = attrs.get("action", "")
        elif tag == "input" and self.active and attrs.get("type", "").lower() == "hidden":
            key = attrs.get("name")
            if key in KNOWN_FORM:
                self.fields[key] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.active = False


def parse_form(body):
    parser = QRForm()
    parser.feed(body)
    if (not parser.fields or set(parser.fields) != KNOWN_FORM or parser.fields["cllt"] != "qrLogin"
            or parser.fields["_eventId"] != "submit" or not parser.fields["execution"]):
        raise AuthFlowError("学校二维码登录页面结构已变化。")
    action = urlsplit(urljoin(LOGIN, parser.action))
    if action.scheme != "https" or action.netloc != "ids.imau.edu.cn" or action.path != "/authserver/login":
        raise AuthFlowError("学校二维码表单地址无法验证。")
    return parser.fields


def permitted_redirect(base, location):
    dest = urlsplit(urljoin(str(base), location))
    if dest.username or dest.password or dest.fragment or dest.port not in (None, 80, 443):
        raise AuthFlowError("重定向地址无法验证。")
    if dest.hostname == "ids.imau.edu.cn" and dest.path == "/authserver/login":
        # The previously observed HTTP hop redirects to this same HTTPS URL.
        if dest.scheme in {"http", "https"}:
            return dest._replace(scheme="https", netloc="ids.imau.edu.cn").geturl()
    if dest.scheme == "https" and dest.hostname == APP_HOST and dest.port in (None, 443) and dest.path == ENTRY_PATH:
        return dest.geturl()
    raise AuthFlowError("学校跳转到了本次认证范围之外。")


def service_parameter(url):
    service = parse_qs(urlsplit(url).query).get("service", [])
    if len(service) != 1:
        raise AuthFlowError("学校登录服务参数无法验证。")
    selected = urlsplit(service[0])
    if (selected.hostname != APP_HOST or selected.scheme != "https" or selected.port not in (None, 443)
            or selected.path != ENTRY_PATH or selected.query or selected.fragment or selected.username or selected.password):
        raise AuthFlowError("学校登录目标与考试应用不一致。")
    return service[0]


def verified_state_from(client):
    # Keep only cookies the HTTP client would actually attach to the three app endpoints.
    from http.cookiejar import CookieJar
    from urllib.request import Request

    jar = client.cookies.jar
    selected = {}
    for cookie in jar:
        if cookie.domain.lstrip(".") not in {APP_HOST, "imau.edu.cn"} or cookie.is_expired():
            continue
        one_cookie = CookieJar()
        one_cookie.set_cookie(cookie)
        req = Request(CONTROLLER + CURRENT)
        one_cookie.add_cookie_header(req)
        if req.has_header("Cookie"):
            selected[(cookie.domain, cookie.path, cookie.name)] = {
                "domain": cookie.domain, "path": cookie.path, "name": cookie.name, "value": cookie.value,
                "secure": cookie.secure, "expires": cookie.expires if cookie.expires is not None else -1,
            }
    if not selected:
        raise AuthFlowError("没有收到可用于考试接口的应用会话。")
    headers = {"origin": "https://" + APP_HOST, "referer": ENTRY, "x-requested-with": "XMLHttpRequest",
               "accept": "application/json, text/javascript, */*; q=0.01",
               "content-type": FORM, "user-agent": AGENT}
    return {"captured_at": datetime.now(timezone.utc).isoformat(), "storage": {"cookies": list(selected.values()), "origins": []},
            "requests": {name: {"headers": headers.copy(), "code": "0"} for name in (CURRENT, TERMS, EXAMS)}}


def stamp():
    return str(time.time_ns() // 1_000_000)


class OfficialQR:
    def __init__(self):
        self.client = httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=12,
                                        headers={"User-Agent": AGENT})
        self.uuid = None
        self.form = None
        self.login_url = None
        self.service = None

    async def close(self):
        await self.client.aclose()
        self.uuid = self.form = self.login_url = self.service = None

    async def start(self):
        response = await self.client.get(ENTRY)
        if response.status_code not in REDIRECTS:
            raise AuthFlowError("考试应用没有进入学校统一认证。")
        self.login_url = permitted_redirect(response.url, response.headers.get("location", ""))
        self.service = service_parameter(self.login_url)
        page = await self.client.get(self.login_url)
        if page.status_code != 200 or "text/html" not in page.headers.get("content-type", ""):
            raise AuthFlowError("学校登录页暂不可用。")
        self.form = parse_form(page.text)
        token = await self.client.get(QR + "getToken", params={"ts": stamp()}, headers={
            "Referer": self.login_url, "X-Requested-With": "XMLHttpRequest", "Accept": "text/plain, */*; q=0.01"})
        if token.status_code != 200 or not TOKEN.fullmatch(token.text.strip()):
            raise AuthFlowError("学校没有发放有效二维码。")
        self.uuid = token.text.strip()
        image = await self.client.get(QR + "getCode", params={"uuid": self.uuid}, headers={"Referer": self.login_url})
        if (image.status_code != 200 or not image.headers.get("content-type", "").lower().startswith("image/png")
                or len(image.content) > 100_000 or not image.content.startswith(b"\x89PNG\r\n\x1a\n")):
            raise AuthFlowError("学校返回的二维码图片无法验证。")
        return base64.b64encode(image.content).decode("ascii")

    async def poll(self):
        response = await self.client.get(QR + "getStatus.htl", params={"ts": stamp(), "uuid": self.uuid},
            headers={"Referer": self.login_url, "X-Requested-With": "XMLHttpRequest", "Accept": "text/plain, */*; q=0.01"})
        if response.status_code != 200 or response.text.strip() not in {"0", "1", "2", "3"}:
            raise AuthFlowError("学校二维码状态无法确认。")
        return {"0": "waiting", "2": "scanned", "3": "expired", "1": "confirmed"}[response.text.strip()]

    async def complete(self):
        response = await self.client.post(LOGIN + "?display=qrLogin&service=" + quote(self.service, safe=""),
            data={**self.form, "uuid": self.uuid}, headers={"Origin": SSO, "Referer": self.login_url})
        for _ in range(6):
            if response.status_code not in REDIRECTS:
                break
            target = permitted_redirect(response.url, response.headers.get("location", ""))
            # A successful QR submission hands off to the fixed CAS application, never to arbitrary services.
            if urlsplit(target).hostname != APP_HOST:
                raise AuthFlowError("扫码已确认，但学校没有签发考试应用会话。")
            response = await self.client.get(target)
        if response.status_code != 200 or response.url.host != APP_HOST or response.url.path != ENTRY_PATH:
            raise AuthFlowError("扫码已确认，但考试应用登录未完成。")
        state = verified_state_from(self.client)
        term, rows = await verify(state)
        return state, term, rows

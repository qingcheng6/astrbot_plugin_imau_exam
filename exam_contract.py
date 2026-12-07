"""Standalone HTTPX query contract, using the verified ExamSync parser and validation."""

import json
import re
from hashlib import sha256
from datetime import datetime
from http.cookiejar import Cookie, CookieJar
from urllib.parse import urlencode, urlsplit

import httpx


ENTRY = "https://ehallapp.imau.edu.cn/qljfwapp/sys/lwPsExamSchedule/index.do"
APP_HOST = urlsplit(ENTRY).hostname
CONTROLLER = ENTRY.rsplit("/", 1)[0] + "/modules/ksapController/"
CURRENT, TERMS, EXAMS = "getDqXnXq.do", "getXnxq.do", "getKsap.do"
GROUPS = ("completeKs", "notUrgentKs", "todayKs", "urgentKs")


class SyncError(Exception):
    """A safe failure from a verified exam endpoint."""


class AuthRequired(SyncError):
    pass


class NetworkRestricted(SyncError):
    pass


class TransientQueryError(SyncError):
    pass


def auth_redirect(url):
    host = urlsplit(url).hostname
    if host == "ids.imau.edu.cn":
        raise AuthRequired("学校统一身份认证要求重新登录，请执行 login。")
    if host == "vpn.imau.edu.cn":
        raise NetworkRestricted("当前网络被重定向到校园 VPN，请通过学校允许的网络访问后重试。")


def detect_auth_message(sample):
    sample = sample.casefold()
    if "vpn.imau.edu.cn" in sample:
        raise NetworkRestricted("当前网络需要学校的校园 VPN 认证。")
    if any(marker in sample for marker in (
        "ids.imau.edu.cn/authserver/login", "/authserver/login", "统一身份认证", "请重新登录",
        "未登录", "登录已过期", "session expired",
    )):
        raise AuthRequired("考试应用拒绝当前会话，请执行 login 检查登录状态或权限。")


def decode(endpoint, status, headers, body, expected_code):
    auth_redirect(headers.get("location", ""))
    if status in (401, 403):
        raise AuthRequired("考试应用拒绝当前会话，请执行 login 检查登录状态或权限。")
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    is_json = media_type == "application/json" or media_type.endswith("+json")
    if not is_json:
        detect_auth_message(body[:65_536].decode("utf-8", errors="ignore"))
    if status in (408, 500, 502, 503, 504):
        raise TransientQueryError(f"{endpoint} 返回暂时性 HTTP {status}。")
    if status != 200:
        raise SyncError(f"{endpoint} 返回 HTTP {status}。")
    if not is_json:
        raise SyncError(f"{endpoint} 返回非 JSON 内容，无法确认查询成功。")
    try:
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("code") != expected_code and isinstance(payload.get("msg"), str):
            detect_auth_message(payload["msg"])
        if not isinstance(payload, dict) or payload.get("code") != expected_code:
            raise SyncError(f"{endpoint} 返回未通过校验的业务状态。")
        return payload["data"]
    except (ValueError, KeyError):
        raise SyncError(f"{endpoint} 的 JSON 响应缺少有效数据。") from None


def cookie_jar(storage):
    jar = CookieJar()
    for item in storage["cookies"]:
        domain = item["domain"]
        if domain.lstrip(".") not in {APP_HOST, "imau.edu.cn"}:
            continue
        expires = item["expires"]
        jar.set_cookie(Cookie(
            version=0, name=item["name"], value=item["value"], port=None, port_specified=False,
            domain=domain, domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
            path=item["path"], path_specified=True, secure=item["secure"],
            expires=None if expires < 0 else int(expires), discard=expires < 0,
            comment=None, comment_url=None, rest={},
        ))
    return jar


async def query(client, auth, endpoint, parameters):
    request = auth["requests"][endpoint]
    form = urlencode({"data": json.dumps(parameters, ensure_ascii=False, separators=(",", ":"))})
    response = await client.post(CONTROLLER + endpoint, headers=request["headers"], content=form)
    return decode(endpoint, response.status_code, response.headers, response.content, request["code"])


def parse_term(data, keys=("XN", "XQ")):
    if not isinstance(data, dict):
        raise SyncError("学期接口返回了异常结构。")
    year, term = (data.get(key) for key in keys)
    if not isinstance(year, str) or not re.fullmatch(r"[0-9]{4}", year):
        raise SyncError("学期接口返回了意外的学年格式。")
    if not isinstance(term, str) or not re.fullmatch(r"[0-9]{1,2}", term):
        raise SyncError("学期接口返回了意外的学期格式。")
    return year, term


def optional_text(row, key):
    value = row.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise SyncError("考试记录包含意外的字段类型。")
    return value


def exam_timestamp(value):
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise SyncError("考试时间格式与已验证格式不符。") from None


FIELD_MAP = {
    "id": "WID", "academic_year": "XN", "semester": "XQ",
    "course_code": "KCDM", "course_name": "KCMC", "location": "KSDD",
    "exam_date": "KSKSSJ", "start_time": "KSKSSJ", "end_time": "KSJSSJ",
    "display_time": "KSKSJS", "campus": None, "seat_number": None, "exam_type": None, "status": None,
}


def normalize(data, term):
    if not isinstance(data, dict) or set(data) != set(GROUPS) or any(not isinstance(data[key], list) for key in GROUPS):
        raise SyncError("考试接口未返回已验证的四组记录。")
    result = {}
    for group in GROUPS:
        for raw in data[group]:
            if parse_term(raw) != term or not optional_text(raw, "WID") or not optional_text(raw, "KCMC"):
                raise SyncError("考试记录缺少标识、课程名称或与查询学期不一致。")
            record = {field: optional_text(raw, key) if key else None for field, key in FIELD_MAP.items()}
            start = exam_timestamp(record["start_time"])
            end = exam_timestamp(record["end_time"])
            record["exam_date"] = start.date().isoformat() if start else None
            record["start_time"] = start.time().isoformat() if start else None
            record["end_time"] = end.time().isoformat() if end else None
            record["raw"] = {key: raw[key] for key in set(FIELD_MAP.values()) - {None} if key in raw}
            prior = result.get(record["id"])
            if prior is not None:
                for field in FIELD_MAP:
                    if prior[field] is not None and record[field] is not None and prior[field] != record[field]:
                        raise SyncError("同一学期的重复 WID 返回了相互冲突的考试字段。")
                    if record[field] is None:
                        record[field] = prior[field]
                record["raw"] = {**prior["raw"], **{key: value for key, value in record["raw"].items() if value}}
            result[record["id"]] = record
    return result


async def get_terms(client, auth):
    current = parse_term(await query(client, auth, CURRENT, {}))
    data = await query(client, auth, TERMS, {})
    if not isinstance(data, list) or not data:
        raise SyncError("可选学期列表为空或格式异常。")
    terms = dict.fromkeys(parse_term(item, ("XNZ", "XQZ")) for item in data)
    if current not in terms:
        raise SyncError("当前学期不在可选学期列表中。")
    return current, list(terms)


async def verify(auth, *, require_identity=False):
    async with httpx.AsyncClient(cookies=cookie_jar(auth["storage"]), follow_redirects=False,
                                 timeout=15, trust_env=False) as client:
        term, _ = await get_terms(client, auth)
        data = await query(client, auth, EXAMS, dict(zip(("XN", "XQ"), term)))
        rows = normalize(data, term)
        identifiers = [row.get("XSBH") for group in GROUPS for row in data[group]]
        account = identifiers[0].strip() if identifiers and isinstance(identifiers[0], str) else ""
        fingerprint = (sha256(("imau-exam-account/" + account).encode()).hexdigest()
                       if account and all(isinstance(value, str) and value.strip() == account for value in identifiers) else None)
        original = auth.get("account_fingerprint")
        if require_identity and not fingerprint:
            raise AuthRequired("本次查询无法从学校响应确认账号身份，原有绑定已保留。")
        if original and fingerprint and original != fingerprint:
            raise AuthRequired("当前会话身份与原绑定不一致。")
        if fingerprint:
            auth["account_fingerprint"] = fingerprint
        return term, rows

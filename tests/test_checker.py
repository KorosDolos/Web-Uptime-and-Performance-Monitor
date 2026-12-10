import httpx

from monitor.checker import check_target
from monitor.config import Target


def make(handler):
    return httpx.MockTransport(handler)


def test_up_records_timings():
    t = Target(name="a", url="https://a.test")
    r = check_target(t, transport=make(lambda req: httpx.Response(200, text="hello")))
    assert r.is_up and r.status_code == 200 and r.error is None
    assert r.response_ms is not None and r.ttfb_ms is not None and r.ttfb_ms <= r.response_ms


def test_bad_status_is_down():
    t = Target(name="a", url="https://a.test")
    r = check_target(t, transport=make(lambda req: httpx.Response(503)))
    assert not r.is_up and r.status_code == 503 and "503" in r.error


def test_expected_status_list():
    t = Target(name="a", url="https://a.test", expected_status=(204,))
    assert check_target(t, transport=make(lambda req: httpx.Response(204))).is_up
    assert not check_target(t, transport=make(lambda req: httpx.Response(200))).is_up


def test_keyword_present_and_missing():
    t = Target(name="a", url="https://a.test", keyword="Welcome")
    assert check_target(t, transport=make(lambda req: httpx.Response(200, text="<h1>Welcome</h1>"))).is_up
    r = check_target(t, transport=make(lambda req: httpx.Response(200, text="Maintenance")))
    assert not r.is_up and "Keyword" in r.error


def test_timeout_and_connect_errors_do_not_raise():
    t = Target(name="a", url="https://a.test")

    def timeout(req):
        raise httpx.ConnectTimeout("boom")

    def refused(req):
        raise httpx.ConnectError("Connection refused")

    r1 = check_target(t, transport=make(timeout))
    r2 = check_target(t, transport=make(refused))
    assert not r1.is_up and r1.error == "Connection timed out" and r1.status_code is None
    assert not r2.is_up and "ConnectError" in r2.error


def test_custom_headers_and_method_sent():
    seen = {}

    def handler(req):
        seen["method"] = req.method
        seen["auth"] = req.headers.get("authorization")
        seen["ua"] = req.headers.get("user-agent")
        return httpx.Response(200)

    t = Target(name="a", url="https://a.test", method="HEAD", headers={"Authorization": "Bearer x"})
    assert check_target(t, transport=make(handler)).is_up
    assert seen["method"] == "HEAD" and seen["auth"] == "Bearer x" and "web-uptime-monitor" in seen["ua"]

import json

import httpx

from monitor.alerts import TelegramNotifier, format_duration


def test_disabled_notifier_does_not_send():
    n = TelegramNotifier(None, None)
    assert not n.enabled and n.send("x") is False


def test_send_ok_and_html_escaped():
    captured = {}

    def handler(req):
        captured["url"] = str(req.url)
        captured["body"] = json.loads(req.content)
        return httpx.Response(200, json={"ok": True})

    n = TelegramNotifier("TOKEN", "123", transport=httpx.MockTransport(handler))
    assert n.notify_down("A <b>", "https://a.test/?x=1&y=2", "boom <err>", 2)
    assert captured["url"].endswith("/botTOKEN/sendMessage")
    assert captured["body"]["chat_id"] == "123"
    assert "&lt;b&gt;" in captured["body"]["text"] and "&amp;y=2" in captured["body"]["text"]


def test_bad_token_not_retried():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, json={"ok": False})

    n = TelegramNotifier("bad", "1", transport=httpx.MockTransport(handler), retries=3)
    assert n.send("x") is False and len(calls) == 1


def test_format_duration():
    assert format_duration(0) == "0s"
    assert format_duration(59) == "59s"
    assert format_duration(3661) == "1h 1m 1s"
    assert format_duration(90000) == "1d 1h"

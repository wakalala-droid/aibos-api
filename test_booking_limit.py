"""
Whose allowance a booking request uses (2 January 2027).

The website booking route takes 10 requests an hour from one address. It read
the last entry of X-Forwarded-For, which on Render is one of Render's own
private addresses: every guest shared a few allowances, and one script could
close the booking form for everybody. Measured on the live service, the header
arrives as

    whatever the caller sent, the real address, Cloudflare, Render

and CF-Connecting-IP is the real address. Cloudflare answers 403 itself when a
caller sends a CF-Connecting-IP of their own, so nobody can pick one. That is
Render's doing, so on any other host the header is not believed.
"""

import main
import rate_limit
from test_booking_sent_twice import _send
from test_website_checkout import site  # noqa: F401 (the fixture)

REAL_CHECK = rate_limit.check
RENDER = "172.70.1.2, 10.16.0.9"       # what the platform adds after every guest


def _from(site, address, claimed="", cloudflare=True):
    chain = ", ".join(x for x in (claimed, address, RENDER) if x)
    site.client.headers["x-forwarded-for"] = chain
    site.client.headers.pop("cf-connecting-ip", None)
    if cloudflare:
        site.client.headers["cf-connecting-ip"] = address
    return _send(site)


def _limited(monkeypatch):
    monkeypatch.setattr(main, "_host_name", lambda: "render")
    monkeypatch.setattr(main.rate_limit, "check", REAL_CHECK)
    monkeypatch.setattr(rate_limit, "_HITS", {})


def test_one_address_using_its_allowance_leaves_everyone_elses_alone(site, monkeypatch):
    _limited(monkeypatch)
    assert [_from(site, "102.1.1.1").status_code for _ in range(10)] == [200] * 10
    stopped = _from(site, "102.1.1.1")
    assert stopped.status_code == 429 and int(stopped.headers["retry-after"]) > 0
    # Another guest, arriving through the same Cloudflare and Render addresses.
    assert _from(site, "102.2.2.2").status_code == 200


def test_a_made_up_address_buys_no_new_allowance(site, monkeypatch):
    _limited(monkeypatch)
    codes = [_from(site, "102.1.1.1", claimed=f"8.8.8.{i}").status_code for i in range(11)]
    assert codes == [200] * 10 + [429]


def test_when_the_header_is_missing_or_cannot_be_trusted_the_last_entry_counts(site, monkeypatch):
    seen = []
    monkeypatch.setattr(main.rate_limit, "check", lambda who, *a, **k: seen.append(who) or (True, 0))
    monkeypatch.setattr(main, "_host_name", lambda: "render")
    _from(site, "102.1.1.1", claimed="8.8.8.8", cloudflare=False)
    monkeypatch.setattr(main, "_host_name", lambda: "railway")
    _from(site, "102.1.1.1")                       # here a caller could have sent it
    assert seen == ["ip:10.16.0.9"] * 2

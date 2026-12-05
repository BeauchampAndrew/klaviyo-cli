"""ab-test and ab-results: campaign A/B tests through the 2026-10-15 API."""

from unittest.mock import patch

from click.testing import CliRunner

from klaviyo_cli.cli import main
from klaviyo_cli.transport import APIError
from tests.test_campaigns import _api, _message, _variation

CLICKS_EVEN = {"winner_metric": "clicks_unique", "winner_percentage": 0, "winner_wait_hours": 24}


def _a(**details):
    base = {"from_email": "support@example.com", "from_label": "Example",
            "preview_text": "Ends tonight", "subject": "Long version"}
    base.update(details)
    return _variation(vid="VA", **base)


def _b(subject="Short version", template="TB"):
    return _variation(vid="VB", subject=subject, template_id=template)


def _draft(**kw):
    return _message(variations=[_a()], **kw)


def _tested(ab_test=CLICKS_EVEN, variations=None, strategy="content_variation"):
    return _message(variations=variations or [_a(), _b()], ab_test=ab_test,
                    send_strategy=strategy)


def _routes(read_back=None, variation_post=None, patch_resp=None, delete_resp=None):
    return [
        (("GET", "/api/campaign-messages/MSG1/"), [_draft(), read_back or _tested()]),
        (("POST", "/api/campaign-variations/"), variation_post or {"data": {"id": "VB"}}),
        (("PATCH", "/api/campaign-messages/MSG1/"), patch_resp if patch_resp is not None else {}),
        (("DELETE", "/api/campaign-variations/VB/"), delete_resp if delete_resp is not None else {}),
    ]


def _body(calls, method, prefix):
    found = [c[2] for c in calls if c[0] == method and c[1].startswith(prefix)]
    assert len(found) == 1, (method, prefix, calls)
    return found[0]


def _run(mock_build, routes, args):
    ctx_obj, calls = _api(routes)
    mock_build.return_value = ctx_obj
    return CliRunner().invoke(main, args), calls


BASE = ["ab-test", "MSG1", "--template", "TB", "--subject", "Short version"]


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_adds_version_b_copies_sender_and_verifies(mock_build):
    result, calls = _run(mock_build, _routes(), BASE)
    assert result.exit_code == 0, result.output
    assert not any(c[1].startswith("/api/template-clone") for c in calls)
    body = _body(calls, "POST", "/api/campaign-variations/")["data"]
    details = body["attributes"]["definition"]["details"]
    assert details["channel"] == "email"
    assert details["template_id"] == "TB"
    assert details["subject"] == "Short version"
    assert details["preview_text"] == "Ends tonight"
    assert details["from_email"] == "support@example.com"
    assert details["from_label"] == "Example"
    assert body["attributes"]["definition"]["name"] == "Variation B"
    assert body["relationships"]["campaign-message"]["data"]["id"] == "MSG1"
    patch_body = _body(calls, "PATCH", "/api/campaign-messages/MSG1/")
    assert patch_body["data"]["attributes"]["definition"]["ab_test"] == CLICKS_EVEN
    assert "Winner by clicks" in result.output
    assert "split evenly" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_options_set_orders_percent_wait_and_preview(mock_build):
    want = {"winner_metric": "placed_orders_unique", "winner_percentage": 80, "winner_wait_hours": 6}
    result, calls = _run(mock_build, _routes(read_back=_tested(ab_test=want)),
                         BASE + ["--winner", "orders", "--test-percent", "20",
                                 "--wait-hours", "6", "--preview", "New preview"])
    assert result.exit_code == 0, result.output
    patch_body = _body(calls, "PATCH", "/api/campaign-messages/MSG1/")
    assert patch_body["data"]["attributes"]["definition"]["ab_test"] == want
    details = _body(calls, "POST", "/api/campaign-variations/")["data"]["attributes"]["definition"]["details"]
    assert details["preview_text"] == "New preview"
    assert "20% test" in result.output
    assert "80%" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_refuses_non_draft(mock_build):
    routes = [(("GET", "/api/campaign-messages/MSG1/"),
               _message(status="scheduled", send_time="2027-03-01T15:00:00+00:00", variations=[_a()]))]
    result, calls = _run(mock_build, routes, BASE)
    assert result.exit_code != 0
    assert "drafts" in result.output
    assert all(c[0] == "GET" for c in calls)


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_refuses_existing_test(mock_build):
    routes = [(("GET", "/api/campaign-messages/MSG1/"), _tested())]
    result, calls = _run(mock_build, routes, BASE)
    assert result.exit_code != 0
    assert "already an A/B test" in result.output
    assert all(c[0] == "GET" for c in calls)


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_refuses_sms(mock_build):
    routes = [(("GET", "/api/campaign-messages/MSG1/"),
               _message(variations=[_variation(vid="VA", channel="sms")]))]
    result, calls = _run(mock_build, routes, BASE)
    assert result.exit_code != 0
    assert "email" in result.output
    assert all(c[0] == "GET" for c in calls)


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_rejects_out_of_range_numbers(mock_build):
    for extra in (["--test-percent", "0"], ["--test-percent", "101"],
                  ["--wait-hours", "0"], ["--wait-hours", "265"]):
        result, calls = _run(mock_build, _routes(), BASE + extra)
        assert result.exit_code == 2, (extra, result.output)
        assert "Invalid value" in result.output
        assert calls == []


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_does_not_offer_opens(mock_build):
    result, calls = _run(mock_build, _routes(), BASE + ["--winner", "opens"])
    assert result.exit_code == 2
    assert "Invalid value for '--winner'" in result.output
    assert calls == []


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_dry_run_writes_nothing(mock_build):
    result, calls = _run(mock_build, _routes(), BASE + ["--dry-run"])
    assert result.exit_code == 0, result.output
    assert all(c[0] == "GET" for c in calls)
    assert "Dry run" in result.output
    assert "Short version" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_rolls_back_when_settings_patch_fails(mock_build):
    result, calls = _run(mock_build, _routes(patch_resp=APIError("boom")), BASE)
    assert result.exit_code != 0
    assert ("DELETE", "/api/campaign-variations/VB/") in [(c[0], c[1]) for c in calls]
    assert not any(c[0] == "DELETE" and c[1].startswith("/api/templates/") for c in calls)
    assert "rolled back" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_rolls_back_when_read_back_differs(mock_build):
    result, calls = _run(mock_build, _routes(read_back=_tested(ab_test=None)), BASE)
    assert result.exit_code != 0
    assert ("DELETE", "/api/campaign-variations/VB/") in [(c[0], c[1]) for c in calls]


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_names_leftovers_when_rollback_fails(mock_build):
    result, calls = _run(mock_build, _routes(patch_resp=APIError("boom"),
                                             delete_resp=APIError("server error")), BASE)
    assert result.exit_code != 0
    assert "VB" in result.output
    assert "delete by hand" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_bad_template_creates_nothing(mock_build):
    result, calls = _run(mock_build, _routes(variation_post=APIError("Template TB not found")), BASE)
    assert result.exit_code != 0
    assert not any(c[0] in ("PATCH", "DELETE") for c in calls)
    assert "TB" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_rolls_back_when_klaviyo_keeps_a_plain_send(mock_build):
    result, calls = _run(mock_build, _routes(read_back=_tested(strategy="static")), BASE)
    assert result.exit_code != 0
    assert ("DELETE", "/api/campaign-variations/VB/") in [(c[0], c[1]) for c in calls]
    assert "static" in result.output

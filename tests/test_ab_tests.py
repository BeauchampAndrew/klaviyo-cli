"""ab-test and ab-results: campaign A/B tests through the 2026-10-15 API."""

import json

from unittest.mock import patch

from click.testing import CliRunner

from klaviyo_cli.cli import main
from klaviyo_cli.transport import APIError
import requests

from tests.test_campaigns import _api, _message, _no_strategy, _strategy, _variation

CLICKS_EVEN = {"winner_metric": "clicks_unique", "winner_percentage": 0, "winner_wait_hours": 24}
PLANNED = _strategy("static", "2027-03-01T15:00:00+00:00")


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


def _routes(read_back=None, variation_post=None, patch_resp=None, delete_resp=None, planned=None):
    return [
        (("GET", "/api/campaign-messages/MSG1/"), [_draft(), read_back or _tested()]),
        (("GET", "/api/campaigns/MSG1/"), planned if planned is not None else PLANNED),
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


# ---------------------------------------------------------------------------
# ab-results
# ---------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

from klaviyo_cli.commands.ab_tests import _click_verdict, _label, _report_windows  # noqa: E402


def _named(vid, name, **details):
    v = _variation(vid=vid, **details)
    v["attributes"]["definition"]["name"] = name
    return v


def _sent(mid="MSG1", sent="2026-03-10T15:00:00+00:00", variations=None, ab_test=CLICKS_EVEN,
          status="sent"):
    variations = variations or [_named("VA", "Variation A", subject="Long version"),
                                _named("VB", "Variation B", subject="Short version")]
    return _message(mid=mid, status=status, send_time=sent, variations=variations,
                    ab_test=ab_test, send_strategy="content_variation", name=f"Test {mid}")


def _row(mid, vid, vname, delivered, clicks, orders, revenue):
    return {"groupings": {"campaign_id": mid, "campaign_message_id": mid,
                          "variation": vid, "variation_name": vname},
            "statistics": {"recipients": delivered, "delivered": delivered,
                           "clicks_unique": clicks, "conversion_uniques": orders,
                           "conversion_value": revenue,
                           "revenue_per_recipient": revenue / delivered if delivered else 0}}


def _report(*rows):
    return {"data": {"type": "campaign-values-report", "attributes": {"results": list(rows)}}}


METRICS = {"data": [{"id": "PO0", "attributes": {"name": "Placed Order", "integration": {"name": "API"}}},
                    {"id": "PO1", "attributes": {"name": "Placed Order", "integration": {"name": "Shopify"}}}]}

ROWS_1 = (_row("MSG1", "VA", "Variation A", 10000, 300, 20, 2000.0),
          _row("MSG1", "VB", "Variation B", 10000, 200, 25, 2600.0))


def test_label_from_names_and_position():
    assert _label("Spring promo Variation B", 0) == "B"
    assert _label("Version A", 1) == "A"
    assert _label("C", 0) == "C"
    assert _label("", 1) == "B"
    assert _label(None, 0) == "A"
    assert _label("Email variation", 2) == "C"


def test_click_verdict():
    assert _click_verdict(300, 10000, 200, 10000)["verdict"] == "real difference"
    assert _click_verdict(120, 10000, 118, 10000)["verdict"] == "too close to call"
    assert _click_verdict(10, 500, 20, 500)["verdict"] == "too small to read"
    assert _click_verdict(50, 0, 40, 1000) == {"verdict": "too small to read", "p": None}


def test_report_windows_split_over_a_year():
    utc = timezone.utc
    times = [datetime(2026, 6, 1, tzinfo=utc), datetime(2025, 1, 10, tzinfo=utc),
             datetime(2025, 3, 1, tzinfo=utc)]
    windows = _report_windows(times, now=datetime(2026, 12, 1, tzinfo=utc))
    assert len(windows) == 2
    assert windows[0] == (datetime(2025, 1, 9, tzinfo=utc), datetime(2025, 3, 3, tzinfo=utc))
    assert windows[1][0] == datetime(2026, 5, 31, tzinfo=utc)


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_shows_click_rate_first_and_verdict(mock_build):
    result, calls = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ], ["ab-results", "MSG1"])
    assert result.exit_code == 0, result.output
    attrs = _body(calls, "POST", "/api/campaign-values-reports/")["data"]["attributes"]
    assert "variation" in attrs["group_by"]
    assert attrs["filter"] == 'contains-any(campaign_id,["MSG1"])'
    assert attrs["conversion_metric_id"] == "PO1"
    assert result.output.index("Click rate") < result.output.index("Orders")
    for text in ("3.0%", "2.0%", "real difference", "$2,600.00"):
        assert text in result.output, text


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_pools_several_campaigns(mock_build):
    result, calls = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/campaign-messages/MSG2/"), _sent(mid="MSG2", sent="2026-03-20T15:00:00+00:00")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(
            *ROWS_1,
            _row("MSG2", "VA", "Variation A", 10000, 310, 21, 2100.0),
            _row("MSG2", "VB", "Variation B", 10000, 190, 22, 2200.0))),
    ], ["--json", "ab-results", "MSG1", "MSG2"])
    assert result.exit_code == 0, result.output
    assert sum(1 for c in calls if c[0] == "POST") == 1
    import json
    pooled = {v["label"]: v for v in json.loads(result.output)["pooled"]["versions"]}
    assert pooled["A"]["delivered"] == 20000
    assert pooled["A"]["clicks_unique"] == 610
    assert pooled["B"]["revenue"] == 4800.0


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_pooled_block_in_text(mock_build):
    result, _ = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/campaign-messages/MSG2/"), _sent(mid="MSG2", sent="2026-03-20T15:00:00+00:00")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(
            *ROWS_1,
            _row("MSG2", "VA", "Variation A", 10000, 310, 21, 2100.0),
            _row("MSG2", "VB", "Variation B", 10000, 190, 22, 2200.0))),
    ], ["ab-results", "MSG1", "MSG2"])
    assert result.exit_code == 0, result.output
    assert "Pooled across 2 tests" in result.output
    assert "20,000" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_makes_one_report_call_per_window(mock_build):
    result, calls = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent(sent="2025-01-10T15:00:00+00:00")),
        (("GET", "/api/campaign-messages/MSG2/"), _sent(mid="MSG2", sent="2026-02-14T15:00:00+00:00")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), [
            _report(*ROWS_1),
            _report(_row("MSG2", "VA", "Variation A", 10000, 310, 21, 2100.0),
                    _row("MSG2", "VB", "Variation B", 10000, 190, 22, 2200.0))]),
    ], ["ab-results", "MSG1", "MSG2"])
    assert result.exit_code == 0, result.output
    posts = [c[2]["data"]["attributes"] for c in calls if c[0] == "POST"]
    assert len(posts) == 2
    assert posts[0]["filter"] == 'contains-any(campaign_id,["MSG1"])'
    assert posts[1]["filter"] == 'contains-any(campaign_id,["MSG2"])'


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_refuses_non_ab_and_unsent(mock_build):
    plain = _message(status="sent", send_time="2026-03-10T15:00:00+00:00")
    result, calls = _run(mock_build, [(("GET", "/api/campaign-messages/MSG1/"), plain)],
                         ["ab-results", "MSG1"])
    assert result.exit_code != 0
    assert "not an A/B test" in result.output
    assert not any(c[0] == "POST" for c in calls)
    result, calls = _run(mock_build, [(("GET", "/api/campaign-messages/MSG1/"),
                                       _sent(status="draft"))], ["ab-results", "MSG1"])
    assert result.exit_code != 0
    assert "hasn't sent yet" in result.output
    assert not any(c[0] == "POST" for c in calls)


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_errors_when_report_has_no_rows_for_a_campaign(mock_build):
    result, _ = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/campaign-messages/MSG2/"), _sent(mid="MSG2", sent="2026-03-20T15:00:00+00:00")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ], ["ab-results", "MSG1", "MSG2"])
    assert result.exit_code != 0
    assert "MSG2" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_uses_conversion_metric_flag(mock_build):
    result, calls = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ], ["ab-results", "MSG1", "--conversion-metric", "PO9"])
    assert result.exit_code == 0, result.output
    assert not any(c[1].startswith("/api/metrics") for c in calls)
    assert _body(calls, "POST", "/api/campaign-values-reports/")["data"]["attributes"][
        "conversion_metric_id"] == "PO9"


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_matches_rows_by_name_when_ids_differ(mock_build):
    result, _ = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(
            _row("MSG1", "OLD1", "Variation A", 10000, 300, 20, 2000.0),
            _row("MSG1", "OLD2", "Variation B", 10000, 200, 25, 2600.0))),
    ], ["--json", "ab-results", "MSG1"])
    assert result.exit_code == 0, result.output
    import json
    versions = {v["label"]: v for v in json.loads(result.output)["campaigns"][0]["versions"]}
    assert versions["A"]["subject"] == "Long version"
    assert versions["A"]["clicks_unique"] == 300
    assert versions["B"]["subject"] == "Short version"
    assert versions["B"]["revenue"] == 2600.0


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_zero_delivered_shows_na(mock_build):
    result, _ = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent()),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(
            ROWS_1[0], _row("MSG1", "VB", "Variation B", 0, 0, 0, 0.0))),
    ], ["ab-results", "MSG1"])
    assert result.exit_code == 0, result.output
    assert "n/a" in result.output
    assert "too small to read" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_never_asks_for_a_campaign_twice_when_windows_touch(mock_build):
    """Sends 360 and 361 days after the first: the padded windows overlap, and
    each campaign must still be in exactly one report call (or its numbers double)."""
    rows3 = [_row(m, v, n, 10000, 300, 20, 2000.0) for m in ("MSG1", "MSG2", "MSG3")
             for v, n in (("VA", "Variation A"), ("VB", "Variation B"))]
    result, calls = _run(mock_build, [
        (("GET", "/api/campaign-messages/MSG1/"), _sent(sent="2025-01-01T15:00:00+00:00")),
        (("GET", "/api/campaign-messages/MSG2/"), _sent(mid="MSG2", sent="2025-12-27T15:00:00+00:00")),
        (("GET", "/api/campaign-messages/MSG3/"), _sent(mid="MSG3", sent="2025-12-28T15:00:00+00:00")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*rows3)),
    ], ["--json", "ab-results", "MSG1", "MSG2", "MSG3"])
    assert result.exit_code == 0, result.output
    asked = [c[2]["data"]["attributes"]["filter"] for c in calls if c[0] == "POST"]
    assert sum(f.count('"MSG2"') for f in asked) == 1
    assert sum(f.count('"MSG3"') for f in asked) == 1
    import json
    pooled = {v["label"]: v for v in json.loads(result.output)["pooled"]["versions"]}
    assert pooled["A"]["delivered"] == 30000


# ---------------------------------------------------------------------------
# Final review fixes
# ---------------------------------------------------------------------------


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_refuses_a_draft_with_no_planned_send_time(mock_build):
    result, calls = _run(mock_build, _routes(planned=_no_strategy()), BASE)
    assert result.exit_code != 0
    assert "patch-campaign" in result.output
    assert all(c[0] == "GET" for c in calls)


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_rolls_back_on_a_network_error(mock_build):
    result, calls = _run(mock_build, _routes(patch_resp=requests.exceptions.ReadTimeout("timed out")),
                         BASE)
    assert result.exit_code != 0
    assert ("DELETE", "/api/campaign-variations/VB/") in [(c[0], c[1]) for c in calls]
    assert "rolled back" in result.output
    assert "timed out" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_test_names_leftover_when_rollback_hits_a_network_error(mock_build):
    result, calls = _run(mock_build, _routes(
        patch_resp=APIError("boom"), delete_resp=requests.exceptions.ConnectionError("offline")), BASE)
    assert result.exit_code != 0
    assert "VB" in result.output
    assert "delete by hand" in result.output


def _winner_send(mid, sent="2026-03-10T15:00:00+00:00"):
    return _sent(mid=mid, sent=sent, ab_test={"winner_metric": "clicks_unique",
                                              "winner_percentage": 80, "winner_wait_hours": 4})


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_winner_send_gets_no_verdict(mock_build):
    ctx_obj, calls = _api([
        (("GET", "/api/campaign-messages/MSG1/"), _winner_send("MSG1")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ])
    mock_build.return_value = ctx_obj
    result = CliRunner().invoke(main, ["ab-results", "MSG1"])
    assert result.exit_code == 0, result.output
    assert "winner send" in result.output
    assert "real difference" not in result.output
    assert "too close to call" not in result.output
    mock_build.return_value = _api([
        (("GET", "/api/campaign-messages/MSG1/"), _winner_send("MSG1")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ])[0]
    data = json.loads(CliRunner().invoke(main, ["--json", "ab-results", "MSG1"]).output)
    assert data["campaigns"][0]["verdicts"] == []
    assert data["campaigns"][0]["winner_send"] is True


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_pooled_leaves_out_winner_send_tests(mock_build):
    rows = ROWS_1 + tuple(_row(m, v, n, 10000, 300, 20, 2000.0) for m in ("MSG2", "MSG3")
                          for v, n in (("VA", "Variation A"), ("VB", "Variation B")))
    ctx_obj, calls = _api([
        (("GET", "/api/campaign-messages/MSG1/"), _sent("MSG1")),
        (("GET", "/api/campaign-messages/MSG2/"), _sent("MSG2")),
        (("GET", "/api/campaign-messages/MSG3/"), _winner_send("MSG3")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*rows)),
    ])
    mock_build.return_value = ctx_obj
    result = CliRunner().invoke(main, ["--json", "ab-results", "MSG1", "MSG2", "MSG3"])
    assert result.exit_code == 0, result.output
    pooled = json.loads(result.output)["pooled"]
    assert pooled["tests"] == 2
    assert pooled["left_out"] == ["MSG3"]
    assert {v["label"]: v["delivered"] for v in pooled["versions"]} == {"A": 20000, "B": 20000}


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_flags_a_version_with_no_numbers(mock_build):
    ctx_obj, calls = _api([
        (("GET", "/api/campaign-messages/MSG1/"), _sent("MSG1")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(ROWS_1[0])),
    ])
    mock_build.return_value = ctx_obj
    result = CliRunner().invoke(main, ["ab-results", "MSG1"])
    assert result.exit_code == 0, result.output
    assert "no numbers for version B" in result.output
    assert "Short version" in result.output


@patch("klaviyo_cli.cli.build_context")
def test_ab_results_same_campaign_twice_counts_once(mock_build):
    ctx_obj, calls = _api([
        (("GET", "/api/campaign-messages/MSG1/"), _sent("MSG1")),
        (("GET", "/api/metrics/"), METRICS),
        (("POST", "/api/campaign-values-reports/"), _report(*ROWS_1)),
    ])
    mock_build.return_value = ctx_obj
    result = CliRunner().invoke(main, ["--json", "ab-results", "MSG1", "MSG1"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert len(data["campaigns"]) == 1
    assert data["pooled"] is None

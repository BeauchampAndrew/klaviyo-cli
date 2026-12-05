"""Campaign A/B tests: `ab-test` sets one up on a draft email, `ab-results`
reads the results of any sent test.

At revision 2026-10-15 an A/B test is one campaign message with two or more
email variations plus the message's `ab_test` settings. Adding a variation and
setting `ab_test` is enough: Klaviyo switches the message's send strategy to
`content_variation` by itself, and scheduling keeps it. Klaviyo can pick a
winner by unique clicks, opens or placed orders, never by revenue; this CLI
offers clicks (the default) and orders.
"""

import json as json_module
import math
import re
from datetime import datetime, timedelta, timezone

import click

from .._util import _find_placed_order_metric, output
from ..cli import main
from ..transport import APIError, AuthError, confirmed_delete
from .campaigns import _get_message, _legacy_send_strategy, _load, _status_label

WINNER_METRICS = {"clicks": "clicks_unique", "orders": "placed_orders_unique"}
METRIC_WORDS = {"clicks_unique": "clicks", "placed_orders_unique": "orders",
                "opens_unique": "opens"}
SENDER_FIELDS = ("from_email", "from_label", "reply_to_email", "cc_email", "bcc_email")


def _ab_settings(winner: str, test_percent: int, wait_hours: int) -> dict:
    """Klaviyo's ab_test block. winner_percentage is the share of the list that
    gets the winner afterwards, so a 100% test (whole list split) is 0."""
    return {"winner_metric": WINNER_METRICS[winner],
            "winner_percentage": 100 - test_percent,
            "winner_wait_hours": wait_hours}


def _settings_words(ab: dict) -> str:
    metric = METRIC_WORDS.get(ab.get("winner_metric"), ab.get("winner_metric"))
    rest = ab.get("winner_percentage") or 0
    if not rest:
        return f"Winner by {metric}. Whole list split evenly, no winner send."
    return (f"Winner by {metric}. {100 - rest}% test, winner goes to the other {rest}% "
            f"after {ab.get('winner_wait_hours')} hours.")


def _rollback(call, variation_id: str) -> list[str]:
    """Delete the variation ab-test just made. Returns the IDs it could not delete."""
    path = f"/api/campaign-variations/{variation_id}/"
    try:
        with confirmed_delete(path):
            call("DELETE", path)
    except Exception:  # API or network: either way it's still there
        return [variation_id]
    return []


def _problem(view: dict, variation_id: str, subject: str, template_id: str,
             settings: dict) -> str | None:
    """What the read-back shows that differs from what was asked, or None."""
    new = [v for v in view["variations"] if v.get("id") == variation_id]
    if len(view["variations"]) != 2 or not new:
        return f"Klaviyo shows {len(view['variations'])} versions, not the 2 expected"
    if new[0].get("subject") != subject or new[0].get("template_id") != template_id:
        return "Version B's subject or template didn't save as sent"
    if view.get("ab_test") != settings:
        return f"The A/B settings didn't save (Klaviyo shows {view.get('ab_test')})"
    if not (view.get("send_strategy") or "").startswith("content_variation"):
        return f"Klaviyo didn't switch the email to an A/B test (send strategy {view.get('send_strategy')})"
    return None


def _versions(view: dict) -> list[dict]:
    return [{"id": v.get("id"), "name": v.get("name"), "subject": v.get("subject"),
             "template_id": v.get("template_id")} for v in view["variations"]]


@main.command("ab-test")
@click.argument("campaign_id")
@click.option("--template", "template_id", required=True,
              help="Template for version B (e.g. the one built for this email)")
@click.option("--subject", required=True, help="Version B's subject line")
@click.option("--preview", default=None, help="Version B's preview text (default: version A's)")
@click.option("--name", "variation_name", default="Variation B", show_default=True,
              help="Version B's name in Klaviyo")
@click.option("--winner", type=click.Choice(sorted(WINNER_METRICS)), default="clicks",
              show_default=True, help="How Klaviyo picks the winner")
@click.option("--test-percent", type=click.IntRange(1, 100), default=100, show_default=True,
              help="Percent of the list in the test; the winner goes to the rest. "
                   "100 = whole list split evenly, no winner send")
@click.option("--wait-hours", type=click.IntRange(1, 264), default=24, show_default=True,
              help="Hours before Klaviyo picks the winner")
@click.option("--message-id", default=None, help="Which message, if the campaign has more than one")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing")
@click.pass_context
def ab_test(ctx, campaign_id, template_id, subject, preview, variation_name, winner,
            test_percent, wait_hours, message_id, dry_run):
    """Turn a draft campaign email into an A/B test by adding version B.

    Version B gets its own subject and template; its sender (and preview text,
    unless --preview) is copied from version A. Verified by reading the email
    back; if any step fails, version B is removed again. Never schedules."""
    use_json = ctx.obj["json"]
    call = ctx.obj["call"]
    try:
        view = _load(call, campaign_id, message_id)
        mid = view["id"]
        if view["status"] != "draft":
            raise click.ClickException(
                f"Campaign {mid} is {_status_label(view['status'])}. "
                "A/B tests can only be added to drafts.")
        variations = view["variations"]
        if not variations:
            raise click.ClickException(f"Campaign {mid} has no content to test against.")
        if any(v.get("channel") != "email" for v in variations):
            raise click.ClickException(
                f"Campaign {mid} isn't an email campaign. ab-test only sets up email tests.")
        if len(variations) > 1:
            raise click.ClickException(
                f"Campaign {mid} is already an A/B test with {len(variations)} versions.")
        if not _legacy_send_strategy(call, mid, strict=True).get("datetime"):
            raise click.ClickException(
                f"Campaign {mid} has no planned send time. Set it before adding version B "
                f"(an A/B test keeps the time it has): klaviyo patch-campaign {mid} "
                "--date MM-DD-YYYY --time 'H:MM AM TZ'")
        a = variations[0]
        details = {"channel": "email", "template_id": template_id, "subject": subject}
        a_preview = preview if preview is not None else a.get("preview_text")
        if a_preview is not None:
            details["preview_text"] = a_preview
        for field in SENDER_FIELDS:
            if a.get(field):
                details[field] = a[field]
        settings = _ab_settings(winner, test_percent, wait_hours)

        if dry_run:
            if use_json:
                output({"dry_run": True, "campaign_id": mid, "variation": details,
                        "ab_test": settings}, use_json=True)
                return
            print(f"Dry run, nothing changed. Would add {variation_name} to "
                  f"{view['name'] or mid} ({mid}):")
            print(f"  Subject: {subject}")
            print(f"  Preview: {details.get('preview_text') or '(none)'}")
            print(f"  Template: {template_id}")
            print(f"  From: {details.get('from_label', '')} <{details.get('from_email', '')}>")
            print(f"  {_settings_words(settings)}")
            return

        try:
            created = call("POST", "/api/campaign-variations/", body={"data": {
                "type": "campaign-variation",
                "attributes": {"definition": {"name": variation_name, "details": details}},
                "relationships": {"campaign-message": {
                    "data": {"type": "campaign-message", "id": mid}}},
            }})
        except APIError as e:
            raise click.ClickException(f"Could not add version B: {e}")
        vid = (created.get("data") or {}).get("id")
        if not vid:
            raise click.ClickException(
                "Klaviyo didn't return an ID for version B. Check the campaign in Klaviyo.")

        try:
            call("PATCH", f"/api/campaign-messages/{mid}/", body={"data": {
                "type": "campaign-message", "id": mid,
                "attributes": {"definition": {"ab_test": settings}},
            }})
            after = _get_message(call, mid)
            problem = _problem(after, vid, subject, template_id, settings)
        except Exception as e:  # API or network: version B exists, so always roll back
            problem = f"Setting up the test failed: {e}"
        if problem:
            left = _rollback(call, vid)
            if left:
                raise click.ClickException(
                    f"{problem}. Could not remove version B ({vid}); "
                    "delete by hand in Klaviyo.")
            raise click.ClickException(
                f"{problem}. The A/B setup was rolled back: version B ({vid}) removed.")

        versions = _versions(after)
        if use_json:
            output({"campaign_id": mid, "variation_id": vid, "ab_test": after["ab_test"],
                    "versions": versions}, use_json=True)
            return
        print(f"A/B test set up on {after['name'] or mid} ({mid}):")
        for i, v in enumerate(versions):
            print(f"  {chr(65 + i)}: {v['subject']}  (template {v['template_id']})")
        print(f"  {_settings_words(after['ab_test'])}")
        print(f"Test both versions: klaviyo test-send {mid} --to you@example.com")
        print(f"Schedule it: klaviyo schedule {mid}")
    except (AuthError, APIError) as e:
        raise click.ClickException(str(e))


# ---------------------------------------------------------------------------
# ab-results
# ---------------------------------------------------------------------------

LETTERS = "ABCDEFGH"
MIN_CLICKS = 30          # fewer unique clicks than this in a version: too small to read
REPORT_CHUNK = 100       # Klaviyo: at most 100 IDs in one contains-any filter
WINDOW_DAYS = 360        # a report's timeframe can be at most a year (padding included)
REPORT_STATS = ["recipients", "delivered", "clicks_unique", "conversion_uniques",
                "conversion_value", "revenue_per_recipient"]
_LABEL_RE = re.compile(r"(?:variation|version)\s+([a-z])\s*$", re.IGNORECASE)


def _label(variation_name: str | None, index: int) -> str:
    """'... Variation B' / 'Version B' / 'B' -> 'B'; anything else -> by position."""
    name = (variation_name or "").strip()
    m = _LABEL_RE.search(name)
    if m:
        return m.group(1).upper()
    if len(name) == 1 and name.isalpha():
        return name.upper()
    return LETTERS[index] if index < len(LETTERS) else str(index + 1)


def _click_verdict(a_clicks: int, a_delivered: int, b_clicks: int, b_delivered: int) -> dict:
    """Is the click-rate gap between two versions real? Pooled two-proportion z-test."""
    if not a_delivered or not b_delivered or min(a_clicks, b_clicks) < MIN_CLICKS:
        return {"verdict": "too small to read", "p": None}
    pooled = (a_clicks + b_clicks) / (a_delivered + b_delivered)
    se = math.sqrt(pooled * (1 - pooled) * (1 / a_delivered + 1 / b_delivered))
    if se == 0:
        return {"verdict": "too close to call", "p": 1.0}
    z = (a_clicks / a_delivered - b_clicks / b_delivered) / se
    p = math.erfc(abs(z) / math.sqrt(2))
    return {"verdict": "real difference" if p < 0.05 else "too close to call", "p": p}


def _report_windows(send_times: list[datetime], now: datetime) -> list[tuple[datetime, datetime]]:
    """Group send times into report timeframes of at most a year each."""
    windows, group = [], []
    for t in sorted(send_times):
        if group and t - group[0] > timedelta(days=WINDOW_DAYS):
            windows.append(group)
            group = []
        group.append(t)
    if group:
        windows.append(group)
    return [(g[0] - timedelta(days=1), min(g[-1] + timedelta(days=2), now)) for g in windows]


def _parse_time(iso: str) -> datetime:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _version(label, variation_id, subject, stats) -> dict:
    delivered = int(stats.get("delivered") or 0)
    recipients = int(stats.get("recipients") or 0)
    clicks = int(stats.get("clicks_unique") or 0)
    revenue = float(stats.get("conversion_value") or 0)
    return {"label": label, "variation_id": variation_id, "subject": subject,
            "recipients": recipients, "delivered": delivered, "clicks_unique": clicks,
            "click_rate": clicks / delivered if delivered else None,
            "orders": int(stats.get("conversion_uniques") or 0), "revenue": revenue,
            "revenue_per_recipient": revenue / recipients if recipients else None}


def _match_rows(view: dict, rows: list[dict]) -> list[dict]:
    """Report rows -> versions, matched by variation ID, else by label from the names."""
    labelled = [(_label(v.get("name"), i), v) for i, v in enumerate(view["variations"])]
    by_id = {v.get("id"): (lab, v) for lab, v in labelled}
    by_label = {lab: (lab, v) for lab, v in labelled}
    versions = []
    for i, row in enumerate(rows):
        g = row.get("groupings") or {}
        hit = by_id.get(g.get("variation")) or by_label.get(_label(g.get("variation_name"), i))
        label, variation = hit if hit else (_label(g.get("variation_name"), i), {})
        versions.append(_version(label, g.get("variation"), variation.get("subject"),
                                 row.get("statistics") or {}))
    return sorted(versions, key=lambda v: v["label"])


def _pool(campaigns: list[dict]) -> dict:
    sums: dict[str, dict] = {}
    for c in campaigns:
        for v in c["versions"]:
            s = sums.setdefault(v["label"], {"recipients": 0, "delivered": 0, "clicks_unique": 0,
                                             "conversion_uniques": 0, "conversion_value": 0.0})
            s["recipients"] += v["recipients"]
            s["delivered"] += v["delivered"]
            s["clicks_unique"] += v["clicks_unique"]
            s["conversion_uniques"] += v["orders"]
            s["conversion_value"] += v["revenue"]
    versions = [_version(lab, None, None, s) for lab, s in sorted(sums.items())]
    sets = {}
    for c in campaigns:
        sets.setdefault(tuple(v["label"] for v in c["versions"]), []).append(c["id"])
    common = max(sets, key=lambda k: len(sets[k]))
    odd = [f"{cid} has versions {', '.join(k)}" for k, ids in sets.items() if k != common
           for cid in ids]
    return {"tests": len(campaigns), "versions": versions, "verdicts": _verdicts(versions),
            "mismatched": odd}


def _verdicts(versions: list[dict]) -> list[dict]:
    if not versions:
        return []
    base = versions[0]
    out = []
    for v in versions[1:]:
        verdict = _click_verdict(v["clicks_unique"], v["delivered"],
                                 base["clicks_unique"], base["delivered"])
        out.append({"version": v["label"], "against": base["label"], **verdict})
    return out


def _pct(rate) -> str:
    return "n/a" if rate is None else f"{rate * 100:.1f}%"


def _money(x) -> str:
    return "n/a" if x is None else f"${x:,.2f}"


def _print_table(versions: list[dict], with_subject: bool = True) -> None:
    head = f"  {'Version':<8}"
    if with_subject:
        head += f"{'Subject':<34}"
    head += f"{'Delivered':>11}{'Clicks':>9}{'Click rate':>12}{'Orders':>8}{'Revenue':>13}{'Rev/recipient':>15}"
    print(head)
    for v in versions:
        line = f"  {v['label']:<8}"
        if with_subject:
            subject = (v["subject"] or "")[:32]
            line += f"{subject:<34}"
        line += (f"{v['delivered']:>11,}{v['clicks_unique']:>9,}{_pct(v['click_rate']):>12}"
                 f"{v['orders']:>8,}{_money(v['revenue']):>13}{_money(v['revenue_per_recipient']):>15}")
        print(line)


def _print_verdicts(versions: list[dict], verdicts: list[dict]) -> None:
    rates = {v["label"]: v["click_rate"] for v in versions}
    for d in verdicts:
        p = "" if d["p"] is None else (" (p<0.001)" if d["p"] < 0.001 else f" (p={d['p']:.2f})")
        print(f"  {d['version']} vs {d['against']}, click rate: {_pct(rates[d['version']])} vs "
              f"{_pct(rates[d['against']])}, {d['verdict']}{p}")


@main.command("ab-results")
@click.argument("campaign_ids", nargs=-1, required=True)
@click.option("--conversion-metric", default=None,
              help="Metric ID for orders and revenue (default: the Placed Order metric, Shopify first)")
@click.pass_context
def ab_results(ctx, campaign_ids, conversion_metric):
    """Results of sent A/B tests, per version: click rate first, then orders and
    revenue per recipient, and whether the click gap is a real difference.
    Several campaign IDs also show the totals pooled across them."""
    use_json = ctx.obj["json"]
    call = ctx.obj["call"]
    try:
        views, seen = [], set()
        for cid in campaign_ids:
            view = _load(call, cid)
            if view["id"] in seen:  # same test twice (or container + message): count once
                continue
            seen.add(view["id"])
            if not view.get("ab_test") and len(view["variations"]) < 2:
                raise click.ClickException(f"{view['id']} is not an A/B test.")
            if view["status"] != "sent":
                raise click.ClickException(
                    f"{view['id']} hasn't sent yet ({_status_label(view['status'])}).")
            views.append(view)

        metric = conversion_metric or _find_placed_order_metric(call)
        if not metric:
            raise click.ClickException(
                "No Placed Order metric found. Pass --conversion-metric <metric id>.")

        sent = {v["id"]: _parse_time(v["send_time"] or v["created"]) for v in views}
        rows: dict[str, list] = {}
        asked: set[str] = set()  # padded windows can overlap; ask for each campaign once
        for start, end in _report_windows(list(sent.values()), datetime.now(timezone.utc)):
            ids = [mid for mid, t in sent.items() if start <= t <= end and mid not in asked]
            asked.update(ids)
            for i in range(0, len(ids), REPORT_CHUNK):
                chunk = ids[i:i + REPORT_CHUNK]
                data = call("POST", "/api/campaign-values-reports/", body={"data": {
                    "type": "campaign-values-report",
                    "attributes": {
                        "statistics": REPORT_STATS,
                        "timeframe": {"start": start.isoformat(), "end": end.isoformat()},
                        "conversion_metric_id": metric,
                        "group_by": ["campaign_id", "campaign_message_id", "variation",
                                     "variation_name"],
                        "filter": f"contains-any(campaign_id,{json_module.dumps(chunk, separators=(',', ':'))})",
                    }}})
                for row in ((data.get("data") or {}).get("attributes") or {}).get("results", []):
                    rows.setdefault((row.get("groupings") or {}).get("campaign_id"), []).append(row)

        missing = [v["id"] for v in views if not rows.get(v["id"])]
        if missing:
            raise click.ClickException(
                f"Klaviyo returned no results for {', '.join(missing)}. Nothing shown, "
                "so no version reads as zero.")

        campaigns = []
        for view in views:
            versions = _match_rows(view, rows[view["id"]])
            got = {v["label"] for v in versions}
            no_data = [{"label": _label(v.get("name"), i), "subject": v.get("subject")}
                       for i, v in enumerate(view["variations"])
                       if _label(v.get("name"), i) not in got]
            # The report adds the winner send to the winning version, so with
            # one the versions aren't a fair comparison.
            winner_send = bool((view.get("ab_test") or {}).get("winner_percentage"))
            campaigns.append({"id": view["id"], "name": view["name"],
                              "sent": sent[view["id"]].isoformat(), "ab_test": view.get("ab_test"),
                              "versions": versions, "no_data": no_data,
                              "winner_send": winner_send,
                              "verdicts": [] if winner_send else _verdicts(versions)})
        clean = [c for c in campaigns if not c["winner_send"]]
        left_out = [c["id"] for c in campaigns if c["winner_send"]]
        pooled = None
        if len(campaigns) > 1 and len(clean) > 1:
            pooled = {**_pool(clean), "left_out": left_out}

        if use_json:
            output({"campaigns": campaigns, "pooled": pooled}, use_json=True)
            return
        for c in campaigns:
            print(f"{c['name'] or c['id']} ({c['id']}), sent {c['sent'][:10]}")
            if c["ab_test"]:
                print(f"  {_settings_words(c['ab_test'])}")
            _print_table(c["versions"])
            for v in c["no_data"]:
                print(f"  Warning: Klaviyo returned no numbers for version {v['label']} "
                      f"({v['subject'] or 'no subject'}).")
            if c["winner_send"]:
                rest = c["ab_test"]["winner_percentage"]
                print(f"  No verdict: the winning version's numbers include the winner send to "
                      f"the other {rest}% of the list, so the versions aren't a fair comparison.")
            _print_verdicts(c["versions"], c["verdicts"])
            print()
        if pooled:
            print(f"Pooled across {pooled['tests']} tests:")
            _print_table(pooled["versions"], with_subject=False)
            _print_verdicts(pooled["versions"], pooled["verdicts"])
            for line in pooled["mismatched"]:
                print(f"  Warning: not the same versions as the other tests: {line}")
            if pooled["left_out"]:
                print(f"  Left out (winner send mixed in): {', '.join(pooled['left_out'])}")
        elif len(campaigns) > 1:
            print("No pooled totals: tests with a winner send are left out, and fewer than 2 "
                  "tests are left.")
    except (AuthError, APIError) as e:
        raise click.ClickException(str(e))

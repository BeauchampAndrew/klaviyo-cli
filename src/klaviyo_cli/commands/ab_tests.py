"""Campaign A/B tests: `ab-test` sets one up on a draft email, `ab-results`
reads the results of any sent test.

At revision 2026-10-15 an A/B test is one campaign message with two or more
email variations plus the message's `ab_test` settings. Adding a variation and
setting `ab_test` is enough: Klaviyo switches the message's send strategy to
`content_variation` by itself, and scheduling keeps it. Klaviyo can pick a
winner by unique clicks, opens or placed orders, never by revenue; this CLI
offers clicks (the default) and orders.
"""

import click

from .._util import output
from ..cli import main
from ..transport import APIError, AuthError, confirmed_delete
from .campaigns import _get_message, _load, _status_label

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
    except (AuthError, APIError):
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
        except (AuthError, APIError) as e:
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

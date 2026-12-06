from datetime import timedelta

import pytest
from django.core import mail
from django.test import override_settings
from django.utils import timezone

from mp.apps.organizations.models import OrganizationMemberStatus
from mp.apps.organizations.tasks import send_organization_invite_email_task
from mp.apps.organizations.tests.factories import (
    OrganizationFactory,
    OrganizationMemberFactory,
)
from mp.emailing import resolve_app_origin, send_organization_invite_email

pytestmark = pytest.mark.django_db


@override_settings(
    DEBUG=True,
    DOMAIN="localhost",
    APP_ORIGIN="",
    CSRF_TRUSTED_ORIGINS=[
        "http://localhost:5173",
        "https://app.mellonpass.test",
    ],
)
def test_resolve_app_origin_uses_trusted_exact_origin():
    assert (
        resolve_app_origin("https://app.mellonpass.test/")
        == "https://app.mellonpass.test"
    )
    assert resolve_app_origin("http://localhost:5173") == "http://localhost:5173"


@override_settings(
    DEBUG=False,
    DOMAIN="mellonpass.com",
    APP_ORIGIN="",
    CSRF_TRUSTED_ORIGINS=["https://*.mellonpass.com"],
)
def test_resolve_app_origin_uses_trusted_wildcard_origin_in_prod():
    assert (
        resolve_app_origin("https://vault.mellonpass.com/")
        == "https://vault.mellonpass.com"
    )


@override_settings(
    DEBUG=False,
    DOMAIN="mellonpass.com",
    APP_ORIGIN="https://vault.mellonpass.com",
    CSRF_TRUSTED_ORIGINS=["https://*.mellonpass.com"],
)
def test_resolve_app_origin_uses_configured_app_origin_fallback_in_prod():
    assert resolve_app_origin(None) == "https://vault.mellonpass.com"


@override_settings(
    DEBUG=False,
    DOMAIN="mellonpass.com",
    APP_ORIGIN="",
    CSRF_TRUSTED_ORIGINS=["https://*.mellonpass.com"],
)
def test_resolve_app_origin_rejects_untrusted_malformed_and_http_origins():
    assert (
        resolve_app_origin("https://untrusted.example.com")
        == "https://mellonpass.com"
    )
    assert (
        resolve_app_origin("https://vault.mellonpass.com/phish?x=1")
        == "https://mellonpass.com"
    )
    assert resolve_app_origin("http://") == "https://mellonpass.com"
    assert (
        resolve_app_origin("https://vault.mellonpass.com\r\nX-Test: 1")
        == "https://mellonpass.com"
    )
    assert (
        resolve_app_origin("http://vault.mellonpass.com")
        == "https://mellonpass.com"
    )
    assert (
        resolve_app_origin("https://user:pass@vault.mellonpass.com")
        == "https://mellonpass.com"
    )


@override_settings(DEBUG=True, DOMAIN="localhost", APP_ORIGIN="")
def test_resolve_app_origin_falls_back_in_debug():
    assert resolve_app_origin(None) == "http://localhost:5173"
    assert resolve_app_origin("testserver") == "http://localhost:5173"


@override_settings(DEBUG=False, DOMAIN="vault.example.com", APP_ORIGIN="")
def test_resolve_app_origin_falls_back_in_prod():
    assert resolve_app_origin(None) == "https://vault.example.com"


@override_settings(
    CSRF_TRUSTED_ORIGINS=["https://web.mellonpass.example"],
)
def test_send_organization_invite_email_success():
    org = OrganizationFactory(name="Fellowship Labs")
    expires_at = timezone.now() + timedelta(days=7)
    member = OrganizationMemberFactory(
        organization=org,
        email="invitee@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="secret-invite-token-123",
        invite_expires_at=expires_at,
    )

    send_organization_invite_email(
        member_uuid=str(member.uuid),
        app_origin="https://web.mellonpass.example",
    )

    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert sent.to == ["invitee@example.com"]
    assert "Fellowship Labs" in sent.subject
    assert "secret-invite-token-123" in sent.body
    assert (
        "https://web.mellonpass.example/login?invite_token=secret-invite-token-123"
        in sent.body
    )
    assert "https://web.mellonpass.example/sign-up" in sent.body
    assert "Already have a MellonPass account?" in sent.body
    assert "New to MellonPass?" in sent.body
    assert "expires in 7 days" in sent.body

    html_body, mime_type = sent.alternatives[0]
    assert mime_type == "text/html"
    assert "secret-invite-token-123" in html_body
    assert "Fellowship Labs" in html_body


def test_send_organization_invite_email_sanitizes_subject_and_unescapes_text_body():
    org = OrganizationFactory(name="Smith & Sons\r\nO'Reilly")
    member = OrganizationMemberFactory(
        organization=org,
        email="invitee@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="token-special-chars",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )

    send_organization_invite_email(member_uuid=str(member.uuid))

    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert sent.subject == "You've been invited to join Smith & Sons O'Reilly on MellonPass"
    assert "Smith & Sons" in sent.body
    assert "O'Reilly" in sent.body
    assert "&amp;" not in sent.body
    assert "&#x27;" not in sent.body


@override_settings(ORGANIZATION_INVITE_EXPIRY_DAYS=1)
def test_send_organization_invite_email_pluralize_and_no_expiry_omits_line():
    org = OrganizationFactory(name="Solo Org")
    one_day_member = OrganizationMemberFactory(
        organization=org,
        email="oneday@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="one-day-token",
        invite_expires_at=timezone.now() + timedelta(days=1),
    )
    no_expiry_member = OrganizationMemberFactory(
        organization=org,
        email="noexpiry@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="no-expiry-token",
        invite_expires_at=None,
    )

    send_organization_invite_email(member_uuid=str(one_day_member.uuid))
    send_organization_invite_email(member_uuid=str(no_expiry_member.uuid))

    assert len(mail.outbox) == 2
    assert "expires in 1 day (" in mail.outbox[0].body
    assert "expires in 1 days" not in mail.outbox[0].body
    assert "This invitation expires in" not in mail.outbox[1].body


def test_send_organization_invite_email_skips_expired_and_inactive():
    org = OrganizationFactory()
    expired_member = OrganizationMemberFactory(
        organization=org,
        email="expired@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="expired-token",
        invite_expires_at=timezone.now() - timedelta(minutes=1),
    )
    accepted_with_token = OrganizationMemberFactory(
        organization=org,
        email="accepted@example.com",
        status=OrganizationMemberStatus.ACCEPTED,
        invite_token="stale-accepted-token",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )
    revoked_with_token = OrganizationMemberFactory(
        organization=org,
        email="revoked@example.com",
        status=OrganizationMemberStatus.REVOKED,
        invite_token="stale-revoked-token",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )
    no_token_member = OrganizationMemberFactory(
        organization=org,
        email="notoken@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token=None,
    )

    send_organization_invite_email(member_uuid=str(expired_member.uuid))
    send_organization_invite_email(member_uuid=str(accepted_with_token.uuid))
    send_organization_invite_email(member_uuid=str(revoked_with_token.uuid))
    send_organization_invite_email(member_uuid=str(no_token_member.uuid))
    send_organization_invite_email(member_uuid="00000000-0000-0000-0000-000000000000")

    assert len(mail.outbox) == 0


def test_send_organization_invite_email_task_calls_email_helper(mocker):
    mock_send = mocker.patch(
        "mp.apps.organizations.tasks.send_organization_invite_email",
    )
    send_organization_invite_email_task.__wrapped__(
        member_uuid="11111111-1111-1111-1111-111111111111",
        app_origin="https://app.example.com",
    )
    mock_send.assert_called_once_with(
        member_uuid="11111111-1111-1111-1111-111111111111",
        app_origin="https://app.example.com",
    )

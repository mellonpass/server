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


def test_resolve_app_origin_uses_valid_http_origin():
    assert resolve_app_origin("https://app.mellonpass.test/") == "https://app.mellonpass.test"
    assert resolve_app_origin("http://localhost:5173") == "http://localhost:5173"


@override_settings(DEBUG=True, DOMAIN="localhost")
def test_resolve_app_origin_falls_back_in_debug():
    assert resolve_app_origin(None) == "http://localhost:5173"
    assert resolve_app_origin("testserver") == "http://localhost:5173"


@override_settings(DEBUG=False, DOMAIN="vault.example.com")
def test_resolve_app_origin_falls_back_in_prod():
    assert resolve_app_origin(None) == "https://vault.example.com"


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
    assert "https://web.mellonpass.example/login?invite_token=secret-invite-token-123" in sent.body
    assert "https://web.mellonpass.example/sign-up" in sent.body
    assert "Already have a MellonPass account?" in sent.body
    assert "New to MellonPass?" in sent.body

    html_body, mime_type = sent.alternatives[0]
    assert mime_type == "text/html"
    assert "secret-invite-token-123" in html_body
    assert "Fellowship Labs" in html_body


def test_send_organization_invite_email_skips_expired_and_inactive():
    org = OrganizationFactory()
    expired_member = OrganizationMemberFactory(
        organization=org,
        email="expired@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="expired-token",
        invite_expires_at=timezone.now() - timedelta(minutes=1),
    )
    accepted_member = OrganizationMemberFactory(
        organization=org,
        email="accepted@example.com",
        status=OrganizationMemberStatus.ACCEPTED,
        invite_token=None,
    )
    no_token_member = OrganizationMemberFactory(
        organization=org,
        email="notoken@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token=None,
    )

    send_organization_invite_email(member_uuid=str(expired_member.uuid))
    send_organization_invite_email(member_uuid=str(accepted_member.uuid))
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

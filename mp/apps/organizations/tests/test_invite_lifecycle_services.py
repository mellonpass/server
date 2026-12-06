from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from mp.apps.authx.tests.factories import UserFactory
from mp.apps.organizations.models import (
    OrganizationMemberRole,
    OrganizationMemberStatus,
)
from mp.apps.organizations.services import (
    accept_invite,
    cancel_invite,
    invite_user,
    resend_invite,
    revoke_member,
)
from mp.apps.organizations.tests.factories import (
    OrganizationFactory,
    OrganizationMemberFactory,
)
from mp.core.exceptions import ServiceValidationError

pytestmark = pytest.mark.django_db


def test_invite_user_sets_expiry_dispatches_task_and_is_non_enumerating(mocker):
    mock_task = mocker.patch(
        "mp.apps.organizations.services.send_organization_invite_email_task",
    )
    owner = UserFactory()
    existing_user = UserFactory(email="existing-target@example.com")
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    before = timezone.now()
    existing_member = invite_user(
        inviter=owner,
        organization_uuid=org.uuid,
        email=existing_user.email,
        role=OrganizationMemberRole.MEMBER,
        app_origin="https://app.example.com",
    )
    unregistered_member = invite_user(
        inviter=owner,
        organization_uuid=org.uuid,
        email="nonexistent-target@example.com",
        role=OrganizationMemberRole.MEMBER,
        app_origin="https://app.example.com",
    )
    after = timezone.now()

    for member in (existing_member, unregistered_member):
        assert member.user is None
        assert member.status == OrganizationMemberStatus.INVITED
        assert member.invite_token is not None
        assert member.invite_expires_at is not None
        assert (
            before + timedelta(days=7)
            <= member.invite_expires_at
            <= after + timedelta(days=7)
        )

    assert mock_task.call_count == 2
    mock_task.assert_any_call(
        member_uuid=str(existing_member.uuid),
        app_origin="https://app.example.com",
    )
    mock_task.assert_any_call(
        member_uuid=str(unregistered_member.uuid),
        app_origin="https://app.example.com",
    )


def test_invite_user_reissues_expired_invitation(mocker):
    mock_task = mocker.patch(
        "mp.apps.organizations.services.send_organization_invite_email_task",
    )
    owner = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    expired_member = OrganizationMemberFactory(
        organization=org,
        email="expired@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="old-expired-token",
        invite_expires_at=timezone.now() - timedelta(hours=1),
    )

    reinvited = invite_user(
        inviter=owner,
        organization_uuid=org.uuid,
        email="expired@example.com",
        role=OrganizationMemberRole.ADMIN,
    )

    assert reinvited.pk == expired_member.pk
    assert reinvited.status == OrganizationMemberStatus.INVITED
    assert reinvited.role == OrganizationMemberRole.ADMIN
    assert reinvited.invite_token != "old-expired-token"
    assert reinvited.invite_expires_at is not None
    assert reinvited.invite_expires_at > timezone.now()
    mock_task.assert_called_once_with(
        member_uuid=str(reinvited.uuid),
        app_origin=None,
    )


def test_invite_user_admin_cannot_overwrite_expired_owner_invite():
    owner = UserFactory()
    admin = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=admin,
        role=OrganizationMemberRole.ADMIN,
    )
    original_expiry = timezone.now() - timedelta(hours=1)
    expired_owner_invite = OrganizationMemberFactory(
        organization=org,
        email="expired-owner@example.com",
        role=OrganizationMemberRole.OWNER,
        status=OrganizationMemberStatus.INVITED,
        invite_token="expired-owner-token",
        invite_expires_at=original_expiry,
    )

    with pytest.raises(
        ServiceValidationError,
        match="Admins cannot modify invitations with the OWNER role",
    ):
        invite_user(
            inviter=admin,
            organization_uuid=org.uuid,
            email="expired-owner@example.com",
            role=OrganizationMemberRole.MEMBER,
        )

    expired_owner_invite.refresh_from_db()
    assert expired_owner_invite.status == OrganizationMemberStatus.INVITED
    assert expired_owner_invite.role == OrganizationMemberRole.OWNER
    assert expired_owner_invite.invite_token == "expired-owner-token"
    assert expired_owner_invite.invite_expires_at == original_expiry

    reissued_by_owner = invite_user(
        inviter=owner,
        organization_uuid=org.uuid,
        email="expired-owner@example.com",
        role=OrganizationMemberRole.OWNER,
    )
    assert reissued_by_owner.pk == expired_owner_invite.pk
    assert reissued_by_owner.role == OrganizationMemberRole.OWNER
    assert reissued_by_owner.invite_token != "expired-owner-token"
    assert reissued_by_owner.invite_expires_at is not None
    assert reissued_by_owner.invite_expires_at > timezone.now()


def test_invite_user_admin_can_reinvite_revoked_former_owner_as_member():
    admin = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=admin,
        role=OrganizationMemberRole.ADMIN,
    )
    revoked_owner = OrganizationMemberFactory(
        organization=org,
        email="former-owner@example.com",
        role=OrganizationMemberRole.OWNER,
        status=OrganizationMemberStatus.REVOKED,
    )

    reinvited = invite_user(
        inviter=admin,
        organization_uuid=org.uuid,
        email="former-owner@example.com",
        role=OrganizationMemberRole.MEMBER,
    )

    assert reinvited.pk == revoked_owner.pk
    assert reinvited.status == OrganizationMemberStatus.INVITED
    assert reinvited.role == OrganizationMemberRole.MEMBER
    assert reinvited.invite_token is not None
    assert reinvited.invite_expires_at is not None


def test_accept_invite_rejects_expired_token_and_clears_expiry_on_success():
    user = UserFactory(email="invitee@example.com")
    org = OrganizationFactory()
    expired_member = OrganizationMemberFactory(
        organization=org,
        email=user.email,
        status=OrganizationMemberStatus.INVITED,
        invite_token="expired-token",
        invite_expires_at=timezone.now() - timedelta(seconds=1),
    )

    with pytest.raises(
        ServiceValidationError, match="Invalid or expired invitation token"
    ):
        accept_invite(user=user, invite_token="expired-token")

    expired_member.refresh_from_db()
    assert expired_member.status == OrganizationMemberStatus.INVITED
    assert expired_member.user is None

    expired_member.invite_expires_at = timezone.now() + timedelta(days=1)
    expired_member.save()

    accepted = accept_invite(user=user, invite_token="expired-token")
    assert accepted.status == OrganizationMemberStatus.ACCEPTED
    assert accepted.user == user
    assert accepted.invite_token is None
    assert accepted.invite_expires_at is None


def test_resend_invite_success_and_boundaries(mocker):
    mock_task = mocker.patch(
        "mp.apps.organizations.services.send_organization_invite_email_task",
    )
    owner = UserFactory()
    admin = UserFactory()
    regular = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=owner, role=OrganizationMemberRole.OWNER
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=admin, role=OrganizationMemberRole.ADMIN
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=regular, role=OrganizationMemberRole.MEMBER
    )

    invited_member = OrganizationMemberFactory(
        organization=org,
        email="pending@example.com",
        role=OrganizationMemberRole.MEMBER,
        status=OrganizationMemberStatus.INVITED,
        invite_token="initial-token",
        invite_expires_at=timezone.now() - timedelta(days=1),
    )
    invited_owner = OrganizationMemberFactory(
        organization=org,
        email="pending-owner@example.com",
        role=OrganizationMemberRole.OWNER,
        status=OrganizationMemberStatus.INVITED,
        invite_token="owner-token",
        invite_expires_at=timezone.now() + timedelta(days=1),
    )
    accepted_member = OrganizationMemberFactory(
        organization=org,
        user=UserFactory(),
        email="accepted@example.com",
        status=OrganizationMemberStatus.ACCEPTED,
    )

    with pytest.raises(
        ServiceValidationError, match="Organization member not found"
    ):
        resend_invite(inviter=owner, member_uuid=uuid4())

    with pytest.raises(
        ServiceValidationError, match="Only organization owners or admins"
    ):
        resend_invite(inviter=regular, member_uuid=invited_member.uuid)

    with pytest.raises(
        ServiceValidationError, match="Admins cannot resend invitations with the OWNER"
    ):
        resend_invite(inviter=admin, member_uuid=invited_owner.uuid)

    with pytest.raises(
        ServiceValidationError, match="Only pending invitations can be resent"
    ):
        resend_invite(inviter=owner, member_uuid=accepted_member.uuid)

    mock_task.assert_not_called()

    resent = resend_invite(
        inviter=admin,
        member_uuid=invited_member.uuid,
        app_origin="https://app.example.com",
    )
    assert resent.invite_token is not None
    assert resent.invite_token != "initial-token"
    assert resent.invite_expires_at is not None
    assert resent.invite_expires_at > timezone.now()
    assert resent.user is None

    resent_owner = resend_invite(
        inviter=owner,
        member_uuid=invited_owner.uuid,
    )
    assert resent_owner.role == OrganizationMemberRole.OWNER
    assert resent_owner.invite_token is not None
    assert resent_owner.invite_token != "owner-token"
    assert resent_owner.invite_expires_at is not None
    assert resent_owner.invite_expires_at > timezone.now()

    assert mock_task.call_count == 2
    mock_task.assert_any_call(
        member_uuid=str(invited_member.uuid),
        app_origin="https://app.example.com",
    )
    mock_task.assert_any_call(
        member_uuid=str(invited_owner.uuid),
        app_origin=None,
    )


def test_cancel_invite_success_and_boundaries():
    owner = UserFactory()
    admin = UserFactory()
    regular = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=owner, role=OrganizationMemberRole.OWNER
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=admin, role=OrganizationMemberRole.ADMIN
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=regular, role=OrganizationMemberRole.MEMBER
    )

    invited_member = OrganizationMemberFactory(
        organization=org,
        email="cancelme@example.com",
        role=OrganizationMemberRole.MEMBER,
        status=OrganizationMemberStatus.INVITED,
        invite_token="cancel-token",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )
    invited_owner = OrganizationMemberFactory(
        organization=org,
        email="cancel-owner@example.com",
        role=OrganizationMemberRole.OWNER,
        status=OrganizationMemberStatus.INVITED,
        invite_token="cancel-owner-token",
    )
    accepted_member = OrganizationMemberFactory(
        organization=org,
        user=UserFactory(),
        email="accepted@example.com",
        status=OrganizationMemberStatus.ACCEPTED,
    )

    with pytest.raises(
        ServiceValidationError, match="Organization member not found"
    ):
        cancel_invite(canceler=owner, member_uuid=uuid4())

    with pytest.raises(
        ServiceValidationError, match="Only organization owners or admins"
    ):
        cancel_invite(canceler=regular, member_uuid=invited_member.uuid)

    with pytest.raises(
        ServiceValidationError, match="Admins cannot cancel invitations with the OWNER"
    ):
        cancel_invite(canceler=admin, member_uuid=invited_owner.uuid)

    with pytest.raises(
        ServiceValidationError, match="Only pending invitations can be canceled"
    ):
        cancel_invite(canceler=owner, member_uuid=accepted_member.uuid)

    canceled = cancel_invite(canceler=admin, member_uuid=invited_member.uuid)
    assert canceled.status == OrganizationMemberStatus.REVOKED
    assert canceled.invite_token is None
    assert canceled.invite_expires_at is None
    assert canceled.protected_symmetric_key is None
    org.refresh_from_db()
    assert org.key_version == 1

    canceled_owner = cancel_invite(canceler=owner, member_uuid=invited_owner.uuid)
    assert canceled_owner.status == OrganizationMemberStatus.REVOKED
    assert canceled_owner.invite_token is None
    assert canceled_owner.invite_expires_at is None
    org.refresh_from_db()
    assert org.key_version == 1


def test_revoke_member_clears_invite_expires_at():
    owner = UserFactory()
    org = OrganizationFactory()
    owner_member = OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    invited_member = OrganizationMemberFactory(
        organization=org,
        email="invited@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="pending-invite-token",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )

    revoked = revoke_member(
        revoker=owner,
        member_uuid=invited_member.uuid,
        expected_key_version=1,
        member_keys={owner_member.uuid: "v2-owner-key"},
        cipher_keys={},
    )
    assert revoked.status == OrganizationMemberStatus.REVOKED
    assert revoked.invite_token is None
    assert revoked.invite_expires_at is None

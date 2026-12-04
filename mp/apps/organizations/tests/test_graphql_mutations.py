import base64
import os
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from strawberry import relay

from mp.apps.authx.tests.factories import UserFactory
from mp.apps.organizations.models import (
    Organization,
    OrganizationMember,
    OrganizationMemberRole,
    OrganizationMemberStatus,
)
from mp.apps.organizations.tests.factories import (
    OrganizationFactory,
    OrganizationMemberFactory,
)
from mp.core.strawberry.test import TestClient

pytestmark = pytest.mark.django_db


def test_create_organization_mutation_success():
    user = UserFactory()
    client = TestClient("/graphql")
    key = base64.b64encode(os.urandom(64)).decode("utf-8")

    query = """
        mutation CreateOrg($input: CreateOrganizationInput!) {
            organization {
                create(input: $input) {
                    __typename
                    ... on Organization {
                        id
                        name
                        currentUserMembership {
                            role
                            status
                            protectedSymmetricKey
                        }
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {
        "input": {
            "name": "Acme Ventures",
            "protectedSymmetricKey": key,
        }
    }

    with client.login(user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["create"]
        assert payload["__typename"] == "Organization"
        assert payload["name"] == "Acme Ventures"
        membership = payload["currentUserMembership"]
        assert membership["role"] == "OWNER"
        assert membership["status"] == "CONFIRMED"
        assert membership["protectedSymmetricKey"] == key

        org = Organization.objects.get(name="Acme Ventures")
        assert org is not None


def test_create_organization_mutation_validation_failure():
    user = UserFactory()
    client = TestClient("/graphql")

    query = """
        mutation CreateOrg($input: CreateOrganizationInput!) {
            organization {
                create(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {
        "input": {
            "name": "   ",
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["create"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "name cannot be empty" in payload["message"]


def test_invite_user_mutation_success():
    owner = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        email
                        role
                        status
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    org_id = relay.to_base64("Organization", str(org.uuid))
    variables = {
        "input": {
            "organizationId": org_id,
            "email": "collaborator@example.com",
            "role": "ADMIN",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["email"] == "collaborator@example.com"
        assert payload["role"] == "ADMIN"
        assert payload["status"] == "INVITED"

        created_member = OrganizationMember.objects.get(
            organization=org,
            email="collaborator@example.com",
        )
        assert created_member.invite_token is not None


def test_invite_user_mutation_forbidden():
    regular_user = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=regular_user,
        role=OrganizationMemberRole.MEMBER,
    )

    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    org_id = relay.to_base64("Organization", str(org.uuid))
    variables = {
        "input": {
            "organizationId": org_id,
            "email": "someone@example.com",
        }
    }

    with client.login(regular_user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Only organization owners or admins" in payload["message"]


def test_accept_invite_mutation_success():
    invitee = UserFactory(email="invitee@example.com")
    org = OrganizationFactory()
    token = "secret-token-xyz-123"
    member = OrganizationMemberFactory(
        organization=org,
        email="invitee@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token=token,
    )

    client = TestClient("/graphql")
    query = """
        mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
            organization {
                acceptInvite(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        email
                        status
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {"input": {"inviteToken": token}}

    with client.login(invitee):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["acceptInvite"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["status"] == "ACCEPTED"

        member.refresh_from_db()
        assert member.user == invitee
        assert member.status == OrganizationMemberStatus.ACCEPTED
        assert member.invite_token is None


def test_accept_invite_mutation_invalid_token():
    user = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
            organization {
                acceptInvite(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {"input": {"inviteToken": "invalid-token"}}

    with client.login(user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["acceptInvite"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Invalid or expired invitation token" in payload["message"]


def test_confirm_member_mutation_success():
    owner = UserFactory()
    invitee = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    member = OrganizationMemberFactory(
        organization=org,
        user=invitee,
        email=invitee.email,
        status=OrganizationMemberStatus.ACCEPTED,
        role=OrganizationMemberRole.MEMBER,
    )

    key = base64.b64encode(os.urandom(64)).decode("utf-8")
    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        email
                        status
                        protectedSymmetricKey
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(member.uuid))
    variables = {
        "input": {
            "memberId": member_id,
            "protectedSymmetricKey": key,
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["status"] == "CONFIRMED"
        # Confirmer cannot read back the recipient's protected symmetric key via GraphQL
        assert payload["protectedSymmetricKey"] is None

        member.refresh_from_db()
        assert member.status == OrganizationMemberStatus.CONFIRMED
        assert member.protected_symmetric_key == key

    # Confirmed member can read their own protected symmetric key
    org_query = """
        query GetOrgs {
            organizations {
                id
                currentUserMembership {
                    status
                    protectedSymmetricKey
                }
            }
        }
    """
    with client.login(invitee):
        resp = client.query(org_query)
        assert resp.errors is None
        orgs = resp.data["organizations"]
        assert len(orgs) == 1
        assert orgs[0]["currentUserMembership"]["status"] == "CONFIRMED"
        assert orgs[0]["currentUserMembership"]["protectedSymmetricKey"] == key


def test_confirm_member_mutation_not_accepted():
    owner = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    member = OrganizationMemberFactory(
        organization=org,
        email="unaccepted@example.com",
        status=OrganizationMemberStatus.INVITED,
    )

    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(member.uuid))
    variables = {
        "input": {
            "memberId": member_id,
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Status must be ACCEPTED" in payload["message"]


def test_revoke_member_mutation_success():
    owner = UserFactory()
    member_user = UserFactory()
    org = OrganizationFactory()
    owner_member = OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    target_member = OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=member_user,
        role=OrganizationMemberRole.MEMBER,
    )

    client = TestClient("/graphql")
    query = """
        mutation RevokeMember($input: RevokeMemberInput!) {
            organization {
                revokeMember(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        status
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(target_member.uuid))
    owner_member_id = relay.to_base64("OrganizationMember", str(owner_member.uuid))
    rotated_owner_key = base64.b64encode(os.urandom(64)).decode("utf-8")
    variables = {
        "input": {
            "memberId": member_id,
            "expectedKeyVersion": 1,
            "memberKeys": [
                {
                    "memberId": owner_member_id,
                    "protectedSymmetricKey": rotated_owner_key,
                }
            ],
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["revokeMember"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["status"] == "REVOKED"

        target_member.refresh_from_db()
        owner_member.refresh_from_db()
        org.refresh_from_db()
        assert target_member.status == OrganizationMemberStatus.REVOKED
        assert target_member.protected_symmetric_key is None
        assert owner_member.protected_symmetric_key == rotated_owner_key
        assert org.key_version == 2


def test_revoke_member_mutation_last_owner_forbidden():
    owner = UserFactory()
    org = OrganizationFactory()
    owner_member = OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    client = TestClient("/graphql")
    query = """
        mutation RevokeMember($input: RevokeMemberInput!) {
            organization {
                revokeMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(owner_member.uuid))
    variables = {"input": {"memberId": member_id}}

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["revokeMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Cannot revoke the last owner" in payload["message"]


def test_organization_mutations_unauthenticated():
    client = TestClient("/graphql")
    query = """
        mutation CreateOrg($input: CreateOrganizationInput!) {
            organization {
                create(input: $input) {
                    __typename
                }
            }
        }
    """
    variables = {"input": {"name": "Test", "protectedSymmetricKey": "key"}}
    response = client.query(query, variables=variables, assert_no_errors=False)
    assert response.errors is not None
    assert "User is not authenticated" in response.errors[0]["message"]


def test_create_organization_mutation_name_too_long():
    user = UserFactory()
    client = TestClient("/graphql")

    query = """
        mutation CreateOrg($input: CreateOrganizationInput!) {
            organization {
                create(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {
        "input": {
            "name": "A" * 151,
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["create"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "cannot exceed 150 characters" in payload["message"]


def test_invite_user_mutation_invalid_global_id_type():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    invalid_global_id = relay.to_base64("User", str(owner.uuid))
    variables = {
        "input": {
            "organizationId": invalid_global_id,
            "email": "collab@example.com",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid organization ID."


def test_invite_user_mutation_malformed_uuid():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    malformed_id = relay.to_base64("Organization", "not-a-valid-uuid")
    variables = {
        "input": {
            "organizationId": malformed_id,
            "email": "collab@example.com",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid organization ID format."


def test_invite_user_mutation_admin_cannot_invite_owner():
    admin = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=admin,
        role=OrganizationMemberRole.ADMIN,
    )

    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    org_id = relay.to_base64("Organization", str(org.uuid))
    variables = {
        "input": {
            "organizationId": org_id,
            "email": "newowner@example.com",
            "role": "OWNER",
        }
    }

    with client.login(admin):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Admins cannot invite members with the OWNER role" in payload["message"]


def test_invite_user_mutation_already_member():
    owner = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    existing_user = UserFactory(email="existing@example.com")
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=existing_user,
        role=OrganizationMemberRole.MEMBER,
    )

    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    org_id = relay.to_base64("Organization", str(org.uuid))
    variables = {
        "input": {
            "organizationId": org_id,
            "email": "existing@example.com",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["inviteUser"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "already exists or has a pending invitation" in payload["message"]


def test_confirm_member_mutation_invalid_global_id_type():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    invalid_id = relay.to_base64("Organization", str(owner.uuid))
    variables = {
        "input": {
            "memberId": invalid_id,
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid member ID."


def test_confirm_member_mutation_malformed_uuid():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    malformed_id = relay.to_base64("OrganizationMember", "not-a-uuid")
    variables = {
        "input": {
            "memberId": malformed_id,
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid member ID format."


def test_confirm_member_mutation_admin_cannot_confirm_owner():
    admin = UserFactory()
    owner_user = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=admin,
        role=OrganizationMemberRole.ADMIN,
    )
    pending_owner = OrganizationMemberFactory(
        organization=org,
        user=owner_user,
        email=owner_user.email,
        status=OrganizationMemberStatus.ACCEPTED,
        role=OrganizationMemberRole.OWNER,
    )

    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(pending_owner.uuid))
    variables = {
        "input": {
            "memberId": member_id,
            "protectedSymmetricKey": "some-key",
        }
    }

    with client.login(admin):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Admins cannot confirm an organization owner" in payload["message"]


def test_confirm_member_mutation_empty_key():
    owner = UserFactory()
    invitee = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )
    member = OrganizationMemberFactory(
        organization=org,
        user=invitee,
        email=invitee.email,
        status=OrganizationMemberStatus.ACCEPTED,
        role=OrganizationMemberRole.MEMBER,
    )

    client = TestClient("/graphql")
    query = """
        mutation ConfirmMember($input: ConfirmMemberInput!) {
            organization {
                confirmMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(member.uuid))
    variables = {
        "input": {
            "memberId": member_id,
            "protectedSymmetricKey": "   ",
        }
    }

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["confirmMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert (
            "Protected symmetric key cannot be empty for confirmation"
            in payload["message"]
        )


def test_revoke_member_mutation_invalid_global_id_type():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation RevokeMember($input: RevokeMemberInput!) {
            organization {
                revokeMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    invalid_id = relay.to_base64("Organization", str(owner.uuid))
    variables = {"input": {"memberId": invalid_id}}

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["revokeMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid member ID."


def test_revoke_member_mutation_malformed_uuid():
    owner = UserFactory()
    client = TestClient("/graphql")
    query = """
        mutation RevokeMember($input: RevokeMemberInput!) {
            organization {
                revokeMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    malformed_id = relay.to_base64("OrganizationMember", "not-a-uuid")
    variables = {"input": {"memberId": malformed_id}}

    with client.login(owner):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["revokeMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert payload["message"] == "Invalid member ID format."


def test_revoke_member_mutation_admin_cannot_revoke_owner():
    admin = UserFactory()
    owner_user = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=admin,
        role=OrganizationMemberRole.ADMIN,
    )
    owner_member = OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner_user,
        role=OrganizationMemberRole.OWNER,
    )

    client = TestClient("/graphql")
    query = """
        mutation RevokeMember($input: RevokeMemberInput!) {
            organization {
                revokeMember(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(owner_member.uuid))
    variables = {"input": {"memberId": member_id}}

    with client.login(admin):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["revokeMember"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "Admins cannot revoke an organization owner" in payload["message"]


def test_accept_invite_mutation_mismatched_email():
    wrong_user = UserFactory(email="wrong@example.com")
    org = OrganizationFactory()
    token = "token-for-alice"
    OrganizationMemberFactory(
        organization=org,
        email="alice@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token=token,
    )

    client = TestClient("/graphql")
    query = """
        mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
            organization {
                acceptInvite(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {"input": {"inviteToken": token}}

    with client.login(wrong_user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["acceptInvite"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert (
            "This invitation was sent to a different email address"
            in payload["message"]
        )


def test_accept_invite_mutation_already_member():
    user = UserFactory(email="alice@example.com")
    org = OrganizationFactory()
    # Already a confirmed member under primary email
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=user,
        role=OrganizationMemberRole.MEMBER,
    )
    token = "token-for-alice-alias"
    OrganizationMember.objects.create(
        organization=org,
        email="alice2@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token=token,
    )
    user.email = "alice2@example.com"
    user.save()

    client = TestClient("/graphql")
    query = """
        mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
            organization {
                acceptInvite(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    variables = {"input": {"inviteToken": token}}

    with client.login(user):
        response = client.query(query, variables=variables)
        assert response.errors is None
        payload = response.data["organization"]["acceptInvite"]
        assert payload["__typename"] == "OrganizationMutateFailed"
        assert "User is already a member of this organization" in payload["message"]


def test_invite_user_mutation_non_enumerating_existing_vs_non_existing(mocker):
    mock_task = mocker.patch(
        "mp.apps.organizations.services.send_organization_invite_email_task",
    )
    owner = UserFactory()
    existing_user = UserFactory(email="registered@example.com")
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org,
        user=owner,
        role=OrganizationMemberRole.OWNER,
    )

    client = TestClient("/graphql")
    query = """
        mutation InviteUser($input: InviteUserInput!) {
            organization {
                inviteUser(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        email
                        role
                        status
                        publicKey
                        inviteExpiresAt
                        user {
                            id
                            email
                            publicKey
                        }
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    org_id = relay.to_base64("Organization", str(org.uuid))

    with client.login(owner):
        resp_existing = client.query(
            query,
            variables={"input": {"organizationId": org_id, "email": existing_user.email}},
            headers={"Origin": "https://web.example.com"},
        )
        resp_new = client.query(
            query,
            variables={
                "input": {
                    "organizationId": org_id,
                    "email": "unregistered@example.com",
                }
            },
            headers={"Origin": "https://web.example.com"},
        )

    assert resp_existing.errors is None
    assert resp_new.errors is None
    payload_existing = resp_existing.data["organization"]["inviteUser"]
    payload_new = resp_new.data["organization"]["inviteUser"]

    for payload in (payload_existing, payload_new):
        assert payload["__typename"] == "OrganizationMember"
        assert payload["role"] == "MEMBER"
        assert payload["status"] == "INVITED"
        assert payload["publicKey"] is None
        assert payload["user"] is None
        assert payload["inviteExpiresAt"] is not None

    assert mock_task.call_count == 2
    assert all(
        call.kwargs["app_origin"] == "https://web.example.com"
        for call in mock_task.call_args_list
    )


def test_accept_invite_mutation_expired_token_returns_generic_error():
    user = UserFactory(email="alice@example.com")
    org = OrganizationFactory()
    OrganizationMemberFactory(
        organization=org,
        email="alice@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="expired-token-value",
        invite_expires_at=timezone.now() - timedelta(minutes=5),
    )

    client = TestClient("/graphql")
    query = """
        mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
            organization {
                acceptInvite(input: $input) {
                    __typename
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """

    with client.login(user):
        expired_resp = client.query(
            query,
            variables={"input": {"inviteToken": "expired-token-value"}},
        )
        unknown_resp = client.query(
            query,
            variables={"input": {"inviteToken": "unknown-token-value"}},
        )

    assert expired_resp.errors is None
    assert unknown_resp.errors is None
    assert (
        expired_resp.data["organization"]["acceptInvite"]
        == unknown_resp.data["organization"]["acceptInvite"]
    )
    assert expired_resp.data["organization"]["acceptInvite"] == {
        "__typename": "OrganizationMutateFailed",
        "message": "Invalid service process: Invalid or expired invitation token.",
    }


def test_resend_invite_mutation_success_and_failures(mocker):
    mock_task = mocker.patch(
        "mp.apps.organizations.services.send_organization_invite_email_task",
    )
    owner = UserFactory()
    regular = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=owner, role=OrganizationMemberRole.OWNER
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=regular, role=OrganizationMemberRole.MEMBER
    )
    invited = OrganizationMemberFactory(
        organization=org,
        email="pending@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="old-token",
        invite_expires_at=timezone.now() - timedelta(days=1),
    )

    client = TestClient("/graphql")
    query = """
        mutation ResendInvite($input: ResendInviteInput!) {
            organization {
                resendInvite(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        email
                        status
                        inviteExpiresAt
                        user {
                            id
                        }
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(invited.uuid))

    with client.login(regular):
        forbidden_resp = client.query(query, variables={"input": {"memberId": member_id}})
        assert forbidden_resp.errors is None
        assert forbidden_resp.data["organization"]["resendInvite"]["__typename"] == (
            "OrganizationMutateFailed"
        )

    with client.login(owner):
        invalid_id_resp = client.query(
            query,
            variables={"input": {"memberId": relay.to_base64("Organization", str(org.uuid))}},
        )
        assert invalid_id_resp.errors is None
        assert invalid_id_resp.data["organization"]["resendInvite"] == {
            "__typename": "OrganizationMutateFailed",
            "message": "Invalid member ID.",
        }

        resp = client.query(
            query,
            variables={"input": {"memberId": member_id}},
            headers={"Origin": "https://app.example.com"},
        )
        assert resp.errors is None
        payload = resp.data["organization"]["resendInvite"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["status"] == "INVITED"
        assert payload["user"] is None
        assert payload["inviteExpiresAt"] is not None

    invited.refresh_from_db()
    assert invited.invite_token != "old-token"
    assert invited.invite_expires_at > timezone.now()
    mock_task.assert_called_once_with(
        member_uuid=str(invited.uuid),
        app_origin="https://app.example.com",
    )


def test_cancel_invite_mutation_success_and_failures():
    owner = UserFactory()
    regular = UserFactory()
    org = OrganizationFactory()
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=owner, role=OrganizationMemberRole.OWNER
    )
    OrganizationMemberFactory.create_confirmed(
        organization=org, user=regular, role=OrganizationMemberRole.MEMBER
    )
    invited = OrganizationMemberFactory(
        organization=org,
        email="pending@example.com",
        status=OrganizationMemberStatus.INVITED,
        invite_token="cancel-token",
        invite_expires_at=timezone.now() + timedelta(days=7),
    )

    client = TestClient("/graphql")
    query = """
        mutation CancelInvite($input: CancelInviteInput!) {
            organization {
                cancelInvite(input: $input) {
                    __typename
                    ... on OrganizationMember {
                        id
                        status
                        inviteExpiresAt
                    }
                    ... on OrganizationMutateFailed {
                        message
                    }
                }
            }
        }
    """
    member_id = relay.to_base64("OrganizationMember", str(invited.uuid))

    with client.login(regular):
        forbidden_resp = client.query(query, variables={"input": {"memberId": member_id}})
        assert forbidden_resp.errors is None
        assert forbidden_resp.data["organization"]["cancelInvite"]["__typename"] == (
            "OrganizationMutateFailed"
        )

    with client.login(owner):
        resp = client.query(query, variables={"input": {"memberId": member_id}})
        assert resp.errors is None
        payload = resp.data["organization"]["cancelInvite"]
        assert payload["__typename"] == "OrganizationMember"
        assert payload["status"] == "REVOKED"
        assert payload["inviteExpiresAt"] is None

        # Canceling an already canceled/revoked invite fails
        second_resp = client.query(query, variables={"input": {"memberId": member_id}})
        assert second_resp.errors is None
        assert second_resp.data["organization"]["cancelInvite"] == {
            "__typename": "OrganizationMutateFailed",
            "message": "Invalid service process: Only pending invitations can be canceled.",
        }

    invited.refresh_from_db()
    assert invited.status == OrganizationMemberStatus.REVOKED
    assert invited.invite_token is None
    assert invited.invite_expires_at is None


@override_settings(
    RATELIMIT_ENABLE=True,
    ORGANIZATION_INVITE_USER_RATE="2/m",
    ORGANIZATION_INVITE_IP_RATE="10/m",
)
def test_invite_and_resend_mutations_rate_limited(mocker):
    mocker.patch("mp.apps.organizations.services.send_organization_invite_email_task")
    cache.clear()
    try:
        owner = UserFactory()
        org = OrganizationFactory()
        OrganizationMemberFactory.create_confirmed(
            organization=org, user=owner, role=OrganizationMemberRole.OWNER
        )
        client = TestClient("/graphql")
        invite_query = """
            mutation InviteUser($input: InviteUserInput!) {
                organization {
                    inviteUser(input: $input) {
                        __typename
                        ... on OrganizationMember {
                            id
                        }
                        ... on OrganizationMutateFailed {
                            message
                        }
                    }
                }
            }
        """
        resend_query = """
            mutation ResendInvite($input: ResendInviteInput!) {
                organization {
                    resendInvite(input: $input) {
                        __typename
                        ... on OrganizationMutateFailed {
                            message
                        }
                    }
                }
            }
        """
        org_id = relay.to_base64("Organization", str(org.uuid))

        with client.login(owner):
            first = client.query(
                invite_query,
                variables={"input": {"organizationId": org_id, "email": "u1@example.com"}},
            )
            assert first.data["organization"]["inviteUser"]["__typename"] == "OrganizationMember"
            member_id = first.data["organization"]["inviteUser"]["id"]

            second = client.query(
                invite_query,
                variables={"input": {"organizationId": org_id, "email": "u2@example.com"}},
            )
            assert second.data["organization"]["inviteUser"]["__typename"] == "OrganizationMember"

            third = client.query(
                invite_query,
                variables={"input": {"organizationId": org_id, "email": "u3@example.com"}},
            )
            assert third.data["organization"]["inviteUser"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }

            # resendInvite shares the org_invite bucket
            resend_blocked = client.query(
                resend_query,
                variables={"input": {"memberId": member_id}},
            )
            assert resend_blocked.data["organization"]["resendInvite"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }
    finally:
        cache.clear()


@override_settings(
    RATELIMIT_ENABLE=True,
    ORGANIZATION_ACCEPT_INVITE_USER_RATE="2/m",
    ORGANIZATION_ACCEPT_INVITE_IP_RATE="10/m",
)
def test_accept_invite_mutation_rate_limited():
    cache.clear()
    try:
        user = UserFactory(email="ratelimited@example.com")
        client = TestClient("/graphql")
        query = """
            mutation AcceptInvite($input: AcceptOrganizationInviteInput!) {
                organization {
                    acceptInvite(input: $input) {
                        __typename
                        ... on OrganizationMutateFailed {
                            message
                        }
                    }
                }
            }
        """

        with client.login(user):
            for _ in range(2):
                resp = client.query(query, variables={"input": {"inviteToken": "bad-token"}})
                assert resp.data["organization"]["acceptInvite"]["message"] == (
                    "Invalid service process: Invalid or expired invitation token."
                )

            blocked = client.query(query, variables={"input": {"inviteToken": "bad-token"}})
            assert blocked.data["organization"]["acceptInvite"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }
    finally:
        cache.clear()

from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, override_settings
from django.utils import timezone
from strawberry import relay

from mp.apps.authx.tests.factories import UserFactory
from mp.apps.organizations.graphql.mutations import _is_mutation_ratelimited
from mp.apps.organizations.models import (
    OrganizationMemberRole,
    OrganizationMemberStatus,
)
from mp.apps.organizations.tests.factories import (
    OrganizationFactory,
    OrganizationMemberFactory,
)
from mp.core.strawberry.test import TestClient
from mp.core.utils.ip import rl_client_ip, rl_user_or_ip

pytestmark = pytest.mark.django_db

INVITE_USER_MUTATION = """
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

RESEND_INVITE_MUTATION = """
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

ACCEPT_INVITE_MUTATION = """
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
    org_id = relay.to_base64("Organization", str(org.uuid))

    with client.login(owner):
        resp_existing = client.query(
            INVITE_USER_MUTATION,
            variables={"input": {"organizationId": org_id, "email": existing_user.email}},
            headers={"Origin": "https://web.example.com"},
        )
        resp_new = client.query(
            INVITE_USER_MUTATION,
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

    with client.login(user):
        expired_resp = client.query(
            ACCEPT_INVITE_MUTATION,
            variables={"input": {"inviteToken": "expired-token-value"}},
        )
        unknown_resp = client.query(
            ACCEPT_INVITE_MUTATION,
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
    member_id = relay.to_base64("OrganizationMember", str(invited.uuid))

    with client.login(regular):
        forbidden_resp = client.query(
            RESEND_INVITE_MUTATION,
            variables={"input": {"memberId": member_id}},
        )
        assert forbidden_resp.errors is None
        assert forbidden_resp.data["organization"]["resendInvite"]["__typename"] == (
            "OrganizationMutateFailed"
        )

    with client.login(owner):
        invalid_id_resp = client.query(
            RESEND_INVITE_MUTATION,
            variables={
                "input": {"memberId": relay.to_base64("Organization", str(org.uuid))}
            },
        )
        assert invalid_id_resp.errors is None
        assert invalid_id_resp.data["organization"]["resendInvite"] == {
            "__typename": "OrganizationMutateFailed",
            "message": "Invalid member ID.",
        }

        resp = client.query(
            RESEND_INVITE_MUTATION,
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
        invalid_id_resp = client.query(
            query,
            variables={
                "input": {"memberId": relay.to_base64("Organization", str(org.uuid))}
            },
        )
        assert invalid_id_resp.errors is None
        assert invalid_id_resp.data["organization"]["cancelInvite"] == {
            "__typename": "OrganizationMutateFailed",
            "message": "Invalid member ID.",
        }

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
        org_id = relay.to_base64("Organization", str(org.uuid))

        with client.login(owner):
            first = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "u1@example.com"}},
            )
            assert (
                first.data["organization"]["inviteUser"]["__typename"]
                == "OrganizationMember"
            )
            member_id = first.data["organization"]["inviteUser"]["id"]

            second = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "u2@example.com"}},
            )
            assert (
                second.data["organization"]["inviteUser"]["__typename"]
                == "OrganizationMember"
            )

            third = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "u3@example.com"}},
            )
            assert third.data["organization"]["inviteUser"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }

            # resendInvite shares the org_invite bucket
            resend_blocked = client.query(
                RESEND_INVITE_MUTATION,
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
    ORGANIZATION_INVITE_USER_RATE="5/m",
    ORGANIZATION_INVITE_IP_RATE="2/m",
)
def test_invite_and_resend_mutations_ip_rate_limited_across_users(mocker):
    mocker.patch("mp.apps.organizations.services.send_organization_invite_email_task")
    cache.clear()
    try:
        owner1 = UserFactory()
        owner2 = UserFactory()
        owner3 = UserFactory()
        org = OrganizationFactory()
        for owner in (owner1, owner2, owner3):
            OrganizationMemberFactory.create_confirmed(
                organization=org, user=owner, role=OrganizationMemberRole.OWNER
            )

        client = TestClient("/graphql")
        org_id = relay.to_base64("Organization", str(org.uuid))
        headers = {"X-Forwarded-For": "203.0.113.10"}

        with client.login(owner1):
            first = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "ip1@example.com"}},
                headers=headers,
            )
            assert (
                first.data["organization"]["inviteUser"]["__typename"]
                == "OrganizationMember"
            )
            member_id = first.data["organization"]["inviteUser"]["id"]

        with client.login(owner2):
            second = client.query(
                RESEND_INVITE_MUTATION,
                variables={"input": {"memberId": member_id}},
                headers=headers,
            )
            assert (
                second.data["organization"]["resendInvite"]["__typename"]
                == "OrganizationMember"
            )

        # Third distinct user from the same IP hits IP limit despite 0 user hits
        with client.login(owner3):
            blocked_invite = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "ip3@example.com"}},
                headers=headers,
            )
            assert blocked_invite.data["organization"]["inviteUser"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }
    finally:
        cache.clear()


@override_settings(
    RATELIMIT_ENABLE=True,
    ORGANIZATION_INVITE_USER_RATE="1/m",
    ORGANIZATION_INVITE_IP_RATE="2/m",
)
def test_user_limited_caller_does_not_exhaust_ip_bucket_for_other_users(mocker):
    mocker.patch("mp.apps.organizations.services.send_organization_invite_email_task")
    cache.clear()
    try:
        owner1 = UserFactory()
        owner2 = UserFactory()
        org = OrganizationFactory()
        OrganizationMemberFactory.create_confirmed(
            organization=org, user=owner1, role=OrganizationMemberRole.OWNER
        )
        OrganizationMemberFactory.create_confirmed(
            organization=org, user=owner2, role=OrganizationMemberRole.OWNER
        )

        client = TestClient("/graphql")
        org_id = relay.to_base64("Organization", str(org.uuid))
        headers = {"X-Forwarded-For": "203.0.113.20"}

        with client.login(owner1):
            first = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "u1@example.com"}},
                headers=headers,
            )
            assert (
                first.data["organization"]["inviteUser"]["__typename"]
                == "OrganizationMember"
            )

            # Subsequent blocked requests from owner1 short-circuit before ip_limited
            for idx in range(3):
                throttled = client.query(
                    INVITE_USER_MUTATION,
                    variables={
                        "input": {
                            "organizationId": org_id,
                            "email": f"u-blocked-{idx}@example.com",
                        }
                    },
                    headers=headers,
                )
                assert throttled.data["organization"]["inviteUser"] == {
                    "__typename": "OrganizationMutateFailed",
                    "message": "Too many requests. Please try again later.",
                }

        # owner2 sharing the same IP can still use the remaining IP quota
        with client.login(owner2):
            second_user_ok = client.query(
                INVITE_USER_MUTATION,
                variables={"input": {"organizationId": org_id, "email": "u2@example.com"}},
                headers=headers,
            )
            assert (
                second_user_ok.data["organization"]["inviteUser"]["__typename"]
                == "OrganizationMember"
            )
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

        with client.login(user):
            for _ in range(2):
                resp = client.query(
                    ACCEPT_INVITE_MUTATION,
                    variables={"input": {"inviteToken": "bad-token"}},
                )
                assert resp.data["organization"]["acceptInvite"]["message"] == (
                    "Invalid service process: Invalid or expired invitation token."
                )

            blocked = client.query(
                ACCEPT_INVITE_MUTATION,
                variables={"input": {"inviteToken": "bad-token"}},
            )
            assert blocked.data["organization"]["acceptInvite"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }
    finally:
        cache.clear()


@override_settings(
    RATELIMIT_ENABLE=True,
    ORGANIZATION_ACCEPT_INVITE_USER_RATE="5/m",
    ORGANIZATION_ACCEPT_INVITE_IP_RATE="2/m",
)
def test_accept_invite_mutation_ip_rate_limited_across_users():
    cache.clear()
    try:
        users = [UserFactory() for _ in range(3)]
        client = TestClient("/graphql")
        headers = {"X-Forwarded-For": "203.0.113.30"}

        for user in users[:2]:
            with client.login(user):
                resp = client.query(
                    ACCEPT_INVITE_MUTATION,
                    variables={"input": {"inviteToken": "bad-token"}},
                    headers=headers,
                )
                assert resp.data["organization"]["acceptInvite"]["message"] == (
                    "Invalid service process: Invalid or expired invitation token."
                )

        with client.login(users[2]):
            blocked = client.query(
                ACCEPT_INVITE_MUTATION,
                variables={"input": {"inviteToken": "bad-token"}},
                headers=headers,
            )
            assert blocked.data["organization"]["acceptInvite"] == {
                "__typename": "OrganizationMutateFailed",
                "message": "Too many requests. Please try again later.",
            }
    finally:
        cache.clear()


@override_settings(RATELIMIT_ENABLE=True)
def test_mutation_ratelimit_handles_missing_and_unparseable_remote_addr():
    cache.clear()
    try:
        rf = RequestFactory()
        user = UserFactory()

        req_missing = rf.post("/graphql")
        req_missing.META.pop("REMOTE_ADDR", None)
        req_missing.user = AnonymousUser()
        assert rl_client_ip("org_invite_ip", req_missing) == "unknown"
        assert rl_user_or_ip("org_invite_user", req_missing) == "unknown"
        assert not _is_mutation_ratelimited(
            req_missing,
            group="org_invite",
            user_rate="1/m",
            ip_rate="5/m",
        )
        assert _is_mutation_ratelimited(
            req_missing,
            group="org_invite",
            user_rate="1/m",
            ip_rate="5/m",
        )

        req_invalid = rf.post("/graphql", REMOTE_ADDR="not-an-ip")
        req_invalid.user = user
        assert rl_client_ip("org_invite_ip", req_invalid) == "unknown"
        assert rl_user_or_ip("org_invite_user", req_invalid) == str(user.pk)
        assert not _is_mutation_ratelimited(
            req_invalid,
            group="org_accept_invite",
            user_rate="2/m",
            ip_rate="1/m",
        )
    finally:
        cache.clear()

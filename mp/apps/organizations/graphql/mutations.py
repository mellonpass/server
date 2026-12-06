import logging
from collections.abc import Callable, Sequence
from typing import TypeVar
from uuid import UUID

import strawberry
from django.conf import settings
from django.http import HttpRequest
from django_ratelimit import ALL
from django_ratelimit.core import is_ratelimited
from strawberry import relay

from mp.apps.organizations.graphql.types import (
    AcceptInvitePayload,
    AcceptOrganizationInviteInput,
    CancelInviteInput,
    CancelInvitePayload,
    ConfirmMemberInput,
    ConfirmMemberPayload,
    CreateOrganizationInput,
    CreateOrganizationPayload,
    InviteUserInput,
    InviteUserPayload,
    Organization,
    OrganizationMember,
    OrganizationMutateFailed,
    ResendInviteInput,
    ResendInvitePayload,
    RevokeMemberInput,
    RevokeMemberPayload,
)
from mp.apps.organizations.services import (
    accept_invite,
    cancel_invite,
    confirm_member,
    create_organization,
    invite_user,
    resend_invite,
    revoke_member,
)
from mp.core.exceptions import ServiceValidationError
from mp.core.graphql.permissions import IsAuthenticated
from mp.core.utils.ip import rl_client_ip, rl_user_or_ip

logger = logging.getLogger(__name__)

TInput = TypeVar("TInput")


def _parse_global_id(
    global_id: relay.GlobalID,
    expected_type: str,
    label: str,
) -> UUID | OrganizationMutateFailed:
    """Validate Relay GlobalID type name and parse its node_id as a UUID."""
    if global_id.type_name != expected_type:
        return OrganizationMutateFailed(message=f"Invalid {label} ID.")
    try:
        return UUID(global_id.node_id)
    except ValueError:
        return OrganizationMutateFailed(message=f"Invalid {label} ID format.")


def _parse_rotated_keys(
    items: Sequence[TInput] | None,
    *,
    get_global_id: Callable[[TInput], relay.GlobalID],
    get_key: Callable[[TInput], str],
    expected_type: str,
    label: str,
    duplicate_message: str,
) -> dict[UUID, str] | None | OrganizationMutateFailed:
    """Parse rotated GlobalID-key pairs into a UUID mapping, rejecting duplicates."""
    if items is None:
        return None
    parsed: dict[UUID, str] = {}
    for item in items:
        item_uuid = _parse_global_id(get_global_id(item), expected_type, label)
        if isinstance(item_uuid, OrganizationMutateFailed):
            return item_uuid
        if item_uuid in parsed:
            return OrganizationMutateFailed(message=duplicate_message)
        parsed[item_uuid] = get_key(item)
    return parsed


def _is_mutation_ratelimited(
    request: HttpRequest,
    *,
    group: str,
    user_rate: str,
    ip_rate: str,
) -> bool:
    """Evaluate user-scoped rate limit first and IP-scoped limit if not user-limited."""
    if not getattr(settings, "RATELIMIT_ENABLE", True):
        return False

    user_limited = is_ratelimited(
        request,
        group=f"{group}_user",
        key=rl_user_or_ip,
        rate=user_rate,
        method=ALL,
        increment=True,
    )
    if user_limited:
        return True

    ip_limited = is_ratelimited(
        request,
        group=f"{group}_ip",
        key=rl_client_ip,
        rate=ip_rate,
        method=ALL,
        increment=True,
    )
    return bool(ip_limited)


def _get_app_origin(request: HttpRequest) -> str | None:
    """Return the HTTP_ORIGIN header from the GraphQL request if present."""
    return request.META.get("HTTP_ORIGIN")


@strawberry.type
class OrganizationMutation:
    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def create(
        self,
        info: strawberry.Info,
        input: CreateOrganizationInput,
    ) -> CreateOrganizationPayload:
        user = info.context.request.user
        try:
            org = create_organization(
                owner=user,
                name=input.name,
                protected_symmetric_key=input.protected_symmetric_key,
            )
            return Organization.from_model(org)
        except ServiceValidationError as err:
            logger.warning("Create organization validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Create organization failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when creating an organization.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def invite_user(
        self,
        info: strawberry.Info,
        input: InviteUserInput,
    ) -> InviteUserPayload:
        request = info.context.request
        if _is_mutation_ratelimited(
            request,
            group="org_invite",
            user_rate=settings.ORGANIZATION_INVITE_USER_RATE,
            ip_rate=settings.ORGANIZATION_INVITE_IP_RATE,
        ):
            return OrganizationMutateFailed(
                message="Too many requests. Please try again later.",
            )

        user = request.user
        organization_uuid = _parse_global_id(
            input.organization_id,
            "Organization",
            "organization",
        )
        if isinstance(organization_uuid, OrganizationMutateFailed):
            return organization_uuid

        try:
            member = invite_user(
                inviter=user,
                organization_uuid=organization_uuid,
                email=input.email,
                role=input.role.value,
                app_origin=_get_app_origin(request),
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Invite user validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Invite user failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when inviting a user.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def accept_invite(
        self,
        info: strawberry.Info,
        input: AcceptOrganizationInviteInput,
    ) -> AcceptInvitePayload:
        request = info.context.request
        if _is_mutation_ratelimited(
            request,
            group="org_accept_invite",
            user_rate=settings.ORGANIZATION_ACCEPT_INVITE_USER_RATE,
            ip_rate=settings.ORGANIZATION_ACCEPT_INVITE_IP_RATE,
        ):
            return OrganizationMutateFailed(
                message="Too many requests. Please try again later.",
            )

        user = request.user
        try:
            member = accept_invite(
                user=user,
                invite_token=input.invite_token,
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Accept invite validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Accept invite failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when accepting an invitation.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def resend_invite(
        self,
        info: strawberry.Info,
        input: ResendInviteInput,
    ) -> ResendInvitePayload:
        request = info.context.request
        if _is_mutation_ratelimited(
            request,
            group="org_invite",
            user_rate=settings.ORGANIZATION_INVITE_USER_RATE,
            ip_rate=settings.ORGANIZATION_INVITE_IP_RATE,
        ):
            return OrganizationMutateFailed(
                message="Too many requests. Please try again later.",
            )

        user = request.user
        member_uuid = _parse_global_id(
            input.member_id,
            "OrganizationMember",
            "member",
        )
        if isinstance(member_uuid, OrganizationMutateFailed):
            return member_uuid

        try:
            member = resend_invite(
                inviter=user,
                member_uuid=member_uuid,
                app_origin=_get_app_origin(request),
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Resend invite validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Resend invite failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when resending an invitation.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def cancel_invite(
        self,
        info: strawberry.Info,
        input: CancelInviteInput,
    ) -> CancelInvitePayload:
        user = info.context.request.user
        member_uuid = _parse_global_id(
            input.member_id,
            "OrganizationMember",
            "member",
        )
        if isinstance(member_uuid, OrganizationMutateFailed):
            return member_uuid

        try:
            member = cancel_invite(
                canceler=user,
                member_uuid=member_uuid,
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Cancel invite validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Cancel invite failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when canceling an invitation.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def confirm_member(
        self,
        info: strawberry.Info,
        input: ConfirmMemberInput,
    ) -> ConfirmMemberPayload:
        user = info.context.request.user
        member_uuid = _parse_global_id(
            input.member_id,
            "OrganizationMember",
            "member",
        )
        if isinstance(member_uuid, OrganizationMutateFailed):
            return member_uuid

        try:
            member = confirm_member(
                confirmer=user,
                member_uuid=member_uuid,
                protected_symmetric_key=input.protected_symmetric_key,
                expected_key_version=input.expected_key_version,
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Confirm member validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Confirm member failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when confirming a member.",
            )

    @strawberry.mutation(permission_classes=[IsAuthenticated])
    def revoke_member(
        self,
        info: strawberry.Info,
        input: RevokeMemberInput,
    ) -> RevokeMemberPayload:
        user = info.context.request.user
        member_uuid = _parse_global_id(
            input.member_id,
            "OrganizationMember",
            "member",
        )
        if isinstance(member_uuid, OrganizationMutateFailed):
            return member_uuid

        parsed_member_keys = _parse_rotated_keys(
            input.member_keys,
            get_global_id=lambda item: item.member_id,
            get_key=lambda item: item.protected_symmetric_key,
            expected_type="OrganizationMember",
            label="member",
            duplicate_message="Duplicate member ID in member keys.",
        )
        if isinstance(parsed_member_keys, OrganizationMutateFailed):
            return parsed_member_keys

        parsed_cipher_keys = _parse_rotated_keys(
            input.cipher_keys,
            get_global_id=lambda item: item.cipher_id,
            get_key=lambda item: item.key,
            expected_type="Cipher",
            label="cipher",
            duplicate_message="Duplicate cipher ID in cipher keys.",
        )
        if isinstance(parsed_cipher_keys, OrganizationMutateFailed):
            return parsed_cipher_keys

        try:
            member = revoke_member(
                revoker=user,
                member_uuid=member_uuid,
                expected_key_version=input.expected_key_version,
                member_keys=parsed_member_keys,
                cipher_keys=parsed_cipher_keys,
            )
            return OrganizationMember.from_model(member)
        except ServiceValidationError as err:
            logger.warning("Revoke member validation error: %s", err)
            return OrganizationMutateFailed(message=str(err))
        except Exception as err:
            logger.exception("Revoke member failed unexpectedly", exc_info=err)
            return OrganizationMutateFailed(
                message="Something went wrong when revoking a member.",
            )

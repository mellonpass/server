import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils.html import strip_tags

from mp.apps.authx.models import EmailVerificationToken
from mp.apps.organizations.models import (
    OrganizationMember,
    OrganizationMemberStatus,
)
from mp.crypto import verify_jwt

logger = logging.getLogger(__name__)


def send_account_verification_link(app_origin: str, email: str):
    with transaction.atomic():
        User = get_user_model()  # noqa: N806
        user = User.objects.get(email=email)

        if user.is_active:
            logger.warning(
                (
                    "Something trying to resend verification "
                    "link to active user's email %s"
                ),
                user.email,
            )
            return

        jwt_token = EmailVerificationToken.generate_token_id()
        _, payload = verify_jwt(jwt_token, verify=False)

        if not isinstance(payload, dict):
            err_msg = (
                "Unable to send verification link. "
                f"Something went wrong when generating a token {payload:r}",
            )
            raise TypeError(err_msg)

        EmailVerificationToken.objects.create(
            token_id=payload["sub"],
            user=user,
            expiry=EmailVerificationToken.get_default_expiry_date(),
        )

        context = {
            "setup_link": f"{app_origin}/account-setup?token_id={jwt_token}",
        }

        html_content = render_to_string(
            "emails/verification_email.html",
            context,
        )
        # Remove html tags.
        text_content = strip_tags(html_content)

        email_ma = EmailMultiAlternatives(
            subject="Verify your account",
            body=text_content,
            from_email=settings.NO_REPLY_EMAIL,
            to=[email],
        )

        email_ma.attach_alternative(html_content, "text/html")
        email_ma.send()


def resolve_app_origin(app_origin: str | None) -> str:
    """Resolve the frontend origin URL from request origin or settings fallback."""
    cleaned_origin = app_origin.strip() if app_origin else ""
    if cleaned_origin.startswith(("http://", "https://")):
        return cleaned_origin.rstrip("/")
    if settings.DEBUG:
        return f"http://{settings.DOMAIN}:5173"
    return f"https://{settings.DOMAIN}"


def send_organization_invite_email(
    member_uuid: str,
    app_origin: str | None = None,
) -> None:
    """Send an organization invitation email for a pending INVITED membership."""
    member = (
        OrganizationMember.objects.select_related("organization")
        .filter(
            uuid=member_uuid,
            status=OrganizationMemberStatus.INVITED,
        )
        .first()
    )
    if not member or not member.invite_token or member.is_invite_expired:
        logger.info(
            (
                "Skipping organization invite email for member %s "
                "(missing, inactive, or expired)."
            ),
            member_uuid,
        )
        return

    base_origin = resolve_app_origin(app_origin)
    accept_link = f"{base_origin}/login?invite_token={member.invite_token}"
    sign_up_link = f"{base_origin}/sign-up"

    context = {
        "organization_name": member.organization.name,
        "invite_token": member.invite_token,
        "accept_link": accept_link,
        "sign_up_link": sign_up_link,
        "expires_at": member.invite_expires_at,
        "expiry_days": settings.ORGANIZATION_INVITE_EXPIRY_DAYS,
    }

    html_content = render_to_string(
        "emails/organization_invite_email.html",
        context,
    )
    text_content = strip_tags(html_content)

    email_ma = EmailMultiAlternatives(
        subject=f"You've been invited to join {member.organization.name} on MellonPass",
        body=text_content,
        from_email=settings.NO_REPLY_EMAIL,
        to=[member.email],
    )
    email_ma.attach_alternative(html_content, "text/html")
    email_ma.send()

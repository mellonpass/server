import html
import logging
from urllib.parse import urlencode, urlsplit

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

MIN_PRINTABLE_ASCII = 32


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


def _parse_origin(raw: str | None) -> tuple[str, str, str] | None:
    """Parse and validate a bare HTTP(S) origin into (scheme, netloc, origin)."""
    cleaned = raw.strip() if raw else ""
    if not cleaned or any(
        ch.isspace() or ord(ch) < MIN_PRINTABLE_ASCII for ch in cleaned
    ):
        return None

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None

    try:
        _ = parsed.port
    except ValueError:
        return None

    netloc = parsed.netloc.lower()
    return scheme, netloc, f"{scheme}://{netloc}"


def _origin_matches_trusted(scheme: str, netloc: str, trusted: str) -> bool:
    """Check whether (scheme, netloc) matches a trusted origin or *.domain pattern."""
    cleaned_trusted = trusted.strip()
    if not cleaned_trusted:
        return False

    trusted_parsed = urlsplit(cleaned_trusted)
    if trusted_parsed.scheme.lower() != scheme or not trusted_parsed.netloc:
        return False

    trusted_netloc = trusted_parsed.netloc.lower()
    if trusted_netloc.startswith("*."):
        suffix = trusted_netloc[1:]
        return netloc.endswith(suffix) and len(netloc) > len(suffix)
    return netloc == trusted_netloc


def resolve_app_origin(app_origin: str | None) -> str:
    """Resolve the frontend origin URL from trusted request origin or fallback."""
    configured_fallback = _parse_origin(getattr(settings, "APP_ORIGIN", ""))
    if configured_fallback and (settings.DEBUG or configured_fallback[0] == "https"):
        fallback = configured_fallback[2]
    elif settings.DEBUG:
        fallback = f"http://{settings.DOMAIN}:5173"
    else:
        fallback = f"https://{settings.DOMAIN}"

    parsed = _parse_origin(app_origin)
    if not parsed:
        return fallback

    scheme, netloc, normalized_origin = parsed
    if not settings.DEBUG and scheme != "https":
        return fallback

    trusted_origins = list(getattr(settings, "CSRF_TRUSTED_ORIGINS", []))
    trusted_origins.append(fallback)
    if not settings.DEBUG:
        trusted_origins.append(f"https://{settings.DOMAIN}")

    if any(_origin_matches_trusted(scheme, netloc, entry) for entry in trusted_origins):
        return normalized_origin
    return fallback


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
    accept_query = urlencode({"invite_token": member.invite_token})
    accept_link = f"{base_origin}/login?{accept_query}"
    sign_up_link = f"{base_origin}/sign-up"
    safe_org_name = " ".join(member.organization.name.split())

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
    text_content = html.unescape(strip_tags(html_content))

    email_ma = EmailMultiAlternatives(
        subject=f"You've been invited to join {safe_org_name} on MellonPass",
        body=text_content,
        from_email=settings.NO_REPLY_EMAIL,
        to=[member.email],
    )
    email_ma.attach_alternative(html_content, "text/html")
    email_ma.send()

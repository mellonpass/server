from huey.contrib.djhuey import on_commit_task

from mp.emailing import send_organization_invite_email


@on_commit_task()
def send_organization_invite_email_task(
    member_uuid: str,
    app_origin: str | None = None,
) -> None:
    """Dispatch an organization invitation email after the transaction commits."""
    send_organization_invite_email(
        member_uuid=member_uuid,
        app_origin=app_origin,
    )

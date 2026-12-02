from django.utils import timezone


def has_active_pro(user):
    if not getattr(user, 'is_authenticated', False):
        return False
    subscription = getattr(user, 'pro_access', None)
    return bool(
        subscription
        and subscription.is_active
        and subscription.expires_at > timezone.now()
    )

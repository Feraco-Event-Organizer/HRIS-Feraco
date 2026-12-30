"""Self-service "Lupa password": one-time reset link by email.

- The request endpoint answers the same for every email, so it never reveals
  which addresses have an account.
- Tokens are Django's PasswordResetTokenGenerator: valid for
  PASSWORD_RESET_TIMEOUT seconds and void once the password changes (the
  token hashes the password and last_login), so each link works once.
- The link is never stored: the delivery log keeps only SENT/FAILED.
- Requests are limited per account (database, all workers) and per IP
  (cache, best effort) so the form cannot be used to flood an inbox.
"""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from .models import User

EVENT = 'PASSWORD_RESET'
KEY_PREFIX = 'password-reset'
REQUEST_MESSAGE = (
    'Jika email tersebut terdaftar dan aktif, link untuk membuat password baru sudah dikirim. '
    'Periksa kotak masuk atau folder spam.'
)
INVALID_LINK_MESSAGE = 'Link reset password tidak valid atau sudah kedaluwarsa. Silakan minta link baru.'


def _limit_per_user():
    return int(getattr(settings, 'PASSWORD_RESET_LIMIT', 3))


def _limit_per_ip():
    return int(getattr(settings, 'PASSWORD_RESET_IP_LIMIT', 10))


def _window():
    return timedelta(minutes=int(getattr(settings, 'PASSWORD_RESET_WINDOW_MINUTES', 15)))


def timeout_minutes():
    return max(1, int(settings.PASSWORD_RESET_TIMEOUT) // 60)


def _ip_allowed(ip):
    """Best-effort per-IP limit (the default cache is per process)."""
    if not ip:
        return True
    key = f'pwreset-ip:{ip}'
    count = cache.get(key, 0)
    if count >= _limit_per_ip():
        return False
    cache.set(key, count + 1, int(_window().total_seconds()))
    return True


def _user_allowed(user):
    from apps.notifications.models import NotificationDeliveryLog

    recent = NotificationDeliveryLog.objects.filter(
        key__startswith=f'{KEY_PREFIX}:{user.pk}:', created_at__gte=timezone.now() - _window(),
    ).count()
    return recent < _limit_per_user()


def reset_link(user):
    base = (getattr(settings, 'HRIS_PUBLIC_URL', '') or '').rstrip('/')
    if not base:
        return ''
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return f'{base}/reset-password?uid={uid}&token={token}'


def _display_name(user):
    personnel = getattr(user, 'personnel', None)
    return (getattr(personnel, 'full_name', '') if personnel else '') or user.get_full_name() or user.email


def request_reset(email, ip=None):
    """Send a reset link when `email` belongs to an active account.

    Returns what happened ('sent', 'queued', 'unknown', 'limited', 'no_url',
    ...) for logging and tests only; callers must answer REQUEST_MESSAGE
    whatever it is.
    """
    from apps.notifications.services import send_secret_email

    email = (email or '').strip()
    if not email or '@' not in email:
        return 'unknown'
    if not _ip_allowed(ip):
        return 'limited'
    # Same lookup as login (first account with this email).
    user = User.objects.filter(email__iexact=email).select_related('personnel').first()
    if user is None or not user.is_active:
        return 'unknown'
    if not _user_allowed(user):
        return 'limited'
    link = reset_link(user)
    if not link:
        return 'no_url'
    subject = '[HRIS] Reset password akun Anda'
    body = (
        f'Halo {_display_name(user)},\n\n'
        'Kami menerima permintaan untuk membuat password baru akun HRIS Feraco Anda. '
        'Buka link berikut untuk mengatur password baru:\n\n'
        f'{link}\n\n'
        f'Link berlaku {timeout_minutes()} menit dan hanya bisa dipakai sekali.\n\n'
        'Jika Anda tidak meminta reset password, abaikan email ini. Password Anda tidak berubah.'
    )
    stamp = timezone.now().strftime('%Y%m%d%H%M%S%f')
    return send_secret_email(f'{KEY_PREFIX}:{user.pk}:{stamp}', EVENT, user.email, subject, body)


def user_from_link(uid, token):
    """The active user the link belongs to, or None when the link is invalid/expired/used."""
    try:
        pk = force_str(urlsafe_base64_decode(str(uid or '')))
        user = User.objects.filter(pk=int(pk), is_active=True).first()
    except (TypeError, ValueError, OverflowError):
        return None
    if user is None or not default_token_generator.check_token(user, str(token or '')):
        return None
    return user


def notify_password_changed(user):
    """Security notice after a reset, so an unauthorized reset is noticed."""
    from apps.notifications.services import notify_profile_security

    when = timezone.localtime().strftime('%d-%m-%Y %H:%M')
    notify_profile_security(
        f'password-reset-done:{user.pk}:{timezone.now():%Y%m%d%H%M%S%f}',
        [user.email],
        '[HRIS] Password akun Anda telah diubah',
        f'Halo {_display_name(user)},\n\n'
        f'Password akun HRIS Feraco Anda baru saja diubah lewat fitur lupa password ({when} WIB). '
        'Semua sesi login lain sudah dikeluarkan.\n\n'
        'Jika bukan Anda yang mengubahnya, segera hubungi HR.',
    )

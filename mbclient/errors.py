"""Exceptions."""


class MBError(Exception):
    """Base error."""


class MBAuthError(MBError):
    """Login rejected or token invalid -> re-login needed."""


class MBAuthTemporaryError(MBError):
    """Temporary server error (5xx/404) - token is kept."""


class MBAuth2FAError(MBAuthError):
    """Account has 2FA enabled - not supported."""


class MBLegalTermsError(MBAuthError):
    """Legal terms could not be accepted during login."""


class MBBlockedError(MBError):
    """Mercedes returned HTTP 429 - account/IP temporarily blocked."""


class MBCommandError(MBError):
    """A car command failed or timed out."""

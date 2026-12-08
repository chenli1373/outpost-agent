"""User-confirmation contracts for actions whose effects are uncertain."""

from typing import Literal, cast


ConfirmationResolution = Literal['succeeded', 'failed', 'cancelled']


def validate_resolution(value: str) -> ConfirmationResolution:
    if value not in {'succeeded', 'failed', 'cancelled'}:
        raise ValueError('resolution must be succeeded, failed, or cancelled')
    return cast(ConfirmationResolution, value)


__all__ = ['ConfirmationResolution', 'validate_resolution']

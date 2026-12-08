from pydantic import BaseModel, Field


class Policy(BaseModel):
    """Inbox authorization policy; execution policy will grow around this contract."""

    enabled: bool
    model_only: bool = Field(default=False, strict=True)
    declared_public_or_synthetic: bool = False
    reviewed_and_authorized: bool = False
    daily_model_limit: int | None = Field(default=None, gt=0)

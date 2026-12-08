from dataclasses import dataclass


@dataclass(frozen=True)
class ArtifactRef:
    id: int
    task_id: int
    session_id: int
    kind: str
    format: str
    version: int
    content_ref: str
    created_at: str

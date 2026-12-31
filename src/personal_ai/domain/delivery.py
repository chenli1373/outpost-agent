"""File requirements describe results, never grant tools or filesystem access."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re


def output_slots(outputs, instruction):
    """Keep multiplicity, but never turn a model-invented name into an instruction."""
    slots = []
    for value in outputs or ():
        if re.fullmatch(r'\*\.[a-zA-Z0-9]{1,16}', value):
            slots.append(value.lower())
        elif (value in instruction and value not in {'.', '..'} and value.isprintable()
              and not any(c in value for c in '*/\\')):
            slots.append(value)
        else:
            slots.append('*')
    return slots


@dataclass(frozen=True)
class DeliveryCheck:
    matched: tuple[tuple[str, int], ...] = ()
    missing: tuple[str, ...] = ()

    @classmethod
    def evaluate(cls, slots, snapshots):
        # Latest version of each output wins. Two snapshots of the same path
        # cannot satisfy two requirements. Match specific names before wildcards.
        remaining = {path: artifact for path, (artifact, size) in snapshots.items() if size > 0}
        matched, missing = [], []
        for slot in sorted(slots, key=lambda s: (s.startswith('*'), s == '*')):
            for path, artifact in remaining.items():
                name = PurePosixPath(path).name
                if slot == '*' or slot == name or (slot.startswith('*.') and name.lower().endswith(slot[1:])):
                    matched.append((slot, artifact))
                    del remaining[path]
                    break
            else:
                missing.append(slot)
        return cls(tuple(matched), tuple(missing))

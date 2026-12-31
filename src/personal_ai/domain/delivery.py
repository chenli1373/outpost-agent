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
    invalid: tuple[tuple[str, str], ...] = ()

    def explanation(self):
        labels = {'snapshot_mismatch': '快照不一致', 'invalid_format': '格式校验失败',
                  'empty': '空文件', 'empty_or_binary': '没有有效文本'}
        reasons = dict(self.invalid)

        def display(slot):
            label = '未命名文件' if slot == '*' else slot
            return f'{label}（{labels[reasons[slot]]}）' if slot in reasons else label
        missing = '、'.join(map(display, self.missing))
        return f'已核对 {len(self.matched)} 份文件，尚缺有效交付：{missing}。'

    @classmethod
    def evaluate(cls, slots, snapshots):
        # Latest version of each output wins. Two snapshots of the same path
        # cannot satisfy two requirements. Match specific names before wildcards.
        remaining = dict(snapshots)
        matched, missing, invalid = [], [], []
        for slot in sorted(slots, key=lambda s: (s.startswith('*'), s == '*')):
            issue = None
            for path, (artifact, problem) in remaining.items():
                name = PurePosixPath(path).name
                if slot == '*' or slot == name or (slot.startswith('*.') and name.lower().endswith(slot[1:])):
                    if problem:
                        issue = problem
                        continue
                    matched.append((slot, artifact))
                    del remaining[path]
                    break
            else:
                missing.append(slot)
                if issue:
                    invalid.append((slot, issue))
        return cls(tuple(matched), tuple(missing), tuple(invalid))

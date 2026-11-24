from dataclasses import dataclass, field

from anyio import Event


def source_hash(source: str) -> str:
    """MurmurHash2 (seed zero), encoded as an unsigned decimal string."""
    data = source.encode("utf-8")
    mask = 0xFFFFFFFF
    multiplier = 0x5BD1E995
    result = len(data)
    end = len(data) // 4 * 4
    for offset in range(0, end, 4):
        word = int.from_bytes(data[offset : offset + 4], "little")
        word = word * multiplier & mask
        word ^= word >> 24
        word = word * multiplier & mask
        result = (result * multiplier & mask) ^ word
    if end < len(data):
        result ^= int.from_bytes(data[end:], "little")
        result = result * multiplier & mask
    result ^= result >> 13
    result = result * multiplier & mask
    return str(result ^ (result >> 15))


@dataclass
class ExecutionSequence:
    next: int = 0
    changed: Event = field(default_factory=Event)
    reset_reason: str | None = None

    def advance(self) -> None:
        self.next += 1
        self.changed.set()
        self.changed = Event()

    def reset(self, reason: str) -> None:
        self.reset_reason = reason
        self.changed.set()

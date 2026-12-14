"""Join independently rendered mono, signed 16-bit narration before tempo adjustment."""

from itertools import islice


def pause_frames(previous, current, sample_rate, playback_rate, *, intro=False):
    """Return the missing quiet frames, preserving both recordings in full."""
    if sample_rate <= 0 or playback_rate <= 0:
        raise ValueError('Positive sample and playback rates required')
    target = round(sample_rate * playback_rate * (0.53 if intro else 0.34))
    if not len(previous) or not len(current):
        return 0
    # Count the two quiet edges only. A quiet region within a word is not a join.
    for edge in (reversed(previous), iter(current)):
        for value in islice(edge, target):
            if abs(int(value)) > 327:
                break
            target -= 1
    return target
